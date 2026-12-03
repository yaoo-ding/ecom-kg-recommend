"""
所有 Prompt 与 LLM 调用的集中地（项目里"模型怎么用"只看这一个文件）。

包含 5 个任务：
1. classify_intent   意图分类（4 类）
2. extract_slots     槽位抽取（类目/功效/人群/场景/属性/预算）
3. 抽取 Prompt       商品文本 -> 三元组（离线批量抽取用）
4. build_cypher_prompt  Text-to-Cypher（模板 + 参数）
5. build_answer_prompt  基于图事实写推荐理由

统一约定：
- Schema、白名单全部来自 config.SCHEMA（读 data/schema.json），不在 prompt 里硬编码；
- 每个 prompt 都要求"只输出 JSON"，并给出字段级约束；
- 解析统一走 utils.llm.parse_json，失败由调用方决定重试还是兜底。
"""
import json
import re

import config
from utils.llm.llm import chat, parse_json

# ======================================================================
# 一、同义词 / 口语归一表（人工领域知识，比调 prompt 更可靠）
# ======================================================================
# 为什么需要它：商家文案和用户口语千变万化，图谱节点必须收敛到标准词。
# 不做归一，"不致痘"和"不闷痘"会在图里变成两个节点，查询只能命中一半，
# 图谱越用越碎 —— 这是图谱项目最常见的隐性质量问题。
ALIAS_MAP = {
    # 功效
    "Effect": {
        "不致痘": "不闷痘", "不长痘": "不闷痘", "不堵塞毛孔": "不闷痘",
        "清爽不油腻": "控油", "去油": "控油",
        "补水": "保湿", "滋润": "保湿",
        "提亮肤色": "美白提亮", "美白": "美白提亮", "去黄": "美白提亮",
        "抗皱": "抗老紧致", "紧致": "抗老紧致",
        "防紫外线": "防晒黑", "防晒": "防晒黑",
        "不刺激": "温和不刺激", "低敏": "温和不刺激",
        "显气色": "显白",
        "不脱妆": "持久不脱妆", "持妆": "持久不脱妆",
    },
    # 人群
    "Crowd": {
        "油性皮肤": "油皮", "大油皮": "油皮", "干性皮肤": "干皮",
        "混合皮": "混油皮", "混油": "混油皮",
        "敏感性皮肤": "敏感肌", "敏肌": "敏感肌",
        "孕妈": "孕妇", "孕期": "孕妇",
        "学生": "学生党", "学生群体": "学生党",
        "熟龄": "熟龄肌", "初老": "熟龄肌",
    },
    # 场景
    "Scene": {
        "上班": "通勤", "日常通勤": "通勤", "室外": "户外", "外出": "户外",
        "送人": "送礼", "礼物": "送礼", "约会妆": "约会",
        "熬夜": "熬夜后", "加班后": "熬夜后",
        "健身": "运动", "锻炼": "运动", "上学": "学生日常", "校园": "学生日常",
    },
    # 属性
    "Attribute": {
        "无酒精": "不含酒精", "0酒精": "不含酒精", "无香": "无香精", "不加香精": "无香精",
        "防水": "防水防汗", "防汗": "防水防汗", "小样": "便携装", "旅行装": "便携装",
        "大瓶": "大容量", "超大容量": "大容量", "湿敷": "可湿敷",
        "轻薄": "清爽质地", "清爽": "清爽质地", "水感": "清爽质地",
        "厚重": "滋润质地",
    },
}


def normalize_entity_name(entity_type: str, name: str) -> str:
    """同义词 -> 标准词。Product/Category/Brand 不做白名单限制。"""
    name = (name or "").strip()
    return ALIAS_MAP.get(entity_type, {}).get(name, name)


