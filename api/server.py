import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from langgraph.types import Command
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

import config
from agent.graph import create_agent_graph

_graph_ctx = None
_agent_app = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _graph_ctx, _agent_app
    _graph_ctx = create_agent_graph()
    _agent_app = await _graph_ctx.__aenter__()
    try:
        yield
    finally:
        await _graph_ctx.__aexit__(None, None, None)


app = FastAPI(title="Data Analysis MCP Agent", lifespan=lifespan)


class AnalyzeRequest(BaseModel):
    query: str
    thread_id: str | None = None


class ResumeRequest(BaseModel):
    thread_id: str
    approved: bool = True
    feedback: str = ""


@app.get("/health")
async def health():
    return {"status": "ok", "model": config.LLM_MODEL, "hitl_enabled": config.ENABLE_HITL}


@app.post("/analyze/stream")
async def analyze_stream(req: AnalyzeRequest):
    thread_id = req.thread_id or f"thread-{uuid.uuid4().hex[:8]}"
    run_cfg = {"configurable": {"thread_id": thread_id}}

    async def event_generator():
        yield {"event": "session", "data": json.dumps({"thread_id": thread_id})}
        async for chunk in _agent_app.astream(
            {"query": req.query, "messages": []},
            config=run_cfg,
            stream_mode="updates",
        ):
            for node_name, update in chunk.items():
                if node_name == "__interrupt__":
                    yield {
                        "event": "interrupt",
                        "data": json.dumps({"thread_id": thread_id, "payload": str(update)}, ensure_ascii=False),
                    }
                else:
                    if not isinstance(update, dict):
                        update = {}
                    summary = {
                        "node": node_name,
                        "selected_tables": update.get("selected_tables"),
                        "last_sql": update.get("last_sql"),
                        "last_error": update.get("last_error"),
                        "retry_count": update.get("retry_count"),
                        "generated_files": update.get("generated_files"),
                        "final_answer": update.get("final_answer"),
                    }
                    summary = {k: v for k, v in summary.items() if v is not None}
                    yield {"event": "node_update", "data": json.dumps(summary, ensure_ascii=False)}
        yield {"event": "done", "data": json.dumps({"thread_id": thread_id})}

    return EventSourceResponse(event_generator())


@app.post("/analyze/resume")
async def analyze_resume(req: ResumeRequest):
    run_cfg = {"configurable": {"thread_id": req.thread_id}}

    async def event_generator():
        cmd = Command(resume={"approved": req.approved, "feedback": req.feedback})
        async for chunk in _agent_app.astream(cmd, config=run_cfg, stream_mode="updates"):
            for node_name, update in chunk.items():
                if not isinstance(update, dict):
                    update = {}
                summary = {
                    "node": node_name,
                    "last_error": update.get("last_error"),
                    "generated_files": update.get("generated_files"),
                    "final_answer": update.get("final_answer"),
                }
                summary = {k: v for k, v in summary.items() if v is not None}
                yield {"event": "node_update", "data": json.dumps(summary, ensure_ascii=False)}
        yield {"event": "done", "data": json.dumps({"thread_id": req.thread_id})}

    return EventSourceResponse(event_generator())


@app.get("/artifacts/{filename}")
async def get_artifact(filename: str):
    safe_name = Path(filename).name
    target = Path(config.WORKSPACE_DIR) / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Artifact not found")
    return FileResponse(target)
