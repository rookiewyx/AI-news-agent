"""Serial, explicitly requested arXiv downloads with a checkpoint for each paper."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import sqlite3
from uuid import uuid4

from app.ingestion.paper_text import PaperError, PaperRateLimit, _source, fetch_selected
from app.security.content import risky_evidence


log = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS fulltext_batches (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
    items TEXT NOT NULL, message TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS one_fulltext_worker ON fulltext_batches((1))
    WHERE status IN ('running', 'pausing');
"""
ACTIVE = ("running", "pausing")


def _load(row):
    if row is None:
        raise PaperError(404, "未找到全文批次")
    return dict(row) | {"items": json.loads(row["items"])}


def _save(db, job):
    db.execute("UPDATE fulltext_batches SET status=?, items=?, message=? WHERE id=?",
               (job["status"], json.dumps(job["items"], ensure_ascii=False), job["message"], job["id"]))


def _busy(db):
    if db.execute("SELECT 1 FROM fulltext_batches WHERE status IN ('running','pausing')").fetchone():
        raise PaperError(409, "已有全文批次在运行，请先暂停或等待结束")


def _selection(db, ids):
    if not 1 <= len(ids) <= 10 or len(ids) != len(set(ids)):
        raise PaperError(422, "请选取 1 至 10 篇不同的 arXiv 论文")
    items = []
    for key in ids:
        if not db.execute("SELECT 1 FROM articles WHERE id=? AND demo=0", (key,)).fetchone():
            raise PaperError(422, "请只选择已入库的真实 arXiv 论文")
        source, number = _source(db, key)
        title = source["title"]
        if risky_evidence({"title": title}):
            title = "arXiv " + number
        items.append(dict(id=key, arxiv_id=number, title=title, revision=source["revision"],
                          status="pending", attempts=0, reason="", retryable=False, format=""))
    return items


