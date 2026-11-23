"""Run a single local workspace with python main.py."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import logging
import os
from pathlib import Path
from time import perf_counter
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from assistant import Assistant, Model, Question
from catalog import SHANGHAI, SOURCES, TOPICS, fetch_source
from harness_runtime import HarnessRuntime
from store import Store

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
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


class Workspace:
    def __init__(self, store, client, assistant):
        self.store = store
        self.client = client
        self.assistant = assistant
        self.refresh_lock = asyncio.Lock()
        self.agent_slots = asyncio.Semaphore(2)

    async def refresh(self, trigger, sources=SOURCES, *, checked_at=None):
        if self.refresh_lock.locked():
            raise HTTPException(status_code=409, detail="采集正在进行")
        async with self.refresh_lock:
            start = perf_counter()
            results = await asyncio.gather(*(fetch_source(self.client, source) for source in sources))
            return self.store.refresh_report(results, round((perf_counter() - start) * 1000), trigger,
                                             checked_at=checked_at)

    async def scheduled_refresh(self, now: datetime):
        now = now.astimezone(SHANGHAI)
        preferences = self.store.preferences()
        if not preferences["schedule"] or now.strftime("%H:%M") < preferences["time"] or self.refresh_lock.locked():
            return
        sources = self.store.due_sources(now)
        if sources:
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


def create_app(database: Path | None = None, transport=None, scheduler=True):
    @asynccontextmanager
    async def lifespan(app):
        path = Path(os.getenv("RADAR_DB", "data/radar.sqlite3"))
        store = Store(database or ROOT / path)
        use_harness = os.getenv("RADAR_AGENT_RUNTIME", "").strip().lower() == "deepseek-harness"
        harness = HarnessRuntime.from_env() if use_harness else None
        model = None if use_harness else Model.from_env()
        async with (
            httpx.AsyncClient(transport=transport, follow_redirects=True, max_redirects=3,
                              headers={"User-Agent": "FrontierRadar/1.0 (personal RSS reader)"}) as feeds,
            httpx.AsyncClient(transport=transport, follow_redirects=False) as model_client,
        ):
            workspace = Workspace(store, feeds, Assistant(store, model, model_client, harness))
            app.state.workspace = workspace
            task = asyncio.create_task(workspace.scheduler()) if scheduler else None
            try:
                yield
            finally:
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(title="Frontier Radar API", version="1.0.0", lifespan=lifespan)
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

    @app.get("/api/state")
    async def state(request: Request):
        workspace = ws(request)
        assistant = workspace.assistant
        return workspace.store.state() | {"model_enabled": assistant.model_enabled, "agent_runtime": assistant.runtime,
                                          "agent_configuration_error": assistant.configuration_error,
                                          "refreshing": workspace.refresh_lock.locked()}

    @app.get("/api/articles")
    async def articles(request: Request, q: str = Query(default="", max_length=200),
                       category: Literal["", "models", "papers", "engineering"] = "",
                       saved: bool = False, days: int = Query(default=0, ge=0, le=365),
                       limit: int = Query(default=24, ge=1, le=120), offset: int = Query(default=0, ge=0)):
        store = ws(request).store
        return store.find(demo=None if saved else store.demo_mode(), query=q, category=category,
                          days=days, saved=saved, limit=limit, offset=offset)

    @app.put("/api/bookmarks/{article_id}")
    async def toggle(request: Request, article_id: str, body: Bookmark):
        if not ws(request).store.bookmark(article_id, body.saved):
            raise HTTPException(status_code=404, detail="找不到资讯")
        return body

    @app.put("/api/preferences")
    async def preferences(request: Request, body: Preferences):
        ws(request).store.save_preferences(body.model_dump())
        return body

    @app.post("/api/refresh")
    async def refresh(request: Request):
        return await ws(request).refresh("manual")

    @app.post("/api/assistant")
    async def ask(request: Request, body: Question):
        workspace = ws(request)
        if workspace.agent_slots.locked():
            raise HTTPException(status_code=429, detail="助手正在处理请求，请稍后再试")
        async with workspace.agent_slots:
            return await workspace.assistant.run(body)

    @app.get("/api/runs")
    async def runs(request: Request):
        return ws(request).store.runs()

    @app.get("/api/digest.md")
    async def export(request: Request):
        store = ws(request).store
        digest = store.digest(store.demo_mode())
        lines = [f"# 前沿雷达 · {digest['date']}", "", f"覆盖范围：{digest['period']} · {digest['count']} 条", ""]
        for row in digest["highlights"]:
            lines += [f"## {row['title']}", "", row["summary"], "", f"出处：{row['source']}  ",
                      f"原文：<{row['url']}>", ""]
        return Response("\n".join(lines), media_type="text/markdown",
                        headers={"Content-Disposition": f"attachment; filename=frontier-{digest['date']}.md"})

    @app.get("/app.js", include_in_schema=False)
    async def browser_script():
        # On Windows the registered .js MIME type can be plain text.
        return FileResponse(ROOT / "web" / "app.js", media_type="text/javascript")

    app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="workspace")
    return app


app = create_app()

if __name__ == "__main__":
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="启动前沿雷达")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-schedule", action="store_true", help="关闭后台轮询，保留手动采集")
    args = parser.parse_args()
    uvicorn.run(create_app(scheduler=not args.no_schedule), host="127.0.0.1", port=args.port)
