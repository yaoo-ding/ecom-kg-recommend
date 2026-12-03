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

import json          # 用来把每行 JSON 文本变成 Python 字典（json.loads）
import os            # 用来拼文件路径、取上级目录名（os.path.join / dirname）
import sys           # 用来读命令行参数（--limit / --verbose）、修改模块搜索路径
import time          # 用来计时（time.time() 取当前时间戳，两个一减就是耗时）

# 把"项目根目录"塞进 Python 的模块搜索路径，这样下一行 import config 才找得到
# __file__               = 本文件路径 offline/evaluate.py
# os.path.abspath()      = 变成绝对路径
# os.path.dirname() 用两次 = 往上退两级：offline/ -> 项目根
# sys.path.insert(0, x)  = 放到搜索列表最前面，保证优先找到项目里的 config.py
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config        # 引入项目根目录的 config.py，用它的路径常量和阈值

# 评测集文件位置：data/eval_set.jsonl（config.DATA_DIR 就是 "<项目根>/data"）
EVAL_SET = os.path.join(config.DATA_DIR, "eval_set.jsonl")

# 4 组"系统输出字段 -> 评测集期望字段"的对应关系，用来判断槽位抽没抽对
# 左边是 pipeline 返回的 slots 里的键，右边是 jsonl 里人写的期望值键
# 注意这里只有 4 组，没有 scene（场景），所以场景槽位实际上没被评测
SLOT_PAIRS = [
    ("category", "expect_category"),      # 类目：slots["category"] 对 expect_category
    ("effect", "expect_effect"),          # 功效：slots["effect"] 对 expect_effect
    ("crowd", "expect_crowd"),            # 人群：slots["crowd"] 对 expect_crowd
    ("attribute", "expect_attribute"),    # 属性：slots["attribute"] 对 expect_attribute
]


def load_eval_set(limit: int = None) -> list:
    """读评测集文件，返回一个列表，列表里每个元素是一条样本（字典）。"""
    with open(EVAL_SET, "r", encoding="utf-8") as f:          # 只读方式打开文件，utf-8 编码（中文必须写）
        items = [json.loads(line) for line in f if line.strip()]
        # 一行一行读；if line.strip() 跳过空行（空行 json.loads 会报错）
        # json.loads(line) 把 '{"id":"e01",...}' 这串文本变成真正的字典
        # 整个列表推导式的结果就是一个 list[dict]，12 条样本就是 12 个字典
    return items[:limit] if limit else items
    # 如果传了 limit（比如 5），就只返回前 5 条（items[:5]）
    # 如果 limit 是 None（默认），返回全部


def check_slot(slots: dict, item: dict) -> bool:
    """判断这条样本期望的槽位，是不是都被系统抽到了。全对才返回 True。"""
    for slot_key, expect_key in SLOT_PAIRS:      # 依次检查 4 组槽位（把元组拆成两个变量）
        expected = item.get(expect_key)          # 取出人写的期望值，没写这个字段就得到 None
        if expected and expected not in (slots.get(slot_key) or []):
            # expected 为 None/空 时直接跳过（这条样本不考这个槽位）
            # slots.get(slot_key) 可能返回 None，or [] 把 None 变成空列表，避免 None 参与 in 运算报错
            # expected not in [...] 意思是"期望值没出现在系统抽出的列表里"
            # 只要有一个期望值没抽到，立刻返回 False —— 严格口径，漏一个就整条算错
            return False
    if item.get("expect_price_max") and slots.get("price_max") is None:
        # 价格单独判：只要求"系统抽到了价格上限这个字段"
        # 注意它不检查数值对不对，抽成 2000 这里也算通过（已知短板）
        return False
    return True                                  # 全部检查完没被拦，说明都过了


