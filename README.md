# 电商知识图谱推荐系统（ecom_kg_recommend）

用「知识图谱 + 规则排序 + 向量兜底」做电商商品推荐：用户一句口语化需求，
先解析成结构化条件，再在图上精确筛出商品，最后给每个商品配上"为什么推荐它"的理由。

> 结构上刻意保持扁平（config.py + utils/ + offline/ + online/ + demo.py），
> 面试时能一眼看清"离线建图"和"在线服务"的边界。

![演示界面](docs/demo.png)

**实测**：输入「我是油皮，想找200以内不容易闷痘的防晒」→ 图谱精确检索命中 3 款，
全部 ≤200 元，Cypher 一次通过（重试 0 次）。完整结果与链路元信息见
[docs/demo-result.png](docs/demo-result.png)。


## 一、目录结构

```
ecom_kg_recommend
├── config.py                  # 全局配置：路径、Neo4j、阈值、Schema 唯一事实源、MERGE_KEY、SLOT_TO_LABEL
├── .env.example               # 环境变量模板（复制成 .env）
├── requirements.txt
├── run_all.sh                 # 离线四步一键构建
├── demo.py                    # 本地命令行试跑（支持 -v 看槽位/Cypher）
├── data
│   ├── raw                    # product_base.csv / product_text.jsonl（清洗后产物）
│   ├── extract                # extract_result.jsonl（抽取+校验后产物）
│   ├── faiss_index            # entity_*.index / product.index / id2product.pkl
│   ├── schema.json            # 7 类节点 + 8 条关系 + 词表白名单
│   └── eval_set.jsonl         # 12 条评测集（含 3 条非推荐意图）
├── utils                      # 全链路复用的能力层
│   ├── llm.py                 # ChatOpenAI 单例 + chat() + parse_json()
│   ├── embedding.py           # BGE-M3 懒加载、归一化向量
│   ├── data_io.py             # parquet 优先、失败回落 CSV
│   ├── neo4j_client.py        # 4.4 驱动封装：约束/写入/MERGE/EXPLAIN/count
│   ├── faiss_store.py         # 两套索引：EntityLinker（实体链接）+ ProductDocIndex（兜底）
│   └── llm_extractor.py       # 抽取/槽位/Cypher/回答 的 6 套 Prompt 与解析
├── offline                    # 离线：可以重跑、可以按天调度
│   ├── data_clean.py          # 原始 -> 干净商品表 + 检索用长文本
│   ├── extract_kg.py          # LLM 批量抽取 + 四层校验（断点续跑）
│   ├── build_neo4j_graph.py   # 先节点后关系，MERGE 幂等入图
│   ├── build_faiss.py         # 实体索引 + 商品全文索引
│   └── evaluate.py            # 离线评测：7 个指标 + P95 延迟，可 --verbose 看明细
├── online                     # 在线：单次请求内的全部逻辑
│   ├── query_pipeline.py      # LangGraph 十节点主链路 + 统一入口类
│   ├── ranker.py              # 规则打分排序 + 可解释证据
│   └── service.py             # FastAPI（普通接口 + SSE 流式）
└── ui
    └── app.py                 # Streamlit 演示界面（主区结果 + 折叠区底层过程）
```

---

## 二、Schema（唯一事实源：`data/schema.json` + `config.py`）

**7 类节点**

| 节点 | 含义 | 关键属性 | 去重键 |
|---|---|---|---|
| Product | 商品 | sku_id, name, price, score, stock | sku_id |
| Category | 类目 | name | name |
| Brand | 品牌 | name | name |
| Attribute | 属性/质地/成分特征 | name | name |
| Effect | 功效 | name | name |
| Scene | 使用场景 | name | name |
| Crowd | 适用人群/肤质 | name | name |

**8 条关系**：`BELONGS_TO`（属于类目）、`HAS_BRAND`、`HAS_ATTRIBUTE`、`HAS_EFFECT`、
`SUITABLE_FOR`（适用人群）、`USED_IN`（使用场景）、`COMPLEMENT_WITH`（可搭配）、`SUBSTITUTE_OF`（可替代）。

