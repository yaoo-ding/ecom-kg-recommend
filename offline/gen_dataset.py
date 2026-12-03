"""
造数：生成 N 条电商商品种子数据（默认 1 万），并直出结构化三元组。

为什么需要这个脚本：
教学版只有 24 条商品，验证不了"1 万级"的建图耗时、索引规模、缓存命中率。
这个脚本用"类目 × 品牌 × 功效 × 人群 × 场景 × 属性"的组合扩写出 N 条，
每条自带结构化标签，因此**三元组可以直接由标签推导出来**，不需要跑 1 万次大模型抽取
（那是几十小时的活，不适合造数）。

重要区分（面试要讲清）：
- 真实数据：详情文案 -> LLM 抽取 -> 四层校验 -> 入库（offline/extract_kg.py）
- 本次造数：结构化标签 -> 直接映射成三元组 -> 入库（本脚本 --emit-triples）
两者产出的 cleaned 文件格式完全一致，下游 build_graph_bulk / build_faiss 共用同一套代码。
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config

# ---------------- 词表（与 data/schema.json 的 vocab 保持一致） ----------------
CATEGORY = ["防晒", "面霜", "洁面", "精华", "口红", "香水", "卸妆", "面膜"]
BRAND = ["澄野", "MOLI", "白鹿纪", "栖光", "NorthLab"]
EFFECT = ["不闷痘", "控油", "保湿", "美白提亮", "抗老紧致", "防晒黑", "温和不刺激", "显白", "持久不脱妆"]
SCENE = ["通勤", "户外", "约会", "送礼", "学生日常", "熬夜后", "运动"]
CROWD = ["油皮", "干皮", "混油皮", "敏感肌", "孕妇", "学生党", "熟龄肌"]
ATTRIBUTE = ["不含酒精", "无香精", "防水防汗", "便携装", "大容量", "可湿敷", "清爽质地", "滋润质地"]

# 每个类目的价格带与规格写法（让价格分布接近真实，不是全站一个区间）
CATEGORY_CFG = {
    "防晒": ((59, 399), ["SPF50+ 50ml", "SPF30 30ml", "SPF50 60ml"]),
    "面霜": ((89, 899), ["50g", "30g 滋润版", "60g 大容量"]),
    "洁面": ((39, 199), ["120g", "150ml 氨基酸"]),
    "精华": ((129, 1299), ["30ml", "20ml 精华液", "50ml 大瓶"]),
    "口红": ((69, 399), ["3.5g 正装", "迷你装 1.8g", "限定色 3.5g"]),
    "香水": ((199, 1599), ["30ml", "50ml 淡香", "100ml 大瓶"]),
    "卸妆": ((49, 259), ["200ml 卸妆水", "100g 卸妆膏"]),
    "面膜": ((29, 299), ["10片装", "5片 补水款", "20片 大容量"]),
}

# 搭配关系：防晒之后要卸妆，口红之后也要卸妆
COMPLEMENT = {"防晒": "卸妆", "口红": "卸妆", "面膜": "面霜", "洁面": "面霜",
              "精华": "面霜", "香水": "口红", "卸妆": "洁面", "面霜": "精华"}

# 标题模板：至少 5 种句式轮换，避免 1 万条标题长得一模一样
TITLE_TPL = [
    "{brand}{effect}{category}{spec}",
    "{brand}{category} {spec} {effect}",
    "【{scene}】{brand}{category}{spec}",
    "{brand}{category} {attr}{spec}",
    "{effect}{category} {brand} {spec}",
    "{category} {brand} {effect} {attr} {spec}",
]


def _pick(rng, pool, k):
    """从池里随机取 k 个（不重复），k 可能大于池长度。"""
    k = min(k, len(pool))
    return rng.sample(pool, k)


def build_one(idx: int, rng: random.Random) -> dict:
    """生成一条商品（结构化的，还没拼成文案）。"""
    category = rng.choice(CATEGORY)
    brand = rng.choice(BRAND)
    (low, high), specs = CATEGORY_CFG[category]

    # 价格：区间内偏低价（长尾分布），并归到 .0 / .9 结尾，看起来像手工定价
    base = low + (high - low) * (rng.random() ** 1.6)
    price = float(int(base)) + rng.choice([0.0, 0.9])

    # 功效和类目要有点常识：防晒必带"防晒黑"，口红必带"显白/持久"
    effects = []
    if category == "防晒":
        effects.append("防晒黑")
        effects += _pick(rng, [e for e in EFFECT if e != "防晒黑"], rng.randint(1, 2))
    elif category == "口红":
        effects.append(rng.choice(["显白", "持久不脱妆"]))
        effects += _pick(rng, ["保湿", "温和不刺激"], 1)
    else:
        effects = _pick(rng, EFFECT, rng.randint(1, 3))
    effects = list(dict.fromkeys(effects))  # 去重且保序

    crowds = _pick(rng, CROWD, rng.randint(1, 2))
    scenes = _pick(rng, SCENE, rng.randint(1, 2))
    attributes = _pick(rng, ATTRIBUTE, rng.randint(0, 2))

    spec = rng.choice(specs)
    title = rng.choice(TITLE_TPL).format(
        brand=brand, category=category, spec=spec,
        effect=effects[0], scene=scenes[0], attr=(attributes[0] if attributes else "经典款"),
    )

    # 3% 缺货、3% 下架：用来测"库存为 0 不推荐"和"下架不召回"两条路径
    stock = 0 if rng.random() < 0.03 else rng.randint(10, 500)
    on_sale = 0 if rng.random() < 0.03 else 1
    # 评分和价格弱相关（贵的普遍分高一点），保留一位小数
    score = round(min(5.0, 3.4 + (price / high) * 0.9 + rng.uniform(-0.4, 0.6)), 1)

    return {
        "sku_id": f"SKU{idx:05d}",
        "title": title,
        "name": title,
        "price": round(price, 2),
        "stock": stock,
        "score": score,
        "category": category,
        "brand": brand,
        "is_on_sale": on_sale,
        "effects": effects,
        "crowds": crowds,
        "scenes": scenes,
        "attributes": attributes,
    }


def to_detail_text(p: dict) -> str:
    """拼成详情页文案，给 build_faiss 做向量化（也模拟真实抽取的输入形态）。"""
    parts = [f"{p['title']}，{p['brand']}出品，属于{p['category']}类目。"]
    if p["effects"]:
        parts.append("主要功效：" + "、".join(p["effects"]) + "。")
    if p["crowds"]:
        parts.append("适合" + "、".join(p["crowds"]) + "使用。")
    if p["scenes"]:
        parts.append("推荐场景：" + "、".join(p["scenes"]) + "。")
    if p["attributes"]:
        parts.append("产品特点：" + "、".join(p["attributes"]) + "。")
    parts.append(f"售价{int(p['price'])}元，现货{p['stock']}件。")
    return "".join(parts)


def to_triples(p: dict, rng: random.Random, by_cat: dict, by_cat_brand: dict) -> dict:
    """
    结构化标签 -> 三元组（等价于 LLM 抽取 + 四层校验之后的产物）。

    产出格式与 offline/extract_kg.py 的 cleaned 文件完全一致，
    这样 build_graph_bulk.py 不需要为"造数"和"真实数据"写两套代码。
    """
    entities = [
        {"entity_type": "Product", "name": p["title"]},
        {"entity_type": "Category", "name": p["category"]},
        {"entity_type": "Brand", "name": p["brand"]},
    ]
    entities += [{"entity_type": "Effect", "name": e} for e in p["effects"]]
    entities += [{"entity_type": "Crowd", "name": c} for c in p["crowds"]]
    entities += [{"entity_type": "Scene", "name": s} for s in p["scenes"]]
    entities += [{"entity_type": "Attribute", "name": a} for a in p["attributes"]]

    conf = lambda: round(rng.uniform(0.88, 0.99), 2)
    rels = [
        # 商品对维度：一端一定是商品，另一端是词节点，方向写死
        {"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "BELONGS_TO",
         "to_type": "Category", "to_entity_name": p["category"], "properties": {"confidence": conf()}},
        {"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "HAS_BRAND",
         "to_type": "Brand", "to_entity_name": p["brand"], "properties": {"confidence": conf()}},
    ]
    for e in p["effects"]:
        rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "HAS_EFFECT",
                     "to_type": "Effect", "to_entity_name": e, "properties": {"confidence": conf()}})
    for c in p["crowds"]:
        rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "SUITABLE_FOR",
                     "to_type": "Crowd", "to_entity_name": c, "properties": {"confidence": conf()}})
    for s in p["scenes"]:
        rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "USED_IN",
                     "to_type": "Scene", "to_entity_name": s, "properties": {"confidence": conf()}})
    for a in p["attributes"]:
        rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "HAS_ATTRIBUTE",
                     "to_type": "Attribute", "to_entity_name": a, "properties": {"confidence": conf()}})

    # 商品对商品：替代（同类目同品牌）—— 支撑"缺货/超预算时换一款"
    siblings = by_cat_brand.get((p["category"], p["brand"]), [])
    if len(siblings) > 1 and rng.random() < 0.9:
        other = rng.choice([s for s in siblings if s["sku_id"] != p["sku_id"]])
        rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "SUBSTITUTE_OF",
                     "to_type": "Product", "to_entity_name": other["sku_id"], "properties": {"confidence": conf()}})

    # 商品对商品：互补（防晒↔卸妆）—— 支撑搭配推荐
    comp_cat = COMPLEMENT.get(p["category"])
    if comp_cat and rng.random() < 0.35:
        candidates = by_cat.get(comp_cat, [])
        if candidates:
            other = rng.choice(candidates)
            rels.append({"from_type": "Product", "from_entity_name": p["sku_id"], "rel_type": "COMPLEMENT_WITH",
                         "to_type": "Product", "to_entity_name": other["sku_id"], "properties": {"confidence": conf()}})

    return {"sku_id": p["sku_id"], "entities": entities, "relations": rels}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=10000, help="生成多少条商品")
    parser.add_argument("--seed", type=int, default=42, help="随机种子，保证可复现")
    parser.add_argument("--emit-triples", action="store_true", default=True,
                        help="同时输出 cleaned 三元组（默认开）")
    args = parser.parse_args()

    rng = random.Random(args.seed)
    products = [build_one(i + 1, rng) for i in range(args.n)]

    # 先建索引，供"替代/互补"关系挑选另一端
    by_cat, by_cat_brand = {}, {}
    for p in products:
        by_cat.setdefault(p["category"], []).append(p)
        by_cat_brand.setdefault((p["category"], p["brand"]), []).append(p)

    os.makedirs(config.RAW_DIR, exist_ok=True)
    os.makedirs(config.EXTRACT_DIR, exist_ok=True)

    # ① CSV：给 MySQL 的 LOAD DATA 用（列名用 title，和表结构对应）
    csv_path = os.path.join(config.RAW_DIR, "product_base.csv")
    cols = ["sku_id", "title", "price", "stock", "score", "category", "brand", "is_on_sale"]
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write(",".join(cols) + "\n")
        for p in products:
            # 标题里可能有逗号，按 CSV 规则加引号
            row = [str(p[c]).replace('"', '""') for c in cols]
            f.write(",".join(f'"{v}"' if ("," in v or '"' in v) else v for v in row) + "\n")

    # ② parquet：给离线脚本（build_faiss）读，列名保持 name
    try:
        import pandas as pd

        df = pd.DataFrame(products)[["sku_id", "name", "price", "stock", "score",
                                     "category", "brand", "is_on_sale"]]
        df.to_parquet(config.PRODUCT_BASE_PARQUET, index=False)
    except Exception as exc:
        print(f"⚠️  parquet 写入失败（{exc}），后续脚本会读 CSV")

    # ③ 详情文案：给商品向量索引用
    with open(config.PRODUCT_TEXT_JSONL, "w", encoding="utf-8") as f:
        for p in products:
            f.write(json.dumps({"sku_id": p["sku_id"], "content": to_detail_text(p)},
                               ensure_ascii=False) + "\n")

    # ④ 三元组：给建图用
    total_rel = 0
    if args.emit_triples:
        with open(config.EXTRACT_CLEANED_PATH, "w", encoding="utf-8") as f:
            for p in products:
                item = to_triples(p, rng, by_cat, by_cat_brand)
                total_rel += len(item["relations"])
                f.write(json.dumps(item, ensure_ascii=False) + "\n")

    print(f"✅ 商品 {len(products)} 条 -> {csv_path}")
    print(f"✅ 详情文案 -> {config.PRODUCT_TEXT_JSONL}")
    print(f"✅ 三元组  -> {config.EXTRACT_CLEANED_PATH}（关系 {total_rel} 条，平均 {total_rel / len(products):.1f} 条/商品）")
    print(f"   类目分布: " + ", ".join(f"{k}={len(v)}" for k, v in sorted(by_cat.items())))


if __name__ == "__main__":
    main()
