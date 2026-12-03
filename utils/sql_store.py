"""
商品主数据访问层：MySQL 优先，SQLite 兜底。

为什么要有这一层（而不是让脚本各自去连库）：
1. 价格/库存是"权威事实"，全项目只能有一个读写入口，否则口径一定漂；
2. MySQL 和 SQLite 的占位符、自增语法、批量导入方式都不同，
   把差异收敛在这里，上层脚本不用关心当前跑在哪种库上；
3. 没装 MySQL 的机器（比如现在这台）用 SQLite 跑通全流程，
   装了 MySQL 只改 .env，代码零改动 —— 这是能"真上线"和"能演示"的平衡点。

表结构（两边一致）：
    product(sku_id PK, title, price, stock, score, category, brand, is_on_sale, updated_at)
索引：(category, price)、(is_on_sale, price) —— 支撑"类目 + 预算"这类最高频的过滤。
"""
import json
import logging
import os
import sqlite3
import time

import config

log = logging.getLogger(__name__)

# MySQL 的占位符是 %s，SQLite 是 ?，写 SQL 时统一用 ? 再替换
_MYSQL_SCHEMA = """
CREATE TABLE IF NOT EXISTS product (
  sku_id      VARCHAR(32)  NOT NULL PRIMARY KEY,
  title       VARCHAR(255) NOT NULL,
  price       DECIMAL(10,2) NOT NULL,
  stock       INT NOT NULL DEFAULT 0,
  score       DECIMAL(3,1) NOT NULL DEFAULT 0,
  category    VARCHAR(32),
  brand       VARCHAR(64),
  is_on_sale  TINYINT NOT NULL DEFAULT 1,
  updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY idx_cat_price (category, price),
  KEY idx_onsale_price (is_on_sale, price)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS product (
  sku_id      TEXT NOT NULL PRIMARY KEY,
  title       TEXT NOT NULL,
  price       REAL NOT NULL,
  stock       INTEGER NOT NULL DEFAULT 0,
  score       REAL NOT NULL DEFAULT 0,
  category    TEXT,
  brand       TEXT,
  is_on_sale  INTEGER NOT NULL DEFAULT 1,
  updated_at  TEXT
)
"""

_SQLITE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_cat_price ON product(category, price)",
    "CREATE INDEX IF NOT EXISTS idx_onsale_price ON product(is_on_sale, price)",
]