**为什么只有 7 类节点**：节点类型是"能被用户直接说出口的筛选维度"。
SKU、价格、库存是商品自身属性，放节点属性而不是建 Price 节点——它们不构成筛选维度之间的关系，
建出来只会让图变大、查询变慢。这是和"万物皆节点"的建模方式最重要的取舍。

---

## 三、离线链路（四步）

### ① `offline/data_clean.py` — 数据清洗
- 去重（sku_id 唯一）、过滤无效价格/评分、类目品牌走白名单；
- 生成两路产物：`product_base.csv`（结构化，入图用）、`product_text.jsonl`（标题+卖点长文本，向量兜底用）；
- **为什么先清洗再抽取**：脏数据喂给 LLM 会抽出脏三元组，后面四层校验只是在补救，
  成本比在源头拦掉高一个数量级。

### ② `offline/extract_kg.py` — 抽取 + 四层校验
对每个商品调一次 LLM，要求输出严格 JSON（实体 + 关系 + 置信度）：

```json
{
  "entities": [{"name": "油皮", "label": "Crowd"}, {"name": "不闷痘", "label": "Effect"}],
  "relations": [{"from": "SKU00101", "from_label": "Product",
                 "rel": "SUITABLE_FOR", "to": "油皮", "to_label": "Crowd", "confidence": 0.92}]
}
```

四层校验（顺序有讲究，便宜的在前）：
1. **结构层**：JSON 能否解析、字段是否齐全 → 不合格直接丢；
2. **词汇层**：实体名归一化（"不致痘"→"不闷痘"）+ 必须命中白名单 → 防止 LLM 造新词，图谱词表爆炸；
3. **三角层**：`(from_label, rel, to_label)` 必须在 Schema 里登记过 → 防止模型编关系类型；
4. **置信层**：`confidence < 0.7` 丢弃 → 这是"宁缺毋滥"，图谱里一条错误边会让推荐直接跑偏。

> 断点续跑：已处理的 sku_id 记在 jsonl 里，重跑跳过；单条失败不中断整批。

### ③ `offline/build_neo4j_graph.py` — 入图
- 先建约束：`Product.sku_id` 唯一，其余 6 类 `name` 唯一（4.4 用 BTREE，不能用 5.x 的语法）；
- **先节点后关系**：关系两端节点必须先存在，否则要么报错、要么产生重复节点；
- 全部 `MERGE`（幂等）：重跑不会产生重复节点，增量补数据也安全；
- Product 的价格/评分/库存用**权威数据回填**，不信 LLM 抽出来的数值。

### ④ `offline/build_faiss.py` — 两套向量索引
| 索引 | 内容 | 用途 | 命中后做什么 |
|---|---|---|---|
| `entity_*.index` | 每个 Label 的标准词向量 + 别名 | 实体链接（口语→标准词） | 补全 Cypher 参数 |
| `product.index` | 商品长文本向量 | 兜底召回 | 图查不到时给"语义相近"结果 |

存 `IndexFlatIP` + 向量归一化（内积=余弦），并把 id→原文/元数据落到 pkl / json，
因为 FAISS 只存向量不存内容。

---

## 四、在线链路（十节点）

