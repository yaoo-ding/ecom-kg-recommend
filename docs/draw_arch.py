# -*- coding: utf-8 -*-
"""生成项目架构图 SVG（可直接用 Chrome 截图成 PNG）。"""

W, H = 1920, 1170

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def box(x, y, w, h, fill, stroke, lines, fs=16, lh=22, bold=0, rx=6, color="#20180f"):
    cy = y + h / 2
    n = len(lines)
    out = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>']
    start = cy - (n - 1) * lh / 2 + fs * 0.36
    for i, ln in enumerate(lines):
        weight = "bold" if i < bold else "normal"
        out.append(f'<text x="{x + w/2}" y="{start + i*lh}" text-anchor="middle" font-size="{fs}" font-weight="{weight}" fill="{color}">{esc(ln)}</text>')
    return "\n".join(out)

def title(x, y, text, fs=19, color="#333333", anchor="start"):
    return f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-size="{fs}" font-weight="bold" fill="{color}">{esc(text)}</text>'

def note(x, y, text, fs=13, color="#5f6b7a", anchor="start"):
    return f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-size="{fs}" fill="{color}">{esc(text)}</text>'

def arrow(x1, y1, x2, y2):
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#4a5568" stroke-width="2" marker-end="url(#a)"/>'

def poly(pts, color="#4a5568", dash=False, label=None, lx=0, ly=0, fs=11, anchor="start"):
    style = ' stroke-dasharray="7,5"' if dash else ""
    d = " ".join(f"{p[0]},{p[1]}" for p in pts)
    s = f'<polyline points="{d}" fill="none" stroke="{color}" stroke-width="2"{style} marker-end="url(#a)"/>'
    if label:
        s += f'<text x="{lx}" y="{ly}" font-size="{fs}" fill="{color}" text-anchor="{anchor}">{esc(label)}</text>'
    return s

def diamond(cx, cy, w, h, lines, fs=13, lh=18):
    pts = f"{cx},{cy-h/2} {cx+w/2},{cy} {cx},{cy+h/2} {cx-w/2},{cy}"
    out = [f'<polygon points="{pts}" fill="#ffffff" stroke="#b45309" stroke-width="2"/>']
    n = len(lines)
    start = cy - (n - 1) * lh / 2 + fs * 0.36
    for i, ln in enumerate(lines):
        out.append(f'<text x="{cx}" y="{start+i*lh}" text-anchor="middle" font-size="{fs}" fill="#20180f">{esc(ln)}</text>')
    return "\n".join(out)

def ellipse(cx, cy, rx, ry, fill, stroke, text, fs=16):
    return (f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
            f'<text x="{cx}" y="{cy+fs*0.36}" text-anchor="middle" font-size="{fs}" font-weight="bold" fill="#20180f">{esc(text)}</text>')

svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">']
svg.append('''<defs>
<marker id="a" markerWidth="9" markerHeight="9" refX="8" refY="4.5" orient="auto">
<path d="M0,0 L9,4.5 L0,9 z" fill="#4a5568"/>
</marker>
<style>text{font-family:"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;}</style>
</defs>''')
svg.append(f'<rect width="{W}" height="{H}" fill="#f7f9fb"/>')

# ---------- 标题条 ----------
svg.append('<rect x="30" y="24" width="1860" height="66" rx="4" fill="#7b6ab3"/>')
svg.append(f'<text x="{W/2}" y="68" text-anchor="middle" font-size="34" font-weight="bold" fill="#ffffff">电商知识图谱 · 可解释口语推荐系统 架构图</text>')
svg.append(note(48, 112, "用户一句话（油皮 / 200 以内 / 不闷痘 / 防晒）→ 知识图谱多条件过滤 → MySQL 校准价格库存 → 可解释商品推荐", fs=15))

