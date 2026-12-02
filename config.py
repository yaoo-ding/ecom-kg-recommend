"""
全局配置（扁平结构版）。

和包结构版的区别：
- 不再有 common/ 包，所有路径、阈值、模型都在这一个文件里，方便面试时"一屏讲完配置"；
- 路径全部以本项目根目录为基准（PROJECT_ROOT），换机器不用改代码；
- 图谱 schema 放在 data/schema.json，抽取 prompt、校验白名单、Cypher prompt 三处共用，
  保证"改一处、三处同步"。
"""
import os

from dotenv import load_dotenv

load_dotenv()

# ---------------- 路径 ----------------
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
RAW_DIR = os.path.join(DATA_DIR, "raw")            # 原始商品表 / 详情文本
EXTRACT_DIR = os.path.join(DATA_DIR, "extract")    # 抽取结果 jsonl
FAISS_DIR = os.path.join(DATA_DIR, "faiss_index")  # 向量索引

SCHEMA_PATH = os.path.join(DATA_DIR, "schema.json")
PRODUCT_BASE_PARQUET = os.path.join(RAW_DIR, "product_base.parquet")
PRODUCT_BASE_CSV = os.path.join(RAW_DIR, "product_base.csv")
PRODUCT_TEXT_JSONL = os.path.join(RAW_DIR, "product_text.jsonl")

EXTRACT_RESULT_PATH = os.path.join(EXTRACT_DIR, "extract_result.jsonl")
EXTRACT_CLEANED_PATH = os.path.join(EXTRACT_DIR, "extract_result_cleaned.jsonl")

ENTITY_INDEX_DIR = FAISS_DIR                       # entity_{Label}.index
DOC_INDEX_PATH = os.path.join(FAISS_DIR, "product.index")
DOC_ID2META_PATH = os.path.join(FAISS_DIR, "id2product.pkl")

# ---------------- 大模型（OpenAI 兼容接口） ----------------
MODEL_API_KEY = os.getenv("MODEL_API_KEY", "sk-xxx")
MODEL_BASE_URL = os.getenv("MODEL_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
MODEL_NAME = os.getenv("MODEL_NAME", "qwen-plus")
MODEL_TEMPERATURE = float(os.getenv("MODEL_TEMPERATURE", "0.1"))

# ---------------- Neo4j（本项目按 4.4 版本适配） ----------------
NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "12345678")

# ---------------- Embedding ----------------
_env_embed = os.getenv("EMBEDDING_MODEL_PATH")
_local_bge = os.path.join(PROJECT_ROOT, "model", "bge-m3")
_neighbor_bge = os.path.join(os.path.dirname(PROJECT_ROOT), "12_k_graph_2", "model", "bge-m3")
if _env_embed and os.path.isdir(_env_embed):
    EMBEDDING_MODEL_PATH = _env_embed
elif os.path.isdir(_local_bge):
    EMBEDDING_MODEL_PATH = _local_bge
else:
    EMBEDDING_MODEL_PATH = _neighbor_bge   # 复用已有 BGE-M3，避免重复下载

# ---------------- 检索参数 ----------------
CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.7"))   # 抽取关系置信度下限
ENTITY_TOP_K = int(os.getenv("ENTITY_TOP_K", "3"))
ENTITY_SIM_THRESHOLD = float(os.getenv("ENTITY_SIM_THRESHOLD", "0.85"))  # 实体链接阈值
DOC_TOP_K = int(os.getenv("DOC_TOP_K", "20"))                            # 兜底召回条数
MAX_CYPHER_RETRY = int(os.getenv("MAX_CYPHER_RETRY", "3"))
HISTORY_NUM = int(os.getenv("HISTORY_NUM", "5"))

# ---------------- Schema（唯一事实源） ----------------
with open(SCHEMA_PATH, "r", encoding="utf-8") as _f:
    SCHEMA_TEXT = _f.read()

import json as _json
SCHEMA = _json.loads(SCHEMA_TEXT)

ENTITY_TYPES = [l["name"] for l in SCHEMA["labels"]]
RELATION_TYPES = [r["type"] for r in SCHEMA["relationships"]]
WHITE_LIST = SCHEMA["vocab"]   # {"Effect": [...], "Crowd": [...], ...}

# 关系方向白名单：(rel_type, from_label, to_label)
VALID_TRIPLES = {(r["type"], r["from"], r["to"]) for r in SCHEMA["relationships"]}

# 各标签的 MERGE 键：电商里 SKU 才是稳定主键，标题随时会改
MERGE_KEY = {
    "Product": "sku_id", "Category": "name", "Brand": "name",
    "Attribute": "name", "Effect": "name", "Scene": "name", "Crowd": "name",
}

# 槽位字段 -> 图谱标签
SLOT_TO_LABEL = {
    "category": "Category", "brand": "Brand", "crowd": "Crowd",
    "scene": "Scene", "effect": "Effect", "attribute": "Attribute",
}

if __name__ == "__main__":
    print("项目根:", PROJECT_ROOT)
    print("Neo4j :", NEO4J_URI)
    print("模型  :", MODEL_NAME)
    print("实体数:", len(ENTITY_TYPES), "关系数:", len(RELATION_TYPES))
