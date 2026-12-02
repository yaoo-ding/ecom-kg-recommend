"""
Streamlit 演示界面（面试现场用这个最好讲）。

三块信息刚好对应面试官的三层追问：
1. 主区：推荐结论 + 商品卡片 + 每条的推荐理由   → "效果怎么样"
2. 折叠区：槽位 / 实体链接 / Cypher / 重试次数  → "底层怎么做的"
3. 侧栏：链路六步说明                          → "整体流程"

用法：
    streamlit run ui/app.py
"""
import os
import sys
import time

import streamlit as st

# streamlit 执行的是脚本本身，工作目录不一定在项目根，必须手动把根目录塞进 sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from online.query_pipeline import EcomKGRecommendPipeline  # noqa: E402

EXAMPLES = [
    "我是油皮，想找200以内不容易闷痘的防晒",
    "送女朋友的礼物，300左右的香水",
    "敏感肌能用的温和洁面，最好不含香精",
    "熬夜后皮肤干，想要保湿的面霜，预算300以内",
    "你好",
]

SOURCE_LABEL = {
    "graph_kg": "图谱精确检索",
    "vector_fallback": "语义兜底召回",
    "direct": "直接回答（未找货）",
}


def render_sidebar():
    """
    渲染侧栏：示例问题下拉 + 链路六步说明 + 排序公式。

    为什么侧栏放"链路六步"：
        面试时面试官通常先问"你整体怎么做的"，侧栏这句话就是现成的回答提纲，
        不需要你现场想顺序。
    """
    with st.sidebar:
        st.header("示例问题")
        # selectbox 只负责"选中"，点按钮才真正写入 session_state，
        # 否则用户一选就覆盖输入框，会打断自己正在敲的问题
        example = st.selectbox("点一条试试", EXAMPLES, label_visibility="collapsed")
        if st.button("填入问题", use_container_width=True):
            st.session_state["query"] = example

        st.divider()
        st.markdown("**链路六步**")
        st.markdown(
            "1. 意图识别 → 决定走不走找货链路\n"
            "2. 槽位抽取 → 类目/功效/人群/场景/预算\n"
            "3. 实体链接 → 口语对齐图谱标准词（FAISS）\n"
            "4. 生成 + 校验 Cypher（EXPLAIN，最多重试 3 次）\n"
            "5. 执行 → 规则排序 → 生成理由\n"
            "6. 失败或为空 → 向量兜底（明确标记）"
        )
        st.divider()
        st.caption("排序公式：0.55 命中率 + 0.20 质量 + 0.15 价格 + 0.10 库存，同类目 >3 个 -0.08")


@st.cache_resource(show_spinner=False)
def get_pipeline() -> EcomKGRecommendPipeline:
    """图编译一次就够，缓存住，避免每次点按钮都重建 LangGraph。"""
    return EcomKGRecommendPipeline()


def render_result(out: dict, cost_ms: float):
    """
    渲染一轮推荐结果：结论文字 + 商品卡片 + 底层过程折叠区。

    参数:
        out:     pipeline.run() 的返回字典
        cost_ms: 本次端到端耗时（毫秒），由 main 计时后传入
    返回: 无（直接写进 Streamlit 页面）
    """
    # 第一层：给结论。面试官先看"答得像不像人话"，这段就是模型生成的自然语言总结
    st.subheader("推荐结论")
    st.write(out["answer"] or "（无回答）")

    # 兜底必须显式提示：宁可说"没完全满足"，也不能让用户以为筛选条件真的生效了
    if out["fallback_used"]:
        st.warning("本次走的是语义兜底召回，筛选条件未完全满足。")

    products = out.get("data", [])
    if products:
        # 第二层：商品卡片。左栏文字（名称/理由）+ 右栏数值（价格/评分/库存/匹配分），
        # 匹配分 rank_score 是排序器算出来的，展示它是为了"可解释"
        for p in products:
            with st.container(border=True):
                left, right = st.columns([3, 1])
                with left:
                    st.markdown(f"**{p['name']}** `{p['sku_id']}`")
                    st.caption(p.get("reason") or "（无理由）")
                with right:
                    st.metric("价格", f"¥{p['price']:g}")
                    st.caption(f"评分 {p['score']} · 库存 {p['stock']} · 匹配分 {p['rank_score']}")
    else:
        st.info("没有找到合适商品，可以放宽条件再试。")

    # 第三层：一行元信息。来源说明走的是图谱还是兜底，候选数/重试次数说明链路健康度
    st.caption(
        f"来源：{SOURCE_LABEL.get(out['source'], out['source'])} · "
        f"候选 {out.get('candidate_count', 0)} 个 · Cypher 重试 {out.get('cypher_retry', 0)} 次 · "
        f"耗时 {cost_ms:.0f} ms"
    )

    # 第四层：折叠区三个页签，对应面试三层追问（怎么解析 / 怎么查 / 怎么兜底）
    with st.expander("查看底层过程（面试展示用）"):
        tab1, tab2, tab3 = st.tabs(["需求解析", "检索语句", "链路调试"])
        # 页签一：需求理解。槽位是"抽到了什么"，实体链接是"口语怎么对齐到标准词"
        with tab1:
            st.write("**槽位**")
            st.json(out.get("slots", {}))
            st.write("**实体链接（口语 → 图谱标准词）**")
            st.json(out.get("matched_entities", {}))
            st.write("**图谱未覆盖的概念**")
            st.json(out.get("unmatched_entities", {}))
        # 页签二：实际执行的 Cypher。空字符串说明这轮没走图谱（闲聊或兜底），也要讲清楚
        with tab2:
            code = "\n\n".join(out.get("cypher", [])) or "-- 本轮未生成 Cypher（非找货意图或走了兜底）"
            st.code(code, language="cypher")
        # 页签三：链路级调试信息，排查"为什么这次没查到"时看这里
        with tab3:
            st.json({
                "intent": out.get("intent"),
                "source": out.get("source"),
                "fallback_used": out.get("fallback_used"),
                "candidate_count": out.get("candidate_count"),
                "cypher_retry": out.get("cypher_retry"),
                "debug": out.get("debug", {}),
            })


def main():
    """
    页面入口：布局 → 侧栏 → 输入框 → 跑链路 → 渲染结果。

    注意 Streamlit 的执行模型：
        每次交互（点按钮、改输入）都会从头重跑整个脚本，
        所以状态要放 st.session_state，重对象要放 @st.cache_resource。
    """
    st.set_page_config(page_title="电商知识图谱推荐", page_icon="🛍️", layout="wide")
    st.title("🛍️ 电商知识图谱推荐 Demo")
    st.caption("提问 → 槽位抽取 → 实体链接 → Cypher 生成/校验 → 图检索 → 规则排序 → 推荐理由")

    render_sidebar()

    # 输入框默认值取自 session_state：侧栏"填入问题"按钮写入的就是这个键
    query = st.text_input("你想买什么？", value=st.session_state.get("query", EXAMPLES[0]))
    # 没点按钮就到此为止：避免每次重跑脚本都自动调一次大模型（费钱又慢）
    if not st.button("开始推荐", type="primary"):
        st.stop()

    # 计时包住整条链路：这个数字会显示在结果底部，面试时说"端到端 X 毫秒"就用它
    with st.spinner("检索中…"):
        t0 = time.time()
        # user_id 固定为 demo_user：本项目没有做用户画像，这个字段只为接口形态完整
        out = get_pipeline().run(query, user_id="demo_user")
        cost_ms = (time.time() - t0) * 1000

    render_result(out, cost_ms)


if __name__ == "__main__":
    main()