# ======================================================================
# 二、意图分类
# ======================================================================
INTENT_PROMPT = """你是电商导购系统的意图分类器，只输出 JSON。

可选意图：
- recommend     找商品/要推荐/带着需求来挑（"有没有适合油皮的防晒""200以内送女朋友的礼物"）
- product_qa    询问某个具体商品（"这个防晒多少钱""SKU00101还有货吗"）
- after_sale    退换货、物流、发票、投诉
- chitchat      打招呼、闲聊、与购物无关

拿不准就选 chitchat（绝不能默认 recommend，否则用户说"你好"系统会去查库）。

## 最近对话
{history}

## 当前问题
{input}

## 输出格式
{{"intent": "recommend", "reason": "一句话依据"}}
"""

INTENTS = {"recommend", "product_qa", "after_sale", "chitchat"}


def classify_intent(query: str, history: list = None) -> tuple:
    """返回 (intent, reason)。任何异常都落到 chitchat，保证链路不会因分类失败而崩。"""
    # 准备数据
    history = history or []
    # 调用模型
    history_text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in history[-6:]) or "（无）"
    try:
        # 调用模型
        data = parse_json(chat(INTENT_PROMPT.format(history=history_text, input=query)))
        # 解析结果
        intent = data.get("intent", "chitchat")
        # 获取理由
        reason = data.get("reason", "")
    except Exception as e:
        intent, reason = "chitchat", f"解析失败: {e}"
    # 返回的是两个值：`(最终意图, 理由)`
    return (intent if intent in INTENTS else "chitchat"), reason


# ======================================================================
# 三、槽位抽取
# ======================================================================
SLOT_PROMPT = """你是电商导购的槽位抽取器，只输出 JSON，不要解释。

槽位定义（没有提到的给空数组 / null，不要猜）：
- category  类目：防晒/面霜/洁面/精华/口红/香水/卸妆/面膜
- brand     品牌名
- effect    功效：不闷痘/控油/保湿/美白提亮/抗老紧致/显白/温和不刺激
- crowd     人群：油皮/干皮/混油皮/敏感肌/孕妇/学生党/熟龄肌
- scene     场景：通勤/户外/约会/送礼/学生日常/熬夜后/运动
- attribute 硬性要求：不含酒精/无香精/防水防汗/便携装/大容量
- exclude   明确不要的
- price_min / price_max  预算（元，数字）
- soft      软偏好（"最好清爽一点"），不参与硬过滤
- keywords  其余关键词（商品名、色号等）

## 最近对话（用于理解"再便宜点的""那油皮的呢"）
{history}

## 当前问题
{input}

## 输出格式
{{"category": ["防晒"], "brand": [], "effect": ["不闷痘"], "crowd": ["油皮"],
  "scene": [], "attribute": [], "exclude": [], "price_min": null, "price_max": 200,
  "soft": ["最好清爽一点"], "keywords": []}}
"""

# 价格正则表达式
RANGE_PATTERN = re.compile(r"(\d+)\s*[-~到至]\s*(\d+)\s*元?")
MAX_PATTERN = re.compile(r"(\d+)\s*元?\s*(以内|以下|之内|内)")
LIMIT_PATTERN = re.compile(r"不超过\s*(\d+)")


def parse_price_by_rule(text: str) -> dict:
    """
    价格正则兜底：模型漏填时用代码再捞一次。

    覆盖三种常见说法:
        "100-300" / "100~300"  -> price_min=100, price_max=300
        "200以内" / "200以下"  -> price_max=200
        "不超过150"            -> price_max=150
    参数: text 用户原话
    返回: {} 或 {"price_min"/"price_max"}
    """
    m = RANGE_PATTERN.search(text)
    if m:
        return {"price_min": int(m.group(1)), "price_max": int(m.group(2))}
    m = MAX_PATTERN.search(text) or LIMIT_PATTERN.search(text)
    if m:
        return {"price_max": int(m.group(1))}
    return {}