def top6_hit(products: list, item: dict) -> bool:
    """前 6 条商品里，有没有任意一条同时满足"类目对 + 不超预算"。有就 True。"""
    for p in products[:6]:                                   # 只看前 6 条（products[:6] 是切片）
        cats = (p.get("evidence") or {}).get("categories") or []
        # 从商品的 evidence 里取它命中的类目
        # (p.get("evidence") or {}) 防止 evidence 是 None；.get("categories") 取类目列表
        # 最后的 or [] 再兜一层，保证 cats 一定是列表
        if item.get("expect_category") and cats and item["expect_category"] not in cats:
            # 三个条件：样本考类目 + 该商品有类目证据 + 期望类目不在它的证据里
            continue      # 类目不符，跳过这条，看下一条
        if item.get("expect_price_max") and (p.get("price") or 0) > item["expect_price_max"]:
            # 样本有预算 + 商品价格超过上限 → 跳过这条
            # (p.get("price") or 0) 防 price 是 None，None 和数字比大小会炸
            continue
        return True       # 走到这里说明类目和价格都过了，前 6 里有 1 条合格就够了
    return False          # 循环走完一条都没过，返回 False


def percentile(values: list, p: float) -> float:
    """算分位数。p=95 就是"95% 的样本比它快"那个值。"""
    if not values:                                # 空列表直接返回 0，避免下面除以 0 或取空列表
        return 0.0
    ordered = sorted(values)                      # 从小到大排序，分位数必须基于有序数据
    idx = min(len(ordered) - 1, max(0, int(round(p / 100 * len(ordered))) - 1))
    # p/100*len 算出"应该落在第几个位置"：95/100*12 = 11.4
    # round(11.4) = 11，再 -1 = 10（因为列表下标从 0 开始）
    # max(0, ...) 防止小样本算成负数下标；min(len-1, ...) 防止越界
    return ordered[idx]                           # 取这个位置的值返回
    # 12 条样本时 idx=10，实际取的是"第 11 小的值"，所以报的 P95 其实是第二大值


def run_eval(pipeline, items: list, verbose: bool = False) -> dict:
    """核心循环：一条条跑，逐条打对错标记，最后把计数和明细一起返回。"""
    stat = {k: 0 for k in ["intent", "slot", "link", "first_pass", "top6", "fallback"]}
    # 字典推导式，一次性造出 6 个计数器，初始都是 0
    # 结果形如 {"intent":0, "slot":0, "link":0, "first_pass":0, "top6":0, "fallback":0}
    latencies = []        # 存每条耗时（毫秒），最后算平均值和 P95
    rows = []             # 存每条明细（哪个样本、哪些指标过了），verbose 和排障用

    for item in items:                                       # 遍历每条评测样本
        t0 = time.time()                                     # 记录开始时间戳
        out = pipeline.run(item["query"], user_id=f"eval_{item['id']}")
        # 调用真实链路跑一遍，拿到完整输出 out（一个字典）
        # user_id 用 "eval_e01" 这种唯一值，是为了让 LangGraph 的多轮状态按样本隔离
        # 如果所有样本共用一个 user_id，上一条的结果会串到下一条，指标全废
        cost = (time.time() - t0) * 1000                     # 结束时间减开始时间，秒转毫秒
        latencies.append(cost)                               # 耗时记进列表

        flags = {}                                           # 这条样本的对错标记，形如 {"intent":True,...}
        flags["intent"] = out.get("intent") == item["intent"]   # 判意图：系统判的 == 人写的期望
        if flags["intent"]:                                  # 意图对了，计数器 +1
            stat["intent"] += 1

        if item["intent"] == "recommend" and flags["intent"]:
            # 双重门槛：① 这条样本本来就是推荐类 ② 意图还得判对
            # 两道都过，才继续评测后四个指标；否则这四个指标这条记 0（分母仍是 9）
            flags["slot"] = check_slot(out.get("slots", {}), item)      # 槽位抽全了没
            flags["link"] = bool(out.get("matched_entities"))           # 链接结果非空即算覆盖
            # bool(...) 把 {} 变 False、有内容变 True
            flags["first_pass"] = out.get("cypher_retry", 0) == 0 and not out.get("fallback_used")
            # 一次通过 = 重试 0 次 且 没走兜底
            # 必须带 "且没兜底"，否则兜底路径（没生成 Cypher、重试自然为 0）会被误算成通过
            flags["top6"] = top6_hit(out.get("data", []), item)         # 前 6 条有合格商品
            for k in ["slot", "link", "first_pass", "top6"]:            # 四个标记为 True 的，计数器 +1
                if flags[k]:
                    stat[k] += 1

        if out.get("fallback_used"):                         # 兜底率对所有 12 条统计
            stat["fallback"] += 1

        rows.append({"id": item["id"], "query": item["query"], "flags": flags,
                     "source": out.get("source"), "intent": out.get("intent"),
                     "ms": round(cost)})
        # 把这条的明细存下来：编号、原话、对错标记、走的哪条路（graph_kg/vector_fallback/direct）、耗时
        if verbose:                                          # 加了 --verbose 才逐条打印
            mark = "".join("✓" if flags.get(k) else "·" for k in ["intent", "slot", "link", "first_pass", "top6"])
            # 把 5 个标记拼成一个 5 字符的串，例如 "✓✓✓✓✓"，没过的位置显示 ·
            print(f"  [{item['id']}] {mark} {out.get('source'):15s} {cost:6.0f}ms  {item['query']}")
            # :15s 表示字符串左对齐占 15 格；:6.0f 表示整数占 6 格，方便列对齐好看

    return {"stat": stat, "rows": rows, "latencies": latencies}
    # 把三样东西打包返回：各指标命中数、逐条明细、所有耗时


