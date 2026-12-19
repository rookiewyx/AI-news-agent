"""Single-workspace evaluation, gated human decisions and append-only release history."""
import asyncio
from datetime import datetime
from hashlib import sha256
import json
import logging
from threading import Event

from pydantic import BaseModel, ConfigDict, Field

from app.improvement.experience import experience_summary
from app.improvement.policy_replay import Backend, optimize
from app.ingestion.catalog import SHANGHAI
from app.paths import APP_DIR
from app.retrieval.retrieval_policy import DEFAULT, POLICIES, describe, proposals


logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS policy_experiments (
    id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL,
    signature TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','blocked','approved','rejected','stale')),
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS policy_history (
    revision INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
    action TEXT NOT NULL, label TEXT NOT NULL, stack TEXT NOT NULL,
    signature TEXT NOT NULL, experiment_id INTEGER REFERENCES policy_experiments(id)
);
"""


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)


class Review(Revision):
    experiment_id: int = Field(ge=1)


class Conflict(Exception):
    pass


def _now():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


_POLICY_SOURCES = (
    "improvement/policy_replay.py", "retrieval/retrieval_policy.py", "retrieval/evidence_guard.py",
    "retrieval/query_plan.py", "retrieval/retrieval.py", "retrieval/reranker.py",
    "retrieval/vector_index.py", "improvement/evaluate_holdout.py", "ingestion/catalog.py", "storage/store.py",
    "storage/papers.py", "ingestion/model_releases.py",
)

# One exact relocation only. Never refresh this hash for later code changes.
# Keep existing approvals and pending reviews without rewriting the audit log.
_RELOCATED_SOURCE_SHA256 = "2798da8f552ac80fdd9c12faf89b0df5ffe1f2db33eca43a0388b88d1eb34941"
_PRE_MOVE_SIGNATURES = {
    "BM25": "5797e7fbdcae105197cd510c95d1c122b55e3b9f93dbe292e76c0fab61060885",
    "BM25 + 轻量重排": "8a0c54ceab83267da3bb27f928369016de3a1934dd3cabd3b028fabb56a035d7",
    "BM25 + BGE": "2e515498b06a60cf64329d25a55a20839390233cb799a6aa15eea07a44f947e8",
    "混合检索": "065838eee74de6b3b5a66d48a2978eee1fe3f01c5d3bf1db5399f7852f850448",
    "混合检索 + 轻量重排": "cb1d17d49770b5d8517bd0b26b6f2ce6072c494f3020d6ed51c876d430574439",
    "混合检索 + BGE": "e74facff604d4e95688796d392b57e7cca135dfb607a0a8af4a17dd703fa6782",
}


def _signature(backend):
    source = b"".join((APP_DIR / name).read_bytes().replace(b"\r\n", b"\n") for name in _POLICY_SOURCES)
    if sha256(source).hexdigest() == _RELOCATED_SOURCE_SHA256 and backend.label in _PRE_MOVE_SIGNATURES:
        return _PRE_MOVE_SIGNATURES[backend.label]
    return sha256(backend.label.encode() + source).hexdigest()


def _state(db):
    last = db.execute("SELECT revision,stack,signature FROM policy_history ORDER BY revision DESC LIMIT 1").fetchone()
    return (last[0], json.loads(last[1]), last[2]) if last else (0, [DEFAULT], "")


def _latest(db):
    row = db.execute("SELECT * FROM policy_experiments ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        return {**json.loads(row["result"]), "id": row["id"], "status": row["status"],
                "revision": row["revision"], "created_at": row["created_at"], "signature": row["signature"]}


class Improvement:
    def __init__(self, store):
        self.store = store
        self.backend = Backend.from_store(store)
        self.signature = _signature(self.backend)
        self._lock = asyncio.Lock()
        self._stop = Event()
        self._task = None
        self._error = ""

    def initialize(self):
        with self.store.connection() as db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            revision, stack, signature = _state(db)
            db.execute("UPDATE policy_experiments SET status='stale' WHERE status='pending' AND signature<>?",
                       (self.signature,))
            # A policy validated on a different implementation or backend must
            # not silently become the default of a new deployment.
            if stack != [DEFAULT] and signature != self.signature:
                self._record(db, revision + 1, "reset", DEFAULT, [DEFAULT], None)

    def _record(self, db, revision, action, policy, stack, experiment_id):
        db.execute("""INSERT INTO policy_history(revision,created_at,action,label,stack,signature,experiment_id)
                      VALUES (?,?,?,?,?,?,?)""",
                   (revision, _now(), action, describe(policy)["label"], json.dumps(stack),
                    self.signature, experiment_id))

    def current(self):
        with self.store.connection() as db:
            revision, stack, signature = _state(db)
        if signature == self.signature and stack[-1] in POLICIES and Backend.from_store(self.store) == self.backend:
            return stack[-1], revision
        return DEFAULT, revision

    def _view(self):
        with self.store.connection() as db:
            db.execute("BEGIN")
            revision, stack, _ = _state(db)
            latest = _latest(db)
            history = db.execute("""SELECT revision,created_at,action,label,experiment_id FROM policy_history
                                    ORDER BY revision DESC LIMIT 10""").fetchall()
        changed = Backend.from_store(self.store) != self.backend
        return dict(revision=revision, active=describe(DEFAULT if changed else stack[-1]), experiment=latest,
                    restart_required=changed,
                    rollback=describe(stack[-2]) if len(stack) > 1 else None,
                    history=[dict(row) for row in history], experience=experience_summary(self.store))

    def _running(self):
        return self._task is not None and not self._task.done()

    async def view(self):
        async with self._lock:
            result = await asyncio.to_thread(self._view)
            return dict(result, error=self._error, running=self._running())

    def _check(self):
        if self._running():
            raise Conflict("已有离线评测正在执行")
        if self._stop.is_set():
            raise Conflict("工作区正在关闭")
        if Backend.from_store(self.store) != self.backend:
            raise Conflict("检索配置已变更，请重启工作区后重新评测")

    async def evaluate(self, request):
        async with self._lock:
            self._check()
            view = await asyncio.to_thread(self._view)
            if request.revision != view["revision"]:
                raise Conflict("策略已变更，请刷新后再试")
            if (view["experiment"] or {}).get("status") == "pending":
                raise Conflict("请先审核上一组候选")
            self._error = ""
            self._task = asyncio.create_task(self._run(view), name="policy-replay")
            return dict(view, running=True, error="")

    async def _run(self, view):
        try:
            result = await asyncio.to_thread(optimize, self.backend, view["active"]["id"],
                                             view["experience"]["priority"], stop=self._stop)
            async with self._lock:
                if not self._stop.is_set():
                    await asyncio.to_thread(self._save, view["revision"], result)
        except InterruptedError:
            if not self._stop.is_set():
                self._error = "评测被中断，未修改策略"
        except Exception as exc:
            logger.warning("Policy replay failed (%s)", type(exc).__name__)
            self._error = "离线评测失败，请检查本地检索模型、评测文件和数据库后重试。当前策略未变更。"

    def _save(self, revision, result):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current, stack, _ = _state(db)
            if revision != current or stack[-1] != result["baseline"]["id"]:
                raise Conflict("过期的评测结果")
            status = "pending" if result["winner"] else "blocked"
            db.execute("""INSERT INTO policy_experiments(revision,signature,created_at,status,result)
                          VALUES (?,?,?,?,?)""",
                       (revision, self.signature, _now(), status, json.dumps(result, ensure_ascii=False)))

    def _decide(self, action, request):
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            revision, stack, _ = _state(db)
            if revision != request.revision:
                raise Conflict("策略已变更，请刷新后再试")
            if action == "rollback":
                if len(stack) < 2:
                    raise Conflict("没有可回滚的版本")
                stack.pop()
                policy, experiment_id = stack[-1], None
                db.execute("UPDATE policy_experiments SET status='stale' WHERE status='pending'")
            elif action in ("approve", "reject"):
                experiment = _latest(db)
                if (not experiment or experiment["status"] != "pending"
                        or experiment["id"] != request.experiment_id or experiment["revision"] != revision
                        or experiment["signature"] != self.signature or experiment["baseline"]["id"] != stack[-1]):
                    raise Conflict("候选已过期或没有待审核的评测")
                winner = experiment["winner"]
                if (not winner or winner["blockers"] or winner not in experiment["candidates"]
                        or winner["id"] not in proposals(stack[-1], experiment["priority"])):
                    raise Conflict("候选没有通过回归检查")
                policy, experiment_id = winner["id"], experiment["id"]
                if action == "approve":
                    stack.append(policy)
                db.execute("UPDATE policy_experiments SET status=? WHERE id=?",
                           ("approved" if action == "approve" else "rejected", experiment_id))
            else:
                raise ValueError("Unknown action")
            self._record(db, revision + 1, action, policy, stack, experiment_id)

    async def decide(self, action, request):
        async with self._lock:
            self._check()
            await asyncio.to_thread(self._decide, action, request)
            self._error = ""
            return dict(await asyncio.to_thread(self._view), running=False, error="")

    async def close(self):
        self._stop.set()
        if self._task:
            await self._task