def extract_slots(query: str, history: list = None) -> dict:
    """
    槽位抽取：模型解析 + 价格正则兜底，输出字段齐全的槽位字典。

    参数:
        query:   用户原话
        history: 历史对话（用于"那油皮的呢"这类省略句）
    返回:
        {"category": [], "brand": [], "effect": [], "crowd": [], "scene": [],
         "attribute": [], "exclude": [], "keywords": [], "soft": [],
         "price_min": None, "price_max": 200}
        即使模型只返回了部分字段，这里也会补齐，保证下游取值不会 KeyError
    异常:
        不抛：模型调用/JSON 解析失败时返回全空槽位，链路继续走（最多查不到东西）
    """
    history = history or []
    history_text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in history[-6:]) or "（无）"
    try:
        slots = parse_json(chat(SLOT_PROMPT.format(history=history_text, input=query)))
    except Exception:
        slots = {}

    for key in ["category", "brand", "effect", "crowd", "scene", "attribute", "exclude", "keywords", "soft"]:
        slots.setdefault(key, [])
    slots.setdefault("price_min", None)
    slots.setdefault("price_max", None)

    rule = parse_price_by_rule(query)
    if slots.get("price_max") is None and "price_max" in rule:
        slots["price_max"] = rule["price_max"]
    if slots.get("price_min") is None and "price_min" in rule:
        slots["price_min"] = rule["price_min"]
    return slots


# ======================================================================
# 四、离线抽取：商品文本 -> 实体 + 关系
# ======================================================================
EXTRACT_PROMPT = """你是电商商品知识图谱的信息抽取器。从【商品文本】抽取实体和关系，只做搬运，不要编造。

## 允许的实体标签（entity_type 只能从这里选）
{labels}

## 允许的关系（rel_type 只能从这里选，方向必须符合 from->to）
{relations}

## 标准词白名单（Product/Category/Brand 之外，name 必须归一到这里；文本没写的一律不输出）
{vocab}

## 抽取规则
1. Product 固定 1 个：name 用商品标题原文，properties 填 sku_id。
2. Category 取类目名，Brand 取品牌名；其余只抽文本明确写出的功效/人群/场景/属性。
3. 每条关系给 confidence（0~1）：文本明说 ≥0.9，隐含推断 ≈0.7，拿不准就不要输出。
4. 只输出 JSON，不要解释、不要代码块。

## 输出格式
{{
  "sku_id": "SKU00101",
  "entities": [
    {{"entity_type": "Product", "name": "清爽防晒霜SPF50", "properties": {{"sku_id": "SKU00101"}}}},
    {{"entity_type": "Effect", "name": "不闷痘", "properties": {{}}}}
  ],
  "relations": [
    {{"from_entity_name": "清爽防晒霜SPF50", "from_type": "Product", "rel_type": "HAS_EFFECT",
      "to_entity_name": "不闷痘", "to_type": "Effect", "properties": {{"confidence": 0.95}}}}
  ]
}}

## 商品文本
{content}
"""


def build_extract_prompt(content: str) -> str:
    relations = [f"{r['type']}({r['from']}->{r['to']})" for r in config.SCHEMA["relationships"]]
    return EXTRACT_PROMPT.format(
        labels="、".join(config.ENTITY_TYPES),
        relations="、".join(relations),
        vocab=json.dumps(config.WHITE_LIST, ensure_ascii=False, indent=2),
        content=content,
    )