# ================= 区块 A：数据准备 =================
AX, AY, AW, AH = 30, 140, 220, 990
svg.append(f'<rect x="{AX}" y="{AY}" width="{AW}" height="{AH}" rx="8" fill="#d9ead3" stroke="#93c47d" stroke-width="2"/>')
svg.append(title(AX + AW/2, AY + 34, "① 数据准备与清洗", anchor="middle"))
svg.append(box(AX + 16, AY + 60, AW - 32, 76, "#ffffff", "#93c47d", ["1 万条种子商品", "gen_dataset.py 合成数据"], fs=13.5, lh=20))
svg.append(arrow(AX + AW/2, AY + 136, AX + AW/2, AY + 174))
svg.append(box(AX + 16, AY + 174, AW - 32, 76, "#ffffff", "#93c47d", ["clean_df()", "去重 · 过滤 · 白名单"], fs=14, lh=20))
svg.append(arrow(AX + AW/2, AY + 250, AX + AW/2, AY + 288))
svg.append(box(AX + 16, AY + 288, AW - 32, 106, "#ffffff", "#93c47d", ["product_base.（csv/parquet）", "product_text.jsonl", "extract_result_cleaned.jsonl"], fs=12, lh=20))
svg.append(note(AX + AW/2, AY + 424, "三方共用同一份口径", fs=12.5, anchor="middle"))
svg.append(box(AX + 16, AY + 446, AW - 32, 100, "#fff2cc", "#d6b656", ["data/schema.json", "7 节点 · 8 关系", "vocab 44 个标准词"], fs=13, lh=21))
svg.append(note(AX + AW/2, AY + 576, "唯一事实源", fs=12.5, anchor="middle"))
svg.append(note(AX + AW/2, AY + 596, "改一处全线生效", fs=12.5, anchor="middle"))

# MySQL 主数据库（价格/库存/上架的权威源）
svg.append(arrow(AX + AW/2, AY + 546, AX + AW/2, AY + 620))
my_top, my_h = AY + 620, 150
svg.append(f'<rect x="{AX+16}" y="{my_top+15}" width="{AW-32}" height="{my_h-30}" fill="#0b6b3a"/>')
svg.append(f'<ellipse cx="{AX+AW/2}" cy="{my_top+15}" rx="{(AW-32)/2}" ry="15" fill="#1f9d5c" stroke="#0b6b3a" stroke-width="2"/>')
svg.append(f'<ellipse cx="{AX+AW/2}" cy="{my_top+my_h-15}" rx="{(AW-32)/2}" ry="15" fill="#0b6b3a" stroke="#0b6b3a" stroke-width="2"/>')
svg.append(f'<text x="{AX+AW/2}" y="{my_top+58}" text-anchor="middle" font-size="14.5" font-weight="bold" fill="#ffffff">MySQL 8.0</text>')
svg.append(f'<text x="{AX+AW/2}" y="{my_top+82}" text-anchor="middle" font-size="12.5" fill="#ffffff">product 表 1 万行</text>')
svg.append(f'<text x="{AX+AW/2}" y="{my_top+104}" text-anchor="middle" font-size="11.5" fill="#ffffff">LOAD DATA 批量导入</text>')
svg.append(note(AX + AW/2, my_top + 172, "价格 / 库存 / 上架状态", fs=12.5, anchor="middle"))
svg.append(note(AX + AW/2, my_top + 190, "以它为准，图里只是快照", fs=12.5, anchor="middle"))
svg.append(note(AX + 16, AY + AH - 20, "offline/data_clean.py", fs=12.5))

# ================= 区块 B：抽取与建图 =================
BX, BY, BW, BH = 276, 140, 470, 990
svg.append(f'<rect x="{BX}" y="{BY}" width="{BW}" height="{BH}" rx="8" fill="#cfe2f3" stroke="#6fa8dc" stroke-width="2"/>')
svg.append(title(BX + BW/2, BY + 34, "② LLM 抽取 · 四层校验 · 建图 · 建索引", anchor="middle"))
cx = BX + BW/2

