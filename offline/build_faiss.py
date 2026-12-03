"""
第四步：构建两套 FAISS 索引。

实体索引：从 Neo4j 拉 7 类节点的 name，每个 Label 一个索引（解决跨类型串味）。
商品索引：从详情文本 + 结构化表构建，只服务于"图查询失败时的语义兜底"。

为什么从数据库拉实体名而不是从抽取结果读：
图谱是唯一事实源。入库后可能有清洗之外的合并（比如人工修正别名），
以库里的实际节点为准，索引和图上永远一致；从抽取结果读容易出现"索引有、图上没有"。

更新策略：
- 实体集合变化（新增类目/人群）-> 全量重建（数据量小，几秒完成）；
- 只新增商品 -> 可以走增量 add（FAISS 支持 add_with_ids），生产里按天调度。
"""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import json

import config
from utils.storage.data_io import load_product_base
from utils.storage.faiss_store import build_doc_index, build_entity_indexes
from utils.storage.neo4j_client import neo4j_client


def build_entities():
    """
    从 Neo4j 拉全量实体名 -> 按标签建索引 -> 落一份统计文件。

    统计文件（entity_index_meta.json）用于上线自检：
    如果某类实体数量突然变成 0，说明上游入图出了问题，索引会静默失效。
    """
    names_by_label = neo4j_client.get_all_nodes_by_label()
    stats = build_entity_indexes(names_by_label)
    print("实体索引:", stats)
    total = sum(stats.values())
    print(f"实体索引合计 {total} 个实体")
    _os.makedirs(config.FAISS_DIR, exist_ok=True)   # 目录可能还不存在，写 meta 前先建
    # 记录本次索引规模，便于对比上一版（回归排查"索引变小了"这类问题）
    with open(f"{config.FAISS_DIR}/entity_index_meta.json", "w", encoding="utf-8") as f:
        json.dump({"total": total, "by_label": stats}, f, ensure_ascii=False, indent=2)


def build_products():
    """
    商品全文索引：文本来自 product_text.jsonl，展示字段来自结构化表。

    这样做的好处：文案（用于语义匹配）和数值（用于卡片展示）各取权威来源，
    不会因为文案里写了"199"而把价格搞错。
    """
    df = load_product_base().set_index("sku_id")     # 以 sku_id 为索引，方便按行取数
    texts, metas = [], []
    with open(config.PRODUCT_TEXT_JSONL, "r", encoding="utf-8") as f:
        for line in f:
            record = json.loads(line)
            row = df.loc[record["sku_id"]]           # 同一 SKU 的权威字段
            texts.append(record["content"])          # 向量化对象：详情长文本
            metas.append({
                "sku_id": record["sku_id"], "name": row["name"],
                "price": float(row["price"]), "score": float(row["score"]),
                "stock": int(row["stock"]),
            })
    n = build_doc_index(texts, metas)
    print(f"商品索引: {n} 条 -> {config.DOC_INDEX_PATH}")


if __name__ == "__main__":
    build_entities()     # 先实体（实体链接要用）
    build_products()     # 后商品（兜底召回要用）
    neo4j_client.close()
