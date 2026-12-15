"""Local research reports with a durable evidence checkpoint and manual approval."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from urllib.parse import quote
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from assistant import Assistant, Question
from catalog import SHANGHAI
from query_plan import DENSE_ONLY_MAX_DISTANCE
from research_tools import cite
from store import Store


logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS research_jobs (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL, days INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','running','interrupted','review','approved')),
    attempt TEXT, snapshot_at TEXT, snapshot TEXT, result TEXT, error TEXT NOT NULL DEFAULT '',
    CHECK((status='running') = (attempt IS NOT NULL)),
    CHECK((status IN ('review','approved')) = (result IS NOT NULL))
)
"""


class ReportSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: str = Field(min_length=1, max_length=160, pattern=r"^[^\x00-\x1f]+$")
    days: int = Field(default=7, ge=0, le=365)
    request_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


class ReportError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _read(db, job_id):
    row = db.execute("SELECT * FROM research_jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ReportError(404, "找不到研究任务")
    return row


def _view(row):
    # The next step follows from the last committed artifact. There is no separate
    # progress counter which could disagree with the persisted evidence.
    job = {k: row[k] for k in ("id", "topic", "days", "created_at", "updated_at", "status", "snapshot_at", "error")}
    stage = row["status"] if row["result"] else ("draft" if row["snapshot"] else "collect")
    result = json.loads(row["result"]) if row["result"] else {"answer": "", "mode": "", "reason": ""}
    return dict(job, stage=stage, sources=cite(json.loads(row["snapshot"] or "[]")), **result)


def _plain(text):
    # Keep numeric citations legible in the raw file without enabling embedded
    # Markdown links, images or HTML from untrusted feeds.
    escaped = re.sub(r"([\\\x60*_{}\[\]()<>#+!|~&=])", r"\\\1", text)
    return re.sub(r"\\\[(\d+)\\\]", r"[\1]", escaped)


def _local_time(value):
    return datetime.fromisoformat(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M") if value else "未知"


def _period(job):
    if job["sources"][0]["demo"]:
        return "历史样例，不代表近期发布"
    return f"近 {job['days']} 天发布或更新" if job["days"] else "全部时间"


class ResearchJobs:
    def __init__(self, store: Store, assistant: Assistant):
        self.store = store
        self.assistant = assistant

    def initialize(self):
        # Single-process workspace. Recovery never triggers another model call.
        with self.store.connection() as db:
            db.execute(SCHEMA)
            db.execute("""UPDATE research_jobs SET status='interrupted', attempt=NULL, updated_at=?,
                          error='服务已重启，请手动继续任务' WHERE status='running'""", (_now(),))

    def create(self, spec: ReportSpec):
        now = _now()
        with self.store.connection() as db:
            db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status)
                          VALUES (?,?,?,?,?,?,'pending') ON CONFLICT(request_id) DO NOTHING""",
                       (uuid4().hex, spec.request_id, spec.topic, spec.days, now, now))
            row = db.execute("SELECT * FROM research_jobs WHERE request_id=?", (spec.request_id,)).fetchone()
            if (row["topic"], row["days"]) != (spec.topic, spec.days):
                raise ReportError(409, "此请求编号已用于其他研究条件")
            return _view(row)

    def get(self, job_id):
        with self.store.connection() as db:
            return _view(_read(db, job_id))

    def list(self):
        with self.store.connection() as db:
            return [_view(row) for row in db.execute("SELECT * FROM research_jobs ORDER BY rowid DESC LIMIT 20")]

    def _claim(self, job_id, attempt):
        with self.store.connection() as db:
            db.execute("""UPDATE research_jobs SET status='running', attempt=?, updated_at=?, error=''
                          WHERE id=? AND status IN ('pending','interrupted')""", (attempt, _now(), job_id))
            row = _read(db, job_id)
            if row["status"] == "running" and row["attempt"] != attempt:
                raise ReportError(409, "该研究任务正在运行")
            return row

    def _collect(self, row, attempt):
        now = datetime.now(timezone.utc)
        demo = self.store.demo_mode()
        window = {}
        if row["days"] and not demo:
            window = {"after": (now - timedelta(days=row["days"])).isoformat(timespec="seconds"),
                      "before": (now + timedelta(seconds=1)).isoformat(timespec="seconds")}
        articles = self.store.find(demo=demo, query=row["topic"], dense_query=row["topic"],
                                   dense_only_max_distance=DENSE_ONLY_MAX_DISTANCE,
                                   include_updates=True, limit=5, **window)
        if not articles:
            return None
        stamp = now.astimezone(SHANGHAI).isoformat(timespec="seconds")
        with self.store.connection() as db:
            saved = db.execute("""UPDATE research_jobs SET snapshot=?, snapshot_at=?, updated_at=?
                                  WHERE id=? AND attempt=?""",
                               (json.dumps(articles, ensure_ascii=False), stamp, stamp, row["id"], attempt))
            if not saved.rowcount:
                raise ReportError(409, "任务已中断，请重新查看进度")
            return _read(db, row["id"])

    def _finish(self, job_id, attempt, *, result=None, error=""):
        # An old thread completing after cancellation cannot overwrite a later run.
        status = "review" if result else "interrupted"
        payload = json.dumps(result, ensure_ascii=False) if result else None
        with self.store.connection() as db:
            db.execute("""UPDATE research_jobs SET status=?, result=?, error=?, updated_at=?, attempt=NULL
                          WHERE id=? AND attempt=?""", (status, payload, error, _now(), job_id, attempt))
            return _view(_read(db, job_id))

    async def run(self, job_id):
        attempt = uuid4().hex
        claim = asyncio.create_task(asyncio.to_thread(self._claim, job_id, attempt))
        try:
            row = await asyncio.shield(claim)
            if row["result"]:
                return _view(row)
            if not row["snapshot"]:
                row = await asyncio.to_thread(self._collect, row, attempt)
                if row is None:
                    return await asyncio.to_thread(self._finish, job_id, attempt,
                                                   error="没有匹配的资料，请采集后重试，或扩大时间范围再新建任务")
            job = _view(row)
            prompt = Question(question=(
                f"请整理「{job['topic']}」的专题研究简报。资料范围为{_period(job)}，截至{job['snapshot_at']}。"
                "选择至多三篇切题的资料，比较方法、结果或局限，每条结论都要有原文支持。"
                "区分首发与修订，不能从更新时间推断首发时间。证据不足时少选，不要凑数。"
            ))
            reply = await self.assistant.run(prompt, snapshot=json.loads(row["snapshot"]))
            if not reply["answer"].strip() or not reply["evidence"] or any(
                    source not in job["sources"] for source in reply["evidence"]):
                return await asyncio.to_thread(self._finish, job_id, attempt, error="未能确认简报来源，请重试")
            result = {k: reply[k] for k in ("answer", "mode", "reason", "tokens", "model_requests", "duration_ms",
                                           "run_id", "trace_id", "model", "prompt_version") if k in reply}
            return await asyncio.to_thread(self._finish, job_id, attempt, result=result)
        except asyncio.CancelledError:
            # A cancelled await does not stop a running SQLite call. Let claim finish first.
            await claim
            await asyncio.to_thread(self._finish, job_id, attempt, error="任务已取消，可手动继续")
            raise
        except ReportError:
            raise
        except Exception as error:
            logger.warning("Report run interrupted (%s)", type(error).__name__)
            return await asyncio.to_thread(self._finish, job_id, attempt, error="任务中断，可从已保存的步骤继续")

    def approve(self, job_id):
        with self.store.connection() as db:
            db.execute("""UPDATE research_jobs SET status='approved', updated_at=?
                          WHERE id=? AND status='review'""", (_now(), job_id))
            row = _read(db, job_id)
            if row["status"] != "approved":
                raise ReportError(409, "请先生成并检查简报草稿")
            return _view(row)

    def export(self, job_id):
        job = self.get(job_id)
        if job["status"] != "approved":
            raise ReportError(409, "请确认草稿后再导出")
        lines = [f"# 专题研究 · {_plain(job['topic'])}", "",
                 f"资料范围为{_period(job)}。快照时间 {_local_time(job['snapshot_at'])}。文中时间均为北京时间。", "",
                 f"生成方式为{job['mode']}，已人工确认。", "", _plain(job["answer"]), "", "## 本次资料", ""]
        for row in job["sources"]:
            dates = [f"首发 {_local_time(row['published_at'])}"]
            if row["updated_at"]:
                dates.append(f"更新 {_local_time(row['updated_at'])}")
            if row["revision"]:
                dates.append(f"v{row['revision']}")
            url = quote(row["url"], safe=":/?&=%#+,;~@")
            lines.extend([f"{row['number']}. {_plain(row['title'])} · {_plain(row['source'])}  ",
                          f"   {' · '.join(dates)}  ", f"   <{url}>", ""])
            if passage := row.get("passage"):
                anchor = quote(passage["url"], safe=":/?&=%#+,;~@")
                lines.extend([f"   {_plain(passage['section'])} · {_plain(passage['locator'])}  ",
                              f"   <{anchor}>", "", f"   {_plain(passage['text'])}", ""])
        return "\n".join(lines)
