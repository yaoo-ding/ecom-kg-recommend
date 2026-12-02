#!/usr/bin/env bash
# 一键构建：原始数据 -> 抽取 -> 校验 -> 入图 -> 向量索引
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python}

echo "① 数据准备与清洗"
$PY offline/data_clean.py

echo "② 批量抽取 + 四层校验"
$PY offline/extract_kg.py

echo "③ 写入 Neo4j（建约束索引 + 先节点后关系）"
$PY offline/build_neo4j_graph.py

echo "④ 构建两套 FAISS 索引"
$PY offline/build_faiss.py

echo "✅ 完成。"
echo "   本地试跑 : $PY demo.py \"我是油皮，想找200以内不容易闷痘的防晒\""
echo "   启服务   : $PY -m uvicorn online.service:app --port 8010"
echo "   演示界面 : streamlit run ui/app.py"
echo "   离线评测 : $PY offline/evaluate.py --verbose"
