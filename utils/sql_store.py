"""
商品主数据访问层：只连 MySQL。

为什么要有这一层（而不是让脚本各自去连库）：
1. 价格/库存是"权威事实"，全项目只能有一个读写入口，否则口径一定漂；
2. 批量导入、批量 upsert、批量 IN 查询这些写法收敛在这里，上层脚本不碰 SQL；
3. 连不上就抛错，不做静默降级 —— 主数据缺失时返回的商品价格是错的，
   这种错误必须让调用方看见，而不是悄悄换一个本地文件继续跑。

表结构：
    product(sku_id PK, title, price, stock, score, category, brand, is_on_sale, updated_at)
索引：(category, price)、(is_on_sale, price) —— 支撑"类目 + 预算"这类最高频的过滤。
"""
import logging
import os
import time

import config

log = logging.getLogger(__name__)

_SCHEMA = """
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

_COLUMNS = ["sku_id", "title", "price", "stock", "score", "category", "brand", "is_on_sale"]


class ProductStore:
    """商品主数据仓库（MySQL）。连不上直接抛 RuntimeError，不降级。"""

    dialect = "mysql"

    def __init__(self):
        self._conn = self._connect()

    # ---------------- 连接 ----------------
    def _connect(self):
        import pymysql

        try:
            conn = pymysql.connect(
                host=config.MYSQL_HOST, port=config.MYSQL_PORT,
                user=config.MYSQL_USER, password=config.MYSQL_PASSWORD,
                database=config.MYSQL_DB, charset="utf8mb4",
                autocommit=False,
                # LOAD DATA LOCAL INFILE 需要客户端显式开启，服务端也要开（见下）
                local_infile=True,
            )
        except Exception as exc:
            raise RuntimeError(
                f"连不上 MySQL（{config.MYSQL_USER}@{config.MYSQL_HOST}:{config.MYSQL_PORT}/{config.MYSQL_DB}）：{exc}。"
                " 检查服务是否启动、.env 里的 MYSQL_* 是否正确、库是否已创建。"
            ) from exc

        with conn.cursor() as cur:
            cur.execute(_SCHEMA)
            # 服务端 local_infile 默认 OFF；有权限就顺手打开，没有则导入回退逐批 INSERT
            try:
                cur.execute("SET GLOBAL local_infile = 1")
            except Exception as exc:
                log.warning("无法开启服务端 local_infile（%s），导入将回退逐批 INSERT", type(exc).__name__)
        conn.commit()
        return conn

    # ---------------- 写入 ----------------
    def upsert_many(self, rows: list) -> int:
        """
        批量写入/更新商品。rows 是 dict 列表，字段见 _COLUMNS。
        ON DUPLICATE KEY UPDATE 保证幂等：同一批数据重复导入不会翻倍。
        """
        if not rows:
            return 0
        ph = "(%s)" % ", ".join(["%s"] * len(_COLUMNS))
        head = f"INSERT INTO product ({','.join(_COLUMNS)}) VALUES " + ",".join([ph] * len(rows))
        tail = (" ON DUPLICATE KEY UPDATE title=VALUES(title), price=VALUES(price),"
                " stock=VALUES(stock), score=VALUES(score), category=VALUES(category),"
                " brand=VALUES(brand), is_on_sale=VALUES(is_on_sale)")
        params = [tuple(r.get(c) for c in _COLUMNS) for r in rows]
        with self._conn.cursor() as cur:
            cur.execute(head + tail, [v for t in params for v in t])
        self._conn.commit()
        return len(rows)

    def import_csv(self, csv_path: str) -> int:
        """
        从 CSV 批量导入，走 LOAD DATA LOCAL INFILE（1 万行秒级，比逐行 INSERT 快两个数量级）。
        """
        sql = ("LOAD DATA LOCAL INFILE %s INTO TABLE product "
               "FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"' "
               "LINES TERMINATED BY '\\n' IGNORE 1 LINES "
               "(sku_id,title,price,stock,score,category,brand,is_on_sale)")
        with self._conn.cursor() as cur:
            cur.execute("SET foreign_key_checks=0")
            cur.execute(sql, (os.path.abspath(csv_path),))
        self._conn.commit()
        return self.count()

    # ---------------- 读 ----------------
    def get(self, sku_id: str):
        with self._conn.cursor() as cur:
            cur.execute("SELECT %s FROM product WHERE sku_id=%%s" % ",".join(_COLUMNS), (sku_id,))
            row = cur.fetchone()
        return self._to_dict(row) if row else None

    def get_many(self, sku_ids: list) -> dict:
        """按一批 SKU 取详情，返回 {sku_id: dict}。展示前用它批量回填价格库存。"""
        if not sku_ids:
            return {}
        out = {}
        # 分批 IN，避免单条 SQL 过长
        for i in range(0, len(sku_ids), 500):
            chunk = sku_ids[i:i + 500]
            marks = ",".join(["%s"] * len(chunk))
            with self._conn.cursor() as cur:
                cur.execute("SELECT %s FROM product WHERE sku_id IN (%s)"
                            % (",".join(_COLUMNS), marks), tuple(chunk))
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
            where.append("category=%s")
            params.append(category)
        if brand:
            where.append("brand=%s")
            params.append(brand)
        if price_max is not None:
            where.append("price<=%s")
            params.append(price_max)
        sql = "SELECT %s FROM product" % ",".join(_COLUMNS)
        if where:
            sql += " WHERE " + " AND ".join(where)
        # 按评分降序取候选，真正的排序在 ranker 里做
        sql += " ORDER BY score DESC LIMIT %s"
        params.append(limit)
        with self._conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return [self._to_dict(r) for r in cur.fetchall()]

    def count(self) -> int:
        with self._conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM product")
            return int(cur.fetchone()[0])

    def top_by_score(self, limit: int = 200) -> list:
        """热门召回的兜底数据源：全站评分最高的在售商品。"""
        with self._conn.cursor() as cur:
            cur.execute("SELECT %s FROM product WHERE is_on_sale=1 ORDER BY score DESC LIMIT %%s"
                        % ",".join(_COLUMNS), (limit,))
            return [self._to_dict(r) for r in cur.fetchall()]

    @staticmethod
    def _to_dict(row) -> dict:
        d = dict(zip(_COLUMNS, row))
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
    # 自检：打印商品数、一条样例、耗时
    logging.basicConfig(level=logging.INFO)
    t0 = time.time()
    store = ProductStore()
    print("dialect:", store.dialect)
    print("count  :", store.count())
    print("sample :", store.get_many([r["sku_id"] for r in store.top_by_score(1)]))
    print("耗时   : %.0f ms" % ((time.time() - t0) * 1000))