class FulltextBatches:
    """Single-instance application. Never hold a database transaction over HTTP or parsing."""

    def __init__(self, store, client, paper_lock, gate, *, on_change=None):
        self.store, self.client = store, client
        self.paper_lock, self.gate = paper_lock, gate
        self.control = asyncio.Lock()
        self.dispatches = set()
        self.task = None
        self.on_change = on_change

    def initialize(self):
        with self.store.connection() as db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT * FROM fulltext_batches WHERE status IN ('running','pausing')"):
                job = _load(row)
                for item in job["items"]:
                    if item["status"] == "running":
                        # A document commit can precede the batch checkpoint. Resume checks the cache.
                        item["status"] = "pending"
                job.update(status="paused", message="上次解析中断，请手动继续。")
                _save(db, job)

    def list(self):
        with self.store.connection() as db:
            return [_load(r) for r in db.execute("""
                SELECT * FROM fulltext_batches
                WHERE status <> 'completed' OR rowid IN (
                    SELECT rowid FROM fulltext_batches ORDER BY rowid DESC LIMIT 5)
                ORDER BY status IN ('running','pausing') DESC, rowid DESC""")]

    def _create(self, ids, request_id, validate=None):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM fulltext_batches WHERE request_id=?", (request_id,)).fetchone()
            if existing:
                job = _load(existing)
                if [item["id"] for item in job["items"]] != ids:
                    raise PaperError(409, "该请求编号已用于其他论文")
                if validate:
                    validate(db, job["items"], replay=True)
                return job, False
            _busy(db)
            job = dict(id=uuid4().hex, request_id=request_id, status="running",
                       items=_selection(db, ids), message="")
            if validate:
                validate(db, job["items"], replay=False)
            db.execute("INSERT INTO fulltext_batches(id,request_id,status,items) VALUES (?,?,'running',?)",
                       (job["id"], request_id, json.dumps(job["items"], ensure_ascii=False)))
            return job, True

    def _change(self, key, action, result=None):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job = _load(db.execute("SELECT * FROM fulltext_batches WHERE id=?", (key,)).fetchone())
            items, status = job["items"], job["status"]
            if action == "pause":
                if status == "running":
                    job.update(status="pausing", message="完成当前论文后暂停。")
            elif action in ("resume", "retry"):
                _busy(db)
                if action == "resume" and status != "paused":
                    raise PaperError(409, "只能继续已暂停的批次")
                if action == "retry":
                    failed = [i for i in items if i["status"] == "failed" and i["retryable"]]
                    if status != "completed" or not failed:
                        raise PaperError(409, "批次未结束或没有可重试的论文")
                    for item in failed:
                        item.update(status="pending", retryable=False, reason="")
                job.update(status="running", message="")
                # Keep a resumed older batch visible after its last item completes.
                db.execute("UPDATE fulltext_batches SET rowid=(SELECT max(rowid)+1 FROM fulltext_batches) WHERE id=?",
                           (key,))
            elif action == "advance" and status in ACTIVE:
                if result:
                    index, changes, limited = result
                    items[index].update(changes)
                    if limited:
                        job["message"] = "arXiv 暂时限流。请稍后再继续或重试。"
                        status = "pausing"
                pending = next((item for item in items if item["status"] == "pending"), None)
                if not pending:
                    job["status"] = "completed"
                    if not result or not result[2]:
                        job["message"] = ""
                elif status == "pausing":
                    job["status"] = "paused"
                    if not result or not result[2]:
                        job["message"] = "已暂停，可手动继续。"
                else:
                    pending["status"] = "running"
            _save(db, job)
            return job

    async def _dispatch(self, action, args):
        async with self.control:
            if action == "create":
                job, start = await asyncio.to_thread(self._create, *args)
            else:
                job = await asyncio.to_thread(self._change, *args)
                start = action in ("resume", "retry")
            if start:
                self.task = asyncio.create_task(self._work(job["id"]))
            return job

    async def _command(self, action, *args):
        # An HTTP disconnect must not split the SQLite commit from starting the worker.
        task = asyncio.create_task(self._dispatch(action, args))
        self.dispatches.add(task)
        task.add_done_callback(self.dispatches.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Retrieve errors from a detached command even if its HTTP caller has gone.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            raise

    async def submit(self, ids, request_id, *, validate=None):
        return await self._command("create", ids, request_id, validate)

    async def change(self, key, action):
        return await self._command(action, key, action)

    async def _fetch(self, item):
        try:
            async with self.paper_lock:
                doc, cached = await fetch_selected(self.store, self.client, item["id"], gate=self.gate,
                                                   expected=(item["arxiv_id"], item["revision"]))
            return dict(status="cached" if cached else "done", format=doc["format"],
                        attempts=item["attempts"] + int(not cached)), False
        except PaperError as error:
            reason = error.detail
            temporary = error.status_code in (502, 503)
            limited = isinstance(error, PaperRateLimit)
        except (sqlite3.Error, OSError, TimeoutError):
            reason, temporary, limited = "本地解析服务暂时不可用", True, False
        attempts = item["attempts"] + 1
        return dict(status="failed", attempts=attempts, reason=reason, retryable=temporary and attempts < 2), limited

    async def _work(self, key):
        result = None
        changed = False
        try:
            while True:
                job = await asyncio.to_thread(self._change, key, "advance", result)
                if job["status"] != "running":
                    return
                index = next(i for i, item in enumerate(job["items"]) if item["status"] == "running")
                changes, limited = await self._fetch(job["items"][index])
                changed |= changes["status"] == "done"
                result = index, changes, limited
        except Exception as exc:
            log.warning("Full-text worker interrupted (%s)", type(exc).__name__)
            await asyncio.to_thread(self.initialize)
        finally:
            if changed and self.on_change:
                self.on_change()

    async def close(self):
        if self.dispatches:
            await asyncio.gather(*self.dispatches, return_exceptions=True)
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            await asyncio.to_thread(self.initialize)
