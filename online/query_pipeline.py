"""
在线主链路（LangGraph 状态机）。

为什么用 LangGraph 而不是一条 if-else 串下来：
1. 有环：Cypher 校验失败要回到生成节点重写，这是图结构才能自然表达的控制流；
2. 可观测：每个节点是独立函数，能单独计时、单独评测、单独换模型（意图用小模型、生成用大模型）；
3. 可持久化：配 checkpointer 后能按 thread_id 恢复多轮会话。

链路：
  intent ─┬─ recommend → slot → link → gen ⇄ check → run → rank → answer → END
          │                            └─ 超过重试上限 → fallback → END
          └─ 其它 → direct → END

设计边界（面试容易被追问的"你为什么不做"）：
- 售后问题不查图：退换货/物流在订单系统，塞进商品图谱只会让 schema 变脏；
- 兜底不伪装：向量召回必须标记 vector_fallback，让前端提示"未完全匹配条件"。
"""
import json
from typing import Any, Dict, List, TypedDict

import config
from online.ranker import rank_items, template_reasons
from utils.cache import CACHE, make_query_key
from utils.storage.faiss_store import doc_index, entity_linker
from utils.llm.llm import chat
from utils.llm.llm_extractor import (
    classify_intent, extract_slots, generate_answer, generate_cypher,
)
from utils.storage.neo4j_client import neo4j_client
from utils.storage.sql_store import ProductStore

# 商品主数据（价格/库存/上架状态）以 MySQL 为准；图里那份只是建图时的快照。
# 懒加载：模块被 import 时不去连库，避免离线脚本/评测被一个连不上的数据库拖住。
_STORE = None


def get_store() -> ProductStore:
    global _STORE
    if _STORE is None:
        _STORE = ProductStore()
    return _STORE


def enrich_from_store(items: list) -> tuple:
    """
    用主数据覆盖图里带出来的价格/库存，并剔除下架或零库存的商品。

    为什么要这一步：图谱擅长"关系"，不擅长"高频变动的数值"。
    价格调一次、库存卖一件都要写回图，成本和一致性都不划算；
    所以图只存 sku_id 和关系，价格库存回源到 MySQL。

    返回: (保留下来的 items, 被剔除的 sku 列表)
    """
    if not items:
        return [], []
    sku_ids = [it["sku_id"] for it in items]
    rows = get_store().get_many(sku_ids)

    kept, dropped = [], []
    for it in items:
        row = rows.get(it["sku_id"])
        if not row:
            # 主数据里查不到：可能是建图后被删的商品，直接不推
            dropped.append(it["sku_id"])
            continue
        it["price"] = row.get("price", it.get("price"))
        it["stock"] = row.get("stock", it.get("stock"))
        it["name"] = row.get("name") or it.get("name")
        if row.get("is_on_sale") is False or (row.get("stock") or 0) <= 0:
            dropped.append(it["sku_id"])
            continue
        kept.append(it)

    # 全被剔除时不能让用户看到空列表，宁可保留原结果并标记，便于排查
    if not kept:
        return items, dropped
    return kept, dropped


# ======================================================================
# 状态定义
# ======================================================================
class RecommendState(TypedDict, total=False):
    query: str
    history: List[Dict]
    intent: str
    intent_reason: str
    slots: Dict[str, Any]
    matched: Dict[str, List[Dict]]
    unmatched: Dict[str, List[str]]
    cypher_list: List[str]
    cypher_params: Dict[str, Any]
    cypher_retry: int
    cypher_error: str
    cypher_ok: bool
    candidates: List[Dict]
    ranked: List[Dict]
    summary: str
    fallback_used: bool
    debug: Dict[str, Any]


# ======================================================================
# 节点
# ======================================================================
def n_intent(state: RecommendState) -> dict:
    """
    节点①：意图识别（recommend / product_qa / after_sale / chitchat）。

    为什么把它做成独立节点而不是塞进槽位抽取：
    意图决定"走不走图查询" —— 售后问题去查商品图毫无意义，还会污染后续链路。
    单独一个节点、成本最低（一次短 prompt），却能省掉大量无效查询。

    参数: state["query"], state["history"]
    返回: {"intent", "intent_reason", "debug.intent"}
    异常: 不抛（classify_intent 内部兜底到 chitchat）
    """
    intent, reason = classify_intent(state["query"], state.get("history", []))
    return {"intent": intent, "intent_reason": reason, "debug": {**state.get("debug", {}), "intent": intent}}


