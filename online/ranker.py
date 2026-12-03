"""
电商推荐打分排序器（全链路唯一不调大模型的环节）。

为什么排序用规则、不用 LLM：
1. 可解释：每一分的来源都能拆开（命中 3 条需求 / 评分 4.8 / 价格在预算内）；
2. 可回归：规则排序结果稳定，离线评测能对比、能定位退化；
3. 可控：能显式加业务约束（同质化惩罚、库存健康度），模型排不出来；
4. 便宜：30 条候选排序是纯内存计算，几毫秒，不烧 token。

打分公式（满分 1）：
  0.55 需求命中率   用户提的每个实体条件，商品是否真的具备（最重要）
  0.20 商品质量     score / 5
  0.15 价格优势     有预算：1 - price/预算；无预算：按 500 元归一
  0.10 库存健康度   库存充足优先，避免推荐即将缺货的商品
  同质化惩罚：同类别超过 3 个，每多一个 -0.08（避免结果全是同一类目）

排序需要"证据"（商品具备哪些功效/人群），候选查询只返回 5 列，所以这里做一次
批量回查：一条 Cypher 把 30 条候选的关系集合全拉回来，避免 N+1。
"""
import config
from utils.storage.neo4j_client import neo4j_client

# 槽位字段 -> 证据字段（判"命中"时用：用户在 effect 槽说了"不闷痘"，就看商品的 effects 里有没有）
SLOT_TO_FIELD = {
    "category": "categories", "brand": "brands", "effect": "effects",
    "crowd": "crowds", "scene": "scenes", "attribute": "attributes",
}

# 一次批量回查所有候选的证据，避免"30 条候选发 30 条 Cypher"的 N+1 问题
EVIDENCE_QUERY = """
MATCH (p:Product) WHERE p.sku_id IN $skus
OPTIONAL MATCH (p)-[:HAS_EFFECT]->(e:Effect)
OPTIONAL MATCH (p)-[:SUITABLE_FOR]->(c:Crowd)
OPTIONAL MATCH (p)-[:HAS_ATTRIBUTE]->(a:Attribute)
OPTIONAL MATCH (p)-[:USED_IN]->(s:Scene)
OPTIONAL MATCH (p)-[:BELONGS_TO]->(cat:Category)
OPTIONAL MATCH (p)-[:HAS_BRAND]->(b:Brand)
RETURN p.sku_id AS sku_id,
       collect(DISTINCT e.name) AS effects,
       collect(DISTINCT c.name) AS crowds,
       collect(DISTINCT a.name) AS attributes,
       collect(DISTINCT s.name) AS scenes,
       collect(DISTINCT cat.name) AS categories,
       collect(DISTINCT b.name) AS brands
"""


def fetch_evidence(skus: list) -> dict:
    """
    批量拉取候选商品的"证据集合"。

    为什么用 OPTIONAL MATCH + collect(DISTINCT ...)：
    商品可能没有某个关系（比如香水没有功效），OPTIONAL 保证它仍然返回一行，
    collect 把多关系压成数组，30 个商品只要 1 次查询。

    参数:
        skus: 候选 sku_id 列表
    返回:
        {sku_id: {effects: [...], crowds: [...], categories: [...], ...}}
    """
    rows = neo4j_client.run_cypher(EVIDENCE_QUERY, {"skus": skus})
    return {r["sku_id"]: r for r in rows}