class ProductStore:
    """商品主数据仓库。dialect = 'mysql' 或 'sqlite'。"""

    def __init__(self, prefer_mysql: bool = True):
        self.dialect = "sqlite"
        self._conn = None
        if prefer_mysql:
            try:
                self._conn = self._connect_mysql()
                self.dialect = "mysql"
            except Exception as exc:  # 没装 MySQL / 没起服务 / 密码错，都走兜底
                log.warning("MySQL 不可用（%s），降级到 SQLite: %s", type(exc).__name__, config.SQLITE_PATH)
        if self._conn is None:
            self._conn = self._connect_sqlite()

    # ---------------- 连接 ----------------
    def _connect_mysql(self):
        import pymysql

        conn = pymysql.connect(
            host=config.MYSQL_HOST, port=config.MYSQL_PORT,
            user=config.MYSQL_USER, password=config.MYSQL_PASSWORD,
            database=config.MYSQL_DB, charset="utf8mb4",
            autocommit=False,
            # LOAD DATA LOCAL INFILE 需要客户端显式开启，服务端也要开（见下）
            local_infile=True,
        )
        with conn.cursor() as cur:
            cur.execute(_MYSQL_SCHEMA)
            # 服务端 local_infile 默认 OFF；有 SUPER 权限就顺手打开，没有也不影响用 upsert 路径
            try:
                cur.execute("SET GLOBAL local_infile = 1")
            except Exception as exc:
                log.warning("无法开启服务端 local_infile（%s），导入将回退逐批 INSERT", type(exc).__name__)
        conn.commit()
        return conn

    def _connect_sqlite(self):
        os.makedirs(os.path.dirname(config.SQLITE_PATH), exist_ok=True)
        conn = sqlite3.connect(config.SQLITE_PATH, check_same_thread=False)
        # WAL：读写不互相阻塞，单机并发读的关键一条
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-64000")  # 64MB 页缓存
        conn.executescript(_SQLITE_SCHEMA)
        for stmt in _SQLITE_INDEXES:
            conn.execute(stmt)
        conn.commit()
        return conn

    def _sql(self, sql: str) -> str:
        """把统一的 ? 占位符换成当前方言的写法。"""
        return sql.replace("?", "%s") if self.dialect == "mysql" else sql

    # ---------------- 写入 ----------------
    def upsert_many(self, rows: list, batch: int = 2000) -> int:
        """
        批量写入/更新商品。rows 是 dict 列表，字段见 _COLUMNS。
        用 ON DUPLICATE KEY / INSERT OR REPLACE 保证幂等：同一批数据重复导入不会翻倍。
        """
        if not rows:
            return 0
        cols = ["sku_id", "title", "price", "stock", "score", "category", "brand", "is_on_sale"]
        if self.dialect == "mysql":
            ph = "(%s)" % ", ".join(["%s"] * len(cols))
            head = (f"INSERT INTO product ({','.join(cols)}) VALUES " + ",".join([ph] * len(rows)))
            tail = (" ON DUPLICATE KEY UPDATE title=VALUES(title), price=VALUES(price),"
                    " stock=VALUES(stock), score=VALUES(score), category=VALUES(category),"
                    " brand=VALUES(brand), is_on_sale=VALUES(is_on_sale)")
            params = [tuple(r.get(c) for c in cols) for r in rows]
            with self._conn.cursor() as cur:
                cur.execute(head + tail, [v for t in params for v in t])
            self._conn.commit()
            return len(rows)

        # SQLite：分批 executemany，避免一条 SQL 里塞太多占位符（变量上限）
        sql = ("INSERT INTO product (sku_id,title,price,stock,score,category,brand,is_on_sale)"
               " VALUES (?,?,?,?,?,?,?,?)"
               " ON CONFLICT(sku_id) DO UPDATE SET title=excluded.title, price=excluded.price,"
               " stock=excluded.stock, score=excluded.score, category=excluded.category,"
               " brand=excluded.brand, is_on_sale=excluded.is_on_sale")
        total = 0
        for i in range(0, len(rows), batch):
            chunk = [tuple(r.get(c) for c in cols) for r in rows[i:i + batch]]
            self._conn.executemany(sql, chunk)
            self._conn.commit()
            total += len(chunk)
        return total

    def import_csv(self, csv_path: str) -> int:
        """
        从 CSV 批量导入。
        MySQL 走 LOAD DATA LOCAL INFILE（1 万行秒级，比逐行 INSERT 快两个数量级）；
        SQLite 走 pandas + executemany。
        """
        if self.dialect == "mysql":
            sql = ("LOAD DATA LOCAL INFILE %s INTO TABLE product "
                   "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"' "
                   "LINES TERMINATED BY '\\n' IGNORE 1 LINES "
                   "(sku_id,title,price,stock,score,category,brand,is_on_sale)")
            with self._conn.cursor() as cur:
                cur.execute("SET foreign_key_checks=0")
                cur.execute(sql, (os.path.abspath(csv_path),))
            self._conn.commit()
            return self.count()

        import pandas as pd

        df = pd.read_csv(csv_path)
        rows = df.to_dict("records")
        return self.upsert_many(rows)

    # ---------------- 读 ----------------
    def get(self, sku_id: str):
        cur = self._conn.cursor()
        cur.execute(self._sql("SELECT sku_id,title,price,stock,score,category,brand,is_on_sale"
                              " FROM product WHERE sku_id=?"), (sku_id,))
        row = cur.fetchone()
        return self._to_dict(row) if row else None

    def get_many(self, sku_ids: list) -> dict:
        """按一批 SKU 取详情，返回 {sku_id: dict}。排序阶段用它批量回填价格库存。"""
        if not sku_ids:
            return {}
        out = {}
        # 分批 IN，避免 SQL 过长（SQLite 变量上限 999，MySQL 也有上限）
        for i in range(0, len(sku_ids), 500):
            chunk = sku_ids[i:i + 500]
            marks = ",".join(["?"] * len(chunk))
            cur = self._conn.cursor()
            cur.execute(self._sql(
                "SELECT sku_id,title,price,stock,score,category,brand,is_on_sale"
                f" FROM product WHERE sku_id IN ({marks})"), tuple(chunk))
            for row in cur.fetchall():
                d = self._to_dict(row)
                out[d["sku_id"]] = d
        return out

    def query(self, category: str = None, brand: str = None, price_max: float = None,
              on_sale_only: bool = True, limit: int = 600) -> list:
        """
        结构化过滤（对应在线召回的第一路）。
        走 (category, price) 索引，1 万级是毫秒；百万级时要靠类目先把候选缩到万级再排序。
        """
        where, params = [], []
        if on_sale_only:
            where.append("is_on_sale=1")
        if category:
            where.append("category=?")
            params.append(category)
        if brand:
            where.append("brand=?")
            params.append(brand)
        if price_max is not None:
            where.append("price<=?")
            params.append(price_max)
        sql = "SELECT sku_id,title,price,stock,score,category,brand,is_on_sale FROM product"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # 按评分降序取候选，真正的排序在 ranker 里做
        sql += " ORDER BY score DESC LIMIT ?"
        params.append(limit)
        cur = self._conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return [self._to_dict(r) for r in cur.fetchall()]

    def count(self) -> int:
        cur = self._conn.cursor()
        cur.execute("SELECT COUNT(*) FROM product")
        return int(cur.fetchone()[0])

    def top_by_score(self, limit: int = 200) -> list:
        """热门召回的兜底数据源：全站评分最高的在售商品。"""
        cur = self._conn.cursor()
        cur.execute(self._sql(
            "SELECT sku_id,title,price,stock,score,category,brand,is_on_sale"
            " FROM product WHERE is_on_sale=1 ORDER BY score DESC LIMIT ?"), (limit,))
        return [self._to_dict(r) for r in cur.fetchall()]

    @staticmethod
    def _to_dict(row) -> dict:
        keys = ["sku_id", "title", "price", "stock", "score", "category", "brand", "is_on_sale"]
        d = dict(zip(keys, row))
        d["name"] = d.pop("title")          # 上层统一用 name，避免两个叫法混用
        d["price"] = float(d["price"])
        d["score"] = float(d["score"])
        d["stock"] = int(d["stock"])
        d["is_on_sale"] = bool(d["is_on_sale"])
        return d

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    # 自检：打印当前方言、商品数、一条样例
    logging.basicConfig(level=logging.INFO)
    t0 = time.time()
    store = ProductStore()
    print("dialect:", store.dialect)
    print("count  :", store.count())
    print("sample :", store.get_many([r["sku_id"] for r in store.top_by_score(1)]))
    print("耗时   : %.0f ms" % ((time.time() - t0) * 1000))
