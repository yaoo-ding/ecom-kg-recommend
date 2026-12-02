"""
大模型统一入口 + LLM 输出 JSON 的容错解析。

为什么要单独一个模块：
1. 全项目只在这里创建一次客户端（连接池、key、超时只配一处）；
2. 换模型/换供应商（DashScope、vLLM、LM Studio）只改 config + 这里；
3. 模型输出格式不稳，容错解析也必须只写一份，否则每个调用点都要重复处理 ```json 包裹。

对外只暴露两个函数：
    chat(prompt) -> str        调一次模型，拿纯文本
    parse_json(text) -> dict   把文本里的 JSON 抠出来
"""
import json
import re

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

import config

# ------------------------------------------------------------------
# 全局单例：结构化任务（抽槽位、生成 Cypher、写推荐理由）要求输出稳定，
# 温度压到 0.1 左右；temperature 由 config 从 .env 读取，方便按场景调。
# 注意：ChatOpenAI 只是构造客户端，真正发请求发生在 invoke() 时。
# ------------------------------------------------------------------
llm = ChatOpenAI(
    api_key=config.MODEL_API_KEY,          # 模型密钥，来自 .env 的 MODEL_API_KEY
    base_url=config.MODEL_BASE_URL,        # OpenAI 兼容地址，可指向 DashScope / vLLM / 本地服务
    model=config.MODEL_NAME,               # 模型名，例如 qwen-plus
    temperature=config.MODEL_TEMPERATURE,  # 越低越确定，适合抽取与代码生成
)


def chat(prompt: str) -> str:
    """
    单轮调用模型，返回纯文本（不保留角色、不带历史）。

    参数:
        prompt: 完整的提示词（本项目的 prompt 都由 llm_extractor 拼好，这里只负责发）
    返回:
        模型回复的字符串内容
    异常:
        网络错误 / 鉴权失败(401) / 限流 会直接抛出，由调用方决定重试还是兜底
        （在线链路里每个节点都有 try/except，不会让异常穿透到接口层）
    """
    # invoke 接收消息列表；这里只有一条 HumanMessage，等价于"用户说一句话"
    response = llm.invoke([HumanMessage(content=prompt)])
    # .content 是模型正文；工具调用等字段本项目用不到
    return response.content


def parse_json(text: str) -> dict:
    """
    容错解析模型输出里的 JSON。

    模型常见的三种"不听话"：
        1. 用 ```json ... ``` 包起来（最常见）
        2. 前面加一句"好的，以下是结果："
        3. 结尾多一段解释

    处理方式：先去掉代码块标记 -> 找第一个 { 和最后一个 } -> 截取中间部分解析。
    这比正则匹配 "```json(...)```" 更稳，因为有的模型用 ``` 不带语言名。

    参数:
        text: 模型原始输出
    返回:
        dict（模型按要求输出的是对象，不是数组）
    异常:
        ValueError: 文本里根本没有 {} 或 JSON 语法错误 -> 调用方走重试/兜底
    """
    text = (text or "").strip()
    # 剥掉代码块标记；```json 与 ``` 都替换成空串
    text = re.sub(r"```json|```", "", text).strip()
    # 截取最外层花括号：模型前后加的解释性文字被自然丢弃
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("模型输出中没有 JSON")
    # 只解析花括号区间，避免"以下是结果"这类前缀导致 json.loads 失败
    return json.loads(text[start:end + 1])


if __name__ == "__main__":
    # 本地连通性自测：能打印出一句话说明 key / base_url / 模型名配对了
    print(chat("用一句话介绍你自己"))