svg.append(box(BX + 45, BY + 58, BW - 90, 66, "#ffffff", "#6fa8dc", ["build_extract_prompt()", "Schema + 词表 + 方向约束"], fs=13.5, lh=21))
svg.append(arrow(cx, BY + 124, cx, BY + 158))
svg.append(box(BX + 45, BY + 158, BW - 90, 66, "#ffffff", "#6fa8dc", ["gemma-4-26b（LM Studio）", "→ entities / relations JSON"], fs=13.5, lh=21))
svg.append(arrow(cx, BY + 224, cx, BY + 258))
svg.append(box(BX + 26, BY + 258, BW - 52, 96, "#ffffff", "#6fa8dc", ["四层校验（代码闸门）", "结构 → 标签词表 → 方向 → 置信"], fs=14, lh=22))
svg.append(note(cx, BY + 376, "不合格三元组在入图前丢弃", fs=12.5, anchor="middle"))
svg.append(arrow(cx, BY + 354, cx, BY + 392))
svg.append(box(BX + 45, BY + 392, BW - 90, 66, "#ffffff", "#6fa8dc", ["build_neo4j_graph.py", "MERGE 幂等 · sku_id 作主键"], fs=13.5, lh=21))
svg.append(arrow(cx, BY + 458, cx, BY + 496))

# Neo4j 圆柱
cyl_top, cyl_h = BY + 496, 138
cyw = BW - 90
svg.append(f'<rect x="{BX+45}" y="{cyl_top+15}" width="{cyw}" height="{cyl_h-30}" fill="#3c78d8"/>')
svg.append(f'<ellipse cx="{cx}" cy="{cyl_top+15}" rx="{cyw/2}" ry="17" fill="#6d9ee8" stroke="#3c78d8" stroke-width="2"/>')
svg.append(f'<ellipse cx="{cx}" cy="{cyl_top+cyl_h-15}" rx="{cyw/2}" ry="17" fill="#3c78d8" stroke="#3c78d8" stroke-width="2"/>')
svg.append(f'<text x="{cx}" y="{cyl_top+62}" text-anchor="middle" font-size="15" font-weight="bold" fill="#ffffff">Neo4j 4.4.41</text>')
svg.append(f'<text x="{cx}" y="{cyl_top+88}" text-anchor="middle" font-size="13.5" fill="#ffffff">10044 节点 · 93059 关系</text>')
svg.append(f'<text x="{cx}" y="{cyl_top+112}" text-anchor="middle" font-size="13" fill="#ffffff">1 万商品 · 8 类目 · 建图 3.1s</text>')

svg.append(arrow(cx, cyl_top + cyl_h, cx, BY + 672))
svg.append(box(BX + 26, BY + 672, BW - 52, 106, "#ffffff", "#6fa8dc",
               ["build_faiss.py（BGE-M3 · 1024 维 + FAISS）", "实体索引 4658 条 · 7 类标签分开建", "product.index · 1 万条商品文案"], fs=12.5, lh=22))
svg.append(note(cx, BY + 806, "实体索引供「实体链接」", fs=12.5, anchor="middle"))
svg.append(note(cx, BY + 824, "商品索引供「向量兜底」", fs=12.5, anchor="middle"))
svg.append(note(BX + 16, BY + BH - 20, "offline/extract_kg.py · build_neo4j_graph.py · build_faiss.py", fs=12))

# 箭头 A→B
svg.append(arrow(AX + AW, AY + 470, BX, AY + 470))

# ================= 区块 C：LangGraph 十节点 =================
CX0, CY0, CW, CH = 772, 140, 600, 990
svg.append(f'<rect x="{CX0}" y="{CY0}" width="{CW}" height="{CH}" rx="8" fill="#f8d7da" stroke="#e6a1a6" stroke-width="2"/>')
svg.append(title(CX0 + CW/2, CY0 + 34, "③ 在线推理 · LangGraph 十节点", anchor="middle"))

main_cx = CX0 + 215          # 987
BW_NODE = 200

svg.append(ellipse(main_cx, CY0 + 62, 54, 20, "#ffffff", "#b45f6d", "START"))
y = CY0 + 84
steps = [
    ("n_intent", "意图分流（4 类）"),
    ("n_slot", "槽位抽取（LLM + 正则）"),
    ("n_link", "实体链接（阈值 0.85）"),
    ("n_gen", "生成 Cypher（参数化）"),
]
for name, desc in steps:
    svg.append(box(main_cx - BW_NODE/2, y, BW_NODE, 52, "#ffffff", "#b45f6d", [name, desc], fs=12.5, lh=17))
    y += 52
    svg.append(arrow(main_cx, y, main_cx, y + 12))
    y += 12