def report(result: dict, n: int, rec: int):
    """把计数变成百分比，打印成一张表。n=总样本数，rec=推荐类样本数。"""
    stat, lat = result["stat"], result["latencies"]      # 拆包，省得每次都写 result["..."]
    def rate(a, b):
        return f"{a}/{b} = {a / b:.1%}" if b else "0/0 = n/a"
        # 内部小工具：拼成 "9/9 = 100.0%" 这种字符串
        # .1% 表示按百分比显示并保留一位小数
        # b 为 0（没有样本）时返回 n/a，防止除以 0 报错
    print("\n===== 评测结果 =====")
    print(f"样本数 {n}（推荐类 {rec}）")                                # 先报样本量，让人知道分母多大
    print(f"意图准确率      : {rate(stat['intent'], n)}")               # 分母是 12（所有样本）
    print(f"槽位召回        : {rate(stat['slot'], rec)}")               # 分母是 9（推荐类样本）
    print(f"实体链接覆盖    : {rate(stat['link'], rec)}")
    print(f"Cypher 一次通过 : {rate(stat['first_pass'], rec)}")
    print(f"Top6 命中       : {rate(stat['top6'], rec)}")
    print(f"兜底率          : {rate(stat['fallback'], n)}")             # 分母是 12
    print(f"平均耗时        : {sum(lat) / len(lat):.0f} ms/条")         # 所有耗时求和除以条数
    print(f"P95 耗时        : {percentile(lat, 95):.0f} ms")            # 调用上面的 percentile
    print("=" * 20)                                                    # 打印 20 个等号当分隔线


def main(pipeline=None):
    """程序入口：解析命令行参数、准备数据、跑评测、出报表。"""
    limit = None                                          # 默认不限制条数
    if "--limit" in sys.argv:                             # sys.argv 是命令行参数列表，如 ["evaluate.py","--limit","5"]
        idx = sys.argv.index("--limit")                   # 找到 "--limit" 在第几个位置
        limit = int(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) else None
        # 取它后面那个位置的字符串转成整数；如果后面没东西就保持 None（不崩）

    items = load_eval_set(limit)                          # 读评测集（可能已被 limit 截断）
    rec = sum(1 for i in items if i["intent"] == "recommend")
    # 数一下有几条是推荐类，作为后四个指标的分母
    # sum(1 for ...) 是"满足条件的计数"惯用写法
    if pipeline is None:                                  # 没从外面传 pipeline，就自己造一个真的
        from online.query_pipeline import EcomKGRecommendPipeline   # 延迟导入：只有需要时才连 Neo4j、加载模型
        pipeline = EcomKGRecommendPipeline()

    result = run_eval(pipeline, items, verbose="--verbose" in sys.argv)   # 跑评测，--verbose 在参数里就开明细
    report(result, len(items), rec)                       # 出报表


if __name__ == "__main__":
    main()
    # Python 的固定写法：只有"直接运行这个文件"时才执行 main()
    # 如果被别的文件 import 进去，这段不执行（方便当模块复用）