# ======================================================================
# 五、Text-to-Cypher
# ======================================================================
CYPHER_PROMPT = """你是 Neo4j Cypher 生成器。根据需求与已对齐的图谱实体，生成一条只读查询。

## 图谱 Schema（只允许使用这里声明的标签、属性、关系）
{schema}

## 生成规则
1. 只读：只能 MATCH / OPTIONAL MATCH / WHERE / RETURN / ORDER BY / LIMIT，禁止 CREATE/MERGE/DELETE/SET/DROP/CALL。
2. 商品节点变量固定叫 p，且必须是 Product。
3. 必须带在售与库存条件：p.is_on_sale = true AND p.stock > 0。
4. 条件用关系表达，不要用字符串匹配：
   - 类目  EXISTS {{ MATCH (p)-[:BELONGS_TO]->(:Category {{name: $cat_0}}) }}
   - 品牌  (p)-[:HAS_BRAND]->(:Brand {{name: $brand_0}})
   - 功效  (p)-[:HAS_EFFECT]->(:Effect {{name: $effect_0}})
   - 人群  (p)-[:SUITABLE_FOR]->(:Crowd {{name: $crowd_0}})
   - 场景  (p)-[:USED_IN]->(:Scene {{name: $scene_0}})
   - 属性  (p)-[:HAS_ATTRIBUTE]->(:Attribute {{name: $attr_0}})
5. 价格：p.price <= $price_max / p.price >= $price_min。
6. 多个条件之间 AND，表示"必须同时满足"。
7. RETURN 固定五列，别名不要改：p.sku_id AS sku_id, p.name AS name, p.price AS price, p.score AS score, p.stock AS stock。
8. 结尾 LIMIT 30。
9. 参数全部放 params，模板里只写 $参数名，不要把中文实体名直接写进语句。

## 已对齐的实体
{entities}

## 价格与排除条件
{constraints}

## 上一次校验错误（如无则忽略）
{last_error}

## 输出格式
{{"cypher": "MATCH (p:Product) WHERE p.is_on_sale = true AND p.stock > 0 AND p.price <= $price_max AND EXISTS {{ MATCH (p)-[:HAS_EFFECT]->(:Effect {{name: $effect_0}}) }} RETURN p.sku_id AS sku_id, p.name AS name, p.price AS price, p.score AS score, p.stock AS stock LIMIT 30",
 "params": {{"price_max": 200, "effect_0": "不闷痘"}},
 "reasoning": "一句话说明查询思路"}}
"""

# 槽位键 -> 参数前缀（与上面的 $cat_0 / $effect_0 对应）
SLOT_PREFIX = {
    "category": "cat", "brand": "brand", "effect": "effect",
    "crowd": "crowd", "scene": "scene", "attribute": "attr",
}

FORBIDDEN_KEYWORDS = ["CREATE", "MERGE", "DELETE", "SET ", "DROP", "REMOVE", "LOAD CSV", "CALL"]


def is_read_only(cypher: str) -> bool:
    """
    代码层硬校验：只读 + 结构完整。

    两条规则:
    1. 出现 CREATE/MERGE/DELETE/SET/DROP/REMOVE/LOAD CSV/CALL -> 判非法（防模型写出写操作）；
    2. 必须同时有 MATCH 和 RETURN（否则这条语句没有意义，也查不出商品）。
    为什么在代码层做而不是只靠 prompt：prompt 是"建议"，代码是"闸门"，模型不听话时得有人拦。
    """
    upper = (cypher or "").upper()
    if any(k in upper for k in FORBIDDEN_KEYWORDS):
        return False
    return "MATCH" in upper and "RETURN" in upper


def build_entity_params(matched: dict) -> tuple:
    """
    把实体链接结果转成 Cypher 参数字典 + 给模型看的可读清单。

    参数:
        matched: {"effect": [{"query": "不致痘", "name": "不闷痘", "score": 0.93}]}
    返回:
        ({"effect_0": "不闷痘", ...}, "- effect: 不致痘 -> 不闷痘（参数 $effect_0，相似度 0.93）")
    参数名规则（前缀 + 序号，与 CYPHER_PROMPT 里一致）:
        category->cat   brand->brand   effect->effect
        crowd->crowd    scene->scene   attribute->attr
    """
    params, lines = {}, []
    for slot, items in matched.items():
        prefix = SLOT_PREFIX.get(slot)
        if not prefix:
            continue
        for i, item in enumerate(items):
            pname = f"{prefix}_{i}"
            params[pname] = item["name"]
            lines.append(f"- {slot}: {item['query']} -> {item['name']}（参数 ${pname}，相似度 {item['score']}）")
    return params, "\n".join(lines) or "（无）"