# 菱形
dy = y + 44
svg.append(diamond(main_cx, dy, 246, 96, ["n_check 三道校验", "Product · RETURN · EXPLAIN"], fs=11.5, lh=17))

# 重试虚线：菱形右 -> n_gen 框右
gen_cy = CY0 + 84 + 3 * 64 + 26
svg.append(poly([(main_cx + 107, dy), (main_cx + 126, dy), (main_cx + 126, gen_cy), (main_cx + BW_NODE/2 + 2, gen_cy)],
                color="#b45309", dash=True, label="重写≤3次", lx=main_cx + 118, ly=gen_cy - 8, fs=10))

y2 = dy + 46
svg.append(arrow(main_cx, y2, main_cx, y2 + 14))
y2 += 14
after = [("n_run", "执行 Cypher · 按 sku 去重"), ("n_rank", "规则打分 Top6"), ("n_answer", "生成推荐理由")]
for name, desc in after:
    svg.append(box(main_cx - BW_NODE/2, y2, BW_NODE, 52, "#ffffff", "#b45f6d", [name, desc], fs=12.5, lh=17))
    y2 += 52
    svg.append(arrow(main_cx, y2, main_cx, y2 + 12))
    y2 += 12

svg.append(ellipse(main_cx, y2 + 22, 54, 20, "#ffffff", "#b45f6d", "END"))
end_y = y2 + 22

# 右侧 n_direct
dx_cx = CX0 + 465
svg.append(box(dx_cx - 85, CY0 + 96, 170, 110, "#ffffff", "#b45f6d",
               ["n_direct", "闲聊 / 售后 / 单品问答", "不查图，直接回复"], fs=12, lh=18))
svg.append(poly([(main_cx + BW_NODE/2, CY0 + 110), (dx_cx - 85, CY0 + 151)]))
svg.append(note((main_cx + BW_NODE/2 + dx_cx - 85) / 2, CY0 + 132, "非推荐意图", fs=10, anchor="middle"))
svg.append(poly([(dx_cx, CY0 + 206), (dx_cx, end_y), (main_cx + 54, end_y)]))

# 左侧 n_fallback
fx_cx = CX0 + 58
fb_top = end_y - 60
svg.append(box(fx_cx - 52, fb_top, 104, 120, "#fff2cc", "#d6b656",
               ["n_fallback", "向量兜底", "vector_fallback"], fs=11.5, lh=19))
# 3 次仍失败
svg.append(poly([(main_cx - 107, dy + 40), (fx_cx, dy + 40), (fx_cx, fb_top)]))
svg.append(note(fx_cx + 8, dy + 34, "3 次仍失败", fs=10.5))
# 0 条结果
run_cy = dy + 46 + 14 + 26
svg.append(poly([(main_cx - BW_NODE/2, run_cy), (fx_cx + 28, run_cy), (fx_cx + 28, fb_top)]))
svg.append(note(fx_cx + 6, run_cy - 8, "0 条结果", fs=10))
# fallback -> END
svg.append(arrow(fx_cx + 52, end_y, main_cx - 54, end_y))

svg.append(note(CX0 + 14, CY0 + CH - 20, "online/query_pipeline.py · ranker.py · 重试环有 3 次硬上限", fs=12))

# 箭头 B→C
svg.append(arrow(BX + BW, AY + 560, CX0, AY + 560))

# ================= 区块 D：对外服务 =================
DX0, DY0, DW, DH = 1398, 140, 492, 990
svg.append(f'<rect x="{DX0}" y="{DY0}" width="{DW}" height="{DH}" rx="8" fill="#d6c26a" stroke="#b59a2a" stroke-width="2"/>')
svg.append(title(DX0 + DW/2, DY0 + 34, "④ 对外服务与交互", anchor="middle"))

svg.append(box(DX0 + 46, DY0 + 58, DW - 92, 76, "#ffffff", "#b59a2a", ["FastAPI  online/service.py", "/api/recommend · /stream（SSE）"], fs=13, lh=22))
svg.append(arrow(DX0 + DW/2, DY0 + 134, DX0 + DW/2, DY0 + 168))
svg.append(box(DX0 + 46, DY0 + 168, DW - 92, 62, "#ffffff", "#b59a2a", ["Streamlit  ui/app.py", "商品卡片 + 推荐理由 + 耗时"], fs=13, lh=22))
svg.append(arrow(DX0 + DW/2, DY0 + 230, DX0 + DW/2, DY0 + 262))

