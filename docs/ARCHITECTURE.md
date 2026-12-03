# 项目说明：电商知识图谱智能推荐系统

> 一份给"想读懂这个项目的人"看的说明：它解决什么问题、边界在哪、每个组件为什么在这里、
> 哪些数字是实测的、哪些地方还是短板。

---

## 1. 它是什么

用户说一句人话——「我是油皮，想找 200 以内不容易闷痘的防晒」——系统返回 6 件商品，
每件都带一条**能追溯到图谱事实**的推荐理由。

关键区别在于**条件必须同时满足**：

- 类目是防晒（图谱关系约束，不是标题里出现"防晒"两个字）
- 价格 ≤ 200（MySQL 主数据，不是图里的历史快照）
- 功效命中"不闷痘 / 控油"（`Effect` 节点关系）
- 人群命中"油皮"（`Crowd` 节点关系）

纯向量检索做不到"四条硬约束同时成立"，它只能给相似度；纯 SQL 又表达不了
「商品 → 功效 → 人群」这种多跳关系。所以是**图做关系、库做事实、向量做兜底、缓存放重复**。

---

## 2. 能力边界（先说不能做什么）

| 不做 | 原因 |
|---|---|
| 下单、支付、售后流程 | 在交易系统里，塞进商品图谱只会让 schema 变脏 |
| 个性化排序（千人千面） | 需要点击/曝光/加购行为日志，本项目只有商品侧静态属性 |
| 实时价格波动推送 | 图不承担高频写；价格查询走 MySQL，缓存 TTL 30 s |
| 全量商品的语义检索 | FAISS 索引 1 万条规模；上百万要换 HNSW / 分片，见第 9 节 |

**兜底不伪装**：图查空时走向量召回，结果显式标 `source=vector_fallback`，
前端提示"条件未完全满足"，绝不包装成精确命中。

---

## 3. 总体架构

![架构图](architecture.png)

四段串联，任何一段退化都会让最终推荐"看起来还行但实际变差"，所以每一段都能单独量化（见第 7 节）。

```
离线：商品表 → 清洗 → LLM 抽取 + 四层校验 → Neo4j；商品文案 → BGE-M3 → FAISS；商品表 → MySQL
在线：Redis 缓存 → 意图 → 槽位 → 链接 → Cypher 生成 ⇄ 校验 → 执行 → 排序 → 理由 → 回填缓存
```

---

## 4. 存储分工：四个组件，四个理由

这是面试最容易被追问"为什么不用一个数据库搞定"的地方，逐个说清。

| 组件 | 存什么 | 为什么是它 |
|---|---|---|
| **MySQL 8.0** | 商品主数据：标题、价格、库存、评分、类目、品牌、上架状态，1 万行 | 价格库存是**高频变动的标量**。写进图里，每次调价都要改图，还得保证图与业务库一致；放关系库里用 `WHERE price <= 200` 一条索引就够。它是价格的**唯一权威源** |
| **Neo4j 4.4** | 10044 节点（Product 10000 + Category 8 + Brand 5 + Effect 9 + Crowd 7 + Scene 7 + Attribute 8）、93059 条关系 | 用户的条件是**多跳关系**："油皮能用的、不闷痘的防晒"要走 Product→Effect、Product→Crowd 两条边。SQL 要写多层 JOIN，Cypher 一句 `MATCH (p)-[:HAS_EFFECT]->(:Effect {name:'不闷痘'})` 就完了 |
| **Redis** | 查询结果缓存，key = `ecom:rec:` + 归一化 query 的 md5，TTL 30 s | 线上流量大量重复（同一句"防晒推荐"一天被问几千次）。缓存的是**整条链路的输出**，命中即 0 次模型调用 |
| **FAISS** | 商品文案向量 1 万条 + 7 类实体名向量 4658 条 | 两件事：① 实体链接（"油皮"→`Crowd.油皮`，"不闷痘"→`Effect.不闷痘`）；② 图查空时的语义兜底 |

**一致性策略**：图里也存了 price/stock，但它只是建图时的快照，**不参与最终展示**。
`online/query_pipeline.py::enrich_from_store()` 在排序后用 MySQL 覆盖价格库存，
并把下架/零库存的商品剔除（剔除数量记在 `debug.dropped_offline`，便于排查）。

**失败策略**（依赖等级不一样，处理方式也不一样）：

- MySQL 连不上 → **直接报错**（`RuntimeError` 带连接参数提示）。主数据缺失时价格就是错的，这种错必须让它显形；
- Redis 连不上 → 自动切进程内 TTL-LRU，接口签名不变，只是多实例时命中率下降。

---

## 5. 离线链路

### ① 造数 / 清洗 `offline/gen_dataset.py`

按「类目 × 品牌 × 功效 × 人群 × 场景 × 属性」组合生成 1 万条商品（`--n 10000 --seed 42`），
每个类目有独立价格带与规格写法，6 种标题模板轮换，3% 缺货、3% 下架，评分与价格弱相关。

