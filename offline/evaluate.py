"""
离线评测：跑一遍评测集，输出可回归的指标。

为什么要有这一套（面试必问"你怎么证明它变好了"）：
图谱 + LLM 的链路是四段串联 —— 意图 → 槽位 → 链接 → Cypher。任何一段退化，
最终推荐"看起来还行"，但实际变差了。只有把每段单独量化，才能判断是
"模型变笨了"还是"索引重建漏了"，而不是靠肉眼看几个 case。

指标口径（与 data/eval_set.jsonl 一一对应）：
1. intent_acc        意图准确率 —— 路由错了后面全错，第一指标
2. slot_recall       槽位召回：期望的类目/功效/人群/属性/价格是否出现在抽取结果
3. link_rate         实体链接覆盖率：抽出来的词至少有一个能对齐到图谱标准词
4. cypher_first_pass 一次通过率（重试 0 次且未兜底）—— 反映 Text-to-Cypher 稳定性
5. top6_hit          Top6 里至少一条同时满足"类目 + 价格上限"
6. fallback_rate     兜底率（不是越低越好：压得太低会牺牲长尾召回）
7. latency           平均耗时 / P95 耗时

用法：
    python offline/evaluate.py                 # 全量
    python offline/evaluate.py --limit 5       # 只跑前 5 条，快速验证
    python offline/evaluate.py --verbose       # 打印每条明细，便于定位失败样本
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config

EVAL_SET = os.path.join(config.DATA_DIR, "eval_set.jsonl")

SLOT_PAIRS = [
    ("category", "expect_category"),
    ("effect", "expect_effect"),
    ("crowd", "expect_crowd"),
    ("attribute", "expect_attribute"),
]


def load_eval_set(limit: int = None) -> list:
    with open(EVAL_SET, "r", encoding="utf-8") as f:
        items = [json.loads(line) for line in f if line.strip()]
    return items[:limit] if limit else items


def check_slot(slots: dict, item: dict) -> bool:
    """期望槽位是否被抽到。价格只校验上限，因为"预算/不超过"才是硬约束。"""
    for slot_key, expect_key in SLOT_PAIRS:
        expected = item.get(expect_key)
        if expected and expected not in (slots.get(slot_key) or []):
            return False
    if item.get("expect_price_max") and slots.get("price_max") is None:
        return False
    return True


def top6_hit(products: list, item: dict) -> bool:
    """Top6 中至少一条：类目符合（有 evidence 时校验）+ 不超预算。"""
    for p in products[:6]:
        cats = (p.get("evidence") or {}).get("categories") or []
        if item.get("expect_category") and cats and item["expect_category"] not in cats:
            continue
        if item.get("expect_price_max") and (p.get("price") or 0) > item["expect_price_max"]:
            continue
        return True
    return False


def percentile(values: list, p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(p / 100 * len(ordered))) - 1))
    return ordered[idx]


def run_eval(pipeline, items: list, verbose: bool = False) -> dict:
    """
    跑完整评测集，逐条打标并累计指标。

    参数:
        pipeline: 有 .run(query, user_id) 的对象（真实链路或测试替身）
        items:    评测集条目
        verbose:  True 时逐条打印 ✓/·，用于定位退化样本
    返回:
        {"stat": {各指标命中数}, "rows": 逐条明细, "latencies": [每条耗时 ms]}
    """
    stat = {k: 0 for k in ["intent", "slot", "link", "first_pass", "top6", "fallback"]}
    latencies = []
    rows = []

    for item in items:
        t0 = time.time()
        out = pipeline.run(item["query"], user_id=f"eval_{item['id']}")
        cost = (time.time() - t0) * 1000
        latencies.append(cost)

        flags = {}
        flags["intent"] = out.get("intent") == item["intent"]
        if flags["intent"]:
            stat["intent"] += 1

        if item["intent"] == "recommend" and flags["intent"]:
            flags["slot"] = check_slot(out.get("slots", {}), item)
            flags["link"] = bool(out.get("matched_entities"))
            flags["first_pass"] = out.get("cypher_retry", 0) == 0 and not out.get("fallback_used")
            flags["top6"] = top6_hit(out.get("data", []), item)
            for k in ["slot", "link", "first_pass", "top6"]:
                if flags[k]:
                    stat[k] += 1

        if out.get("fallback_used"):
            stat["fallback"] += 1

        rows.append({"id": item["id"], "query": item["query"], "flags": flags,
                     "source": out.get("source"), "intent": out.get("intent"),
                     "ms": round(cost)})
        if verbose:
            mark = "".join("✓" if flags.get(k) else "·" for k in ["intent", "slot", "link", "first_pass", "top6"])
            print(f"  [{item['id']}] {mark} {out.get('source'):15s} {cost:6.0f}ms  {item['query']}")

    return {"stat": stat, "rows": rows, "latencies": latencies}


def report(result: dict, n: int, rec: int):
    """
    打印指标报表。

    参数:
        result: run_eval 的返回
        n:      样本总数（所有意图）
        rec:    推荐类样本数（槽位/链接/一次通过/Top6 的分母）
    """
    stat, lat = result["stat"], result["latencies"]
    def rate(a, b):
        return f"{a}/{b} = {a / b:.1%}" if b else "0/0 = n/a"

    print("\n===== 评测结果 =====")
    print(f"样本数 {n}（推荐类 {rec}）")
    print(f"意图准确率      : {rate(stat['intent'], n)}")
    print(f"槽位召回        : {rate(stat['slot'], rec)}")
    print(f"实体链接覆盖    : {rate(stat['link'], rec)}")
    print(f"Cypher 一次通过 : {rate(stat['first_pass'], rec)}")
    print(f"Top6 命中       : {rate(stat['top6'], rec)}")
    print(f"兜底率          : {rate(stat['fallback'], n)}")
    print(f"平均耗时        : {sum(lat) / len(lat):.0f} ms/条")
    print(f"P95 耗时        : {percentile(lat, 95):.0f} ms")
    print("=" * 20)


def main(pipeline=None):
    limit = None
    if "--limit" in sys.argv:
        idx = sys.argv.index("--limit")
        limit = int(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) else None

    items = load_eval_set(limit)
    rec = sum(1 for i in items if i["intent"] == "recommend")
    if pipeline is None:
        from online.query_pipeline import EcomKGRecommendPipeline
        pipeline = EcomKGRecommendPipeline()

    result = run_eval(pipeline, items, verbose="--verbose" in sys.argv)
    report(result, len(items), rec)


if __name__ == "__main__":
    main()
