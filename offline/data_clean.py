"""
第一步：数据准备与清洗。

真实项目的数据来源是：商家后台 MySQL 商品表 -> 导出 CSV/Parquet -> 清洗。
本项目用 24 条可复现的种子 SKU 代替真实导出，产出的数据形态和真实数据一致，
所以把数据源换成真实表时，下游（抽取、建图、向量库）完全不用改。

产出两份数据，对应真实项目的两类源：
  data/raw/product_base.csv|parquet   结构化表（价格/库存/评分这些"数值事实"）
  data/raw/product_text.jsonl         详情文本（LLM 抽取的输入）

清洗做了什么（这一步很关键，脏数据进图后极难回滚）：
1. 按 sku_id 去重（同一 SKU 重复上架）；
2. 过滤 price<=0 / 非法库存；
3. 文本字段 strip；
4. 类目/功效/人群/场景/属性做白名单过滤 —— 清洗阶段就挡掉图谱认知外的词，
   和后面抽取阶段的四层校验形成"双保险"。
"""

import os as _os
import sys as _sys
# 允许 `python offline/xxx.py` 直接运行时也能找到项目根下的 config / utils
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import json
import os

import pandas as pd

import config
from utils.storage.data_io import save_product_base

# 24 条种子商品：sku, 名称, 品牌, 类目, 价格, 库存, 评分, 功效, 人群, 场景, 属性
PRODUCTS = [
    ("SKU00101", "清爽防晒霜SPF50", "澄野", "防晒", 149, 236, 4.8, ["不闷痘", "防晒黑", "控油"], ["油皮", "混油皮"], ["通勤", "户外"], ["不含酒精", "清爽质地"]),
    ("SKU00102", "水感防晒乳SPF30", "MOLI", "防晒", 99, 120, 4.5, ["防晒黑", "不闷痘"], ["油皮"], ["通勤"], ["清爽质地", "便携装"]),
    ("SKU00103", "户外高倍防晒喷雾SPF50+", "NorthLab", "防晒", 189, 64, 4.6, ["防晒黑"], ["油皮", "混油皮"], ["户外", "运动"], ["防水防汗", "大容量"]),
    ("SKU00104", "敏感肌物理防晒霜", "白鹿纪", "防晒", 228, 41, 4.7, ["温和不刺激", "防晒黑"], ["敏感肌", "孕妇"], ["通勤"], ["无香精", "不含酒精"]),
    ("SKU00105", "控油哑光防晒乳", "澄野", "防晒", 168, 0, 4.3, ["控油", "不闷痘"], ["油皮"], ["通勤"], ["清爽质地"]),   # 缺货样本
    ("SKU00201", "舒缓保湿面霜", "栖光", "面霜", 259, 88, 4.9, ["保湿", "温和不刺激"], ["干皮", "敏感肌"], ["熬夜后"], ["滋润质地", "无香精"]),
    ("SKU00202", "轻润控油面霜", "MOLI", "面霜", 199, 152, 4.4, ["控油", "保湿"], ["油皮", "混油皮"], ["通勤"], ["清爽质地"]),
    ("SKU00203", "抗老紧致晚霜", "白鹿纪", "面霜", 429, 33, 4.7, ["抗老紧致", "保湿"], ["熟龄肌", "干皮"], ["熬夜后"], ["滋润质地"]),
    ("SKU00204", "学生党大容量面霜", "澄野", "面霜", 89, 300, 4.2, ["保湿"], ["学生党", "干皮"], ["学生日常"], ["大容量"]),
    ("SKU00301", "氨基酸温和洁面乳", "栖光", "洁面", 79, 410, 4.6, ["温和不刺激", "控油"], ["敏感肌", "油皮"], ["通勤"], ["无香精"]),
    ("SKU00302", "控油深层洁面膏", "MOLI", "洁面", 69, 275, 4.3, ["控油", "不闷痘"], ["油皮"], ["运动"], ["清爽质地"]),
    ("SKU00401", "烟酰胺美白精华", "白鹿纪", "精华", 299, 96, 4.8, ["美白提亮", "保湿"], ["干皮", "混油皮"], ["熬夜后"], ["便携装"]),
    ("SKU00402", "早C晚A抗老精华", "NorthLab", "精华", 359, 58, 4.5, ["抗老紧致", "美白提亮"], ["熟龄肌"], ["通勤"], ["不含酒精"]),
    ("SKU00501", "丝绒哑光口红#正红", "MOLI", "口红", 129, 180, 4.7, ["显白", "持久不脱妆"], ["学生党", "油皮"], ["约会", "送礼"], ["便携装"]),
    ("SKU00502", "滋润养唇口红#豆沙", "澄野", "口红", 119, 220, 4.4, ["显白", "保湿"], ["干皮"], ["约会"], ["滋润质地"]),
    ("SKU00601", "木质调淡香水50ml", "栖光", "香水", 399, 47, 4.6, [], ["熟龄肌"], ["约会", "送礼"], ["大容量"]),
    ("SKU00701", "温和卸妆油", "白鹿纪", "卸妆", 109, 165, 4.5, ["温和不刺激"], ["敏感肌", "干皮"], ["通勤"], ["不含酒精"]),
    ("SKU00702", "清爽卸妆水", "MOLI", "卸妆", 89, 240, 4.2, ["温和不刺激", "控油"], ["油皮", "混油皮"], ["通勤"], ["清爽质地", "可湿敷"]),
    ("SKU00801", "舒缓修护面膜", "栖光", "面膜", 159, 130, 4.7, ["保湿", "温和不刺激"], ["敏感肌", "干皮"], ["熬夜后"], ["可湿敷", "无香精"]),
    ("SKU00802", "控油清洁泥膜", "澄野", "面膜", 139, 95, 4.3, ["控油", "不闷痘"], ["油皮"], ["运动"], ["清爽质地"]),
    ("SKU00403", "平价保湿精华液", "澄野", "精华", 139, 210, 4.1, ["保湿"], ["学生党", "干皮"], ["学生日常"], ["大容量"]),
    ("SKU00602", "清新柑橘香水30ml", "NorthLab", "香水", 259, 72, 4.4, [], ["学生党"], ["约会"], ["便携装"]),
    ("SKU00205", "孕妇可用保湿霜", "白鹿纪", "面霜", 249, 55, 4.6, ["保湿", "温和不刺激"], ["孕妇", "敏感肌"], ["通勤"], ["无香精", "不含酒精"]),
    ("SKU00106", "平价学生防晒乳SPF30", "MOLI", "防晒", 59, 380, 4.0, ["防晒黑", "不闷痘"], ["学生党", "油皮"], ["学生日常", "通勤"], ["便携装", "清爽质地"]),
]


