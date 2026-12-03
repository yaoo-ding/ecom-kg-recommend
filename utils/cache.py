"""
查询结果缓存（Cache-Aside 模式）：Redis 优先，进程内 TTL-LRU 兜底。

为什么要缓存：
一次推荐请求要 7 次模型调用（意图、槽位、Cypher 生成、理由…），端到端 6 秒级。
但线上大量请求是重复的——"200 以内的防晒""防晒 200 以内"本质是同一个查询。
把"归一化后的条件"当 key，命中直接返回，0 次模型调用。

三个关键设计（面试会问）：
1. key 用归一化后的意图 + 槽位 + 价格区间，不用原始 query：
   否则语序一变就不命中，缓存等于白做；
2. TTL 只给 30 秒：缓存的是价格和库存，过期太久会推已下架商品；
3. Redis 不可用要能穿透：任何异常都退回"直接算"，不能因为缓存挂了把主链路带崩。
"""
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict

import config

log = logging.getLogger(__name__)


def make_query_key(query: str) -> str:
    """
    按原始 query 生成缓存 key（管线最外层用这个）。

    为什么不在这里用"意图 + 槽位"做 key：
    那要先跑一次模型抽取，等于缓存没省掉最贵的那几步。
    所以最外层用"归一化后的原话"做 key，槽位级 key 留给需要更细粒度的场景。

    归一化只做无害处理：去空白、去标点、全角转半角、转小写。
    语义等价但字面不同的说法（"200 以内"和"不超过 200"）不会命中——这是有意的取舍：
    命中率低一点没关系，绝对不能把"两个不同需求的查询"混成一个 key。
    """
    import re
    import unicodedata

    text = unicodedata.normalize("NFKC", query or "").lower()
    text = re.sub(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()\[\]【】~·\-]+", "", text)
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def make_key(intent: str, slots: dict, price_max=None) -> str:
    """
    把一次查询归一化成稳定的缓存 key。

    归一化做三件事：
    - 槽位值排序并去重（"油皮/敏感肌" 和 "敏感肌/油皮" 是同一个查询）
    - 价格只保留千位档（199 和 200 对结果影响极小，但会让缓存碎片化）
    - 整体做 md5，避免 key 过长
    """
    norm = {}
    for k, v in sorted((slots or {}).items()):
        if isinstance(v, (list, tuple, set)):
            norm[k] = sorted({str(x) for x in v})
        elif v is not None:
            norm[k] = str(v)
    bucket = None
    if price_max:
        bucket = int(float(price_max) // 100 * 100)  # 199 -> 100 档，200 -> 200 档
    raw = json.dumps({"i": intent, "s": norm, "p": bucket}, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


class _MemoryCache:
    """进程内 LRU + TTL。单机、无 Redis 时的兜底，多进程不共享（这点要讲清楚）。"""

    def __init__(self, maxsize: int = 4096, ttl: float = 30.0):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            value, expire_at = item
            if expire_at < now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)   # LRU：命中就挪到队尾
            return value

    def set(self, key, value):
        with self._lock:
            self._data[key] = (value, time.time() + self.ttl)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)   # 淘汰最久未用


class QueryCache:
    """统一缓存门面。对外只有 get / set / stats 三个方法。"""

    def __init__(self):
        self.memory = _MemoryCache(maxsize=4096, ttl=float(config.CACHE_TTL))
        self.redis = None
        self.backend = "memory"
        self._memory_stats = {"hit": 0, "miss": 0, "set": 0, "error": 0}
        self._lock = threading.Lock()
        self._connect_redis()

    def _connect_redis(self):
        """启动时探活一次；连不上就永久走内存兜底，不在每次请求里重试拖慢链路。"""
        try:
            import redis

            client = redis.Redis(
                host=config.REDIS_HOST, port=config.REDIS_PORT,
                db=config.REDIS_DB, password=config.REDIS_PASSWORD,
                socket_connect_timeout=0.3, socket_timeout=0.3,
                decode_responses=True,
            )
            client.ping()
            self.redis = client
            self.backend = "redis"
            log.info("Redis 已连接 %s:%s", config.REDIS_HOST, config.REDIS_PORT)
        except Exception as exc:
            log.warning("Redis 不可用（%s），使用进程内缓存", type(exc).__name__)

    # ---------------- 对外接口 ----------------
    def get(self, key: str):
        full = f"{config.CACHE_PREFIX}:{key}"
        if self.redis is not None:
            try:
                raw = self.redis.get(full)
                if raw is None:
                    self._incr("miss")
                    return None
                self._incr("hit")
                return json.loads(raw)
            except Exception as exc:
                self._incr("error")
                log.warning("Redis get 失败，穿透：%s", exc)
                # 不 return None 之外的东西：Volatile，宁可重算也不返回错数据
        value = self.memory.get(full)
        self._incr("hit" if value is not None else "miss")
        return value

    def set(self, key: str, value, ttl: int = None):
        full = f"{config.CACHE_PREFIX}:{key}"
        ttl = ttl or config.CACHE_TTL
        if self.redis is not None:
            try:
                # 只缓存可 JSON 序列化的结果；序列化失败说明数据结构有问题，直接跳过
                self.redis.setex(full, ttl, json.dumps(value, ensure_ascii=False))
                self._incr("set")
                return
            except Exception as exc:
                self._incr("error")
                log.warning("Redis set 失败：%s", exc)
        self.memory.set(full, value)
        self._incr("set")

    def stats(self) -> dict:
        with self._lock:
            s = dict(self._memory_stats)
        total = s["hit"] + s["miss"]
        s["hit_rate"] = round(s["hit"] / total, 4) if total else 0.0
        s["backend"] = self.backend
        return s

    def reset_stats(self):
        with self._lock:
            for k in self._memory_stats:
                self._memory_stats[k] = 0

    def _incr(self, field: str):
        with self._lock:
            self._memory_stats[field] = self._memory_stats.get(field, 0) + 1


# 模块级单例：全进程共用一条连接和一个内存缓存
CACHE = QueryCache()