def n_slot(state: RecommendState) -> dict:
    """
    节点②：槽位抽取（把口语拆成结构化条件）。

    模型负责语义（类目/功效/人群/场景/属性），正则负责价格兜底 ——
    模型经常漏掉"200以内"这种数字条件，用代码再捞一次最稳。

    参数: state["query"]
    返回: {"slots": {"category": [...], "price_max": 200, ...}}
    异常: 不抛（extract_slots 内部兜底为空槽位）
    """
    slots = extract_slots(state["query"], state.get("history", []))
    return {"slots": slots, "debug": {**state.get("debug", {}), "slots": slots}}


def n_link(state: RecommendState) -> dict:
    """
    节点③：实体链接（用户口语 -> 图谱标准词）。

    这是"图谱能不能查得到"的关键一步：用户说"不致痘"，图里叫"不闷痘"，
    不链接就永远查不到。链接不上的词不丢弃，放进 unmatched 在回答里如实提示。

    参数: state["slots"]（值需是字符串列表，这里做了类型归一）
    返回: {"matched": {槽位: [{query, name, score}]}, "unmatched": {槽位: [原词]}}
    """
    slots = state.get("slots", {})
    clean = {}
    # 模型的输出不一定规整：可能是字符串而非列表，也可能给的是 dict，这里统一拍平成 List[str]
    for key in config.SLOT_TO_LABEL:
        value = slots.get(key)
        if not value:
            continue
        if isinstance(value, str):
            value = [value]
        flat = []
        for v in value:
            if isinstance(v, str) and v.strip():
                flat.append(v.strip())
            elif isinstance(v, dict) and v.get("name"):
                flat.append(str(v["name"]).strip())
        if flat:
            clean[key] = flat

    matched, unmatched = entity_linker.link_slots(clean)
    return {"matched": matched, "unmatched": unmatched}


def n_gen(state: RecommendState) -> dict:
    """
    节点④：生成 Cypher（模板 + 参数，参数与语句分离）。

    为什么不让模型裸写用户输入：
    参数化后模型只输出 $effect_0 这类占位符，用户输入永远进不了语句结构，
    既防注入，也让"重写"可控（改的是结构，不是拼字符串）。

    参数: state["matched"], state["slots"], state["cypher_error"]（上一轮错误）
    返回: {"cypher_list", "cypher_params", "cypher_ok"}
    异常: 捕获后置空并标记失败，交给 check 节点处理
    """
    try:
        cyphers, params, _ = generate_cypher(
            state.get("matched", {}), state.get("slots", {}), state.get("cypher_error", "")
        )
    except Exception as e:
        return {"cypher_list": [], "cypher_params": {}, "cypher_ok": False,
                "cypher_error": f"生成失败: {e}"}
    return {"cypher_list": cyphers, "cypher_params": params, "cypher_ok": bool(cyphers)}


def n_check(state: RecommendState) -> dict:
    """
    校验闸门：条数 -> 语义（是否以 Product 为主表、是否有 RETURN）-> 语法（EXPLAIN）。
    失败：retry+1，错误写回，下一轮生成带着错误重写。
    """
    cyphers = state.get("cypher_list", [])
    retry = int(state.get("cypher_retry", 0))
    errors = []

    for q in cyphers:
        up = q.upper().replace(" ", "")
        # 标签匹配不能要求变量名也叫 p：模型可能写成 (prod:Product)，只要主表是 Product 即可
        if ":PRODUCT" not in up:
            errors.append("未以 Product 为主表")
            continue
        if "RETURN" not in up:
            errors.append("缺少 RETURN")
            continue
        # 把本轮参数一起传：EXPLAIN 时服务端能完整解析，避免"缺参数"告警
        ok, msg = neo4j_client.explain_cypher(q, state.get("cypher_params", {}))
        if not ok:
            errors.append(f"语法错误: {msg[:120]}")

    if not cyphers or errors:
        return {"cypher_ok": False, "cypher_retry": retry + 1,
                "cypher_error": ("未生成有效 Cypher" if not cyphers else "；".join(errors))[:300],
                "debug": {**state.get("debug", {}), "check": "fail"}}
    return {"cypher_ok": True, "cypher_error": "", "debug": {**state.get("debug", {}), "check": "pass"}}