def build_raw_df() -> pd.DataFrame:
    """
    把 PRODUCTS 元组列表转成 DataFrame（模拟"刚导出、还没清洗"的原始表）。

    返回:
        DataFrame，每行一个 SKU；列表字段（功效/人群等）保持 Python list 形态
        （pandas 里存 object 列，写入 CSV 时会变成 "['不闷痘', '控油']" 这种字符串，
        这只是 CSV 的妥协；换成 parquet 会保留结构）
    """
    rows = []
    # PRODUCTS 每行的字段顺序：sku, 名称, 品牌, 类目, 价格, 库存, 评分, 功效, 人群, 场景, 属性
    for sku, name, brand, cat, price, stock, score, effects, crowds, scenes, attrs in PRODUCTS:
        rows.append({
            "sku_id": sku, "name": name, "brand": brand, "category": cat,
            # 显式转类型：价格用 float（后面要比较大小），库存/评分按数值语义
            "price": float(price), "stock": int(stock), "score": float(score),
            "effects": effects, "crowds": crowds, "scenes": scenes, "attributes": attrs,
            # 在售标记：入图后会成为 p.is_on_sale，Cypher 里的在售条件依赖它
            "is_on_sale": True,
        })
    return pd.DataFrame(rows)


def clean_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    清洗：去重、去非法数值、字段 trim、白名单过滤。

    为什么这些要在抽取之前做：
    脏数据喂给 LLM 会抽出脏三元组；后面的四层校验只能"补救"，成本和漏网率都更高。
    源头挡掉最划算（比如价格负数、类目不在白名单的商品，直接不进入抽取）。

    参数:
        df: build_raw_df() 的产出
    返回:
        清洗后的 DataFrame（index 已重置，后续按行遍历更直观）
    """
    # ① 同一个 SKU 重复上架 -> 只留一条（真实场景里这是最常见的脏数据）
    df = df.drop_duplicates(subset=["sku_id"]).copy()
    # ② 价格必须为正、库存不能为负（0 库存保留，用于演示"缺货不推荐"）
    df = df[(df["price"] > 0) & (df["stock"] >= 0)]
    # ③ 文本字段去首尾空格（商家后台录入常带空格，会导致实体名对不上）
    for col in ["name", "brand", "category"]:
        df[col] = df[col].astype(str).str.strip()

    # ④ 白名单过滤：schema 里没有的类目/功效/人群等直接丢弃，不让它进图
    vocab = config.WHITE_LIST
    for col, label in [("effects", "Effect"), ("crowds", "Crowd"),
                       ("scenes", "Scene"), ("attributes", "Attribute")]:
        allowed = set(vocab.get(label, []))
        # 列表里逐项过滤：["不致痘", "保湿"] -> ["保湿"]（不致痘不在白名单）
        df[col] = df[col].apply(lambda xs: [x for x in xs if x in allowed])
    # 类目是单值：不在白名单就置空，随后整行被丢掉（没有类目的商品无法归类，不入图）
    df["category"] = df["category"].apply(lambda c: c if c in vocab["Category"] else "")
    df = df[df["category"] != ""]
    return df.reset_index(drop=True)


def build_detail_text(row) -> str:
    """
    把结构化行拼成"详情页文案"，模拟真实爬虫/商家填写的文本。
    目的是让抽取模块拿到自然语言，而不是已经结构化的字段（否则抽取就没有意义了）。

    参数:
        row: DataFrame 的一行（Series）
    返回:
        一段完整的中文商品描述，例如
        "清爽防晒霜SPF50，澄野出品，属于防晒类目。主要功效：不闷痘、控油。..."
    """
    # 固定开头：名称 + 品牌 + 类目（这三项是抽取 Product/Category/Brand 的依据）
    parts = [f"{row['name']}，{row['brand']}出品，属于{row['category']}类目。"]
    # 以下每段都只在有值时拼入，避免出现"主要功效：。"这种空句
    if row["effects"]:
        parts.append("主要功效：" + "、".join(row["effects"]) + "。")
    if row["crowds"]:
        parts.append("适合" + "、".join(row["crowds"]) + "使用。")
    if row["scenes"]:
        parts.append("推荐场景：" + "、".join(row["scenes"]) + "。")
    if row["attributes"]:
        parts.append("产品特点：" + "、".join(row["attributes"]) + "。")
    # 价格与库存：让抽取结果里有"数值事实"，但入图时仍以权威表为准
    parts.append(f"售价{int(row['price'])}元，现货{row['stock']}件。")
    return "".join(parts)


def main():
    """
    流水线第一步的入口：生成 -> 清洗 -> 落盘结构化表 + 详情文本。

    产出两个文件，形态上等价于真实项目的"商品表"与"详情页正文"，
    后续抽取/入图/建索引完全不用关心数据是种子还是真实导出的。
    """
    os.makedirs(config.RAW_DIR, exist_ok=True)
    raw_df = build_raw_df()      # 原始（模拟）
    df = clean_df(raw_df)        # 清洗后

    # 结构化表：价格/库存/评分等数值事实的权威来源（供入图回填、索引建 meta）
    base_path = save_product_base(df)
    # 详情文本：LLM 抽取的输入，一行一个 JSON（jsonl 便于流式读取与断点续跑）
    text_path = config.PRODUCT_TEXT_JSONL
    with open(text_path, "w", encoding="utf-8") as f:
        for _, row in df.iterrows():
            f.write(json.dumps({
                "sku_id": row["sku_id"],
                "source": "detail_page",           # 数据来源标记，便于回溯问题数据
                "content": build_detail_text(row), # 拼好的自然语言文案
                "update_time": "2026-12-01",       # 真实项目里用于增量更新判断
            }, ensure_ascii=False) + "\n")

    print(f"✅ 结构化表: {base_path}（{len(df)} 条）")
    print(f"✅ 详情文本: {text_path}（{len(df)} 行）")
    print("类目分布:\n" + df["category"].value_counts().to_string())


if __name__ == "__main__":
    main()