同时产出四份口径一致的文件：

| 文件 | 给谁用 |
|---|---|
| `data/raw/product_base.csv`（列名 `title`） | MySQL `LOAD DATA` |
| `data/raw/product_base.parquet`（列名 `name`） | `build_faiss.py` |
| `data/raw/product_text.jsonl` | 商品文案向量化 |
| `data/extract/extract_result_cleaned.jsonl` | 三元组，格式与 LLM 抽取产物完全一致 |

> 为什么三元组是"直出"而不是"再跑一遍 LLM"：1 万条 × 每条 15~30 s 的本地模型调用要 40 小时以上。
> 结构化标签本身就知道商品属于哪个类目、有什么功效，直接映射成三元组，
> 与真实抽取走同一份 `schema.json` 和同一套四层校验，**产物格式一致、下游无差别**。
> 真实商家数据接入时换回 `offline/extract_kg.py`（LLM 抽取）即可，管线不变。

### ② 抽取 + 四层校验 `offline/extract_kg.py`

LLM 输出三元组后过四道代码闸门：结构完整 → 标签在词表内 → 关系方向合法 → 置信度达标。
不合格的在入图前丢弃，**不让脏数据进图**。

### ③ 批量建图 `offline/build_graph_bulk.py`

- 节点按标签分组 `UNWIND` 批量 `MERGE`（商品用 `sku_id`，其余用 `name`）；
- 关系按「关系类型 + 两端标签」分组批量 `MATCH ... MERGE`；
- 价格库存从权威表（parquet 优先）回填；
- `--limit N` 小批验证，`--clear` 清库重建。

实测：1 万商品 → **10044 节点 / 93059 关系，总耗时 3.1 秒**（节点 0.4 s，关系 2.0 s）。

### ④ 双索引 `offline/build_faiss.py`

- `product.index`：1 万条商品文案，BGE-M3（1024 维），用于语义兜底；
- `entity_*.index`：7 类标签各自建库，共 4658 条，用于实体链接。

**按 Label 分索引**是关键：`油皮` 只去 `Crowd` 里找，不会串到 `Effect`。
跨类型混建索引是这类系统最常见的隐性 bug。

---

## 6. 在线链路（LangGraph 十节点）

```
START → n_intent ─┬─ recommend → n_slot → n_link → n_gen ⇄ n_check → n_run → n_rank → n_answer → END
                  │                                  └ 重试 3 次仍失败 → n_fallback → END
                  └─ chitchat / after_sale / product_qa → n_direct → END
```

| 节点 | 做什么 | 工程细节 |
|---|---|---|
| `n_intent` | 四类意图分流 | 意图错后面全错，是第一指标 |
| `n_slot` | 槽位抽取 | LLM + 正则双跑，价格"200 以内/预算 300"归一成 `price_max` |
| `n_link` | 实体链接 | 按 Label 查 FAISS，阈值 0.85，抽出的词映射到标准词 |
| `n_gen` | 生成 Cypher | **参数化模板**，LLM 只填槽位，不让它自由发挥表结构 |
| `n_check` | 三道校验 | 必须查 `Product` 主表 / 必须 `RETURN` / `EXPLAIN` 能编译 |
| `n_run` | 执行 | 按 `sku_id` 去重 |
| `n_rank` | 规则排序 | `0.55 命中率 + 0.20 质量 + 0.15 价格 + 0.10 库存`，同类递减 0.08 |
| `n_answer` | 生成理由 | LLM 写自然语言，事实来自图谱 evidence，不许编 |
| `n_fallback` | 向量兜底 | 标记 `vector_fallback`，前端提示条件未完全满足 |
| `n_direct` | 直答 | 闲聊/售后不查图 |

**为什么用 LangGraph 而不是 if-else**：`n_check` 失败要回到 `n_gen` 重写，这是环，
图结构才能自然表达；且每个节点可单独计时、单独评测、单独换模型。

**缓存前置**：`run()` 第一步查 Redis，命中直接返回（`_cache="hit"`）；未命中算完再回填。

---

## 7. 指标口径

`offline/evaluate.py` 跑 12 条评测集，逐段量化：

| 指标 | 含义 | 为什么单列 |
|---|---|---|
| `intent_acc` | 意图准确率 | 路由错，后面全错 |
| `slot_recall` | 槽位召回 | 期望的类目/功效/人群/属性/价格是否抽到 |
| `link_rate` | 实体链接覆盖率 | 抽出来的词能否对齐到图谱标准词 |
| `cypher_first_pass` | 一次通过率（重试 0 次且未兜底） | 反映 Text-to-Cypher 稳定性 |
| `top6_hit` | Top6 至少一条同时满足类目 + 价格上限 | 端到端可用性 |
| `fallback_rate` | 兜底率 | **不是越低越好**，压太低会牺牲长尾召回 |
| `latency` | 平均 / P95 | 本地模型 6~12 s，换云端 API 可到 1~2 s |

