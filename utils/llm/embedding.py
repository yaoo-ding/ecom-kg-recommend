"""
BGE-M3 向量化统一入口（全项目只有这一处加载模型）。

向量化在两个地方用：
1. 实体链接：把用户口语（"不容易闷痘"）对齐到图谱标准实体（"不闷痘"）；
2. 兜底召回：商品标题 + 卖点的语义召回（独立索引，不与实体索引混用）。

为什么必须 L2 归一化：
FAISS 用 IndexFlatL2（欧氏距离）检索，归一化后向量模长为 1，
距离 d 与余弦相似度满足 sim = 1 - d/2，0.85 这个阈值才有统一、可解释的含义。
如果不归一化，不同长度的文本距离尺度不同，阈值就形同虚设。

为什么要懒加载：
模型加载要几百 MB 和几秒，import 阶段就加载会让"只想跑个数据清洗"也等半天。
"""
from sentence_transformers import SentenceTransformer

import config

_model = None   # 进程级缓存；首次调用 get_model() 才真正加载


def get_model() -> SentenceTransformer:
    """
    获取（必要时加载）BGE-M3 模型单例。

    返回:
        SentenceTransformer 实例
    异常:
        OSError / ValueError: EMBEDDING_MODEL_PATH 路径不存在或模型文件损坏
    """
    global _model
    if _model is None:
        _model = SentenceTransformer(config.EMBEDDING_MODEL_PATH)
    return _model


def embed(texts: list):
    """
    批量编码 + L2 归一化。

    参数:
        texts: 字符串列表（单条也传列表，保持接口统一）
    返回:
        numpy.ndarray, shape=(n, dim), dtype=float32（FAISS 只接受 float32）
    """
    return get_model().encode(
        texts,
        convert_to_numpy=True,      # 要 numpy 矩阵，不要 torch tensor
        normalize_embeddings=True,  # 关键：归一化，使 L2 距离等价于余弦
    ).astype("float32")            # FAISS add/search 的硬性要求


def embed_one(text: str):
    """单条文本的便捷封装，返回 shape=(1, dim) 的矩阵。"""
    return embed([text])
