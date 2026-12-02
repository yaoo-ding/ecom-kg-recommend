"""
本地测试 demo：不启服务，直接命令行跑整条链路。

用法：
  python demo.py "我是油皮，想找200以内不容易闷痘的防晒"
  python demo.py -v "敏感肌能用的温和洁面"    # -v 打印槽位/实体链接/Cypher
  python demo.py                               # 交互模式，输入 exit 退出
"""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import sys

from online.query_pipeline import EcomKGRecommendPipeline

pipeline = EcomKGRecommendPipeline()

EXAMPLES = [
    "我是油皮，想找200以内不容易闷痘的防晒",
    "送女朋友的礼物，300左右的香水",
    "敏感肌能用的温和洁面，最好不含香精",
    "熬夜后皮肤干，想要保湿的面霜，预算300以内",
    "你好",
]


def show(query: str, verbose: bool = False):
    """
    跑一条 query 并打印结果（命令行演示用）。

    参数:
        query:   用户问题
        verbose: True 时额外打印槽位 / 实体链接 / 未覆盖概念 / Cypher
                 （面试演示"底层过程"时用 -v）
    """
    out = pipeline.run(query, user_id="demo")
    print("\n" + "=" * 60)
    print(f"❓ {query}")
    print(f"🧭 意图: {out['intent']} | 来源: {out['source']}")
    print(f"💬 {out['answer']}")
    for i, item in enumerate(out["data"], 1):
        print(f"  {i}. {item['name']}（{item['sku_id']}）¥{item['price']} "
              f"评分{item['score']} 匹配分{item['rank_score']}")
        if item.get("reason"):
            print(f"     └ {item['reason']}")

    if verbose:
        print("\n--- 槽位 ---")
        print(out["slots"])
        print("--- 实体链接 ---")
        print(out["matched_entities"])
        print("--- 未覆盖概念 ---")
        print(out["unmatched_entities"])
        print("--- Cypher ---")
        for c in out["cypher"]:
            print(c)
    print("=" * 60)


def main():
    """
    入口：带参数则单次问答，不带参数进入交互模式。

    用法:
        python demo.py "油皮 200以内 不闷痘防晒"
        python demo.py -v "敏感肌洁面"
        python demo.py            # 交互模式
    """
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    verbose = "-v" in sys.argv

    if args:
        show(" ".join(args), verbose)
        return

    print("进入交互模式（输入 exit 退出）。可以试：")
    for e in EXAMPLES:
        print("  -", e)
    while True:
        try:
            q = input("\n你问：").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not q or q.lower() in {"exit", "quit"}:
            break
        show(q, verbose)


if __name__ == "__main__":
    main()
