"""Explicit literature discovery. None of these operations are model tools."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from time import monotonic, perf_counter
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ingestion.catalog import ARXIV_FEEDS
from app.ingestion.paper_providers import search_provider
from app.security.privacy import contains_sensitive
from app.security.content import risky_text
from app.storage import paper_library


router = APIRouter(prefix="/api/papers", tags=["论文库"])


class ArxivGate:
    """Share the legacy API single-connection and three-second spacing across RSS and Atom."""
    def __init__(self):
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def __aenter__(self):
        await self._lock.acquire()
        try:
            delay = self._next - monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next = monotonic() + 3.0
        except BaseException:
            self._lock.release()
            raise

    async def __aexit__(self, *_):
        self._lock.release()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Subscriptions(Contract):
    categories: list[str] = Field(min_length=1, max_length=len(ARXIV_FEEDS))

    @field_validator("categories")
    @classmethod
    def supported(cls, codes):
        if len(set(codes)) != len(codes) or not all(code in ARXIV_FEEDS for code in codes):
            raise ValueError("请使用不重复的受支持学科")
        return codes


class Search(Subscriptions):
    query: str = Field(min_length=2, max_length=160, pattern=r"^[^\x00-\x1f]+$")
    providers: list[Literal["arxiv", "openalex", "openreview"]] = Field(
        default_factory=lambda: ["arxiv"], min_length=1, max_length=3)
    categories: list[str] = Field(default_factory=list, max_length=len(ARXIV_FEEDS))
    page: int = Field(default=1, ge=1, le=10)
    limit: int = Field(default=10, ge=1, le=20)

    @field_validator("providers")
    @classmethod
    def distinct(cls, providers):
        if len(set(providers)) != len(providers):
            raise ValueError("来源不能重复")
        return providers


class Browse(Contract):
    query: str = Field(default="", max_length=200, pattern=r"^[^\x00-\x1f]*$")
    sort: Literal["relevance", "recent"] = "relevance"
    limit: int = Field(default=12, ge=1, le=60)
    offset: int = Field(default=0, ge=0, le=10_000_000)


@router.get("/quality")
def quality(request: Request):
    return paper_library.quality(request.app.state.workspace.store)


@router.post("/browse")
def browse(request: Request, body: Browse):
    return paper_library.browse(request.app.state.workspace.store, **body.model_dump())


@router.put("/subscriptions")
def subscribe(request: Request, body: Subscriptions):
    store = request.app.state.workspace.store
    with store.connection() as db:
        store._set(db, "paper_subscriptions", body.categories)
    return body


async def _discover(workspace, body: Search | None):
    if workspace.refresh_lock.locked():
        raise HTTPException(409, detail="正在采集或检索，请稍后再试")
    async with workspace.refresh_lock:
        started = perf_counter()
        requested = None
        if body is None:
            requested = await asyncio.to_thread(paper_library.missing_ids, workspace.store)
            query = ""
            if requested:
                async with workspace.arxiv_gate:
                    results = [await search_provider(workspace.client, "arxiv", "", limit=len(requested),
                                                     page=1, categories=[], arxiv_ids=requested)]
            else:
                results = []
        else:
            query = body.query

            async def fetch(provider):
                gate = workspace.arxiv_gate if provider == "arxiv" else nullcontext()
                async with gate:
                    return await search_provider(workspace.client, provider, query, limit=body.limit,
                                                 page=body.page, categories=body.categories if provider == "arxiv" else [])

            results = await asyncio.gather(*(fetch(p) for p in body.providers))
            if body.page == 10:
                for status, _ in results:
                    status["has_more"] = False
        report = await asyncio.to_thread(paper_library.commit_search, workspace.store, results, query,
                                         started, requested=requested)
        if report["added"] or report["updated"]:
            if body:
                workspace.index.request()
            workspace.watches.notify()
        return report


class Supplement(Contract):
    job: str = Field(pattern=r"^[a-f0-9]{32}$")
    step: str = Field(pattern=r"^search-[123]$")
    grant: str = Field(default="", max_length=64)


@router.post("/supplement")
async def supplement(request: Request, body: Supplement):
    """Only an explicit one-time grant can send a suggested subquery to academic services."""
    workspace = request.app.state.workspace
    job = await workspace.queue.get(body.job)
    step = next((s for s in job["steps"] if s["id"] == body.step and s["tool"] == "search"), None)
    if (job["planner"] not in ("team", "adaptive") or job["status"] != "interrupted"
            or job.get("queue_state") in ("queued", "running", "cancelled") or not step or step["status"] != "failed"):
        raise HTTPException(409, detail="仅能为等待补采的子问题联网检索")
    query = step["query"].strip()
    if not 2 <= len(query) <= 160 or contains_sensitive(query) or risky_text(query):
        raise HTTPException(422, detail="此检索词不适合联网，请在论文库手动检索")
    search = Search(query=query, providers=["arxiv", "openalex"], limit=3)
    binding = body.job + body.step + search.model_dump_json()
    if not body.grant:
        return {"query": query, "providers": search.providers, "grant": workspace.research_approvals.issue(binding)}
    if not workspace.research_approvals.consume(body.grant, binding):
        raise HTTPException(403, detail="授权已使用或已过期，请重新确认")
    return await _discover(workspace, search)


@router.post("/search")
async def search(request: Request, body: Search):
    if contains_sensitive(body.query):
        raise HTTPException(422, detail="检索词疑似含有敏感信息，请移除后再试")
    return await _discover(request.app.state.workspace, body)


@router.post("/backfill")
async def backfill(request: Request, body: Contract | None = None):
    return await _discover(request.app.state.workspace, None)


class FulltextSelection(Contract):
    request_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    paper_ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")]] = Field(min_length=1, max_length=10)


@router.get("/batches")
def fulltext_batches(request: Request):
    return {"items": request.app.state.workspace.batches.list()}


@router.post("/batches", status_code=202)
async def start_batch(request: Request, body: FulltextSelection):
    return await request.app.state.workspace.batches.submit(body.paper_ids, body.request_id)


@router.post("/batches/{key}/{action}")
async def manage_batch(request: Request, key: str, action: Literal["pause", "resume", "retry"]):
    return await request.app.state.workspace.batches.change(key, action)
