"""
第二步：批量抽取 + 四层校验。

流程：
  读 data/raw/product_text.jsonl
    -> 逐条调 LLM 抽三元组（断点续跑、单条失败不中断整批）
    -> 写 data/extract/extract_result.jsonl（原始抽取，保留 source_text 便于溯源）
    -> 四层校验清洗
    -> 写 data/extract/extract_result_cleaned.jsonl（入库只用这一份）

四层校验（按成本从低到高，有问题尽早挡掉）：
  ① 结构：字段齐全、类型正确
  ② Schema：标签在枚举内、关系在 8 种内、方向符合 from->to
  ③ 白名单归一：同义词 -> 标准词；不在白名单的丢弃（防止图谱碎片化）
  ④ 置信度：confidence < 0.7 的关系丢弃（模型脑补的部分）

为什么校验必须放在"入库前"而不是"查询时"：
图谱是持久化数据，脏节点一旦写进去，后续所有查询都会被污染，而且很难清理干净。
查询侧再做过滤，只是补救，成本高得多。

用法：
  python offline/extract_kg.py              # 抽取 + 校验
  python offline/extract_kg.py --validate-only   # 只校验已有抽取结果（不调模型）
"""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import json
import os
import sys
from collections import Counter

import config
from utils.llm.llm import chat, parse_json
from utils.llm.llm_extractor import build_extract_prompt, normalize_entity_name


# ---------------- ① 批量抽取 ----------------
def load_done_sku_ids() -> set:
    """断点续跑：已经抽过的 sku 不再重复调模型（省钱、可重入）。"""
    # 抽取结果存在才读
    if not os.path.exists(config.EXTRACT_RESULT_PATH):
        return set()
    done = set()
    with open(config.EXTRACT_RESULT_PATH, "r", encoding="utf-8") as f:
        for line in f:
            try:
                done.add(json.loads(line)["sku_id"])
            except Exception:
                continue
    return done


def extract_one(record: dict) -> dict:
    """
    对单个商品调一次模型，抽出实体与关系，并补上溯源字段。

    参数:
        record: product_text.jsonl 的一行 {"sku_id", "source", "content", "update_time"}
    返回:
        {"sku_id", "source", "update_time", "source_text", "entities", "relations"}
        source_text 保留原文，是为了出问题时能回看"模型是从哪句话抽出来的"
    异常:
        模型超时/401/JSON 解析失败都会抛出，由 run_extract 记录并跳过该条
    """
    resp = chat(build_extract_prompt(record["content"]))
    data = parse_json(resp)
    return {
        "sku_id": record["sku_id"],
        "source": record.get("source", "detail_page"),
        "update_time": record.get("update_time", ""),
        "source_text": record["content"],
        "entities": data.get("entities", []),
        "relations": data.get("relations", []),
    }


def run_extract():
    """
    批量抽取主循环。

    三个工程细节:
    1. 断点续跑：先读已处理过的 sku，重跑时跳过（模型调用要花钱，不能重复烧）；
    2. 单条失败不中断：失败计数 + 打印原因，整批能跑完；
    3. 追加写：每成功一条立刻落盘，进程被 kill 也不丢已抽好的部分（配合断点续跑）。
    """
    done = load_done_sku_ids()
    ok, fail = 0, 0
    with open(config.PRODUCT_TEXT_JSONL, "r", encoding="utf-8") as fin:
        for line in fin:
            record = json.loads(line)
            if record["sku_id"] in done:
                continue
            try:
                result = extract_one(record)
            except Exception as e:
                fail += 1
                print(f"❌ {record['sku_id']} 抽取失败: {e}")
                continue
            with open(config.EXTRACT_RESULT_PATH, "a", encoding="utf-8") as fout:
                fout.write(json.dumps(result, ensure_ascii=False) + "\n")
            ok += 1
            print(f"✅ {record['sku_id']} 实体 {len(result['entities'])}，关系 {len(result['relations'])}")
    print(f"抽取完成：成功 {ok}，失败 {fail}")