| # | 节点 | 做什么 | 为什么 |
|---|---|---|---|
| 1 | intent | 判定 recommend / product_qa / after_sale / chitchat | 售后问题不查图，直接答，避免图谱被无关意图污染 |
| 2 | slot | 抽 category/brand/effect/crowd/scene/attribute + price_max | 把口语变结构化；价格用正则兜底，模型漏了也能救 |
| 3 | link | 每个槽位词去 FAISS 找最近标准词（top3、阈值 0.85） | 用户说"不致痘"，图谱里叫"不闷痘"，不链接就查不到 |
| 4 | gen | 按槽位拼参数化 Cypher（不用模型裸写） | 参数化杜绝注入；槽位→语句模板，可测试、可控 |
| 5 | check | 条数 → 语义（Product 主表 + RETURN）→ 语法（EXPLAIN） | EXPLAIN 只编译不执行，安全网 |
| 6 | run | 执行、按 sku 去重合并、只传语句真正用到的参数 | 多条语句可能有交集；多余参数会让 Neo4j 报错 |
| 7 | rank | 0.55 命中率 + 0.20 质量 + 0.15 价格 + 0.10 库存，同类别 >3 个 -0.08 | 可解释、可回归、可控，比让模型排序稳 |
| 8 | answer | 只拿图里的证据生成理由 | 理由必须可追溯，不能是模型脑补 |
| 9 | fallback | 商品向量召回，标 `vector_fallback` | Cypher 失败/空结果时必须还有结果，且不伪装成精确匹配 |
| 10 | direct | 闲聊/售后直接回答 | 保住体验，不硬凑推荐 |

**关键控制点**
- `check → gen` 是唯一的环，`MAX_CYPHER_RETRY=3` 硬上限（中医参考项目这里没有上限，是真死循环风险）；
- 每轮入口显式重置全部中间字段，防 checkpointer 把上一轮 `ranked` 残留进来；
- 兜底结果必须带 `match_type`，前端据此提示"条件未完全满足"。

---

## 五、怎么跑

```bash
cd ecom_kg_recommend
conda activate AI_agent

pip install -r requirements.txt          # 首次
cp .env.example .env                     # 填模型 key、Neo4j 密码、BGE-M3 路径

# Neo4j 4.4 起停（tar 包安装）
# ./bin/neo4j start | stop | status | restart ；前台调试用 ./bin/neo4j console

bash run_all.sh                          # ①清洗 ②抽取校验 ③入图 ④建索引

python demo.py "我是油皮，想找200以内不容易闷痘的防晒"
python demo.py -v "敏感肌能用的温和洁面"   # 看槽位/链接/Cypher

python -m uvicorn online.service:app --host 127.0.0.1 --port 8010
# POST /api/recommend          （一次性）
# POST /api/recommend/stream   （SSE 逐节点进度）

streamlit run ui/app.py                  # 演示界面（面试现场用这个）
python offline/evaluate.py --verbose     # 离线评测，7 个指标 + 每条明细
```

单跑某一步也支持：`python offline/data_clean.py`、`python offline/extract_kg.py --validate-only`
（后者只跑校验，不调模型，适合改完清洗规则后回归）。

---

## 六、面试常被追问的点（本项目的答案）

1. **为什么不用纯向量 RAG？** 向量擅长"像不像"，不擅长"满不满足条件"。
   "200 以内 + 油皮 + 不闷痘"是三个硬约束，向量召回无法保证同时命中，图查询可以。
2. **为什么还要向量？** 两个位置：实体链接（口语→标准词）和兜底召回（图查空时）。分工明确。
3. **图里为什么冗余存价格？** 价格是高频过滤字段，放 Product 属性可让 Cypher 一次过滤完；
   严格规范化应该拆成 Price 节点+时间维度，但演示项目按"读多写少"取舍。
4. **LLM 抽错了怎么办？** 四层校验 + 置信度阈值 + 白名单，把错误挡在图外；入图是 MERGE 幂等，修正后可重跑。
5. **怎么评测？** `offline/evaluate.py` 已实现：意图准确率、槽位召回、实体链接覆盖、
   Cypher 一次通过率、Top6 命中、兜底率、平均/P95 延迟；`--verbose` 逐条打标，退化能定位到环节。
6. **规模上来怎么办？** 抽取批量化（并发 + 缓存）、入图用 `neo4j-admin import` 或 `UNWIND` 批量、
   实体链接换成 HNSW（faiss IVF/HNSW）、Cypher 模板缓存。

---

## 七、和参考项目 `12_k_graph_2`（中医图谱）的对应关系