def build_constraints_text(slots: dict) -> str:
    """
    把"价格区间 / 排除项"渲染成给模型的中文约束说明（模型据此写 WHERE）。

    参数: slots 槽位字典
    返回: 多行文本；没有约束时返回"（无价格与排除条件）"
    """
    parts = []
    if slots.get("price_max") is not None:
        parts.append(f"- 价格上限：$price_max = {slots['price_max']}（p.price <= $price_max）")
    if slots.get("price_min") is not None:
        parts.append(f"- 价格下限：$price_min = {slots['price_min']}（p.price >= $price_min）")
    for v in slots.get("exclude", []):
        parts.append(f"- 需要排除：{v}（用 NOT EXISTS 排除）")
    return "\n".join(parts) or "（无价格与排除条件）"


def build_cypher_prompt(matched: dict, slots: dict, last_error: str = "") -> str:
    _, entity_lines = build_entity_params(matched)
    return CYPHER_PROMPT.format(
        schema=config.SCHEMA_TEXT,
        entities=entity_lines,
        constraints=build_constraints_text(slots),
        last_error=last_error or "（无）",
    )


def generate_cypher(matched: dict, slots: dict, last_error: str = "") -> tuple:
    """
    调模型生成 Cypher，并做第一道硬检查（只读 + 结构完整）。

    参数:
        matched:    实体链接结果（用于生成 $xxx_0 参数）
        slots:      槽位（价格上下限、排除项）
        last_error: 上一轮校验错误；非空时提示模型"上次错在这里"
    返回:
        (cypher_list, params, reasoning)
        cypher_list: 通过 is_read_only 的语句列表（模型可能给字符串或数组）
        params:      参数字典，含实体参数与模型自带的 price/exclude 参数
    异常:
        模型调用/解析失败直接抛出，由 n_gen 节点捕获
    """
    base_params, _ = build_entity_params(matched)
    data = parse_json(chat(build_cypher_prompt(matched, slots, last_error)))

    raw = data.get("cypher", [])
    cyphers = [raw] if isinstance(raw, str) else list(raw)
    cyphers = [c for c in cyphers if is_read_only(c)]
    params = {**base_params, **(data.get("params") or {})}
    return cyphers, params, data.get("reasoning", "")


# ======================================================================
# 六、推荐理由生成
# ======================================================================
ANSWER_PROMPT = """你是电商导购。根据【检索到的商品事实】组织推荐，只输出 JSON。

硬性要求：
1. 只能使用下面给出的事实，禁止编造功效、成分、销量、优惠；
2. 每件商品 1~2 句理由，必须落到具体事实（命中哪个需求、评分、价格优势）；
3. 若有未命中的条件，在 summary 里如实说明"部分条件暂无完全匹配"；
4. 口语化，不要罗列字段名，不要说"根据数据"。

## 用户原始问题
{input}

## 图谱未覆盖的概念（如有）
{unmatched}

## 候选商品事实（按优先级排序）
{facts}

## 输出格式
{{"summary": "总体推荐说明，2~3 句",
  "items": [{{"sku_id": "SKU00101", "reason": "推荐理由"}}]}}
"""


def build_facts(ranked: list) -> str:
    """把排序结果压成模型能读的事实清单（含命中/未命中，便于它写可解释理由）。"""
    lines = []
    for i, p in enumerate(ranked, 1):
        ev = p.get("evidence", {}) or {}
        detail = p.get("match_detail", {}) or {}
        lines.append(
            f"{i}. {p['name']}（{p['sku_id']}）¥{p['price']}，评分 {p['score']}，库存 {p['stock']}；"
            f"功效 {ev.get('effects', [])}，人群 {ev.get('crowds', [])}，场景 {ev.get('scenes', [])}，"
            f"属性 {ev.get('attributes', [])}；命中 {detail.get('hits', [])}，未命中 {detail.get('misses', [])}"
        )
    return "\n".join(lines)


def generate_answer(input_text: str, ranked: list, unmatched: dict) -> dict:
    """返回 {"summary": str, "items": [{"sku_id","reason"}]}，失败时由调用方走模板兜底。"""
    return parse_json(chat(ANSWER_PROMPT.format(
        input=input_text,
        unmatched=unmatched or "（无）",
        facts=build_facts(ranked),
    )))