# UI 预览卡
ux, uy, uw, uh = DX0 + 26, DY0 + 262, DW - 52, 448
svg.append(f'<rect x="{ux}" y="{uy}" width="{uw}" height="{uh}" rx="10" fill="#ffffff" stroke="#cbb26a" stroke-width="1.5"/>')
svg.append(f'<text x="{ux+18}" y="{uy+30}" font-size="14.5" font-weight="bold" fill="#333">电商智能导购</text>')
svg.append(f'<rect x="{ux+16}" y="{uy+44}" width="{uw-32}" height="32" rx="16" fill="#eef2f7"/>')
svg.append(f'<text x="{ux+28}" y="{uy+64}" font-size="11.5" fill="#555">我是油皮，想找 200 以内不容易闷痘的防晒</text>')
svg.append(f'<text x="{ux+16}" y="{uy+104}" font-size="12" fill="#2f7d4f">为你找到 3 款，按「条件命中 → 评分 → 价格」排序：</text>')

cards = [
    ("SKU00101  清爽防晒霜SPF50", "¥149 · 命中「不闷痘 / 控油 / 油皮」· 评分 4.8"),
    ("SKU00102  水感防晒乳SPF30", "¥99 · 命中「不闷痘 / 油皮」· 评分 4.5"),
    ("SKU00106  平价学生防晒SPF30", "¥59 · 命中「不闷痘 / 油皮」· 评分 4.0"),
]
cy0 = uy + 120
for i, (nm, desc) in enumerate(cards):
    yy = cy0 + i * 76
    svg.append(f'<rect x="{ux+14}" y="{yy}" width="{uw-28}" height="64" rx="8" fill="#fafbfc" stroke="#e3e8ee"/>')
    svg.append(f'<text x="{ux+28}" y="{yy+25}" font-size="11.5" font-weight="bold" fill="#222">{esc(nm)}</text>')
    svg.append(f'<text x="{ux+28}" y="{yy+47}" font-size="10.5" fill="#666">{esc(desc)}</text>')
svg.append(f'<text x="{ux+16}" y="{cy0 + 3*76 + 16}" font-size="10" fill="#999">来源 graph_kg · Cypher 重试 0 次 · 未命中约 6.5 s</text>')

# Redis 缓存层（横条）
ry = uy + uh + 26
svg.append(f'<rect x="{DX0+26}" y="{ry}" width="{DW-52}" height="132" rx="8" fill="#fde2d0" stroke="#d2691e" stroke-width="2"/>')
svg.append(f'<text x="{DX0+DW/2}" y="{ry+28}" text-anchor="middle" font-size="15" font-weight="bold" fill="#8a3b09">Redis 查询缓存（Cache-Aside）</text>')
svg.append(f'<text x="{DX0+DW/2}" y="{ry+54}" text-anchor="middle" font-size="12" fill="#5a2b0c">key = ecom:rec:（归一化 query 的 md5）· TTL 30 s</text>')
svg.append(f'<text x="{DX0+DW/2}" y="{ry+78}" text-anchor="middle" font-size="12" fill="#5a2b0c">命中 → 单次 0.13 ms，0 次模型调用</text>')
svg.append(f'<text x="{DX0+DW/2}" y="{ry+102}" text-anchor="middle" font-size="12" fill="#5a2b0c">未命中 → 走完十节点后回填；Redis 挂掉降级进程内 LRU</text>')

svg.append(note(DX0 + 20, ry + 156, "demo.py（命令行）· EcomKGRecommendPipeline 唯一入口 · FastAPI 与 Streamlit 共用", fs=11.5))

# 箭头 C→D
svg.append(arrow(CX0 + CW, AY + 620, DX0, AY + 620))

svg.append("</svg>")

open("/Users/yao/Desktop/python_work/ecom_kg_recommend/docs/architecture.svg", "w", encoding="utf-8").write("\n".join(svg))
print("svg written")
