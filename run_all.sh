#!/usr/bin/env bash
# 一键构建：造数/清洗 -> MySQL 主数据 -> 批量入图 -> 双索引
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python}

echo "① 造数 + 清洗（默认 1 万条；换真实数据时改 data_clean.py 的列名映射）"
$PY offline/gen_dataset.py --n 10000 --seed 42
$PY offline/data_clean.py

echo "② 商品主数据入 MySQL（连不上会直接报错并提示，不做静默降级）"
$PY - <<'PY'
from utils.sql_store import ProductStore
s = ProductStore()
n = s.import_csv("data/raw/product_base.csv")
print(f"  dialect={s.dialect} 表内 {n} 条")
PY

echo "③ 批量入图（UNWIND 分组 MERGE，幂等可重跑）"
$PY offline/build_graph_bulk.py

echo "④ 构建两套 FAISS 索引（商品文案 + 7 类实体）"
$PY offline/build_faiss.py

echo "✅ 完成。"
echo "   本地试跑 : $PY demo.py \"我是油皮，想找200以内不容易闷痘的防晒\""
echo "   启服务   : $PY -m uvicorn online.service:app --port 8010"
echo "   演示界面 : streamlit run ui/app.py"
echo "   离线评测 : $PY offline/evaluate.py --verbose"
echo "   缓存压测 : $PY bench/cache_bench.py"
