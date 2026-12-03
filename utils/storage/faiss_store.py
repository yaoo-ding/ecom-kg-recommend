"""
FAISS 索引的构建与检索（两套完全独立的索引）。

为什么是两套而不是一套：
1. entity_{Label}.index  实体链接用。按 Label 分库，解决"油皮(Crowd)"被链接成
   "清爽质地(Attribute)"的跨类型串味问题。检索结果只用于生成 Cypher 的条件。
2. product.index         兜底召回用。商品标题+卖点的语义索引，只在图查询失败时使用，
   结果必须标记 match_type="vector_fallback"。

两者混用会出一个很隐蔽的问题：用户问"油皮"，可能召回一堆标题里带"油"的商品，
看起来"命中了"，实际条件完全没进 Cypher，推荐结果不受控。

索引选型：IndexFlatL2 精确检索。实体量级万级以内完全够用（一次检索 < 1ms），
涨到百万级再换 IVF-PQ / HNSW，对外接口不变（都是 add/search）。
"""
import json
import os
import pickle

import faiss

import config
from utils.llm.embedding import embed

LABELS = config.ENTITY_TYPES


# ======================================================================
# 构建
# ======================================================================
def build_entity_indexes(names_by_label: dict) -> dict:
    """
    为 7 类实体各建一个索引，同时把 id -> 实体名的映射存 pkl。

    为什么 id2text 要单独存：
    FAISS 只存向量，不存原文。检索返回的是下标，必须靠这份映射还原成"不闷痘"。

    参数:
        names_by_label: {"Effect": ["不闷痘", ...], "Crowd": ["油皮", ...]}
    返回:
        {"Effect": 9, "Crowd": 7, ...} 每类建了多少条
    """
    os.makedirs(config.ENTITY_INDEX_DIR, exist_ok=True)
    stats = {}
    for label in LABELS:
        names = names_by_label.get(label, [])
        if not names:
            stats[label] = 0        # 空标签不建索引，避免 Read 时出现空文件
            continue
        vectors = embed(names)      # (n, dim) float32，已归一化
        index = faiss.IndexFlatL2(vectors.shape[1])   # 维度由向量决定，不能写死
        index.add(vectors)                            # 下标 0..n-1 与 names 顺序一致
        faiss.write_index(index, os.path.join(config.ENTITY_INDEX_DIR, f"entity_{label}.index"))
        # 下标 -> 实体名，检索时用它把 distance 变成"不闷痘"
        with open(os.path.join(config.ENTITY_INDEX_DIR, f"entity_{label}_id2text.pkl"), "wb") as f:
            pickle.dump({i: n for i, n in enumerate(names)}, f)
        stats[label] = len(names)
    return stats


def build_doc_index(texts: list, metas: list) -> int:
    """
    商品全文索引：texts 是详情文案，metas 是对应的展示字段（sku/name/price/score/stock）。

    参数:
        texts: 商品详情文本列表
        metas: 与 texts 一一对应的元数据
    返回:
        写入条数
    """
    os.makedirs(config.FAISS_DIR, exist_ok=True)
    vectors = embed(texts)
    index = faiss.IndexFlatL2(vectors.shape[1])
    index.add(vectors)
    faiss.write_index(index, config.DOC_INDEX_PATH)
    # 兜底召回时要把下标还原成商品卡片信息，所以整份 meta 一起存
    with open(config.DOC_ID2META_PATH, "wb") as f:
        pickle.dump({i: m for i, m in enumerate(metas)}, f)
    return len(texts)


