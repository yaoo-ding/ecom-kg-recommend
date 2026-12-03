"""
第三步：写入 Neo4j（4.4 版本）。

面试必问的三个决策：
1) 为什么先节点、后关系？
   关系写入依赖 MATCH 两端节点。节点不存在时 MATCH 返回空集，MERGE 什么都不写，
   而且不报错 —— 这是最隐蔽的数据丢失。先节点后关系，保证每条边都能落地。

2) 为什么用 MERGE 而不是 CREATE？
   同一个"不闷痘"会被几十个商品引用。用 CREATE 会建出几十个同名节点，
   图谱直接碎掉，查询只能命中一部分。MERGE = 存在复用、不存在新建。
   再加唯一约束（上一个脚本建好的），物理层面双保险。

3) 为什么数值属性以结构化表为准？
   抽取负责"谁有什么功效"这类语义关系；价格/库存/评分这种数值，LLM 会抄错。
   所以这里从 product_base 回填权威属性，图结构来自抽取、数值事实来自商家表。

批量策略：每条语句独立 session（4.4 驱动下最省心）。
数据量大时改成一个事务批量提交（100~200 条/批）以提升吞吐，
用 UNWIND $rows AS row 一次提交一批，而不是在 Python 里循环发 N 条。
"""

import os as _os
import sys as _sys
# 允许 `python offline/xxx.py` 直接运行时也能找到项目根的 config / utils
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import json
import os

import config
from utils.storage.data_io import load_product_base
from utils.storage.neo4j_client import neo4j_client

# 只允许这些字段落到 Product 节点上（白名单，防止抽取结果把脏字段带进图）
PRODUCT_PROPS = ["name", "sku_id", "price", "stock", "score", "is_on_sale"]


def load_cleaned() -> list:
    """
    读取四层校验后的抽取结果（入库只用 cleaned 这一份）。

    返回:
        [{"sku_id": "...", "entities": [...], "relations": [...]}]
    异常:
        FileNotFoundError: 没跑过 offline/extract_kg.py
    """
    if not os.path.exists(config.EXTRACT_CLEANED_PATH):
        raise FileNotFoundError("缺少 cleaned 抽取结果，先跑 offline/extract_kg.py")
    with open(config.EXTRACT_CLEANED_PATH, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_authoritative(auth_df) -> dict:
    """
    从商品表构建"权威属性"字典：sku_id -> 价格/库存/评分/名称/在售状态。

    参数:
        auth_df: offline/data_clean.py 产出的结构化表
    返回:
        {sku_id: {name, sku_id, price, stock, score, is_on_sale}}
    """
    auth = {}
    for _, row in auth_df.iterrows():
        auth[row["sku_id"]] = {
            "name": row["name"], "sku_id": row["sku_id"],
            # 显式转类型：CSV 读回来可能是 numpy 类型，Neo4j 驱动只接受 Python 原生类型
            "price": float(row["price"]), "stock": int(row["stock"]),
            "score": float(row["score"]), "is_on_sale": bool(row["is_on_sale"]),
        }
    return auth


def write_nodes(items: list, auth: dict):
    """
    遍历每条商品的抽取结果，把其中的实体写入对应标签的节点。

    策略:
    - Product：身份用 item 的 sku_id（不是模型抽的标题），属性用权威表回填；
    - Category：额外带 parent 字段（有则写入，类目树后续可扩展）；
    - 其余实体：只写 name。

    参数:
        items: cleaned 抽取结果
        auth:  sku_id -> 权威属性
    """
    count = 0
    for item in items:
        for e in item["entities"]:
            label, name = e["entity_type"], e["name"]
            if label == "Product":
                sku = item["sku_id"]                       # 商品身份以 SKU 为准，不信模型抄的
                # 权威属性里取不到该 SKU 时退回"名称+sku"的最小属性集，保证节点不空
                props = {k: v for k, v in auth.get(sku, {"name": name, "sku_id": sku}).items()
                         if k in PRODUCT_PROPS}
                neo4j_client.write_entity("Product", sku, props)
            elif label == "Category":
                parent = (e.get("properties") or {}).get("parent", "")
                neo4j_client.write_entity(label, name,
                                          {"name": name, "parent": parent} if parent else {"name": name})
            else:
                neo4j_client.write_entity(label, name, {"name": name})
            count += 1
    print(f"节点写入语句 {count} 条")


def write_relations(items: list, title2sku: dict):
    """
    遍历关系写入边（此时节点已全部存在，MATCH 一定能命中）。

    两端 key 的取法:
    - 商品端一律用 SKU（稳定主键，标题随时会改）；
    - 另一端如果不是商品，直接用实体名；
    - 另一端如果是商品（COMPLEMENT_WITH / SUBSTITUTE_OF），用标题反查 SKU，
      查不到就跳过 —— 宁可少一条边，也不要写悬空边。

    参数:
        items:      cleaned 抽取结果
        title2sku:  商品标题 -> sku_id
    """
    count, skipped = 0, 0
    for item in items:
        for r in item["relations"]:
            f_type, t_type = r["from_type"], r["to_type"]
            # 商品端统一用 SKU；另一端若是商品（互补/替代），用标题反查 SKU
            f_val = item["sku_id"] if f_type == "Product" else r["from_entity_name"]
            if t_type == "Product":
                t_val = title2sku.get(r["to_entity_name"])
                if not t_val:
                    skipped += 1
                    continue                            # 关系指向的商品不存在，跳过而不是写悬空边
            else:
                t_val = r["to_entity_name"]

            neo4j_client.write_relation(
                f_type, f_val, r["rel_type"], t_type, t_val,
                {"confidence": r.get("properties", {}).get("confidence", 0.9)},
            )
            count += 1
    print(f"关系写入 {count} 条（跳过 {skipped} 条指向不存在商品的关系）")


def main():
    """
    完整入图流程：建约束索引 -> 先节点 -> 后关系 -> 打印库内分布自检。
    """
    neo4j_client.create_indexes()          # 必须先建唯一约束，MERGE 才会走索引
    items = load_cleaned()
    auth_df = load_product_base()
    auth = load_authoritative(auth_df)
    title2sku = {v["name"]: k for k, v in auth.items()}   # 标题 -> SKU 反查表

    write_nodes(items, auth)               # 第一步：所有节点
    write_relations(items, title2sku)      # 第二步：所有关系（此时两端都已在图里）

    print("\n===== 库内分布 =====")
    print(neo4j_client.count_nodes())      # 自检：数量对不上说明抽取或校验有问题
    neo4j_client.close()


if __name__ == "__main__":
    main()