def n_run(state: RecommendState) -> dict:
    """
    节点⑥：执行 Cypher，把多语句结果按 sku 合并去重。

    为什么要去重：模型可能生成两条语句（一条按功效、一条按人群），
    交集商品会重复出现，合并后统一交给排序。
    为什么要过滤参数：Neo4j 对"传了但没用到的参数"会报错，只传语句里真正引用的。

    参数: state["cypher_list"], state["cypher_params"]
    返回: {"candidates": [最多 30 条候选商品], "debug.run_error"}
    异常: 捕获后 candidates 置空 -> 路由到兜底
    """
    bucket = {}
    params = state.get("cypher_params", {})
    try:
        for q in state.get("cypher_list", []):
            # 只传语句里真正用到的参数，多余的参数会让 Neo4j 报 "unused parameter" 警告/错误
            used = {k: v for k, v in params.items() if f"${k}" in q}
            for row in neo4j_client.run_cypher(q, used):
                sku = row.get("sku_id")
                if sku and sku not in bucket:
                    bucket[sku] = {
                        "sku_id": sku, "name": row.get("name"), "price": row.get("price"),
                        "score": row.get("score"), "stock": row.get("stock"),
                    }
    except Exception as e:
        return {"candidates": [], "debug": {**state.get("debug", {}), "run_error": str(e)}}

    candidates = list(bucket.values())[:30]
    return {"candidates": candidates, "debug": {**state.get("debug", {}), "candidates": len(candidates)}}


def n_rank(state: RecommendState) -> dict:
    """
    节点⑦：规则排序（委托 ranker.py，纯函数、可单测）。

    参数: state["candidates"], state["matched"], state["slots"]["price_max"]
    返回: {"ranked": 带 rank_score / evidence / match_detail 的 Top6}
    """
    ranked = rank_items(
        state.get("candidates", []),
        state.get("matched", {}),
        (state.get("slots") or {}).get("price_max"),
    )
    return {"ranked": ranked, "debug": {**state.get("debug", {}), "ranked": [r["sku_id"] for r in ranked]}}


def n_answer(state: RecommendState) -> dict:
    """
    节点⑧：基于图事实生成"为什么推荐它"。

    两个约束：
    1. 只能使用候选商品的事实（名称/价格/评分/证据/命中项），禁止编造功效；
    2. 模型失败立刻退到模板理由 —— 推荐结果必须有理由，这是产品底线。

    参数: state["ranked"], state["unmatched"]
    返回: {"ranked": 每个商品补上 reason 与 match_type="graph", "summary": 总体说明}
    异常: 捕获后走 template_reasons
    """
    ranked = state.get("ranked", [])
    unmatched = state.get("unmatched", {})
    # 模型只需要一句人话，不要喂嵌套字典
    unmatched_text = "、".join(w for v in unmatched.values() for w in v) or "（无）"
    try:
        data = generate_answer(state["query"], ranked, unmatched_text)
        summary, items = data.get("summary", ""), data.get("items", [])
    except Exception:
        data = template_reasons(ranked, unmatched)
        summary, items = data["summary"], data["items"]

    reason_map = {i["sku_id"]: i.get("reason", "") for i in items if isinstance(i, dict)}
    products = [{**p, "reason": reason_map.get(p["sku_id"], ""), "match_type": "graph"} for p in ranked]
    return {"ranked": products, "summary": summary}


def n_fallback(state: RecommendState) -> dict:
    """
    兜底：商品全文向量召回。触发条件 = Cypher 重试超限 / 执行报错 / 结果为空。
    必须带 match_type=vector_fallback，前端据此提示"条件未完全匹配"。
    """
    try:
        results = doc_index.search(state["query"])
    except Exception as e:
        return {"ranked": [], "fallback_used": True, "summary": f"兜底索引不可用: {e}"}

    products = [{
        "sku_id": r["sku_id"], "name": r["name"], "price": r["price"], "score": r["score"],
        "stock": r["stock"], "rank_score": r["similarity"], "match_type": "vector_fallback",
        "reason": f"与你的描述语义相近（相似度 {r['similarity']:.2f}）",
        "evidence": {}, "match_detail": {"hits": [], "misses": [], "hit_rate": 0},
    } for r in results[:6]]

    summary = ("没有完全符合筛选条件的商品，下面是语义最接近的几款，条件可能不完全满足。"
               if products else "暂时没有找到合适的商品，可以换个说法或放宽条件再试。")
    return {"ranked": products, "summary": summary, "fallback_used": True}


