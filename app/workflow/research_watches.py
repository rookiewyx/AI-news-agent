"""Opt-in, single-process monitoring of local papers. No network or model dispatch."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
from uuid import uuid4

from app.workflow import report_diff, watch_candidates
from app.workflow.report_queue import _finish
from app.workflow.research_jobs import ReportError, _now, _read, _view


log = logging.getLogger(__name__)
MAX_WATCHES = 12
SCHEMA = """
CREATE TABLE IF NOT EXISTS research_watches (
    id TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE, topic TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, checked_at TEXT NOT NULL, message TEXT NOT NULL,
    seen TEXT NOT NULL, recommendations TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watch_versions (
    watch_id TEXT NOT NULL REFERENCES research_watches(id) ON DELETE CASCADE,
    number INTEGER NOT NULL, report_id TEXT NOT NULL REFERENCES research_jobs(id),
    PRIMARY KEY(watch_id, number), UNIQUE(watch_id, report_id)
);
"""


def _json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _watch(db, key):
    row = db.execute("SELECT * FROM research_watches WHERE id=?", (key,)).fetchone()
    if not row:
        raise ReportError(404, "找不到跟踪主题")
    return row


def _history(db, key):
    rows = db.execute("""
        SELECT v.number,v.report_id,j.created_at,
               json_extract(j.result,'$.comparison.audit.label') AS level_label,
               json_extract(j.result,'$.change') AS changes
        FROM watch_versions v JOIN research_jobs j ON j.id=v.report_id
        WHERE v.watch_id=? ORDER BY v.number DESC
    """, (key,))
    return [dict(number=r["number"], report_id=r["report_id"], created_at=r["created_at"],
                 level_label=r["level_label"], diff=json.loads(r["changes"] or "null") if r["number"] > 1 else None)
            for r in rows]


class ResearchWatches:
    """Merge change notifications and serialize updates. SQLite commits a new version and its inputs together."""

    def __init__(self, reports, slots):
        self.jobs, self.store, self.slots = reports, reports.store, slots
        self.lock = asyncio.Lock()
        self.checking = None
        self.worker = None
        self.dirty = False
        self.closed = False

    def initialize(self):
        with self.store.connection() as db:
            db.executescript(SCHEMA)

    def _list(self, key=None):
        with self.store.connection() as db:
            db.execute("BEGIN")
            rows = [_watch(db, key)] if key else db.execute("SELECT * FROM research_watches ORDER BY rowid DESC")
            downloading = {r[0].split(":")[1] for r in db.execute("""
                SELECT request_id FROM fulltext_batches WHERE request_id LIKE 'watch:%'
                AND status IN ('running','pausing')
            """)}
            return [dict(id=r["id"], topic=r["topic"], enabled=bool(r["enabled"]), checked_at=r["checked_at"],
                         message=r["message"], matched=len(json.loads(r["seen"])), versions=_history(db, r["id"]),
                         recommendations=json.loads(r["recommendations"]), updating=r["id"] in downloading)
                    for r in rows]

    async def list(self, key=None):
        items = await asyncio.to_thread(self._list, key)
        for item in items:
            item["updating"] |= item["enabled"] and (item["id"] == self.checking or
                                                      self.worker is not None and not self.worker.done())
        return items

    def _create(self, report_id):
        with self.store.connection() as db:
            row = _read(db, report_id)
            job = _view(row)
            if (not job.get("deep") or not (job.get("comparison") or
                    job["status"] == "interrupted" and job.get("stop_reason"))):
                raise ReportError(409, "请先完成一次本地深度研究或等待检索结束")
            if db.execute("SELECT 1 FROM report_queue WHERE job_id=? AND state='cancelled'", (report_id,)).fetchone():
                raise ReportError(409, "已取消的任务不能用于跟踪")
            identity = " ".join(job["topic"].casefold().split())
            existing = db.execute("SELECT id FROM research_watches WHERE identity=?", (identity,)).fetchone()
            if existing:
                return existing["id"], False
            if db.execute("SELECT count(*) FROM research_watches").fetchone()[0] >= MAX_WATCHES:
                raise ReportError(409, "最多同时保存 12 个跟踪主题")
        window, marks = watch_candidates.scan(self.store, job["topic"])
        snapshot = json.loads(row["snapshot"] or "[]")
        checked = json.loads(row["workflow"])["discovery"]["checked_ids"]
        seen = watch_candidates.baseline(window, snapshot, job["snapshot_at"], checked)
        picks = watch_candidates.recommend(window, job)
        key = uuid4().hex
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO research_watches(id,identity,topic,checked_at,message,seen,recommendations)
                          VALUES (?,?,?,?,?,?,?)""",
                       (key, identity, job["topic"], _now(), "已开始跟踪本地论文变化", _json(seen), _json(picks)))
            if job.get("comparison"):
                db.execute("INSERT INTO watch_versions VALUES (?,1,?)", (key, report_id))
        return key, seen != marks

    async def create(self, report_id):
        async with self.lock:
            key, stale = await _finish(asyncio.to_thread(self._create, report_id))
            if stale:
                self.notify()
            return (await self.list(key))[0]

    def _inputs(self, key):
        with self.store.connection() as db:
            db.execute("BEGIN")
            watch = _watch(db, key)
            if not watch["enabled"]:
                raise ReportError(409, "请先恢复跟踪")
            last = db.execute("SELECT * FROM watch_versions WHERE watch_id=? ORDER BY number DESC LIMIT 1",
                              (key,)).fetchone()
        window, marks = watch_candidates.scan(self.store, watch["topic"])
        return watch, last, window, marks

    def _baseline(self, last):
        if not last:
            return {}, []
        with self.store.connection() as db:
            job = _read(db, last["report_id"])
        return _view(job), json.loads(job["snapshot"])

    def _publish(self, key, number, topic, marks, picks, message, staged):
        now = _now()
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _watch(db, key)["enabled"]:
                return
            if staged:
                plan, result = staged["plan"], staged["result"]
                report_id = uuid4().hex
                # The private namespace cannot collide with client-provided request IDs.
                db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,
                            snapshot_at,snapshot,result,planner,workflow)
                            VALUES (?,?,?,0,?,?,'review',?,?,?,'local',?)""",
                           (report_id, f"watch:{key}:{number+1}", topic, now, now, plan.anchor,
                            _json(staged["snapshot"]), _json(result), plan.model_dump_json()))
                db.execute("INSERT INTO watch_versions VALUES (?,?,?)", (key, number+1, report_id))
                self.store._log(db, "assistant", staged["details"])
            db.execute("""UPDATE research_watches SET checked_at=?,seen=?,recommendations=?,message=?
                          WHERE id=?""", (now, _json(marks), _json(picks), message, key))

    async def _check(self, key):
        watch, last, window, marks = await asyncio.to_thread(self._inputs, key)
        number = last["number"] if last else 0
        topic, seen = watch["topic"], json.loads(watch["seen"])
        if marks == seen:
            # Avoid reading a potentially large frozen snapshot on an unchanged feed refresh.
            message = "相关论文和缓存全文没有变化" if number else "尚无足够证据，等待新论文或全文"
            picks = json.loads(watch["recommendations"])
            await _finish(asyncio.to_thread(self._publish, key, number, topic, marks, picks, message, None))
            return

        previous, snapshot = await asyncio.to_thread(self._baseline, last)
        staged, latest = None, previous
        execution = self.jobs.assistant.execution(None, report=True)
        try:
            execution.emit("search", "started")
            async with asyncio.timeout(execution.remaining()):
                selected, checked, reused = await asyncio.to_thread(
                    watch_candidates.select, self.store, topic, window, marks, seen, snapshot)
                if len(selected) < 2:
                    message = "当前有效论文不足两篇，未生成新版本"
                else:
                    proposal = await self.jobs.stage_update(topic, selected, checked, reused, execution)
                    candidate = dict(paper_ids=proposal["plan"].paper_ids,
                                     sources=proposal["snapshot"], comparison=proposal["result"]["comparison"])
                    diff = report_diff.compare(previous, candidate)
                    message = "候选资料有变，选入的证据没有变化"
                    if diff["has_changes"]:
                        latest, staged = candidate, proposal
                        if number:
                            staged["result"]["change"] = diff
                        message = f"已生成第 {number+1} 版，等待人工确认"
            picks = watch_candidates.recommend(window, latest)

            async def publish():
                await asyncio.to_thread(self._publish, key, number, topic, marks, picks, message, staged)
                execution.finish("completed")

            await _finish(publish())
        except asyncio.CancelledError:
            execution.finish("cancelled")
            raise
        except Exception:
            execution.finish("failed")
            raise

    def _set(self, key, action):
        with self.store.connection() as db:
            _watch(db, key)
            if action == "delete":
                db.execute("DELETE FROM research_watches WHERE id=?", (key,))
            elif action in ("resume", "pause"):
                db.execute("UPDATE research_watches SET enabled=?,message=? WHERE id=?",
                           (int(action == "resume"), "已恢复跟踪" if action == "resume" else "已暂停自动检查", key))
            elif action == "error":
                db.execute("UPDATE research_watches SET message=? WHERE id=?",
                           ("本次检查未完成，已保留上次结果。可手动再试。", key))

    async def manage(self, key, action, *, background=False):
        if action in ("pause", "delete"):
            async with self.lock:
                await _finish(asyncio.to_thread(self._set, key, action))
                return {"deleted": True} if action == "delete" else (await self.list(key))[0]
        async with self.slots, self.lock:
            if action == "resume":
                await _finish(asyncio.to_thread(self._set, key, action))
            self.checking = key
            try:
                await self._check(key)
            except ReportError:
                raise
            except Exception as exc:
                log.warning("Topic check failed (%s)", type(exc).__name__)
                await asyncio.to_thread(self._set, key, "error")
                raise ReportError(503, "本次检查未完成，已保留上次结果。可手动再试。") from None
            finally:
                self.checking = None
            if not background:
                return (await self.list(key))[0]

    def _enabled(self):
        with self.store.connection() as db:
            return [r[0] for r in db.execute("SELECT id FROM research_watches WHERE enabled=1")]

    def notify(self):
        """Signal only after a local commit. A single worker coalesces bursts, including changes mid-check."""
        if self.closed:
            return
        self.dirty = True
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain(), name="local-watch-checks")

    async def _drain(self):
        try:
            while self.dirty:
                self.dirty = False
                keys = await asyncio.to_thread(self._enabled)
                for key in keys:
                    try:
                        await self.manage(key, "check", background=True)
                    except ReportError:
                        # A pause/delete can win admission. Failures leave input stamps unchanged for retry.
                        continue
        except Exception as exc:
            log.warning("Watch worker interrupted (%s)", type(exc).__name__)

    async def close(self):
        self.closed = True
        if self.worker and not self.worker.done():
            self.worker.cancel()
            with suppress(asyncio.CancelledError):
                await self.worker

    async def fulltext(self, batches, key, request_id, papers):
        ids = [p.id for p in papers]

        def validate(db, items, *, replay):
            # Revalidate in the same write transaction that pins the arXiv IDs in the batch.
            watch = _watch(db, key)
            if not watch["enabled"]:
                raise ReportError(409, "请先恢复跟踪")
            if [i["revision"] for i in items] != [p.revision for p in papers]:
                raise ReportError(409, "论文版本不匹配，请重新检查主题")
            if replay:
                return
            allowed = {(p["id"], p["revision"]) for p in json.loads(watch["recommendations"])}
            seen = json.loads(watch["seen"])
            marks = watch_candidates.fingerprints(watch_candidates.records(db, ids))
            if not all((p.id, p.revision) in allowed and p.id in marks and marks[p.id] == seen.get(p.id)
                       for p in papers):
                raise ReportError(409, "推荐列表或论文版本已变化，请重新检查主题")

        async with self.lock:
            return await batches.submit(ids, f"watch:{key}:{request_id}", validate=validate)