# ---------------- ② 四层校验 ----------------
def check_structure(item: dict) -> bool:
    """
    ① 结构层校验：字段是否齐全、类型是否正确（最便宜的一层，先挡明显的坏数据）。

    参数:
        item: 单条抽取结果
    返回:
        True 表示字段层面可用，可以进入后续校验
    """
    if not isinstance(item.get("sku_id"), str) or not item["sku_id"]:
        return False
    if not isinstance(item.get("entities"), list) or not isinstance(item.get("relations"), list):
        return False
    for e in item["entities"]:
        if not {"entity_type", "name"} <= set(e.keys()):
            return False
    need = {"from_entity_name", "from_type", "rel_type", "to_entity_name", "to_type"}
    for r in item["relations"]:
        if not need <= set(r.keys()):
            return False
    return True


def clean_item(item: dict, stat: Counter):
    """
    ②③④ 三层的执行者：标签/白名单归一 + 关系方向 + 置信度，并统计每类丢弃数量。

    参数:
        item: 已通过结构校验的单条结果
        stat: Counter，累计各类丢弃原因（最终打印，方便定位是哪一层在拦）
    返回:
        清洗后的新 dict（entities / relations 只保留合格的）
    """
    entities, relations = [], []

    for e in item["entities"]:
        etype = e["entity_type"]
        name = normalize_entity_name(etype, e["name"])
        if etype not in config.ENTITY_TYPES:
            stat["drop_entity_bad_label"] += 1
            continue
        if etype in config.WHITE_LIST and name not in config.WHITE_LIST[etype]:
            stat["drop_entity_not_in_vocab"] += 1
            continue
        e["name"] = name
        entities.append(e)

    valid_names = {(e["entity_type"], e["name"]) for e in entities}
    for r in item["relations"]:
        r["from_entity_name"] = normalize_entity_name(r["from_type"], r["from_entity_name"])
        r["to_entity_name"] = normalize_entity_name(r["to_type"], r["to_entity_name"])

        if (r["rel_type"], r["from_type"], r["to_type"]) not in config.VALID_TRIPLES:
            stat["drop_rel_bad_type"] += 1
            continue
        # 关系两端必须真实存在，否则会产生"悬空边"（MATCH 不到节点，边写不进去）
        if (r["from_type"], r["from_entity_name"]) not in valid_names or \
           (r["to_type"], r["to_entity_name"]) not in valid_names:
            stat["drop_rel_dangling"] += 1
            continue
        conf = float(r.get("properties", {}).get("confidence", 0.9))
        if conf < config.CONFIDENCE_THRESHOLD:
            stat["drop_rel_low_confidence"] += 1
            continue
        r["properties"] = {"confidence": conf}
        relations.append(r)

    return {**item, "entities": entities, "relations": relations}


def run_validate():
    """
    读取原始抽取结果 -> 逐条校验 -> 写 cleaned 文件 + 打印统计。

    为什么输出单独一个 _cleaned 文件：
    原始结果保留现场（可复查模型到底写了什么），cleaned 才是入图唯一输入，
    两者分开，出问题能对比"是模型写错还是校验规则误杀"。
    """
    if not os.path.exists(config.EXTRACT_RESULT_PATH):
        print("❌ 没有抽取结果，先跑抽取：python offline/extract_kg.py")
        return

    stat = Counter()
    kept = 0
    with open(config.EXTRACT_RESULT_PATH, "r", encoding="utf-8") as fin, \
            open(config.EXTRACT_CLEANED_PATH, "w", encoding="utf-8") as fout:
        for line in fin:
            stat["total"] += 1
            item = json.loads(line)
            if not check_structure(item):
                stat["drop_bad_structure"] += 1
                continue
            cleaned = clean_item(item, stat)
            if not any(e["entity_type"] == "Product" for e in cleaned["entities"]):
                stat["drop_no_product"] += 1
                continue
            fout.write(json.dumps(cleaned, ensure_ascii=False) + "\n")
            kept += 1

    print("===== 校验统计 =====")
    print(f"输入 {stat['total']} 条，通过 {kept} 条")
    for k, v in stat.items():
        if k != "total":
            print(f"  {k}: {v}")
    print(f"输出: {config.EXTRACT_CLEANED_PATH}")


def main():
    """
    命令行入口。

    用法:
        python offline/extract_kg.py                 抽取 + 校验
        python offline/extract_kg.py --validate-only 只跑校验（不调模型，改完规则快速回归）
    """
    if "--validate-only" not in sys.argv:
        run_extract()
    run_validate()


if __name__ == "__main__":
    main()