`bench/cache_bench.py` 单独量化缓存收益：冷阶段 12 条全 miss，热阶段按 70% 重复度发 60 次请求，
输出命中率、冷/热 P50 与 P95、加速比。

> 说清一件事：热路径省掉的是**模型调用**，不是数据库查询。命中率随流量重复度变化，
> 报数字时要带上"重复度"这个前提。

---

## 8. 规模与扩容

| 环节 | 当前规模 | 到百万级要改什么 |
|---|---|---|
| 商品主数据 | MySQL 1 万行，`LOAD DATA` 导入 0.06 s | 分库分表 / 读副本；价格库存加 Redis 热点缓存 |
| 建图 | `UNWIND` 批量，1 万节点 3.1 s | `neo4j-admin import` 离线首建，增量走批量事务；关系表按类目分片 |
| 向量检索 | FAISS `IndexFlat` 1 万条 | 换 HNSW / IVF-PQ，或上 Milvus；分片 + 副本 |
| 在线查询 | 单进程 FastAPI | 多 worker + 连接池；缓存前置后 QPS 主要受缓存与图查询限制 |
| 缓存 | Redis 单实例 | Cluster 分片，key 按 query 哈希；热点 key 本地二级缓存 |

---

## 9. 已知短板（写在明面上，别等面试官问）

1. **数据是合成的**：1 万条商品由模板生成，标签分布均匀，比真实电商数据"干净得多"。
   真实数据会有错类目、错标点、同义词泛滥，抽取与校验的召回率会明显下降。
2. **没有用户画像**：`user_id` 只用于多轮会话的 checkpointer 隔离，不是个性化推荐。
3. **延迟受本地模型限制**：gemma-4-26b 在 M 系列芯片上单次查询 6~12 s，
   换云端 API 或换小模型（意图用 3B、生成用 7B）是正路。
4. **缓存一致性靠 TTL**：30 s 内价格变动用户看不到。秒杀场景要改成主动失效（价格变更发消息清 key）。
5. **评测集只有 12 条**：样本太小，指标波动大。要严肃评估至少 200 条，并按意图/类目分层统计。

---

## 10. 目录结构

分组规则一句话：**阶段在外、能力在内**。

- 第一层按"阶段"分（`offline/` 批处理、`online/` 在线服务），因为这两者是不同的部署单元、
  不同的失败模式：离线跑挂了不影响线上，线上要 200 ms 级响应而离线可以跑十分钟；
- 第二层按"能力"分（`utils/storage` 碰数据源、`utils/llm` 碰模型、`cache` 碰重复流量），
  同一份能力被两侧复用，抽出来才不会出现"离线和在线各写一份连库代码"；
- 依赖永远单向：`offline/online → utils`，`utils` 不反向依赖任何阶段代码。

什么时候该改成按业务域分组（`modules/product_kg/`、`modules/after_sale/`）？
等出现第二个互不相干的业务流程时。一个业务域都没有，先按域拆就是提前抽象。

```
ecom_kg_recommend/
├── config.py                  # 全部可调参数（模型、Neo4j、MySQL、Redis、阈值）
├── data/
│   ├── schema.json            # 图谱 Schema，唯一事实源
│   ├── raw/                   # 商品 CSV / parquet / 文案 jsonl
│   ├── extract/               # 抽取产物（三元组 jsonl）
│   └── faiss_index/           # 商品索引 + 7 类实体索引
├── offline/
│   ├── gen_dataset.py         # 造数 + 三元组直出
│   ├── data_clean.py          # 清洗
│   ├── extract_kg.py          # LLM 抽取 + 四层校验
│   ├── build_graph_bulk.py    # UNWIND 批量建图
│   ├── build_faiss.py         # 双索引
│   └── evaluate.py            # 分段评测
├── online/
│   ├── query_pipeline.py      # LangGraph 十节点 + 缓存 + MySQL 对齐
│   ├── ranker.py              # 规则排序 + 理由模板
│   └── service.py             # FastAPI
├── utils/                     # 能力层：阶段在外、能力在内
│   ├── storage/               # 只碰数据源，不碰业务
│   │   ├── sql_store.py       # MySQL 商品仓库（唯一读写入口）
│   │   ├── neo4j_client.py    # 图数据库客户端
│   │   ├── faiss_store.py     # 索引加载与实体链接
│   │   └── data_io.py         # parquet/jsonl 读写
│   ├── llm/                   # 只碰模型，不碰存储
│   │   ├── llm.py             # OpenAI 兼容客户端 + JSON 解析
│   │   ├── llm_extractor.py   # 意图/槽位/Cypher/理由 prompt
│   │   └── embedding.py       # BGE-M3 向量化
│   └── cache.py               # Redis + 内存兜底缓存
├── bench/cache_bench.py       # 冷热对比压测
├── ui/app.py                  # Streamlit 界面
└── docs/                      # 架构图与说明
```