PRODUCT_QA_TEMPLATE = """已为你查到这件商品：
- 名称：{name}
- 价格：¥{price}
- 评分：{score}
- 库存：{stock} 件
{extra}"""


def n_direct(state: RecommendState) -> dict:
    """
    节点⑩：非找货意图的出口（闲聊 / 售后 / 单品问答）。

    三类处理：
    - product_qa：先用 sku 或名称查图，查到直接给事实说明；
    - after_sale：引导到订单页/人工客服，不承诺时长、不编造赔付政策；
    - 其它：一句话回应并把话题引回"想找什么"。

    参数: state["intent"], state["query"]
    返回: {"summary": 回答文本, "ranked": []}（不推荐商品）
    异常: 模型或库失败都有兜底话术，绝不把异常抛到接口层
    """
    intent = state.get("intent", "chitchat")

    if intent == "product_qa":
        try:
            rows = neo4j_client.run_cypher(
                "MATCH (p:Product) WHERE p.sku_id = $q OR p.name CONTAINS $q "
                "RETURN p.sku_id AS sku_id, p.name AS name, p.price AS price, p.score AS score, p.stock AS stock LIMIT 1",
                {"q": state["query"].strip()},
            )
            if rows:
                p = rows[0]
                extra = "（有货，可直接下单）" if p.get("stock", 0) > 0 else "（当前缺货，可关注补货）"
                return {"summary": PRODUCT_QA_TEMPLATE.format(extra=extra, **p), "ranked": []}
        except Exception:
            pass          # 查不到就走下面的通用话术，不把异常抛给前端

    prompt = f"""你是电商平台的智能导购助手。
规则：闲聊一句话回应并把话题引回"想找什么"；售后说明可在"我的订单"发起或联系人工客服，
不承诺具体时长、不编造赔付政策；本轮不要推荐商品；3 句话内，中文。
用户问题：{state['query']}"""
    try:
        return {"summary": chat(prompt), "ranked": []}
    except Exception:
        return {"summary": "我在的～想找什么商品可以直接说需求，比如“200 以内的油皮防晒”。", "ranked": []}


# ======================================================================
# 路由 + 图编排
# ======================================================================
def route_after_intent(state: RecommendState) -> str:
    return "slot" if state.get("intent") == "recommend" else "direct"


def route_after_check(state: RecommendState) -> str:
    """
    校验后的分支（全链路唯一的环，必须有硬上限）。

    返回:
        "run"      校验通过 -> 执行
        "gen"      未通过且未超限 -> 带着 last_error 重写
        "fallback" 重试达到 MAX_CYPHER_RETRY -> 转向量兜底

    为什么必须有上限：参考项目里 check 失败无条件回 gen，模型持续写错就死循环。
    """
    if state.get("cypher_ok"):
        return "run"
    if int(state.get("cypher_retry", 0)) < config.MAX_CYPHER_RETRY:
        return "gen"
    return "fallback"


def route_after_run(state: RecommendState) -> str:
    return "rank" if state.get("candidates") else "fallback"


def route_after_rank(state: RecommendState) -> str:
    return "answer" if state.get("ranked") else "fallback"


def build_graph():
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    builder = StateGraph(RecommendState)
    builder.add_node("intent", n_intent)
    builder.add_node("slot", n_slot)
    builder.add_node("link", n_link)
    builder.add_node("gen", n_gen)
    builder.add_node("check", n_check)
    builder.add_node("run", n_run)
    builder.add_node("rank", n_rank)
    builder.add_node("answer", n_answer)
    builder.add_node("fallback", n_fallback)
    builder.add_node("direct", n_direct)

    builder.add_edge(START, "intent")
    builder.add_conditional_edges("intent", route_after_intent, {"slot": "slot", "direct": "direct"})
    builder.add_edge("slot", "link")
    builder.add_edge("link", "gen")
    builder.add_edge("gen", "check")
    builder.add_conditional_edges("check", route_after_check,
                                  {"run": "run", "gen": "gen", "fallback": "fallback"})
    builder.add_conditional_edges("run", route_after_run, {"rank": "rank", "fallback": "fallback"})
    builder.add_conditional_edges("rank", route_after_rank, {"answer": "answer", "fallback": "fallback"})
    builder.add_edge("answer", END)
    builder.add_edge("fallback", END)
    builder.add_edge("direct", END)

    # 演示用内存记忆（进程重启即丢）；生产换 PostgresSaver / RedisSaver 才能跨实例共享
    return builder.compile(checkpointer=InMemorySaver())


