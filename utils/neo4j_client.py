"""
Neo4j 客户端（按 4.4 版本适配），全项目所有 Cypher 的唯一出口。

4.4 的四个注意点：
1. 索引是 BTREE，不是 5.x 的 RANGE，所以写 CREATE INDEX ... ON (n.name)；
2. 约束语法：CREATE CONSTRAINT ... IF NOT EXISTS FOR ... REQUIRE ... IS UNIQUE（4.4 支持）；
3. 驱动必须用 4.x（neo4j==4.4.11），5.x 驱动能连但类型推导/报错行为有差异；
4. 4.4 没有原生向量索引 —— 向量检索走 FAISS，图里只存实体，两库分工。

统一在这里做的三件事：
- 参数化：所有值走 $params，绝不字符串拼接用户输入（防 Cypher 注入）；
- 异常处理：写失败抛异常由上游决定重试，读失败返回空；
- 日志：语句执行有 INFO 级日志，排障不用改代码。
"""
import logging

from neo4j import GraphDatabase

import config

logging.basicConfig(level=logging.INFO)


class Neo4jClient:
    """Neo4j 连接与常用操作的薄封装（无状态，可全局复用）。"""

    def __init__(self, uri=None, user=None, password=None):
        """
        参数缺省时从 config 读（config 又从 .env 读）。

        注意: GraphDatabase.driver 只是创建驱动对象，不会立刻建连接；
        真正的连接在第一次 session.run 时建立（懒连接，构造开销极小）。
        """
        self.driver = GraphDatabase.driver(
            uri or config.NEO4J_URI,
            auth=(user or config.NEO4J_USER, password or config.NEO4J_PASSWORD),
        )

    def close(self):
        """释放连接池。脚本结束前调用；服务常驻进程不用调。"""
        self.driver.close()

    # ---------------- 建索引 / 约束 ----------------
    def create_indexes(self):
        """
        创建唯一约束与查询索引（幂等：重复执行只是跳过）。

        为什么先建约束再写数据：
        唯一约束会让 MERGE 在大数据量下走索引而不是全表扫描，
        同时从物理层面保证"不闷痘"不会出现两个节点。
        """
        statements = [
            # 7 类节点的唯一约束：Product 用 sku_id（业务主键），其余用 name（实体名即身份）
            "CREATE CONSTRAINT product_sku_unique IF NOT EXISTS FOR (n:Product) REQUIRE n.sku_id IS UNIQUE",
            "CREATE CONSTRAINT category_name_unique IF NOT EXISTS FOR (n:Category) REQUIRE n.name IS UNIQUE",
            "CREATE CONSTRAINT brand_name_unique IF NOT EXISTS FOR (n:Brand) REQUIRE n.name IS UNIQUE",
            "CREATE CONSTRAINT attribute_name_unique IF NOT EXISTS FOR (n:Attribute) REQUIRE n.name IS UNIQUE",
            "CREATE CONSTRAINT effect_name_unique IF NOT EXISTS FOR (n:Effect) REQUIRE n.name IS UNIQUE",
            "CREATE CONSTRAINT scene_name_unique IF NOT EXISTS FOR (n:Scene) REQUIRE n.name IS UNIQUE",
            "CREATE CONSTRAINT crowd_name_unique IF NOT EXISTS FOR (n:Crowd) REQUIRE n.name IS UNIQUE",
            # 3 个高频过滤字段建普通索引：排序/价格过滤时避免全节点扫描
            "CREATE INDEX product_price_idx IF NOT EXISTS FOR (n:Product) ON (n.price)",
            "CREATE INDEX product_score_idx IF NOT EXISTS FOR (n:Product) ON (n.score)",
            "CREATE INDEX product_onsale_idx IF NOT EXISTS FOR (n:Product) ON (n.is_on_sale)",
        ]
        with self.driver.session() as session:
            for cypher in statements:
                session.run(cypher)      # 每条独立执行；IF NOT EXISTS 保证可重跑
        logging.info("约束与索引创建完成")

    # ---------------- 写 ----------------
    def write_entity(self, label: str, key_value: str, props: dict):
        """
        写单个节点（MERGE：存在则复用，不存在才创建）。

        参数:
            label:     节点标签，如 "Effect"
            key_value: 去重键的值（Product 传 sku_id，其余传 name）
            props:     节点属性，SET n += $props 会覆盖同名属性、保留其他属性
        """
        key = config.MERGE_KEY[label]      # 标签 -> 去重键字段（config 里统一定义）
        # 标签和属性名不能参数化（Cypher 语法限制），但这里的 label/key 来自代码常量，不是用户输入
        cypher = f"MERGE (n:{label} {{{key}: $key}}) SET n += $props"
        with self.driver.session() as session:
            session.run(cypher, key=key_value, props=props)

    def write_relation(self, from_type, from_key, rel_type, to_type, to_key, props=None):
        """
        写一条关系（先 MATCH 两端节点，再 MERGE 边）。

        为什么不是 MERGE (a)-[:R]->(b) 一把梭：
        MERGE 作用于整条模式时，如果 a 或 b 不存在会"顺手创建空节点"，
        产生只有标签没有属性的脏节点。先 MATCH 再 MERGE 边，节点缺失时这条关系
        自然写不进去（返回 0 行），配合上游的"先节点后关系"策略最安全。

        参数:
            from_type/to_type: 两端节点标签
            from_key/to_key:   两端节点的去重键值（Product 用 sku_id，其余用 name）
            rel_type:          关系类型，必须来自 schema 的 8 种
            props:             关系属性（本项目只放 confidence）
        """
        fk = config.MERGE_KEY[from_type]    # 起点去重键字段名
        tk = config.MERGE_KEY[to_type]      # 终点去重键字段名
        cypher = (
            f"MATCH (a:{from_type} {{{fk}: $from_val}}) "      # 起点必须已存在
            f"MATCH (b:{to_type} {{{tk}: $to_val}}) "          # 终点必须已存在
            f"MERGE (a)-[r:{rel_type}]->(b) SET r += $props"   # 边存在则复用，属性累加
        )
        with self.driver.session() as session:
            session.run(cypher, from_val=from_key, to_val=to_key, props=props or {})

    # ---------------- 读 ----------------
    def run_cypher(self, cypher: str, params: dict = None) -> list:
        """
        执行任意 Cypher，返回 list[dict]（每行一个字典）。

        参数:
            cypher: 语句（本项目的读语句都由模板 + 参数生成）
            params: 参数字典，None 视为空
        返回:
            [{"sku_id": "SKU00101", ...}] 这样的记录列表
        异常:
            语法/连接错误直接抛出，由调用方（节点的 try/except）处理
        """
        params = params or {}
        with self.driver.session() as session:
            # record.data() 把 Neo4j Record 转成普通 dict，避免上层依赖驱动类型
            return [record.data() for record in session.run(cypher, params)]

    def explain_cypher(self, cypher: str, params: dict = None) -> tuple:
        """
        用 EXPLAIN 做语法校验（只生成执行计划，不真的读数据）。

        这是拦住 LLM 乱写 Cypher 的关键闸门，成本几乎为 0：
        校验失败 -> 把错误信息回灌给模型重写，最多 MAX_CYPHER_RETRY 次。

        参数:
            cypher: 待校验语句
            params: 语句里 $xxx 占位符的取值。EXPLAIN 不会真读数据，但带上参数
                    才能让服务端按完整语句解析（否则 4.4 会回一条 "缺少参数" 的 warning）
        返回:
            (True, "ok") 或 (False, 错误信息)
        """
        try:
            with self.driver.session() as session:
                session.run(f"EXPLAIN {cypher}", params or {})
            return True, "ok"
        except Exception as e:
            return False, str(e)

    # ---------------- 元信息 ----------------
    def get_all_node_names(self, label: str = None) -> list:
        """
        取某个标签下全部实体的 name（按字典序）。

        参数:
            label: 传 None 则取全库所有带 name 的节点
        返回:
            字符串列表；建实体向量索引时用
        """
        if label:
            cypher = f"MATCH (n:{label}) WHERE n.name IS NOT NULL RETURN DISTINCT n.name AS name ORDER BY name"
        else:
            cypher = "MATCH (n) WHERE n.name IS NOT NULL RETURN DISTINCT n.name AS name ORDER BY name"
        return [r["name"] for r in self.run_cypher(cypher)]

    def get_all_nodes_by_label(self) -> dict:
        """按 7 类标签批量取实体名，返回 {"Effect": [...], "Crowd": [...]}。"""
        return {label: self.get_all_node_names(label) for label in config.ENTITY_TYPES}

    def count_nodes(self) -> dict:
        """统计每类节点数量，用于入库后的自检与演示。"""
        rows = self.run_cypher(
            "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS cnt ORDER BY cnt DESC"
        )
        return {r["label"]: r["cnt"] for r in rows}

    def clear_database(self):
        """
        清空整图（DETACH 先删关系再删节点，否则有边的节点删不掉）。

        只用于"推倒重建"场景；正常增量更新靠 MERGE，不需要清库。
        """
        self.run_cypher("MATCH (n) DETACH DELETE n")
        logging.warning("已清空整图")


# 模块级单例：import neo4j_client 拿到的就是这一个实例
neo4j_client = Neo4jClient()

if __name__ == "__main__":
    # 直接 python utils/neo4j_client.py 可自检连通性与节点分布
    print("节点分布:", neo4j_client.count_nodes())