def score_one(product: dict, evidence: dict, matched: dict, price_max: float) -> tuple:
    """
    给单个商品打分，并输出"命中/未命中"明细（理由生成要用）。

    参数:
        product:  候选商品 {"sku_id","name","price","score","stock"}
        evidence: 该商品的证据集合（来自 fetch_evidence）
        matched:  实体链接结果 {"effect": [{"name": "不闷痘"}], ...}
        price_max: 用户预算上限，None 表示没提预算
    返回:
        (总分, {"hits": [...], "misses": [...], "hit_rate": 0.67})
    """
    hits, misses = [], []
    # 逐个槽位比对：用户说的每个标准词，商品是否真的具备
    for slot, items in matched.items():
        field = SLOT_TO_FIELD.get(slot)
        if not field:
            continue                      # 非图谱槽位（如 keywords）不参与打分
        values = set(evidence.get(field, []))   # set 化：判断 O(1)，且避免重复计数
        for item in items:
            (hits if item["name"] in values else misses).append(f"{slot}:{item['name']}")

    total = len(hits) + len(misses)
    # 用户一个条件都没提时给 0.5 中性分，避免"无条件查询"被系统性压低
    hit_rate = (len(hits) / total) if total else 0.5
    # 质量：5 分制归一化；缺评分按 3.0 兜底（不给高分也不给 0 分）
    quality = (product.get("score") or 3.0) / 5.0
    price = product.get("price") or 0
    # 价格优势：有预算按预算归一，没预算按 500 元这条"心理价位线"归一
    price_score = max(0.0, 1.0 - price / price_max) if price_max else max(0.0, 1.0 - price / 500.0)
    # 库存健康：>=20 件满分，有货但少给 0.6，无货 0（图查询已过滤 0 库存，这里兜底防脏数据）
    stock_score = 1.0 if (product.get("stock") or 0) >= 20 else (0.6 if product.get("stock") else 0.0)

    # 加权求和，权重总和为 1，最终分数落在 [0, 1]
    final = 0.55 * hit_rate + 0.20 * quality + 0.15 * price_score + 0.10 * stock_score
    return round(final, 4), {"hits": hits, "misses": misses, "hit_rate": round(hit_rate, 3)}


def rank_items(candidates: list, matched: dict, price_max: float = None, top_n: int = 6) -> list:
    """
    候选列表 -> 打过分、排好序、去过同质化的 Top-N。

    参数:
        candidates: n_run 节点产出的候选商品（30 条以内）
        matched:    实体链接结果
        price_max:  预算上限
        top_n:      最终返回条数（默认 6，前端一屏能展示）
    返回:
        每个元素在候选基础上多了 rank_score / match_detail / evidence 三个字段
    """
    if not candidates:
        return []

    # ① 一次批量回查，避免逐条查库（N+1）
    evidence_map = fetch_evidence([c["sku_id"] for c in candidates])
    scored = []
    for c in candidates:
        ev = evidence_map.get(c["sku_id"], {})
        score, detail = score_one(c, ev, matched, price_max)
        # 用 dict 展开的方式往上叠字段，原候选的 5 列不动
        scored.append({**c, "rank_score": score, "match_detail": detail, "evidence": ev})
    scored.sort(key=lambda x: x["rank_score"], reverse=True)   # 初排：按分数降序

    # ② 同质化惩罚：结果不能全是同一类目，用户要的是"挑一挑"而不是"看一堆差不多的"
    category_count = {}
    for item in scored:
        cats = item["evidence"].get("categories") or ["unknown"]
        cat = cats[0]                       # 取第一个类目作为代表
        category_count[cat] = category_count.get(cat, 0) + 1
        if category_count[cat] > 3:         # 第 4 个开始，每多一个扣 0.08
            item["rank_score"] = round(item["rank_score"] - 0.08, 4)
    scored.sort(key=lambda x: x["rank_score"], reverse=True)   # 惩罚会改变顺序，需要重排
    return scored[:top_n]


def template_reasons(products: list, unmatched: dict) -> dict:
    """
    模型不可用时的理由模板（保证"永远有结果、永远有理由"）。

    参数:
        products:  排序后的商品列表（含 match_detail）
        unmatched: 未覆盖概念 {"effect": ["不显老"]}
    返回:
        {"summary": 总体说明, "items": [{"sku_id","reason"}]}
    """
    items = []
    for p in products:
        hits = (p.get("match_detail") or {}).get("hits", [])
        # 基础理由：评分 + 价格；有命中项就补一句"哪几个条件对上了"
        reason = f"评分 {p['score']}，价格 ¥{p['price']}"
        if hits:
            reason += "，" + "、".join(h.replace(":", "：") for h in hits[:2]) + " 都符合你的要求"
        items.append({"sku_id": p["sku_id"], "reason": reason})

    summary = f"按你的需求筛出 {len(products)} 款，已按匹配度排序。"
    # 把"图谱没覆盖的词"如实写出来，避免用户以为我们忽略了他说的话
    words = [w for v in (unmatched or {}).values() for w in v]
    if words:
        summary += f"（{'、'.join(words)} 暂未覆盖，未纳入筛选）"
    return {"summary": summary, "items": items}
