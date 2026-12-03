"""
商品结构化表的读写封装（唯一入口）。

为什么要单独抽一层：
1. Parquet 依赖 pyarrow / fastparquet，环境缺引擎时 pandas 会直接抛错；
   这里"优先 parquet，失败回落 CSV"，保证换机器也能一路跑通；
2. 读写路径统一从 config 取，下游脚本不出现裸路径字符串；
3. 以后换存储（数据库、OSS）只改这两个函数。

对外两个函数：
    save_product_base(df) -> 实际写入的文件路径
    load_product_base()   -> DataFrame
"""
import os

import pandas as pd

import config


def save_product_base(df: pd.DataFrame) -> str:
    """
    保存清洗后的商品结构化表。

    参数:
        df: 至少包含 sku_id/name/brand/category/price/stock/score/is_on_sale 等列
    返回:
        实际写入的文件绝对路径（parquet 成功就是 .parquet，回落则是 .csv）
    异常:
        不抛出：parquet 失败会被捕获并降级为 CSV，保证流水线不中断
    """
    # 目录不存在就建（首次运行 data/raw 是空的）
    os.makedirs(config.RAW_DIR, exist_ok=True)
    try:
        # 首选 parquet：列式存储、体积小、保留 dtype（价格不会被读成字符串）
        df.to_parquet(config.PRODUCT_BASE_PARQUET, index=False)
        return config.PRODUCT_BASE_PARQUET
    except Exception as e:
        # 缺 pyarrow/fastparquet 时 to_parquet 会抛 ImportError，这里显式降级
        print(f"⚠️  Parquet 写入失败（{type(e).__name__}），回落 CSV")
        # utf-8-sig：带 BOM，Excel 双击打开不乱码（Mac/Windows 都正常）
        df.to_csv(config.PRODUCT_BASE_CSV, index=False, encoding="utf-8-sig")
        return config.PRODUCT_BASE_CSV


def load_product_base() -> pd.DataFrame:
    """
    读取商品结构化表（先找 parquet，再找 csv）。

    返回:
        DataFrame
    异常:
        FileNotFoundError: 两种格式都不存在，说明还没跑 offline/data_clean.py
    """
    if os.path.exists(config.PRODUCT_BASE_PARQUET):
        return pd.read_parquet(config.PRODUCT_BASE_PARQUET)
    if os.path.exists(config.PRODUCT_BASE_CSV):
        # 与写入时的 utf-8-sig 对应
        return pd.read_csv(config.PRODUCT_BASE_CSV)
    raise FileNotFoundError("未找到商品表，请先执行 offline/data_clean.py")