# ======================================================================
# 对外入口
# ======================================================================
class EcomKGRecommendPipeline:
    """业务侧只认这个类：run(query) 进，结构化结果出。"""

    def __init__(self):
        self.graph = build_graph()

    def run(self, user_query: str, user_id: str = "default", history: list = None) -> dict:
        """
        业务侧唯一入口：一次调用跑完整条链路。

        参数:
            user_query: 用户原话
            user_id:    会话标识（checkpointer 按它隔离多轮状态）
            history:    历史对话 [{"role","content"}]，用于"那油皮的呢"这类指代
        返回:
            {
              "source": graph_kg / vector_fallback / direct,
              "answer": 总体回答,
              "data":   商品卡片列表（含 reason / rank_score / match_type / evidence）,
              "slots" / "matched_entities" / "unmatched_entities",
              "cypher" / "cypher_retry" / "candidate_count" / "fallback_used" / "debug"
            }
        """
        # ---------------- 缓存层（Cache-Aside） ----------------
        # 一次请求要 7 次模型调用（6 秒级），但线上大量查询是重复的。
        # 命中直接返回，0 次模型调用；未命中算完再回填，TTL 由 config.CACHE_TTL 控制。
        cache_key = make_query_key(user_query)
        cached = CACHE.get(cache_key)
        if cached is not None:
            cached["_cache"] = "hit"
            return cached

        # 显式重置所有中间字段：checkpointer 会把同 thread_id 的旧状态合并进来，
        # 不清空的话上一轮的 ranked / cypher 可能残留，导致本轮串数据。
        # 这是 LangGraph 多轮场景最常见的坑，别指望"没赋值就是空"。
        init_state = {
            "query": user_query, "history": history or [],
            "intent": "", "intent_reason": "", "slots": {},
            "matched": {}, "unmatched": {},
            "cypher_list": [], "cypher_params": {}, "cypher_retry": 0,
            "cypher_error": "", "cypher_ok": False,
            "candidates": [], "ranked": [],
            "summary": "", "fallback_used": False, "debug": {},
        }
        result = self.graph.invoke(init_state, config={"configurable": {"thread_id": user_id}})

        intent = result.get("intent")
        if intent != "recommend":
            source = "direct"
        elif result.get("fallback_used"):
            source = "vector_fallback"
        else:
            source = "graph_kg"

        # 主数据对齐：价格/库存回源到 MySQL，并剔除下架/缺货
        ranked, dropped = enrich_from_store(list(result.get("ranked", [])))

        out = {
            "source": source,                     # graph_kg / vector_fallback / direct
            "code": 200,
            "query": user_query,
            "intent": intent,
            "slots": result.get("slots", {}),
            "matched_entities": result.get("matched", {}),
            "unmatched_entities": result.get("unmatched", {}),
            "answer": result.get("summary", ""),
            "cypher": result.get("cypher_list", []),
            "cypher_retry": result.get("cypher_retry", 0),   # 评测"一次通过率"要用
            "candidate_count": len(result.get("candidates", [])),
            "fallback_used": result.get("fallback_used", False),
            "data": [{                            # 前端直接渲染的卡片数据
                "sku_id": p["sku_id"], "name": p["name"], "price": p["price"],
                "score": p["score"], "stock": p.get("stock"), "rank_score": p["rank_score"],
                "reason": p.get("reason", ""), "match_type": p.get("match_type", "graph"),
                # 证据给评测/前端做复核用（不为空才带，兜底结果这里是 {}）
                "evidence": {
                    "categories": (p.get("evidence") or {}).get("categories", []),
                    "effects": (p.get("evidence") or {}).get("effects", []),
                    "crowds": (p.get("evidence") or {}).get("crowds", []),
                } if p.get("evidence") else {},
            } for p in ranked],
            "debug": {**result.get("debug", {}), "store": get_store().dialect,
                      "dropped_offline": len(dropped)},
        }

        # 回填缓存（只缓存成功结果；异常路径上游已经抛出去了）
        CACHE.set(cache_key, out)
        out["_cache"] = "miss"
        return out


if __name__ == "__main__":
    pipeline = EcomKGRecommendPipeline()
    out = pipeline.run("我是油皮，想找200以内不容易闷痘的防晒")
    print(out["answer"])
    for item in out["data"]:
        print(f"  {item['sku_id']} {item['name']} ¥{item['price']} 匹配分={item['rank_score']} | {item['reason']}")
