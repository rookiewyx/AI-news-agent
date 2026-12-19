"""FastAPI application factory, local workspace lifecycle and HTTP routes."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager, suppress
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from time import perf_counter
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.background import BackgroundTask

from app.agent.agent_runtime import ExecutionLimits
from app.agent.assistant import Assistant, Question, needs_saved_approval
from app.agent.model_runtime import configured_runtime
from app.improvement.improvement import Conflict, Improvement, Review, Revision
from app.ingestion.catalog import ARXIV_FEEDS, MODEL_SOURCES, SHANGHAI, TOPICS, fetch_source
from app.ingestion.paper_providers import protect_query_logs
from app.ingestion.paper_text import PaperError, fetch_paper, paper_info, read_passages
from app.memory.memory_store import MemoryNote, MemoryStore, NoteError
from app.observability.run_metrics import Feedback, record_feedback, summary, workflow_summary
from app.observability.telemetry import Tracing, trace_fields
from app.paper_api import ArxivGate, router as paper_router
from app.paths import ROOT, WEB
from app.retrieval.index_worker import IndexWorker
from app.retrieval.reranker import Reranker
from app.retrieval.vector_index import VectorIndex
from app.security.approvals import SavedApprovals
from app.storage.store import Store
from app.watch_api import router as watch_router
from app.workflow.fulltext_batches import FulltextBatches
from app.workflow.report_queue import ReportQueue
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs
from app.workflow.research_watches import ResearchWatches

logger = logging.getLogger(__name__)


class Preferences(BaseModel):
    topics: list[str] = Field(max_length=len(TOPICS))
    schedule: bool
    time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @field_validator("topics")
    @classmethod
    def check_topics(cls, value):
        if not set(value) <= TOPICS.keys():
            raise ValueError("未知主题")
        return list(dict.fromkeys(value))


class Bookmark(BaseModel):
    saved: bool


class MemorySettings(BaseModel):
    enabled: bool = Field(strict=True)


class MemorySearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    q: str = Field(max_length=200, pattern=r"^[^\x00]*$")


class Workspace:
    def __init__(self, store, client, assistant):
        self.store = store
        self.client = client
        self.assistant = assistant
        self.index = IndexWorker(store)
        self.improvement = Improvement(store)
        self.assistant.policy_provider = self.improvement.current
        self.reports = ResearchJobs(store, assistant)
        self.refresh_lock = asyncio.Lock()
        self.arxiv_gate = ArxivGate()
        self.paper_lock = asyncio.Lock()
        self.agent_slots = asyncio.Semaphore(2)
        self.watches = ResearchWatches(self.reports, self.agent_slots)
        self.batches = FulltextBatches(store, client, self.paper_lock, self.arxiv_gate, on_change=self.fulltext_changed)
        self.saved_approvals = SavedApprovals()
        self.research_approvals = SavedApprovals()
        self.queue = ReportQueue(self.reports, self.agent_slots)
        self.source_slots = asyncio.Semaphore(3)

    def fulltext_changed(self):
        self.index.request()
        self.watches.notify()

    async def fetch(self, source, validators):
        async with self.source_slots:
            with self.assistant.tracing.span("radar.source", source=source.key) as span:
                gate = self.arxiv_gate if source in ARXIV_FEEDS.values() else None
                result = await fetch_source(self.client, source, validators, gate=gate)
                if span:
                    span.set_attribute("source.result", result[0]["state"])
                    span.set_attribute("source.not_modified", result[0].get("not_modified", False))
                return result

    async def refresh(self, trigger, sources=None, *, checked_at=None):
        if self.refresh_lock.locked():
            raise HTTPException(status_code=409, detail="采集正在进行")
        async with self.refresh_lock:
            if sources is None:
                sources = await asyncio.to_thread(self.store.sources)
            with self.assistant.tracing.span("radar.collection", trigger=trigger, sources=len(sources)) as span:
                start = perf_counter()
                # Explicit model backfill must also reparse previously cached RSS entries.
                validators = {} if trigger == "models" else await asyncio.to_thread(self.store.validators)
                results = await asyncio.gather(*(self.fetch(source, validators.get(source.key)) for source in sources))
                report = await asyncio.to_thread(
                    self.store.refresh_report, results, round((perf_counter() - start) * 1000), trigger,
                    checked_at=checked_at, trace=trace_fields(span),
                )
                if report["added"] or report["updated"] or self.index.status()["state"] == "error":
                    self.index.request()
                if report["added"] or report["updated"]:
                    self.watches.notify()
                return report

    async def scheduled_refresh(self, now: datetime):
        now = now.astimezone(SHANGHAI)
        preferences = await asyncio.to_thread(self.store.preferences)
        if not preferences["schedule"] or now.strftime("%H:%M") < preferences["time"] or self.refresh_lock.locked():
            return
        sources = await asyncio.to_thread(self.store.due_sources, now)
        if sources and not self.refresh_lock.locked():
            await self.refresh("schedule", sources, checked_at=now)

    async def scheduler(self):
        while True:
            # Delay startup so the UI and the manual refresh are available first.
            await asyncio.sleep(30)
            try:
                await self.scheduled_refresh(datetime.now(SHANGHAI))
            except Exception:
                logger.exception("Scheduled collection failed")
                await asyncio.sleep(270)


def create_app(database: Path | None = None, transport=None, scheduler=True, tracing=None):
    @asynccontextmanager
    async def lifespan(app):
        from app.agent.context_size import estimate
        estimate("初始化本地分词器")
        limits = ExecutionLimits.from_env()
        path = Path(os.getenv("RADAR_DB", "data/radar.sqlite3"))
        db_path = database or ROOT / path
        cache = db_path.parent / "embeddings"
        hybrid = os.getenv("RADAR_HYBRID", "auto")
        vector_index = VectorIndex(cache) if hybrid == "1" or (hybrid == "auto" and (cache / ".ready").is_file()) else None
        reranker = Reranker(db_path.parent / "reranker", mode=os.getenv("RADAR_RERANK", "auto").strip().lower())
        store = await asyncio.to_thread(Store, db_path, vector_index=vector_index, reranker=reranker)
        memory = await asyncio.to_thread(MemoryStore, store)
        tracer = tracing if tracing is not None else Tracing.from_env()
        async with configured_runtime() as runtime, protect_query_logs(), httpx.AsyncClient(
            transport=transport, follow_redirects=True, max_redirects=3,
            headers={"User-Agent": "FrontierRadar/1.0 (personal RSS reader)"}
        ) as feeds:
            workspace = Workspace(store, feeds, Assistant(
                store, runtime, tracing=tracer, memory=memory, limits=limits, fast_rag=os.getenv("RADAR_FAST_RAG") == "1"))
            app.state.workspace = workspace
            await asyncio.to_thread(workspace.reports.initialize)
            await asyncio.to_thread(workspace.batches.initialize)
            await asyncio.to_thread(workspace.improvement.initialize)
            await workspace.queue.start()
            await asyncio.to_thread(workspace.watches.initialize)
            workspace.watches.notify()
            workspace.index.start()
            schedule_enabled = scheduler and os.getenv("RADAR_SCHEDULE", "1") != "0"
            workspace.schedule_enabled = schedule_enabled
            task = asyncio.create_task(workspace.scheduler()) if schedule_enabled else None
            try:
                yield
            finally:
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                await workspace.watches.close()
                await workspace.batches.close()
                await workspace.improvement.close()
                await workspace.queue.close()
                await workspace.index.close()
                if tracing is None:
                    await asyncio.to_thread(tracer.shutdown)

    app = FastAPI(title="Frontier Radar API", version="1.0.0", lifespan=lifespan)
    app.include_router(paper_router)
    app.include_router(watch_router)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])

    @app.middleware("http")
    async def local_requests(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != str(request.base_url).rstrip("/")):
                return JSONResponse({"detail": "仅允许工作台同源请求"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def ws(request: Request) -> Workspace:
        return request.app.state.workspace

    @app.exception_handler(PaperError)
    @app.exception_handler(NoteError)
    @app.exception_handler(ReportError)
    async def workspace_error(_request: Request, error: PaperError | NoteError | ReportError):
        return JSONResponse({"detail": error.detail}, status_code=error.status_code)

    @app.get("/api/health")
    async def health(request: Request):
        workspace = ws(request)
        await asyncio.to_thread(workspace.store.demo_mode)
        return {"status": "ok", "index": workspace.index.status()}

    @app.get("/api/state")
    async def state(request: Request):
        workspace = ws(request)
        assistant = workspace.assistant
        snapshot = await asyncio.to_thread(workspace.store.state)
        return snapshot | {"memory_enabled": await asyncio.to_thread(assistant.memory.enabled),
                                          "rerank_mode": workspace.store.reranker.mode,
                                          "model_enabled": assistant.model_enabled, "agent_runtime": assistant.runtime,
                                          "agent_configuration_error": assistant.configuration_error,
                                          "index": workspace.index.status(),
                                          "schedule_enabled": workspace.schedule_enabled,
                                          "refreshing": workspace.refresh_lock.locked()}

    @app.get("/api/articles")
    async def articles(request: Request, q: str = Query(default="", max_length=200),
                       category: Literal["", "models", "papers", "engineering"] = "",
                       saved: bool = False, days: int = Query(default=0, ge=0, le=365),
                       limit: int = Query(default=24, ge=1, le=120), offset: int = Query(default=0, ge=0)):
        store = ws(request).store
        demo = None if saved else await asyncio.to_thread(store.demo_mode)
        return await asyncio.to_thread(store.find, demo=demo, query=q, category=category, model_browser=category == "models",
                                       days=days, saved=saved, limit=limit, offset=offset)

    @app.post("/api/articles/{article_id}/fulltext")
    async def parse_article(request: Request, article_id: str):
        workspace = ws(request)
        if workspace.paper_lock.locked():
            raise HTTPException(status_code=429, detail="已有论文正在解析，请稍后再试")
        async with workspace.paper_lock:
            result = await fetch_paper(workspace.store, workspace.client, article_id, gate=workspace.arxiv_gate)
            workspace.fulltext_changed()
            return result

    @app.get("/api/articles/{article_id}/fulltext")
    def article_passages(request: Request, article_id: str, offset: int = Query(default=0, ge=0),
                         limit: int = Query(default=20, ge=1, le=50)):
        with ws(request).store.connection() as db:
            db.execute("BEGIN")
            paper = paper_info(db, article_id)
            if not paper:
                raise HTTPException(status_code=404, detail="尚未解析该版本论文")
            return {"paper": paper, "passages": read_passages(db, article_id, offset=offset, limit=limit)}

    @app.get("/api/memories")
    def memories(request: Request, q: str = Query(default="", max_length=200)):
        memory = ws(request).assistant.memory
        return {"enabled": memory.enabled(), "items": memory.list(q)}

    @app.post("/api/memories/search")
    def search_memories(request: Request, body: MemorySearch):
        # Keep notebook searches out of URLs and normal HTTP access logs.
        return memories(request, q=body.q)

    @app.put("/api/memories/settings")
    def memory_settings(request: Request, body: MemorySettings):
        return {"enabled": ws(request).assistant.memory.set_enabled(body.enabled)}

    @app.post("/api/memories")
    def create_memory(request: Request, body: MemoryNote):
        return ws(request).assistant.memory.save(body)

    @app.put("/api/memories/{note_id}")
    def edit_memory(request: Request, note_id: str, body: MemoryNote):
        return ws(request).assistant.memory.save(body, note_id)

    @app.delete("/api/memories/{note_id}")
    def delete_memory(request: Request, note_id: str):
        if not ws(request).assistant.memory.delete(note_id):
            raise HTTPException(status_code=404, detail="找不到这条记忆")
        return {"deleted": True}

    @app.put("/api/bookmarks/{article_id}")
    async def toggle(request: Request, article_id: str, body: Bookmark):
        if not await asyncio.to_thread(ws(request).store.bookmark, article_id, body.saved):
            raise HTTPException(status_code=404, detail="找不到资讯")
        return body

    @app.put("/api/preferences")
    async def preferences(request: Request, body: Preferences):
        await asyncio.to_thread(ws(request).store.save_preferences, body.model_dump())
        return body

    @app.post("/api/refresh")
    async def refresh(request: Request, scope: Literal["all", "models"] = "all"):
        if scope == "models":
            return await ws(request).refresh("models", MODEL_SOURCES)
        return await ws(request).refresh("manual")

    @app.post("/api/assistant")
    async def ask(request: Request, body: Question):
        workspace = ws(request)
        if workspace.agent_slots.locked():
            raise HTTPException(status_code=429, detail="助手正在处理请求，请稍后再试")
        # Challenge before acquiring an SSE slot, looking up notes or contacting a model.
        tokens = request.headers.getlist("x-radar-approval")
        requires = workspace.assistant.model_enabled and needs_saved_approval(body)
        approved = False
        if requires and not tokens:
            approvals = workspace.saved_approvals
            raise HTTPException(409, detail={"code": "saved_approval_required", "expires_in": approvals.ttl,
                                             "token": approvals.issue(body.model_dump_json())})
        if tokens:
            if (len(tokens) != 1 or not workspace.saved_approvals.consume(tokens[0], body.model_dump_json())
                    or not requires):
                raise HTTPException(403, detail="本次收藏授权无效或已过期，请重新提问")
            approved = True
        if "text/event-stream" in request.headers.get("accept", "").lower():
            await workspace.agent_slots.acquire()
            released = False

            async def release():
                nonlocal released
                if not released:
                    released = True
                    workspace.agent_slots.release()

            async def events():
                try:
                    async with aclosing(workspace.assistant.stream(body, saved_approved=approved)) as events:
                        async for event in events:
                            data = json.dumps(event, ensure_ascii=False)
                            yield f"event: {event['event']}\ndata: {data}\n\n"
                finally:
                    await release()

            return StreamingResponse(events(), media_type="text/event-stream",
                                     headers={"X-Accel-Buffering": "no"}, background=BackgroundTask(release))
        async with workspace.agent_slots:
            return await workspace.assistant.run(body, saved_approved=approved)

    @app.post("/api/reports")
    async def create_report(request: Request, spec: ReportSpec):
        workspace = ws(request)
        job = await asyncio.to_thread(workspace.reports.create, spec)
        return await workspace.queue.get(job["id"])

    @app.get("/api/reports")
    async def list_reports(request: Request):
        return await ws(request).queue.list()

    @app.get("/api/reports/{job_id}")
    async def get_report(request: Request, job_id: str):
        return await ws(request).queue.get(job_id)

    @app.post("/api/reports/{job_id}/run")
    async def run_report(request: Request, job_id: str):
        return await ws(request).queue.run_now(job_id)

    @app.post("/api/reports/{job_id}/enqueue", status_code=202)
    async def enqueue_report(request: Request, job_id: str):
        return await ws(request).queue.enqueue(job_id)

    @app.post("/api/reports/{job_id}/pause")
    async def pause_report(request: Request, job_id: str):
        return await ws(request).queue.pause(job_id)

    @app.post("/api/reports/{job_id}/cancel")
    async def cancel_report(request: Request, job_id: str):
        return await ws(request).queue.cancel(job_id)

    @app.post("/api/reports/{job_id}/approve")
    async def approve_report(request: Request, job_id: str):
        return await asyncio.to_thread(ws(request).reports.approve, job_id)

    @app.get("/api/reports/{job_id}/export")
    async def export_report(request: Request, job_id: str):
        markdown = await asyncio.to_thread(ws(request).reports.export, job_id)
        return Response(markdown, media_type="text/markdown",
                        headers={"Content-Disposition": f"attachment; filename=research-{job_id}.md"})

    @app.put("/api/runs/{run_id}/feedback")
    async def feedback(request: Request, run_id: str, body: Feedback):
        if not await asyncio.to_thread(record_feedback, ws(request).store, run_id, body):
            raise HTTPException(status_code=404, detail="找不到问答记录")
        return body

    @app.get("/api/metrics")
    async def metrics(request: Request):
        return await asyncio.to_thread(summary, ws(request).store)

    @app.exception_handler(Conflict)
    async def policy_conflict(_request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.get("/api/improvement")
    async def improvement(request: Request):
        return await ws(request).improvement.view()

    @app.post("/api/improvement/evaluate", status_code=202)
    async def evaluate_policy(request: Request, body: Revision):
        return await ws(request).improvement.evaluate(body)

    @app.post("/api/improvement/approve")
    async def approve_policy(request: Request, body: Review):
        return await ws(request).improvement.decide("approve", body)

    @app.post("/api/improvement/reject")
    async def reject_policy(request: Request, body: Review):
        return await ws(request).improvement.decide("reject", body)

    @app.post("/api/improvement/rollback")
    async def rollback_policy(request: Request, body: Revision):
        return await ws(request).improvement.decide("rollback", body)

    @app.get("/api/metrics/workflows")
    async def workflow_metrics(request: Request):
        return await asyncio.to_thread(workflow_summary, ws(request).store)

    @app.get("/api/runs")
    async def runs(request: Request):
        return await asyncio.to_thread(ws(request).store.runs)

    @app.get("/api/digest.md")
    async def export(request: Request):
        store = ws(request).store
        digest = await asyncio.to_thread(lambda: store.digest(store.demo_mode()))
        lines = [f"# 前沿雷达 · {digest['date']}", "", f"覆盖范围：{digest['period']} · {digest['count']} 条", ""]
        for row in digest["highlights"]:
            lines += [f"## {row['title']}", "", row["summary"], "", f"出处：{row['source']}  ",
                      f"原文：<{row['url']}>", ""]
        return Response("\n".join(lines), media_type="text/markdown",
                        headers={"Content-Disposition": f"attachment; filename=frontier-{digest['date']}.md"})

    @app.get("/improvement.js", include_in_schema=False)
    async def improvement_script():
        return FileResponse(WEB / "improvement.js", media_type="text/javascript")

    @app.get("/library.js", include_in_schema=False)
    async def library_script():
        return FileResponse(WEB / "library.js", media_type="text/javascript")

    @app.get("/papers.js", include_in_schema=False)
    async def paper_script():
        return FileResponse(WEB / "papers.js", media_type="text/javascript")

    @app.get("/fulltext.js", include_in_schema=False)
    async def fulltext_script():
        return FileResponse(WEB / "fulltext.js", media_type="text/javascript")

    @app.get("/comparison.js", include_in_schema=False)
    async def comparison_script():
        return FileResponse(WEB / "comparison.js", media_type="text/javascript")

    @app.get("/comparison.css", include_in_schema=False)
    async def comparison_style():
        return FileResponse(WEB / "comparison.css", media_type="text/css")

    @app.get("/papers.css", include_in_schema=False)
    async def paper_style():
        return FileResponse(WEB / "papers.css", media_type="text/css")

    @app.get("/dialogue.js", include_in_schema=False)
    async def dialogue_script():
        return FileResponse(WEB / "dialogue.js", media_type="text/javascript")

    @app.get("/execution.js", include_in_schema=False)
    async def execution_script():
        return FileResponse(WEB / "execution.js", media_type="text/javascript")

    @app.get("/reports.js", include_in_schema=False)
    async def report_script():
        return FileResponse(WEB / "reports.js", media_type="text/javascript")

    @app.get("/watches.js", include_in_schema=False)
    async def watch_script():
        return FileResponse(WEB / "watches.js", media_type="text/javascript")

    @app.get("/app.js", include_in_schema=False)
    async def browser_script():
        # On Windows the registered .js MIME type can be plain text.
        return FileResponse(WEB / "app.js", media_type="text/javascript")

    app.mount("/", StaticFiles(directory=WEB, html=True), name="workspace")
    return app