# ======================================================================
# 检索
# ======================================================================
class EntityLinker:
    """
    按 Label 索引做实体链接；阈值以下视为"图谱没有这个概念"，不硬塞。

    懒加载策略：第一次查某个 Label 才读它的索引文件，
    避免服务启动时就加载 7 个索引（冷启动会慢 1~2 秒）。
    """

    def __init__(self):
        self._index = {}      # {label: faiss Index 或 None}
        self._id2text = {}    # {label: {id: name}}

    def _load(self, label: str):
        """首次访问某标签时加载索引与映射；文件不存在则缓存 None，避免反复查盘。"""
        if label in self._index:
            return
        path = os.path.join(config.ENTITY_INDEX_DIR, f"entity_{label}.index")
        if not os.path.exists(path):
            self._index[label] = None      # 该类实体在库里为空（比如没有 Scene）
            return
        self._index[label] = faiss.read_index(path)
        with open(os.path.join(config.ENTITY_INDEX_DIR, f"entity_{label}_id2text.pkl"), "rb") as f:
            self._id2text[label] = pickle.load(f)

    def link(self, text: str, label: str, top_k: int = None, threshold: float = None) -> list:
        """
        把一个口语词链接到同标签下最相近的标准实体。

        参数:
            text:      用户/抽取出来的词，如"不容易闷痘"
            label:     目标标签，如 "Effect"（限定类型，防止跨类串味）
            top_k:     候选数，默认 config.ENTITY_TOP_K=3
            threshold: 相似度阈值，默认 0.85；低于它视为"图谱没有"
        返回:
            [{"name": "不闷痘", "score": 0.93}]，可能为空列表
        """
        top_k = top_k or config.ENTITY_TOP_K
        threshold = config.ENTITY_SIM_THRESHOLD if threshold is None else threshold
        self._load(label)
        index = self._index.get(label)
        if index is None or index.ntotal == 0:
            return []                      # 该标签没有索引，直接判未命中

        # embed 返回 (1, dim)；FAISS 的 search 要求二维数组
        distances, ids = index.search(embed([text]), min(top_k, index.ntotal))
        hits = []
        for dist, idx in zip(distances[0], ids[0]):
            if idx == -1:                  # FAISS 结果不足时用 -1 填充
                continue
            # 归一化向量下：L2 距离 d 与余弦相似度满足 sim = 1 - d/2
            sim = 1.0 - float(dist) / 2.0
            if sim < threshold:            # 低于阈值不硬塞，交给上游如实提示"未覆盖"
                continue
            hits.append({"name": self._id2text[label][int(idx)], "score": round(sim, 4)})
        return hits

    def link_slots(self, slots: dict) -> tuple:
        """
        批量链接槽位里的每个词。

        参数:
            slots: {"effect": ["不闷痘"], "crowd": ["油皮"]}（值必须是字符串列表）
        返回:
            (matched, unmatched)
            matched:   {"effect": [{"query": "不容易闷痘", "name": "不闷痘", "score": 0.93}]}
            unmatched: {"effect": ["不显老"]}  -> 最终回答里如实提示"这部分未纳入筛选"
        """
        matched, unmatched = {}, {}
        for slot_key, values in slots.items():
            label = config.SLOT_TO_LABEL.get(slot_key)   # 槽位名 -> 图谱标签
            if not label or not values:
                continue
            for v in values:
                hits = self.link(v, label)
                if hits:
                    # 取 top1；query 保留用户原话，用于生成理由时展示"你说的是…我理解成…"
                    matched.setdefault(slot_key, []).append({"query": v, **hits[0]})
                else:
                    unmatched.setdefault(slot_key, []).append(v)
        return matched, unmatched


class ProductDocIndex:
    """
    商品全文向量索引，兜底链路专用。

    只在"图查不到"时调用：Cypher 重试超限 / 执行报错 / 结果为空。
    返回结果必须打 vector_fallback 标记，前端据此提示"条件未完全满足"。
    """

    def __init__(self):
        self.index = None
        self.id2meta = None

    def _load(self):
        """懒加载索引与元数据（首次兜底召回时才读盘）。"""
        if self.index is None:
            self.index = faiss.read_index(config.DOC_INDEX_PATH)
            with open(config.DOC_ID2META_PATH, "rb") as f:
                self.id2meta = pickle.load(f)

    def search(self, query: str, top_k: int = None) -> list:
        """
        语义召回商品。

        参数:
            query: 用户原话
            top_k: 取多少条，默认 config.DOC_TOP_K=20（排序/过滤前先多取一些）
        返回:
            [{"sku_id","name","price","score","stock","similarity"}]，已过滤缺货
        """
        self._load()
        top_k = top_k or config.DOC_TOP_K
        distances, ids = self.index.search(embed([query]), min(top_k, self.index.ntotal))
        results = []
        for dist, idx in zip(distances[0], ids[0]):
            if idx == -1:
                continue
            meta = self.id2meta[int(idx)]
            if meta.get("stock", 0) <= 0:
                continue                  # 缺货不推：兜底也不例外，别让用户点进去发现买不了
            # 与实体链接同一套换算：sim = 1 - d/2
            results.append({**meta, "similarity": round(1.0 - float(dist) / 2.0, 4)})
        return results


# 模块级单例：服务启动后懒加载一次，后续请求复用
entity_linker = EntityLinker()
doc_index = ProductDocIndex()

if __name__ == "__main__":
    # 自检：直接跑本文件可验证实体索引是否可用
    print(entity_linker.link("不容易闷痘", "Effect"))
