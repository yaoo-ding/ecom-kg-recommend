"""
缓存压测：量化"冷启动一次 vs 命中缓存"的差距。

为什么这么设计（这点决定了数字可信不可信）：
- TTL 是 30 秒，单条未命中的查询要 10 秒左右。如果按均匀随机流量发请求，
  上一轮写进缓存的 key 早就过期了，测出来的命中率会低得毫无意义 —— 那不是缓存不行，
  是压测模型不符合真实流量。
- 真实电商流量的形态是「热点聚集」：同一句"防晒推荐"会被大量用户在一两分钟内反复问。
  所以压测按 burst 建模：随机挑一条 query，然后连续发 N 次（模拟同一热点在几秒内被多次问），
  再穿插少量长尾新查询。

输出三类数字：
1. 单次命中延迟（缓存读 vs 全链路）
2. burst 内命中率
3. 冷/热 P50、P95、加速比

用法：
    python bench/cache_bench.py                 # 默认 12 轮 × 5 次 + 10 条长尾
    python bench/cache_bench.py --rounds 6 --burst 3
"""
import argparse
import json
import os
import random
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from utils.cache import CACHE


def load_queries(limit: int = 12) -> list:
    path = os.path.join(config.DATA_DIR, "eval_set.jsonl")
    items = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                items.append(json.loads(line)["query"])
    return items[:limit]


def pct(values: list, p: float) -> float:
    """分位数：小样本下退化为"第 k 小的值"，够看量级。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(p / 100 * len(ordered))) - 1))
    return ordered[idx]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=12, help="热点轮数（每条 query 打一轮）")
    parser.add_argument("--burst", type=int, default=5, help="每轮连续请求次数（第 1 次 miss，其余应命中）")
    parser.add_argument("--novel", type=int, default=10, help="穿插的长尾新查询数量")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    from online.query_pipeline import EcomKGRecommendPipeline

    print("加载链路中（首次会加载 FAISS 索引与模型）…")
    t0 = time.time()
    pipeline = EcomKGRecommendPipeline()
    print(f"加载完成 {time.time() - t0:.1f}s | 缓存后端 {CACHE.backend} | TTL {config.CACHE_TTL}s\n")

    queries = load_queries()
    rng = random.Random(args.seed)
    CACHE.reset_stats()

    cold, hot = [], []
    burst_marks = []          # 每个 burst 的实际表现，用于算"burst 内命中率"

    print(f"【热点 burst】{args.rounds} 轮 × {args.burst} 次")
    for r in range(args.rounds):
        q = queries[r % len(queries)]
        marks = []
        for k in range(args.burst):
            t = time.time()
            out = pipeline.run(q, user_id="bench")
            ms = (time.time() - t) * 1000
            cached = out.get("_cache")
            (cold if cached == "miss" else hot).append(ms)
            marks.append(cached)
            if k == 0:
                print(f"  第{r+1:2d}轮 miss {ms:7.0f} ms  {q}")
        burst_marks.append(marks)
        tail = " ".join("hit" if m == "hit" else "MISS" for m in marks[1:])
        print(f"          后续 {tail}  →  {hot[-1]:.1f} ms/次")

    if args.novel:
        print(f"\n【长尾新查询】{args.novel} 条（必然 miss）")
        cats = ["防晒", "面霜", "洁面", "精华", "口红"]
        for i in range(args.novel):
            q = f"{rng.choice(cats)}推荐 长尾样本{i}号"
            t = time.time()
            pipeline.run(q, user_id="bench")
            cold.append((time.time() - t) * 1000)
        print(f"  平均 {statistics.median(cold[-args.novel:]):.0f} ms/条")

    stats = CACHE.stats()
    hit_in_burst = sum(1 for m in burst_marks for x in m[1:] if x == "hit")
    total_in_burst = sum(len(m) - 1 for m in burst_marks)

    print("\n===== 结果 =====")
    print(f"缓存后端          : {stats['backend']}")
    print(f"总命中 / 未命中   : {stats['hit']} / {stats['miss']}（hit_rate {stats['hit_rate']:.1%}）")
    print(f"burst 内命中      : {hit_in_burst}/{total_in_burst} = {hit_in_burst/max(total_in_burst,1):.1%}")
    print(f"冷（miss）P50     : {statistics.median(cold):.0f} ms")
    print(f"冷（miss）P95     : {pct(cold, 95):.0f} ms")
    print(f"热（hit）P50      : {statistics.median(hot):.1f} ms")
    print(f"热（hit）P95      : {pct(hot, 95):.1f} ms")
    print(f"P50 加速比        : {statistics.median(cold) / max(statistics.median(hot), 0.001):.0f}x")


if __name__ == "__main__":
    main()
