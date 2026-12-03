"""
批量建图（1 万级）：UNWIND 分批写入 Neo4j。

为什么不能用 build_neo4j_graph.py 的做法（逐条 session.run）：
每条商品 9~10 条关系，1 万商品 ≈ 9.3 万条语句。
逐条写 = 9.3 万次网络往返，实测要几十分钟；
用 UNWIND 把 1000 条打包成一条语句，往返次数降到百级，分钟级完成。
（如果走 HTTP API，差距会更大，因为每次都有一个完整的请求-响应周期。）

四个必须遵守的顺序：
1. 先建唯一约束再写数据 —— MERGE 才能走索引，否则每写一条都全表扫；
2. 先写节点再写关系 —— 关系靠 MATCH 命中节点，节点不存在就写不进去；
3. 商品节点用 sku_id 做 MERGE 键 —— 标题会改，SKU 不会；
4. 价格库存从权威表回填 —— 不信模型抽的数值（这里权威表是 parquet/CSV）。
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from utils.storage.neo4j_client import neo4j_client

BATCH = config.NEO4J_BATCH_SIZE

# 商品节点允许写入的属性（白名单，防止模型抽的脏字段进库）
PRODUCT_PROPS = {"name", "price", "stock", "score", "is_on_sale"}


def load_authority() -> dict:
    """读商品权威表：sku_id -> {name, price, stock, score, is_on_sale}。"""
    import pandas as pd

    if os.path.exists(config.PRODUCT_BASE_PARQUET):
        df = pd.read_parquet(config.PRODUCT_BASE_PARQUET)
    else:
        df = pd.read_csv(config.PRODUCT_BASE_CSV)

    if "title" in df.columns and "name" not in df.columns:
        df = df.rename(columns={"title": "name"})

    auth = {}
    for row in df.to_dict("records"):
        auth[str(row["sku_id"])] = {
            "name": str(row["name"]),
            "price": float(row["price"]),
            "stock": int(row["stock"]),
            "score": float(row["score"]),
            "is_on_sale": bool(int(row["is_on_sale"])),
        }
    return auth


def load_cleaned(limit: int = None) -> list:
    """流式读 cleaned 文件；limit 用于小批量验证。"""
    items = []
    with open(config.EXTRACT_CLEANED_PATH, "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            items.append(json.loads(line))
            if limit and len(items) >= limit:
                break
    return items


def clear_graph():
    """清空图（只用于重建，生产里要走版本化双写而不是删库）。"""
    neo4j_client.run_cypher("MATCH (n) DETACH DELETE n")


def write_nodes(items: list, auth: dict) -> int:
    """
    按标签分组，每组一条 UNWIND 语句。

    节点去重靠 MERGE + 唯一约束：同一个"不闷痘"被 3000 个商品引用，只会有一个节点。
    """
    buckets = defaultdict(dict)   # {label: {name: props}}，用 dict 天然去重
    for item in items:
        for e in item["entities"]:
            label, name = e["entity_type"], e["name"]
            if label == "Product":
                sku = item["sku_id"]
                # 权威表取不到就退回最小属性集，保证节点不空
                props = auth.get(sku, {"name": name})
                buckets["Product"][sku] = {k: v for k, v in props.items() if k in PRODUCT_PROPS}
            else:
                buckets[label][name] = {"name": name}

    written = 0
    for label, mapping in buckets.items():
        rows = [{"key": k, **v} for k, v in mapping.items()]
        # 商品用 sku_id 当键，其余用 name
        key_field = "sku_id" if label == "Product" else "name"
        cypher = (
            f"UNWIND $rows AS row "
            f"MERGE (n:{label} {{{key_field}: row.key}}) "
            f"SET n += row"
        )
        for i in range(0, len(rows), BATCH):
            neo4j_client.run_cypher(cypher, {"rows": rows[i:i + BATCH]})
            written += len(rows[i:i + BATCH])
        print(f"  节点 {label:10s} {len(rows):>6d}")
    return written


def write_relations(items: list) -> int:
    """
    关系按"类型 + 两端标签"分组，每条语句处理一批。

    两端 key 的取法：
    - Product 端一律用 sku_id（cleaned 里商品对商品的关系已经把 name 填成 sku）；
    - 非商品端用实体名。
    """
    groups = defaultdict(list)   # {(rel_type, from_label, to_label): [ {f, t, c} ]}
    for item in items:
        for r in item["relations"]:
            f_type, t_type, rel = r["from_type"], r["to_type"], r["rel_type"]
            # 商品端统一成 sku：实体名里存的是 sku_id
            f_val = item["sku_id"] if f_type == "Product" else r["from_entity_name"]
            t_val = r["to_entity_name"]
            groups[(rel, f_type, t_type)].append({
                "f": f_val, "t": t_val,
                "c": float((r.get("properties") or {}).get("confidence", 0.9)),
            })

    written = 0
    for (rel, f_type, t_type), rows in groups.items():
        fk = "sku_id" if f_type == "Product" else "name"
        tk = "sku_id" if t_type == "Product" else "name"
        # 先 MATCH 两端再 MERGE 边：节点缺失时这条语句匹配 0 行，
        # 不会像 MERGE 整条模式那样"顺手创建空节点"
        cypher = (
            f"UNWIND $rows AS row "
            f"MATCH (a:{f_type} {{{fk}: row.f}}) "
            f"MATCH (b:{t_type} {{{tk}: row.t}}) "
            f"MERGE (a)-[r:{rel}]->(b) SET r.confidence = row.c"
        )
        for i in range(0, len(rows), BATCH):
            neo4j_client.run_cypher(cypher, {"rows": rows[i:i + BATCH]})
            written += len(rows[i:i + BATCH])
        print(f"  关系 {rel:16s} {len(rows):>6d}  ({f_type}->{t_type})")
    return written


def report():
    """入库后自检：节点按标签分布、关系总数、总耗时由调用方打印。"""
    nodes = neo4j_client.run_cypher(
        "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS c ORDER BY c DESC")
    rels = neo4j_client.run_cypher("MATCH ()-[r]->() RETURN count(r) AS c")
    print("\n===== 库内分布 =====")
    total = 0
    for row in nodes:
        print(f"  {row['label']:10s} {row['c']:>7d}")
        total += row["c"]
    print(f"  节点合计   {total:>7d}")
    print(f"  关系合计   {rels[0]['c']:>7d}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="只导前 N 条（快速验证）")
    parser.add_argument("--clear", action="store_true", help="先清空图（重建时用）")
    args = parser.parse_args()

    t_all = time.time()
    t0 = time.time()
    auth = load_authority()
    items = load_cleaned(args.limit)
    print(f"读到 {len(items)} 条抽取结果、{len(auth)} 条权威商品，耗时 {time.time() - t0:.1f}s")

    if args.clear:
        t0 = time.time()
        clear_graph()
        print(f"已清空图，耗时 {time.time() - t0:.1f}s")

    t0 = time.time()
    neo4j_client.create_indexes()      # 约束必须最先建，MERGE 才走索引
    print(f"约束与索引就绪，耗时 {time.time() - t0:.1f}s")

    t0 = time.time()
    n_nodes = write_nodes(items, auth)
    t_nodes = time.time() - t0
    print(f"节点写入 {n_nodes} 条，耗时 {t_nodes:.1f}s")

    t0 = time.time()
    n_rels = write_relations(items)
    t_rels = time.time() - t0
    print(f"关系写入 {n_rels} 条，耗时 {t_rels:.1f}s")

    report()
    print(f"\n总耗时 {time.time() - t_all:.1f}s（节点 {n_nodes} / 关系 {n_rels}）")
    neo4j_client.close()


if __name__ == "__main__":
    main()