面试可以说"我是在一个中医知识图谱项目上做的迁移改造"，改造点都是可讲的：

| 中医项目 | 本项目 | 为什么这么改 |
|---|---|---|
| `__002__extract_information`（无校验） | `offline/extract_kg.py` + 四层校验 | 中医语料是权威教材，电商文案是商家自述，脏得多，必须加闸 |
| `__003__create_neo4j_database`（CREATE 为主） | `offline/build_neo4j_graph.py`（全 MERGE + 唯一约束） | 商品每天上下架，要能增量重跑不炸图 |
| 实体匹配 `sim = 1 - dist/2`、阈值 0.85 | `utils/faiss_store.py` 同算法，但**按 Label 分索引** | 中医"症状/证型"不易混，电商"油皮/清爽"跨类型极易串味 |
| `_09_generate_cypher → _10_check_cypher` 回环**无上限** | `check → gen` 回环 + `MAX_CYPHER_RETRY=3` | 原项目存在真实死循环风险，线上必须硬上限 |
| 只有图查询，无兜底 | `product.index` 向量兜底 + `match_type` 标记 | 电商长尾 query 极多，图查空不能直接回"没找到" |
| 无排序、无理由 | `ranker.py` 规则排序 + `answer` 节点生成可解释理由 | 推荐场景必须"为什么推它" |
| 无评测 | `offline/evaluate.py` + 12 条评测集，7 指标 | 面试最容易被问"你怎么证明它变好了" |

---

## 八、本地实跑记录（2026-12-02，macOS + 本地 LM Studio）

这一节是"我真的跑通了"的证据，也记录了踩到的坑，面试讲排障可以直接用。

**环境**
- Python：`/opt/anaconda3/envs/neo4j_env`（faiss / sentence-transformers / neo4j / streamlit 均已安装）
- Neo4j：4.4.41 社区版，`bolt://localhost:7687`，库内 24 商品 + 54 辅助实体
- 模型：本地 LM Studio `http://127.0.0.1:1234/v1`，模型 `gemma-4-26b-a4b-it-qat-mlx`
- Embedding：本地 `bge-m3`（device=mps）

**离线四步产物**
| 步骤 | 结果 |
|---|---|
| `data_clean.py` | 24 条商品 → `product_base.csv` + `product_text.jsonl` |
| `extract_kg.py` | 24/24 抽取成功，四层校验 24/24 通过 → `extract_result_cleaned.jsonl` |
| `build_neo4j_graph.py` | 节点 215 条语句、关系 191 条；库内 Product 24 / Effect 9 / Attribute 8 / Category 8 / Crowd 7 / Scene 7 / Brand 5 |
| `build_faiss.py` | 实体索引 68 个（7 个 Label 各一个）+ 商品索引 24 条 |

**在线单条实测**

![完整结果](docs/demo-result.png)

```
python demo.py "我是油皮，想找200以内不容易闷痘的防晒"
→ 意图 recommend，来源 graph_kg
→ SKU00106 ¥59（匹配分 0.9158）/ SKU00102 ¥99（0.9058）/ SKU00101 ¥149（0.8802）
```

**踩过的两个坑（都可直接讲）**

1. **401 invalid_api_key**：项目根只有 `.env.example` 没有 `.env`，`config.MODEL_API_KEY`
   落到默认占位值 `sk-xxx`，请求打到 DashScope 就被拒。`cp .env.example .env` 并填真实配置即可。
   注意 `.env` 应写进 `.gitignore`，提交的是 `.env.example`。
2. **本地 Qwen3 思考模型返回 content 为空**：`qwen/qwen3.6-35b-a3b` 把内容全写进
   `reasoning_content`，`content` 是空字符串，`parse_json` 必然失败，单条耗时 200s。
   换成非思考模型（gemma-4 / qwen3.8）后单条 15~30s，JSON 结构直接可用。
   **结论：抽取这类结构化任务不要用思考模型，延迟和格式都不划算。**
