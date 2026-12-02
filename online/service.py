"""
FastAPI 服务层（对外唯一入口）。

两个接口：
  POST /api/recommend         一次性返回，给 App / 自动化测试 / 内部调用
  POST /api/recommend/stream  SSE 流式，逐节点推送进度

为什么用 SSE：
推荐是"一问一答"的单向流，SSE 比 WebSocket 更轻、能过大部分网关、断线自动重连。
用 graph.stream(stream_mode="updates") 每跑完一个节点就吐一个事件，
前端能实时显示"解析需求 → 对齐概念 → 检索商品库"，避免 3~5 秒白屏。
"""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)
)))
import json
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from online.query_pipeline import EcomKGRecommendPipeline

app = FastAPI(title="电商知识图谱推荐 API", version="1.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

pipeline = EcomKGRecommendPipeline()

NODE_LABELS = {
    "intent": "识别意图", "slot": "解析需求", "link": "对齐商品概念",
    "gen": "生成查询", "check": "校验查询", "run": "检索商品库",
    "rank": "排序打分", "answer": "整理推荐理由", "fallback": "语义兜底召回", "direct": "直接回答",
}


class RecommendRequest(BaseModel):
    query: str = Field(..., description="用户问题")
    user_id: str = Field("default", description="用户标识，用于多轮记忆")
    history: list = Field(default_factory=list, description="历史对话 [{'role','content'}]")


@app.get("/health")
def health():
    """健康检查：负载均衡 / K8s 探针用，返回固定结构，不查库（避免探针把库打挂）。"""
    return {"status": "ok", "ts": int(time.time())}


@app.post("/api/recommend")
def recommend(req: RecommendRequest):
    """
    非流式接口：一次请求跑完整条链路，直接返回结构化结果。

    参数:
        req: {query, user_id, history}
    返回:
        pipeline.run() 的完整结果（source / answer / data / cypher / ...）
    什么时候用:
        服务端调用、自动化测试、前端不需要进度条的简单场景
    """
    return pipeline.run(req.query, user_id=req.user_id, history=req.history)


@app.post("/api/recommend/stream")
def recommend_stream(req: RecommendRequest):
    """
    SSE 流式接口：每跑完一个节点推一条 progress，结束推一条 done。

    为什么在服务层重建 init_state：
        graph.stream 需要一个完整初始状态；这里与 pipeline.run 的重置逻辑保持一致，
        保证"流式"和"非流式"两条路径状态语义相同。

    事件格式（前端按 data.type 分发）:
        {"type": "progress", "node": "slot", "label": "解析需求", "payload": {...}}
        {"type": "done", "answer": "...", "data": [...], "cypher": [...]}
        {"type": "error", "message": "..."}
    """
    def gen():
        init = {
            "query": req.query, "history": req.history, "intent": "", "intent_reason": "",
            "slots": {}, "matched": {}, "unmatched": {}, "cypher_list": [], "cypher_params": {},
            "cypher_retry": 0, "cypher_error": "", "cypher_ok": False,
            "candidates": [], "ranked": [], "summary": "", "fallback_used": False, "debug": {},
        }
        # merged 用来在流式过程中累积各节点增量，done 时一次性下发最终态
        merged = dict(init)
        cfg = {"configurable": {"thread_id": req.user_id}}
        try:
            # stream_mode="updates"：每个节点执行完产出一条 {节点名: 增量} 的块
            for chunk in pipeline.graph.stream(init, config=cfg, stream_mode="updates"):
                for node, delta in chunk.items():
                    if isinstance(delta, dict):
                        merged.update(delta)
                    # SSE 每条消息以 "data: " 开头、以两个换行结束；前端用 EventSource 接收
                    yield "data: " + json.dumps({
                        "type": "progress", "node": node,
                        "label": NODE_LABELS.get(node, node),
                        "payload": {
                            "intent": merged.get("intent"),
                            "slots": merged.get("slots"),
                            "matched": merged.get("matched"),
                            "candidate_count": len(merged.get("candidates") or []),
                            "fallback_used": merged.get("fallback_used", False),
                        },
                    }, ensure_ascii=False) + "\n\n"

            # 收尾事件：把整轮最终结果一次性下发（answer + 商品卡片 + 实际执行的 Cypher）
            yield "data: " + json.dumps({
                "type": "done",
                "answer": merged.get("summary", ""),
                "fallback_used": merged.get("fallback_used", False),
                "data": [{
                    "sku_id": p["sku_id"], "name": p["name"], "price": p["price"],
                    "score": p["score"], "rank_score": p["rank_score"],
                    "reason": p.get("reason", ""), "match_type": p.get("match_type", "graph"),
                } for p in merged.get("ranked", [])],
                "cypher": merged.get("cypher_list", []),
            }, ensure_ascii=False) + "\n\n"
        except Exception as e:
            yield "data: " + json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8010)
