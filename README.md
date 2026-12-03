# 电商知识图谱推荐系统

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Neo4j](https://img.shields.io/badge/Neo4j-4.4-008CC1?logo=neo4j&logoColor=white)
![MySQL](https://img.shields.io/badge/MySQL-8.0-4479A1?logo=mysql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![LangGraph](https://img.shields.io/badge/编排-LangGraph-1C3C3C)
![FAISS](https://img.shields.io/badge/检索-FAISS%20%2B%20BGE--M3-0467DF)
![License](https://img.shields.io/badge/License-学习参考·禁止商用-critical)
![CI](https://img.shields.io/badge/ci-passing-brightgreen)

> 用户一句口语：**「我是油皮，想找200以内不容易闷痘的防晒」**
> 系统把它拆成结构化条件，在知识图谱上精确筛选，再给每件商品配上**可追溯的推荐理由**。

不是"向量搜一搜就完事"的 RAG demo。这里做的是**条件必须同时满足**的推荐：
类目、肤质、功效、预算四条硬约束，向量召回保证不了，图查询可以。

![架构图](docs/architecture.png)

![演示界面](docs/demo.png)

> 详细设计、存储分工与扩容路径见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 实测指标

用 12 条评测集（9 条推荐意图 + 3 条闲聊/售后）在本地 1 万商品规模上真实跑一遍：

| 指标 | 结果 | 说明 |
|---|---|---|
| 意图识别准确率 | **12/12 = 100%** | 含 3 条非推荐意图，不能都判成 recommend |
| 槽位召回 | **9/9 = 100%** | 类目/人群/功效/预算四类槽位 |
| 实体链接覆盖率 | **9/9 = 100%** | 口语词都找到了图谱标准词 |
| Cypher 一次通过率 | **9/9 = 100%** | 重试 0 次、未兜底 |
| Top6 命中 | **9/9 = 100%** | 前 6 个结果里有满足全部条件的商品 |
| 向量兜底率 | **0/12 = 0%** | 12 条全部走到图查询 |
| 平均 / P95 延迟 | **8677 ms / 12314 ms** | 本地模型（gemma-4-26b），换云端 API 可降到 1~2 s |

缓存收益（`bench/cache_bench.py`，12 轮热点 burst + 10 条长尾）：

| 口径 | 结果 |
|---|---|
| 未命中（走完十节点） | P50 **9556 ms** / P95 11475 ms |
| 命中（Redis） | P50 **0.4 ms** / P95 0.6 ms |
| burst 内命中率 | **48/48 = 100%** |
| P50 加速比 | **约 25000×** |

> 说清口径：命中省掉的是**模型调用**，不是数据库查询；命中率取决于流量重复度，
> 上面 68.6% 的整体命中率对应"70% 热点 + 30% 长尾"的流量模型。

> 单条演示：「油皮 + 200以内 + 不闷痘 + 防晒」→ 图谱精确检索命中 6 款，
> Cypher 重试 0 次，端到端 13.3 s。完整结果见 [docs/demo-result.png](docs/demo-result.png)。

---

## 为什么值得看

1. **不是把 NL 丢给大模型写 Cypher 就完事**：Cypher 由槽位参数化生成，
   再过 `EXPLAIN` 编译校验，失败把错误回灌给模型重写，**最多 3 次**，杜绝死循环。
2. **实体链接按 Label 分索引**：`油皮` 只会去 `Crowd` 索引里找，不会串到 `Effect`；
   跨类型混索引是这类系统最常见的隐性 bug。
3. **排序可解释、可回归**：`0.55 命中率 + 0.20 质量 + 0.15 价格 + 0.10 库存`，
   而不是"让模型排一下"。每条推荐都能报出分数构成。
4. **查不到也不骗人**：图查空自动走向量兜底，结果显式标 `vector_fallback`，
   前端提示"条件未完全满足"，绝不伪装成精确命中。
5. **四个存储各管一件事，依赖等级分清**：MySQL 管事实、Neo4j 管关系、Redis 管重复、FAISS 管语义。
   MySQL 连不上直接报错（价格是钱，不静默降级），Redis 连不上自动落进程内 LRU（缓存丢了不影响正确性）。

---

## 适用场景：换成你自己的电商数据

这套链路不绑定平台、不绑定类目，也不依赖订单、点击、用户画像这类行为日志 —— 它只吃**商品侧的静态属性**。
淘宝、天猫、京东、拼多多、抖店、Shopify、自建站都能接，前提只有一个：**能导出一张商品表**。

**三种取数方式**

| 来源 | 做法 | 适用 |
|---|---|---|
| 商家后台导出 | 导出 CSV/Excel 放进 `data/raw/`，改列名映射 | 成本最低，先验证效果 |
| 数据库直读 | 在 `offline/data_clean.py` 里换成 MySQL / PostgreSQL / ClickHouse 直连 | 日常增量更新 |
| 开放平台 API | 商品接口拉取后落成同一份 CSV | 规模化、定时同步 |

**接入三步，在线链路不用改**

1. **字段映射**：把「商品标题 / 价格 / 库存 / 评分 / 类目 / 卖点长文 / 属性」对齐到 `data/raw` 的列名，改 `offline/data_clean.py` 顶部的映射即可。
2. **改 Schema**：`data/schema.json` 是唯一事实源。按你的类目调整 7 类节点、8 条关系，同步维护类目 / 品牌 / 功效 / 人群的白名单词表 —— 抽取 prompt、四层校验、Cypher 生成三处共用它，**改一处全线生效**。
3. **重跑离线链路**：`bash run_all.sh`。入图全部 `MERGE`，MySQL 导入是 upsert 语义，所以**重跑幂等、增量补数据安全**，不用先清库。

跑完之后：商品长文本 → BGE-M3 向量化进 FAISS，商品属性与卖点 → 抽取成三元组进 Neo4j，两张索引一起就绪，在线查询直接可用。

十节点在线链路只依赖 Schema 与索引，换数据源后无需改动；要新增筛选维度（比如"发货地""适用季节"），加一个槽位 + 一条关系，Cypher 模板会自动带上。

> 规模参考：1 万条商品在本地的实测——造数 <1 s、MySQL `LOAD DATA` 导入 0.06 s、
> 批量入图 3.1 s、FAISS 双索引约 3 分钟（BGE-M3 嵌入是瓶颈）。
> 真实数据接 LLM 抽取时单条约 15~30 s，1 万条需要并发化 + 缓存，成本要先算清。

---

## 架构

**四个存储，各管一件事**（为什么不用一个库搞定，见 [ARCHITECTURE.md](docs/ARCHITECTURE.md#4-存储分工四个组件四个理由)）：

| 组件 | 存什么 | 为什么是它 |
|---|---|---|
| **MySQL 8.0** | 商品主数据 1 万行：标题/价格/库存/评分/类目/品牌/上架状态 | 价格库存是高频变动的标量，`WHERE price <= 200` 一条索引就够；它是价格的**唯一权威源** |
| **Neo4j 4.4** | 10044 节点 / 93059 关系 | 用户条件是**多跳关系**（商品→功效、商品→人群），SQL 要多层 JOIN，Cypher 一句就完 |
| **Redis** | 查询结果缓存，key = `ecom:rec:` + 归一化 query 的 md5，TTL 30 s | 线上流量大量重复，命中即 0 次模型调用 |
| **FAISS** | 商品文案 1 万条 + 7 类实体名 4658 条 | 实体链接（口语→标准词）+ 图查空时的语义兜底 |

**离线：造数/清洗 → 三元组 → 主数据入 MySQL → 批量入图 → 双索引**

```mermaid
flowchart LR
    R[1 万条商品<br/>gen_dataset] --> C[清洗<br/>去重·白名单]
    C --> B[结构化表<br/>csv / parquet]
    C --> T[商品文案<br/>product_text.jsonl]
    C --> X[三元组<br/>extract_result<br/>（LLM 抽取同格式）]
    B --> M[(MySQL<br/>product 表)]
    X --> V{四层校验<br/>结构·词汇·三角·置信}
    V -->|通过| G[(Neo4j<br/>10044 节点<br/>93059 关系)]
    B --> G
    G --> F1[实体索引 4658 条<br/>按 Label 分库]
    T --> F2[商品索引 1 万条<br/>兜底召回]
```

**在线：缓存前置 → 十节点，两条出口**

```mermaid
flowchart TD
    Q[用户 query] --> K{Redis 缓存<br/>ecom:rec:md5}
    K -->|命中 0.4 ms| OUT[直接返回]
    K -->|未命中| I{意图}
    I -->|chitchat / after_sale| D[直答<br/>不查图]
    I -->|recommend| S[槽位抽取]
    S --> L[实体链接<br/>口语→标准词]
    L --> G[Cypher 生成<br/>参数化]
    G --> CH{校验<br/>主表·RETURN·EXPLAIN}
    CH -->|失败 ≤3 次| G
    CH -->|通过| RUN[执行 + 按 sku 去重]
    RUN -->|有结果| R[规则排序<br/>+ 查证据]
    RUN -->|空结果| FB[向量兜底<br/>标记来源]
    R --> EN[MySQL 校准价格库存<br/>剔下架/缺货]
    FB --> A[生成可解释理由]
    EN --> A
    A --> W[回填缓存]
```

---

## 快速开始

```bash
git clone https://github.com/yaoo-ding/ecom-kg-recommend.git
cd ecom-kg-recommend && pip install -r requirements.txt

cp .env.example .env      # 填：模型 key / base_url、Neo4j 密码、MySQL 与 Redis（可选）、BGE-M3 路径
bash run_all.sh           # ①造数 ②清洗 ③入 MySQL ④批量入图 ⑤建两套索引
```

三条命令验收：

```bash
python demo.py "我是油皮，想找200以内不容易闷痘的防晒"   # 命令行
streamlit run ui/app.py                                  # 演示界面
python offline/evaluate.py --verbose                     # 7 指标评测
```

依赖三件**必需**外部设施：**Neo4j 4.4**（社区版够用，`./bin/neo4j start`）、
**OpenAI 兼容模型接口**（DashScope / vLLM / LM Studio 均可）、
**本地 BGE-M3 目录**（约 2.1 GB，见下方说明）。

**MySQL 与 Redis 是可选的**，但建议起起来——它们决定了这个项目是"demo"还是"能上线"：

```bash
# MySQL：商品主数据（价格/库存/上架的权威源）
mysql -uroot -p -e "CREATE DATABASE IF NOT EXISTS ecom_kg DEFAULT CHARSET utf8mb4;"
# 在 .env 里填 MYSQL_PASSWORD，导入由 run_all.sh 的第 ③ 步自动完成（LOAD DATA，1 万行 0.06 s）

# Redis：查询缓存
docker run -d --name redis-ecom -p 6379:6379 redis:7-alpine
```

**MySQL 是硬依赖**：连不上直接抛错并提示检查服务 / `.env` / 建库，不做静默降级 ——
价格错了比查不出来更糟。**Redis 是软依赖**：连不上自动降级进程内 TTL-LRU，可以在 `CACHE.backend` 里看到。

> 📦 **BGE-M3 权重不上传仓库**：2.1 GB 超出 GitHub 单文件 100 MB 限制，已在 `.gitignore`
> 里排除 `model/`、`*.bin`、`*.pt`、`*.safetensors`。克隆后需自己准备，两种方式任选：
>
> ```bash
> # 方式一：下载到项目内固定位置 model/bge-m3（推荐，克隆完即可直接跑）
> pip install -U huggingface_hub
> huggingface-cli download BAAI/bge-m3 --local-dir model/bge-m3
> ```
>
> ```ini
> # 方式二：复用机器上已有的权重，只改 .env 指向绝对路径，位置不限
> EMBEDDING_MODEL_PATH=/your/path/to/bge-m3
> ```
>
> 就位校验：该目录下应存在 `config.json`、`pytorch_model.bin`、`tokenizer_config.json`。
> 若路径不存在，`offline/build_faiss.py` 会在加载模型那一步直接报错；路径留空时
> sentence-transformers 会尝试从 Hugging Face 拉取 `BAAI/bge-m3` 默认仓库（国内可能很慢）。

> ⚠️ 抽取阶段别用"思考模型"（Qwen3 系列那种把内容写进 `reasoning_content` 的）：
> `content` 为空会导致 JSON 解析失败，且单条要 200 s。用 gemma / qwen3.8 这类非思考模型，
> 单条 15~30 s。这个坑我们踩过，写在[实测记录](#本地实跑记录)里了。

---

## 项目结构

刻意保持扁平，一眼看清「离线建图」和「在线服务」的边界：

```
ecom_kg_recommend
├── config.py                # 全局配置（模型 / Neo4j / MySQL / Redis / 阈值）
├── demo.py                  # 命令行试跑（-v 看槽位/链接/Cypher）
├── run_all.sh               # 离线一键构建（造数→清洗→MySQL→入图→双索引）
├── data/
│   ├── raw/                 # 商品 CSV / parquet / 文案 jsonl
│   ├── extract/             # 三元组产物（与 LLM 抽取同格式）
│   ├── faiss_index/         # entity_*.index / product.index
│   ├── schema.json          # 7 节点 + 8 关系 + 词表白名单
│   └── eval_set.jsonl       # 12 条评测集
├── utils/                   # 能力层（阶段在外、能力在内）
│   ├── storage/             # 存储：sql_store（MySQL）· neo4j_client · faiss_store · data_io
│   ├── llm/                 # 模型：llm（客户端）· llm_extractor（抽取/提示词）· embedding
│   └── cache.py             # Redis + 内存兜底缓存
├── offline/                 # 造数 → 清洗 → 抽取 → 批量入图 → 建索引 → 评测
├── online/                  # LangGraph 十节点 + 排序器 + FastAPI
├── bench/cache_bench.py     # 冷热对比压测
├── ui/app.py                # Streamlit 演示界面
└── docs/                    # 架构图与项目说明
```

---

## 数据模型

**7 类节点**：Product（商品）、Category、Brand、Attribute（质地/成分）、
Effect（功效）、Scene（场景）、Crowd（人群/肤质）。

**8 条关系**：`BELONGS_TO`、`HAS_BRAND`、`HAS_ATTRIBUTE`、`HAS_EFFECT`、
`SUITABLE_FOR`、`USED_IN`、`COMPLEMENT_WITH`、`SUBSTITUTE_OF`。

只有 7 类节点的原因：**节点类型 = 用户能直接说出口的筛选维度**。
价格、库存、评分是商品自身属性，放节点属性而不是建 `Price` 节点——
它们不构成"维度之间的关系"，建出来只会让图变大、查询变慢。
这是"万物皆节点"与"按查询建模"之间最重要的取舍。

`data/schema.json` 是唯一事实源：抽取 prompt、校验白名单、Cypher 生成三处共用它。

---

## 离线链路

### ⓪ 造数与主数据入库

`offline/gen_dataset.py` 按「类目 × 品牌 × 功效 × 人群 × 场景 × 属性」组合生成 1 万条商品
（`--n 10000 --seed 42`，8 类目各有独立价格带与规格写法，3% 缺货 / 3% 下架），
同时产出四份口径一致的文件：商品 CSV（给 MySQL）、parquet（给建图）、文案 jsonl（给 FAISS）、
三元组 jsonl（给建图，格式与 LLM 抽取产物完全一致）。

> 为什么三元组是"直出"而不是再跑一遍 LLM：1 万条 × 每条 15~30 s 需要 40 小时以上。
> 结构化标签本身就知道商品有什么功效、适合谁，直接映射成三元组并过同一套四层校验，
> 下游完全无感。接真实商家数据时换回 `offline/extract_kg.py`，管线不变。

然后 `utils/sql_store.py::import_csv()` 把 CSV 灌进 MySQL（`LOAD DATA LOCAL INFILE`，1 万行 0.06 s）。

### ① 清洗 `offline/data_clean.py`
去重、过滤无效价格/评分、类目品牌走白名单；产出两路：
`product_base.parquet`（结构化，入图用）与 `product_text.jsonl`（长文本，兜底检索用）。
结构化表默认写 parquet（保留 dtype、体积小、读取快）；环境缺 pyarrow 时自动降级为 `product_base.csv`。

> 为什么先清洗再抽取：脏数据喂 LLM 只会抽出脏三元组，后面四层校验全是补救，
> 成本比在源头拦掉高一个数量级。

### ② 抽取 + 四层校验 `offline/extract_kg.py`

每个商品一次 LLM 调用，要求输出严格 JSON（实体 + 关系 + 置信度）。
四层校验**按成本从低到高**排列：

| 层 | 检查 | 拦什么 |
|---|---|---|
| 结构 | JSON 可解析、字段齐全 | 模型跑题、截断 |
| 词汇 | 别名归一 + 白名单命中 | 模型造新词导致词表爆炸 |
| 三角 | `(from_label, rel, to_label)` 在 Schema 登记过 | 模型自创关系类型 |
| 置信 | `confidence ≥ 0.7` | 低置信边污染图谱 |

断点续跑：已处理的 `sku_id` 跳过；单条失败不中断整批；每成功一条立即落盘。

### ③ 入图 `offline/build_graph_bulk.py`
- 按标签分组 `UNWIND` 批量 `MERGE` 节点，按「关系类型 + 两端标签」分组批量 `MATCH ... MERGE` 关系；
- 商品用 `sku_id`、其余用 `name` 作主键，重跑幂等，增量补数据安全；
- 价格/评分/库存用**权威数据回填**，不信 LLM 抽出来的数字；
- 1 万商品实测：10044 节点 / 93059 关系，**3.1 s**。

### ④ 双索引 `offline/build_faiss.py`

| 索引 | 内容 | 用途 |
|---|---|---|
| `entity_{Label}.index` | 每类标准词向量 | 实体链接：口语 → 标准词 |
| `product.index` | 商品长文本向量 | 兜底：图查空时给语义相近结果 |

向量归一化 + 内积检索（等价余弦）；FAISS 只存向量，所以 id → 原文落 `pkl/json`。

---

## 在线链路（十节点）

| # | 节点 | 做什么 | 为什么这么做 |
|---|---|---|---|
| 1 | intent | 判 recommend / qa / after_sale / chitchat | 售后问题不查图，避免无关意图污染图谱 |
| 2 | slot | 抽类目/品牌/功效/人群/场景/属性 + 预算 | 口语 → 结构化；价格再用正则兜底 |
| 3 | link | 每个槽位词在**对应 Label 的** FAISS 里找 top3（阈值 0.85） | “不致痘”对齐到图谱里的“不闷痘” |
| 4 | gen | 用槽位拼**参数化** Cypher | 杜绝注入；模板可控、可测试 |
| 5 | check | 条数 → 主表是 Product → 有 RETURN → `EXPLAIN` | 只编译不执行，安全网 |
| 6 | run | 执行、按 sku 去重、只传语句真正用到的参数 | 多语句有交集；多余参数 Neo4j 会报错 |
| 7 | rank | 0.55 命中 + 0.20 质量 + 0.15 价格 + 0.10 库存；同类 >3 个每个 -0.08 | 可解释、可回归 |
| 8 | answer | 只拿图里的证据写理由 | 理由必须可追溯 |
| 9 | fallback | 商品向量召回，标 `vector_fallback` | 查空也要有结果，且不伪装 |
| 10 | direct | 闲聊/售后直接回答 | 不硬凑推荐 |

**三个关键控制点**

1. `check → gen` 是唯一的环，`MAX_CYPHER_RETRY=3` 硬上限；
2. 每轮入口**显式重置**全部中间字段，防 checkpointer 把上一轮 `ranked` 残留进来；
3. 兜底结果必带 `match_type` / `fallback_used`，前端据此提示。

---

## 排序与可解释

```python
score = 0.55 * 槽位命中率      # 用户的硬条件满足了几条
      + 0.20 * 商品质量分      # 评分
      + 0.15 * 价格贴近度      # 越靠近预算上限越高
      + 0.10 * 库存充足度      # 缺货直接垫底
# 同品类超过 3 个时，每个递减 0.08，避免一屏全是同一类
```

每个分数都能落到一条具体的图证据（`HAS_EFFECT`、`SUITABLE_FOR` 等），
`answer` 节点只允许用这些证据组织语言，不允许模型自由发挥。

---

## 评测

```bash
python offline/evaluate.py            # 汇总
python offline/evaluate.py --verbose  # 逐条打标，定位退化样本
python offline/evaluate.py --limit 5  # 快速抽检
```

七个指标：意图准确率、槽位召回、实体链接覆盖、Cypher 一次通过率、
Top6 命中率、兜底率、平均/P95 延迟。

设计上刻意让**非推荐意图也算分**（意图准确率的分母是 12 而不是 9），
否则"把一切问题都判成推荐"反而能拿高分。

---

## 本地实跑记录

环境：macOS + Neo4j 4.4.41 + MySQL 8.0.46 + Redis 7（Docker）+ 本地 LM Studio（gemma-4-26b）+ bge-m3（device=mps）。

| 步骤 | 结果 |
|---|---|
| 造数 | 1 万条商品，8 类目均衡（每类 1240~1279），93059 条关系，平均 9.3 条/商品 |
| MySQL 导入 | `LOAD DATA LOCAL INFILE` 1 万行 **0.06 s**；`防晒 & ≤200` 查询 600 条 **4 ms** |
| 批量入图 | **10044 节点 / 93059 关系，3.1 s**（节点 0.4 s，关系 2.0 s） |
| 双索引 | 商品索引 1 万条 + 实体索引 4658 条（Product 4614 / 其余 7 类共 44 个标准词） |
| 在线 | 图谱命中 6 款，Cypher 重试 0 次，端到端 13.3 s；命中缓存 **0.4 ms** |
| 评测 | 意图 12/12、槽位 9/9、链接 9/9、一次通过 9/9、Top6 9/9、兜底 0 |

![完整结果](docs/demo-result.png)

**踩过的两个坑（都值得写进自己的排障笔记）**

1. **401 invalid_api_key**：项目根只有 `.env.example` 没 `.env`，
   `config.MODEL_API_KEY` 落到占位值 `sk-xxx`，请求被 DashScope 拒绝。
   `cp .env.example .env` 填真实配置即可。`.env` 必须进 `.gitignore`。
2. **思考模型 content 为空**：Qwen3 系列把输出写进 `reasoning_content`，
   `content` 是空字符串 → JSON 解析必然失败，单条 200 s。
   换非思考模型后单条 15~30 s。

---

## 设计取舍 / FAQ

**Q：为什么不用纯向量 RAG？**
向量擅长"像不像"，不擅长"满不满足条件"。"200 以内 + 油皮 + 不闷痘"是三条硬约束，
向量召回无法保证同时命中，图查询可以。两者在本项目分工明确：链接用向量，筛选用图。

**Q：为什么还要向量？**
两个位置：实体链接（口语 → 标准词）与兜底召回（图查空时）。都不是用来替代图查询的。

**Q：价格为什么不在图里做权威源？**
价格库存是**高频变动的标量**，写进图意味着每次调价都要改图、还得跟业务库对账。
所以分工是：图存关系（品类/功效/人群），MySQL 存事实（价格/库存/上架）。
图里留了一份价格快照，只用于 Cypher 的粗筛；展示前统一由 `enrich_from_store()` 用 MySQL 覆盖，
并剔掉下架/零库存的商品（剔除数量记在 `debug.dropped_offline`）。

**Q：缓存命中率多少算正常？**
取决于流量重复度，不能单看一个数。本项目按"70% 热点 + 30% 长尾"建模：
热点 query 连续重复时 burst 内命中 100%，整体命中 68.6%，命中一次 0.4 ms vs 未命中 9.5 s。
TTL 30 s 是有意压短的——缓存里有价格，宁可贵一点也要保证不卖过时价。

**Q：缓存和 MySQL 数据不一致怎么办？**
靠 TTL 兜底（30 s 内可能看到旧价）。真实交易场景要改成主动失效：调价时发消息清掉对应 key，
或者缓存只存"商品 id 列表"，价格每次实时回查 MySQL——后者是我们推荐的线上做法。

**Q：LLM 抽错怎么办？**
四层校验 + 置信度阈值 + 白名单把错误挡在图外；入图是 `MERGE` 幂等，修正后重跑即可。

**Q：规模上来怎么办？**
百万级要动四个地方：MySQL 分库分表 + 读副本；建图改 `neo4j-admin import` 首建 + 增量批量事务；
FAISS 换 HNSW / IVF-PQ 或上 Milvus；在线多 worker + 缓存 Cluster 分片。
详细扩容路径写在 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#8-规模与扩容)。

**已知不足（诚实版）**

- 商品是**合成数据**（模板生成，标签分布比真实电商干净得多），指标证明"链路正确"，不是"效果上限"；
- 没有用户画像，`user_id` 只用于多轮会话隔离，不是个性化推荐；
- 延迟受本地模型限制（单次 6~12 s），换云端 API 或小模型是正路；
- 缓存一致性靠 TTL，秒杀场景会把旧价卖出去（见上面那条 FAQ）；
- 评测集 12 条偏小，只够发现"链路断了"，不够做 A/B；要严肃评估至少 200 条并分层统计。

---

## 授权

本项目**仅限学习参考，禁止商业使用**。详见 [LICENSE](LICENSE)。

- ✅ 阅读、克隆、个人学习、课程作业、面试作品集、课堂教学引用（注明出处）
- ❌ 公司内部使用、对外产品、SaaS、付费课程、外包交付、二次销售
- 💼 商业授权：开一个标题为 `[Commercial License]` 的 Issue，或在 LICENSE 中查看联系方式

项目内所有商品、品牌、文案均为**虚构示例数据**。

---

## 如果这个项目对你有帮助

点个 ⭐ Star 是对作者最直接的鼓励，也能让更多做「图谱 + RAG」的人看到它。
有问题欢迎开 Issue；有改进欢迎 PR（请先看 LICENSE 的授权范围）。
