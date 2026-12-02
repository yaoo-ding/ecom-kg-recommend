# 电商知识图谱推荐系统

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Neo4j](https://img.shields.io/badge/Neo4j-4.4-008CC1?logo=neo4j&logoColor=white)
![LangGraph](https://img.shields.io/badge/编排-LangGraph-1C3C3C)
![FAISS](https://img.shields.io/badge/检索-FAISS%20%2B%20BGE--M3-0467DF)
![License](https://img.shields.io/badge/License-学习参考·禁止商用-critical)
![CI](https://img.shields.io/badge/ci-passing-brightgreen)

> 用户一句口语：**「我是油皮，想找200以内不容易闷痘的防晒」**
> 系统把它拆成结构化条件，在知识图谱上精确筛选，再给每件商品配上**可追溯的推荐理由**。

不是"向量搜一搜就完事"的 RAG demo。这里做的是**条件必须同时满足**的推荐：
类目、肤质、功效、预算四条硬约束，向量召回保证不了，图查询可以。

![演示界面](docs/demo.png)

---

## 实测指标

用 12 条评测集（9 条推荐意图 + 3 条闲聊/售后）在本地真实跑一遍的结果：

| 指标 | 结果 | 说明 |
|---|---|---|
| 意图识别准确率 | **12/12 = 100%** | 含 3 条非推荐意图，不能都判成 recommend |
| 槽位召回 | **9/9 = 100%** | 类目/人群/功效/预算四类槽位 |
| 实体链接覆盖率 | **9/9 = 100%** | 口语词都找到了图谱标准词 |
| Cypher 一次通过率 | **8/9 = 88.9%** | 1 条首轮语法错误，重试后通过 |
| Top6 命中 | **9/9 = 100%** | 前 6 个结果里有满足全部条件的商品 |
| 向量兜底率 | **1/12 = 8.3%** | 只有 1 条图查空走了兜底 |
| 平均 / P95 延迟 | **6251 ms / 8542 ms** | 本地模型（gemma-4-26b），换云端 API 可降到 1~2 s |

> 单条演示：「油皮 + 200以内 + 不闷痘 + 防晒」→ 图谱精确检索命中 3 款，
> Cypher 重试 0 次，端到端 11.5 s。完整结果见 [docs/demo-result.png](docs/demo-result.png)。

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
3. **重跑离线四步**：`bash run_all.sh`。抽取按 `sku_id` 断点续跑，入图全部 `MERGE`，所以**重跑幂等、增量补数据安全**，不用先清库。

跑完之后：商品长文本 → BGE-M3 向量化进 FAISS，商品属性与卖点 → 抽取成三元组进 Neo4j，两张索引一起就绪，在线查询直接可用。

十节点在线链路只依赖 Schema 与索引，换数据源后无需改动；要新增筛选维度（比如"发货地""适用季节"），加一个槽位 + 一条关系，Cypher 模板会自动带上。

> 规模参考：24 条商品在本地跑完离线四步约 10 分钟（含 LLM 抽取，单条约 15~30 s）；
> 商品量上千时建议抽取并发化 + 缓存、入图改 `UNWIND` 批量写、实体链接换 HNSW。

---

## 架构

**离线：把商品变成图 + 两套向量索引**

```mermaid
flowchart LR
    R[原始商品表] --> C[清洗<br/>去重·白名单]
    C --> T[商品长文本<br/>product_text.jsonl]
    C --> B[结构化表<br/>product_base.parquet]
    T --> E[LLM 抽取<br/>实体+关系]
    E --> V{四层校验<br/>结构·词汇·三角·置信}
    V -->|通过| G[(Neo4j 图谱<br/>7 节点 · 8 关系)]
    B --> G
    G --> F1[实体索引<br/>按 Label 分库]
    T --> F2[商品索引<br/>兜底召回]
```

**在线：十节点，两条出口**

```mermaid
flowchart TD
    Q[用户 query] --> I{意图}
    I -->|chitchat / after_sale| D[直答<br/>不查图]
    I -->|recommend| S[槽位抽取]
    S --> L[实体链接<br/>口语→标准词]
    L --> G[Cypher 生成<br/>参数化]
    G --> K{校验<br/>主表·RETURN·EXPLAIN}
    K -->|失败 ≤3 次| G
    K -->|通过| RUN[执行 + 按 sku 去重]
    RUN -->|有结果| R[规则排序<br/>+ 查证据]
    RUN -->|空结果| FB[向量兜底<br/>标记来源]
    R --> A[生成可解释理由]
    FB --> A
```

---

## 快速开始

```bash
git clone https://github.com/yaoo-ding/ecom-kg-recommend.git
cd ecom-kg-recommend && pip install -r requirements.txt

cp .env.example .env      # 填：模型 key / base_url、Neo4j 密码、BGE-M3 路径
bash run_all.sh           # ①清洗 ②抽取+校验 ③入图 ④建两套索引
```

三条命令验收：

```bash
python demo.py "我是油皮，想找200以内不容易闷痘的防晒"   # 命令行
streamlit run ui/app.py                                  # 演示界面
python offline/evaluate.py --verbose                     # 7 指标评测
```

依赖三件外部设施：**Neo4j 4.4**（社区版够用，`./bin/neo4j start`）、
**OpenAI 兼容模型接口**（DashScope / vLLM / LM Studio 均可）、
**本地 BGE-M3 目录**（约 2.1 GB，见下方说明）。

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
├── config.py                # 全局配置 + Schema 唯一事实源 + 阈值
├── demo.py                  # 命令行试跑（-v 看槽位/链接/Cypher）
├── run_all.sh               # 离线四步一键构建
├── data/
│   ├── raw/                 # 清洗后的商品表与长文本
│   ├── extract/             # 抽取 + 四层校验后产物
│   ├── faiss_index/         # entity_*.index / product.index
│   ├── schema.json          # 7 节点 + 8 关系 + 词表白名单
│   └── eval_set.jsonl       # 12 条评测集
├── utils/                   # 能力层：LLM / 向量 / Neo4j / FAISS / Prompt
├── offline/                 # 清洗 → 抽取 → 入图 → 建索引 → 评测
├── online/                  # LangGraph 十节点 + 排序器 + FastAPI
└── ui/app.py                # Streamlit 演示界面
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

## 离线链路（四步）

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

### ③ 入图 `offline/build_neo4j_graph.py`
- 先建唯一约束（`Product.sku_id`，其余 6 类 `name`，4.4 用 BTREE 语法）；
- **先节点后关系**：关系两端必须已存在；
- 全部 `MERGE`：重跑幂等，增量补数据安全；
- 价格/评分/库存用**权威数据回填**，不信 LLM 抽出来的数字。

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

环境：macOS + Neo4j 4.4.41 + 本地 LM Studio（gemma-4-26b）+ bge-m3（device=mps）。

| 步骤 | 结果 |
|---|---|
| 清洗 | 24 条商品 → 结构化表 + 长文本 |
| 抽取 | 24/24 成功，四层校验 24/24 通过 |
| 入图 | 节点 215 条语句、关系 191 条；库内 Product 24 / Effect 9 / Attribute 8 / Category 8 / Crowd 7 / Scene 7 / Brand 5 |
| 建索引 | 实体 68 个（7 个 Label 各一套）+ 商品 24 条 |
| 在线 | 图谱命中 3 款，Cypher 重试 0 次，端到端 11.5 s |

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

**Q：价格为什么冗余存在商品属性上？**
价格是高频过滤字段，放 `Product` 属性可让 Cypher 一次过滤完。
严格规范化应该拆 `Price` 节点 + 时间维度，本项目按"读多写少"的演示场景取舍。

**Q：LLM 抽错怎么办？**
四层校验 + 置信度阈值 + 白名单把错误挡在图外；入图是 `MERGE` 幂等，修正后重跑即可。

**Q：规模上来怎么办？**
抽取批量化（并发 + 缓存）、入图改 `UNWIND` 批量或 `neo4j-admin import`、
实体链接换 HNSW、Cypher 模板结果缓存。

**已知不足（诚实版）**

- 只有 24 条示例商品，指标是"链路正确性"证据，不是效果上限；
- 排序权重是手调的，没有做 learn-to-rank；
- 单机单进程，没有并发压测与降级策略；
- 评测集 12 条偏小，只够发现"链路断了"，不够做 A/B。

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
