"""Local research reports with a durable evidence checkpoint and manual approval."""
import asyncio
from datetime import datetime
import json
import logging
import re
import sqlite3
from time import perf_counter
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.agent_runtime import Execution
from app.agent.assistant import Assistant, Question, ReportSession, ReportUnavailable
from app.ingestion.catalog import SHANGHAI
from app.retrieval.evidence_guard import alternate_query, requirements
from app.security.content import risky_evidence
from app.storage.store import Store
from app.tools.research_tools import cite, is_retryable_store_error
from app.workflow import research_team, deep_research, paper_comparison, paper_synthesis, report_diff
from app.workflow.research_plan import (
    PaperIDs, Planner, Replan, Workflow, confirmed, local_queries, make_plan, search_batch, select_sources,
)


logger = logging.getLogger(__name__)
STOPPED = "任务已停止，已保留上次保存的进度"
RESTARTED = "服务已重启，请手动继续任务"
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
    planner: Planner = "local"
    deep: bool = Field(default=False, strict=True)
    paper_ids: PaperIDs | None = None
    synthesis: Literal["local", "model"] = "local"
    request_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def check_selection(self):
        if self.planner in ("adaptive", "team") and (risky_evidence({"title": self.topic})
                or not requirements(self.topic).terms):
            raise ValueError("请使用不含敏感信息的研究主题")
        if self.deep:
            if (self.paper_ids is not None or self.planner != "local" or self.synthesis != "local"
                    or ("days" in self.model_fields_set and self.days != 0)):
                raise ValueError("深度研究仅支持全部时间的本地论文自动选取")
            if (len(local_queries(self.topic)) != 1 or not requirements(self.topic).terms
                    or risky_evidence({"title": self.topic})):
                raise ValueError("请用一个具体的技术主题作为深度研究关键词")
            self.days = 0
            return self
        if self.paper_ids is None:
            if self.synthesis != "local":
                raise ValueError("模型综合只用于指定论文的对比")
            return self
        if len(set(self.paper_ids)) != len(self.paper_ids):
            raise ValueError("请选择不同论文")
        if self.planner != "local" or ("days" in self.model_fields_set and self.days != 0):
            raise ValueError("指定论文时仅允许固定计划和全部时间")
        self.days = 0
        if risky_evidence({"title": self.topic}):
            self.topic = f"论文对比 · {len(self.paper_ids)} 篇"
        return self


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
    job = {k: row[k] for k in ("id", "topic", "days", "planner", "created_at", "updated_at",
                               "status", "snapshot_at", "error")}
    plan = Workflow.model_validate_json(row["workflow"]) if row["workflow"] else None
    progress = plan.public() if plan else {"steps": [], "plan_source": "", "plan_note": "", "plan_demo": None,
                                           "planning_ms": 0, "planning_tokens": 0, "execution": None}
    stage = row["status"] if row["result"] else ("draft" if row["snapshot"] else "collect")
    if not row["result"] and plan and plan.draft is not None:
        stage = "verify"
    result = json.loads(row["result"]) if row["result"] else {"answer": "", "mode": "", "reason": ""}
    return dict(job, stage=stage, sources=cite(json.loads(row["snapshot"] or "[]")), **progress, **result)


def _plain(text):
    # Keep numeric citations legible in the raw file without enabling embedded
    # Markdown links, images or HTML from untrusted feeds.
    escaped = re.sub(r"([\\\x60*_{}\[\]()<>#+!|~&=])", r"\\\1", text)
    return re.sub(r"\\\[(\d+)\\\]", r"[\1]", escaped)


def _local_time(value):
    return datetime.fromisoformat(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M") if value else "未知"


def _period(job):
    if job.get("deep"):
        return f"全部时间的本地论文，按主题自动选入 {len(job['paper_ids'])} 篇"
    if job.get("paper_ids"):
        return f"已选 {len(job['paper_ids'])} 篇本地论文"
    if job["sources"][0]["demo"]:
        return "历史样例，不代表近期发布"
    return f"近 {job['days']} 天发布或更新" if job["days"] else "全部时间"


class ResearchJobs:
    def __init__(self, store: Store, assistant: Assistant):
        self.store = store
        self.assistant = assistant
        self._live_attempts = set()

    def initialize(self):
        # Single-process workspace. Recovery never triggers another model call.
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(research_jobs)")}
            if "planner" not in columns:
                db.execute("ALTER TABLE research_jobs ADD COLUMN planner TEXT NOT NULL DEFAULT 'local'")
            if "workflow" not in columns:
                db.execute("ALTER TABLE research_jobs ADD COLUMN workflow TEXT")
            for row in db.execute("SELECT * FROM research_jobs WHERE status='running'").fetchall():
                self._interrupt(db, row, RESTARTED)

    @staticmethod
    def _interrupt(db, row, error, execution=None):
        saved = row["workflow"]
        if saved:
            plan = Workflow.model_validate_json(saved)
            plan.interrupt(error)
            if execution and plan.execution and plan.execution.run_id == execution.run_id:
                # Only reserved calls can have reached the provider. Merge their latest
                # metering, never a tentative step, draft, snapshot or verification result.
                if len(plan.calls) == len(execution.calls):
                    plan.calls = execution.calls
                    plan.execution = execution.record("interrupted")
                else:
                    plan.execution.status = "interrupted"
                    plan.execution.blocked = execution.blocked
            elif plan.execution and plan.execution.status == "running":
                plan.execution.status = "interrupted"
            saved = plan.model_dump_json()
        db.execute("""UPDATE research_jobs SET status='interrupted', attempt=NULL, updated_at=?, workflow=?, error=?
                      WHERE id=? AND attempt=?""", (_now(), saved, error, row["id"], row["attempt"]))

    def create(self, spec: ReportSpec):
        now = _now()
        if spec.deep:
            initial = Workflow.discover(spec.topic).model_dump_json()
        elif spec.paper_ids:
            initial = Workflow.comparison(spec.paper_ids, spec.synthesis).model_dump_json()
        else:
            initial = Workflow.build(local_queries(spec.topic)).model_dump_json() if spec.planner == "local" else None
        with self.store.connection() as db:
            created = db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,planner,workflow)
                          VALUES (?,?,?,?,?,?,'pending',?,?) ON CONFLICT(request_id) DO NOTHING""",
                       (uuid4().hex, spec.request_id, spec.topic, spec.days, now, now, spec.planner, initial))
            row = db.execute("SELECT * FROM research_jobs WHERE request_id=?", (spec.request_id,)).fetchone()
            job = _view(row)
            if ((row["topic"], row["days"], row["planner"]) != (spec.topic, spec.days, spec.planner)
                    or job.get("deep", False) != spec.deep
                    or (not spec.deep and job.get("paper_ids") != spec.paper_ids)
                    or job.get("synthesis", "local") != spec.synthesis):
                raise ReportError(409, "此请求编号已用于其他研究条件")
            if created.rowcount and spec.paper_ids:
                try:
                    paper_comparison.selected(db, spec.paper_ids)
                except paper_comparison.ComparisonError as error:
                    raise ReportError(422, str(error)) from None
            return job

    def get(self, job_id):
        with self.store.connection() as db:
            return _view(_read(db, job_id))

    def list(self, *, include=()):
        with self.store.connection() as db:
            rows = db.execute("""SELECT * FROM research_jobs
                                 WHERE rowid IN (SELECT rowid FROM research_jobs ORDER BY rowid DESC LIMIT 20)
                                    OR id IN (SELECT value FROM json_each(?))
                                 ORDER BY rowid DESC""", (json.dumps(include),))
            return [_view(row) for row in rows]

    def _claim(self, job_id, attempt):
        with self.store.connection() as db:
            db.execute("""UPDATE research_jobs SET status='running', attempt=?, updated_at=?, error=''
                          WHERE id=? AND status IN ('pending','interrupted')""", (attempt, _now(), job_id))
            row = _read(db, job_id)
            if row["status"] == "running" and row["attempt"] != attempt:
                raise ReportError(409, "该研究任务正在运行")
            return row

    def _checkpoint(self, row, plan, execution: Execution | None = None, *, snapshot=None, result=None,
                    error="", run_details=None):
        """The progress and its output commit together, fenced by the current attempt."""
        status = "review" if result is not None else "interrupted" if error else "running"
        if execution:
            outcome = "completed" if result is not None else "interrupted" if error else "running"
            plan.execution = execution.record(outcome)
            if run_details is not None:
                run_details["execution"] = plan.execution.model_dump()
        encoded = json.dumps(result, ensure_ascii=False) if result is not None else None
        articles = json.dumps(snapshot, ensure_ascii=False) if snapshot is not None else None
        with self.store.connection() as db:
            cursor = db.execute("""UPDATE research_jobs SET workflow=?, status=?, updated_at=?, error=?,
                                   attempt=?, result=?, snapshot=COALESCE(?,snapshot),
                                   snapshot_at=COALESCE(?,snapshot_at)
                                   WHERE id=? AND status='running' AND attempt=?""",
                                (plan.model_dump_json(), status, _now(), error,
                                 row["attempt"] if status == "running" else None, encoded, articles,
                                 plan.anchor if articles else None, row["id"], row["attempt"]))
            if not cursor.rowcount:
                raise ReportError(409, "任务执行权已变更，请刷新进度")
            if run_details is not None:
                self.store._log(db, "assistant", run_details)
            return _read(db, row["id"])

    def _cancel(self, job_id, attempt, message=STOPPED, *, execution=None):
        # A worker thread may have committed a step while its coroutine was cancelled.
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _read(db, job_id)
            if row["attempt"] == attempt:
                self._interrupt(db, row, message, execution)
                row = _read(db, job_id)
            return row

    def interrupt_orphan(self, db, job_id):
        """Repair a failed final write under the caller's SQLite write lock."""
        row = db.execute("""SELECT id, attempt, workflow FROM research_jobs
                            WHERE id=? AND status='running'""", (job_id,)).fetchone()
        # Direct callers of run() can bypass the HTTP queue.
        if row and row["attempt"] not in self._live_attempts:
            self._interrupt(db, row, STOPPED)

    async def _search(self, row, plan, step, execution):
        if not plan.batches:
            plan.demo = await asyncio.to_thread(self.store.demo_mode)
            plan.anchor = _now()
        for retry in range(2):
            started = step.begin()
            execution.emit("search", "retry" if retry else "started")
            await asyncio.to_thread(self._checkpoint, row, plan, execution)
            try:
                async with asyncio.timeout(25):
                    scope = plan.scope(row["days"])

                    async def collect(query):
                        stats = {}
                        rows = await asyncio.to_thread(search_batch, self.store, query, scope,
                                                       target=step.query, diagnostics=stats)
                        step.guard_decision = stats["guard_decision"]
                        step.guard_filtered += stats["guard_filtered"]
                        return rows, stats["guard_reason"]

                    revision = step.replans[0] if step.replans else None
                    rows, reason = await collect(revision.query if revision else step.query)
                    if not rows and revision is None and (alternative := alternate_query(step.query)):
                        # Persist the changed plan before performing a second read.
                        # A restart or a transient retry reuses it, never expands it again.
                        revision = Replan(query=alternative, reason=reason)
                        step.replans.append(revision)
                        execution.emit("replan", "started")
                        await asyncio.to_thread(self._checkpoint, row, plan, execution)
                        rows, _ = await collect(alternative)
                    if revision:
                        revision.hits = len(rows)
                        execution.emit("replan", "completed" if rows else "empty")
            except (sqlite3.OperationalError, TimeoutError) as error:
                step.ms += round((perf_counter() - started) * 1000)
                if not is_retryable_store_error(error):
                    raise
                if retry:
                    raise ReportUnavailable("本地检索暂不可用，已重试一次，请稍后继续") from None
                await asyncio.sleep(0.15)
                continue
            if not rows:
                step.ms += round((perf_counter() - started) * 1000)
                execution.emit("search", "empty")
                step.hits = 0
                raise ReportUnavailable("未找到这一步的资料，请补采范围内的资料后继续，或调整主题新建任务")
            plan.batches[step.id] = rows
            step.complete(started, len(rows))
            execution.emit("search", "completed")
            return await asyncio.to_thread(self._checkpoint, row, plan, execution)

    async def _compose(self, row, plan, step, execution):
        snapshot = json.loads(row["snapshot"])
        stamp = row["snapshot_at"]
        prompt = Question(question=(
            f"请整理「{row['topic']}」的专题研究简报。资料范围为{_period(_view(row))}，截至{stamp}。"
            "选择至多三篇切题的资料，比较方法、结果或局限，每条结论都要有原文支持。"
            "区分首发与修订，不能从更新时间推断首发时间。证据不足时少选，不要凑数。"
        ))
        started = step.begin()
        if not self.assistant.model_enabled and step.tool == "draft":
            step.label = "整理本地摘录"
            plan.steps[-1].label = "核对摘录来源"
        elif step.tool == "draft":
            step.label = "生成草稿"
            plan.steps[-1].label = "核验结论和来源"
        await asyncio.to_thread(self._checkpoint, row, plan, execution)

        async def save_draft(text):
            nonlocal step, started
            # Keep raw draft private. A retry must still perform the independent verifier call.
            plan.draft = text
            step.complete(started)
            step = plan.next_step()
            started = step.begin()
            await asyncio.to_thread(self._checkpoint, row, plan, execution)

        session = ReportSession(plan.draft, save_draft, execution, stamp[:10])
        try:
            reply = await self.assistant.run(prompt, snapshot=snapshot, session=session)
        except Exception:
            step.ms += round((perf_counter() - started) * 1000)
            raise
        if reply.get("mode") == "本地检索":
            execution.emit("excerpt", "completed")
        if step.tool != "verify" or not confirmed(reply, snapshot):
            execution.emit("sources", "failed")
            # Do not keep replaying a rejected candidate. Frozen sources remain usable.
            plan.draft = None
            draft = next(s for s in plan.steps if s.tool == "draft")
            if draft.status == "done":
                draft.status, draft.reused = "pending", False
            raise ReportUnavailable("未能确认简报来源，继续时将重新生成草稿")
        execution.emit("sources", "completed")
        step.complete(started, len(reply["evidence"]))
        plan.draft = None
        result = {k: reply[k] for k in ("answer", "mode", "reason", "tokens", "model_requests", "duration_ms",
                                       "run_id", "trace_id", "model", "prompt_version") if k in reply}
        return await asyncio.to_thread(self._checkpoint, row, plan, execution, result=result,
                                       run_details=session.run_details)

    async def _execute(self, row, plan, execution):
        # Completed dependencies are replayed from storage, never fetched or generated again.
        for step in plan.steps:
            step.reused = step.status == "done"
            if step.reused and (plan.paper_ids or step.tool in ("search", "freeze")):
                execution.emit("excerpt" if step.tool == "draft" else step.tool, "reused")
        if plan.paper_ids or plan.discovery:
            try:
                return await self._compare(row, plan, execution)
            except paper_comparison.ComparisonError as error:
                raise ReportUnavailable(str(error)) from None
        if plan.source in ("adaptive", "team") and not row["snapshot"]:
            if not any(plan.batches.values()):
                plan.demo = await asyncio.to_thread(self.store.demo_mode)
                plan.anchor = _now()
            await research_team.investigate(row, plan, self.assistant, execution)
            missing = [s for s in plan.steps if s.tool == "search" and not plan.batches.get(s.id)]
            if missing and (len(local_queries(row["topic"])) > 1 or not any(plan.batches.values())):
                for step in missing:
                    step.status = "failed"
                    step.error = "未找到相关资料，可确认联网补采后继续"
                raise ReportUnavailable("有子问题尚无可用证据，请补充资料后继续")
            await execution.reserve()
        while step := plan.next_step():
            if step.tool == "search":
                row = await self._search(row, plan, step, execution)
            elif step.tool == "freeze":
                started = step.begin()
                execution.emit("freeze", "started")
                await asyncio.to_thread(self._checkpoint, row, plan, execution)
                snapshot = select_sources(plan)
                step.complete(started, len(snapshot))
                plan.batches.clear()
                execution.emit("freeze", "completed")
                row = await asyncio.to_thread(self._checkpoint, row, plan, execution, snapshot=snapshot)
            else:
                return await self._compose(row, plan, step, execution)
        raise ReportUnavailable("没有可执行的步骤，请检查任务状态")

    async def _discover(self, row, plan, step, execution):
        state = plan.discovery
        for retry in range(2):
            try:
                checked, selected, audit = await asyncio.to_thread(
                    deep_research.run_round, self.store, row["topic"], state, plan.batches.get("selected", []))
                break
            except sqlite3.OperationalError as error:
                if not is_retryable_store_error(error):
                    raise
                if retry:
                    raise ReportUnavailable("本地论文库暂不可用，已重试一次，请稍后继续") from None
                step.attempts += 1
                execution.emit("search", "retry")
                await asyncio.to_thread(self._checkpoint, row, plan, execution)
                await asyncio.sleep(0.15)
        state.record(checked, selected, audit)
        if not state.stop_reason:
            plan.schedule_followup(step)
            execution.emit("replan", "completed")
        elif len(selected) < 2:
            plan.batches.clear()
            step.hits = len(checked)
            execution.emit("search", "empty")
            raise ReportUnavailable("有效论文不足两篇，请补充本地论文或解析全文后继续，将重新检索")
        else:
            plan.paper_ids = [p["id"] for p in selected]
            plan.anchor = _now()
        plan.batches["selected"] = selected
        return len(checked)

    async def _compare(self, row, plan, execution, *, save=None):
        """Normal runs checkpoint each step. Local watch updates stage before atomic publication."""
        save = save or self._checkpoint
        papers = json.loads(row["snapshot"]) if row["snapshot"] else None
        comparison = None
        while step := plan.next_step():
            started = step.begin()
            stage = "excerpt" if step.tool == "draft" else step.tool
            execution.emit(stage, "started")
            await asyncio.to_thread(save, row, plan, execution)
            freeze = None
            if step.tool == "search" and plan.discovery:
                hits = await self._discover(row, plan, step, execution)
            elif step.tool == "search":
                plan.anchor = _now()
                plan.batches["selected"] = await asyncio.to_thread(
                    paper_comparison.collect, self.store, plan.paper_ids)
                hits = len(plan.batches["selected"])
            elif step.tool == "freeze":
                papers = plan.batches["selected"]
                comparison = await asyncio.to_thread(paper_comparison.compare, papers, plan.paper_ids)
                freeze = papers
                plan.batches.clear()
                hits = len(papers)
            else:
                # Bind once per attempt, including on resume from a private draft.
                if comparison is None:
                    comparison = await asyncio.to_thread(paper_comparison.compare, papers, plan.paper_ids)
                execution.security.quarantined.evidence = sum(p["excluded"] for p in papers)
                if step.tool == "draft":
                    candidate = {"claims": [], "reason": ""}
                    if plan.synthesis == "model":
                        candidate = await paper_synthesis.draft(self.assistant, execution, comparison)
                    candidate["summary"] = paper_comparison.summarize(comparison)
                    plan.draft = json.dumps(candidate, ensure_ascii=False)
                    hits = len(comparison["papers"])
                else:
                    candidate = json.loads(plan.draft)
                    answer, assertions = paper_comparison.summary_with_evidence(comparison)
                    if candidate.get("summary") != answer:
                        raise paper_comparison.ComparisonError("本地对比草稿与冻结的资料不一致，请新建任务")
                    extra = reason = ""
                    if plan.synthesis == "model":
                        extra, reason, accepted = await paper_synthesis.verify(
                            self.assistant, execution, comparison, candidate)
                        assertions.extend(accepted)
                    comparison["assertions"] = assertions
                    if extra:
                        answer += "\n\n模型综合（已核验引文）\n" + extra
                    mode = "论文对比与模型综合" if extra else "本地论文对比"
                    if plan.discovery:
                        mode = "本地深度研究"
                    step.complete(started, len(papers))
                    execution.emit("verify", "completed")
                    plan.draft = None
                    metrics = dict(mode=mode, reason=reason, tokens=execution.tokens,
                                   model_requests=execution.requests, duration_ms=execution.elapsed(),
                                   run_id=execution.run_id,
                                   prompt_version="deep-research-v1" if plan.discovery else "paper-comparison-v1",
                                   model=getattr(self.assistant.provider, "model", "") if plan.calls else "")
                    result = dict(metrics, answer=answer, comparison=comparison)
                    details = dict(metrics, snapshot=True, citations=len(papers), calls=plan.calls,
                                   usage=execution.usage, runtime=self.assistant.runtime if plan.calls else "local",
                                   request_mode="research")
                    return await asyncio.to_thread(save, row, plan, execution, result=result,
                                                   run_details=details)
            step.complete(started, hits)
            execution.emit(stage, "completed")
            row = await asyncio.to_thread(save, row, plan, execution, snapshot=freeze)
        raise ReportUnavailable("论文对比缺少可执行步骤，请检查任务状态")

    async def stage_update(self, topic, selected, checked, reused, execution):
        """A watch cannot inherit a planner, prompts, model synthesis or approval from its source."""
        plan = Workflow.discover(topic)
        plan.note = f"持续跟踪 · 重新检查 {checked} 篇，复用 {reused} 篇未变化的论文"
        plan.anchor = _now()
        plan.paper_ids = [r["id"] for r in selected]
        plan.batches["selected"] = selected
        step = plan.steps[0]
        step.label = "核对本地论文更新"
        started = step.begin()
        step.complete(started, checked)
        step.ms = execution.elapsed()
        execution.emit("search", "completed")

        def stage(row, plan, execution, *, snapshot=None, result=None, run_details=None):
            if snapshot is not None:
                row["snapshot"] = snapshot
            if result is not None:
                audit = result["comparison"]["audit"]
                plan.discovery.rounds.append(deep_research.Round(
                    number=1, focus=step.label, checked=checked, selected=len(selected), gaps=audit["gaps"]))
                plan.discovery.stop_reason = "已完成本次增量检查，等待下一次资料变化"
                plan.execution = execution.record("completed")
                run_details["execution"] = plan.execution.model_dump()
                row.update(plan=plan, result=result, details=run_details)
            return row

        return await self._compare({"snapshot": None}, plan, execution, save=stage)

    @staticmethod
    def _load_plan(row):
        if row["workflow"]:
            plan = Workflow.model_validate_json(row["workflow"])
            if plan.discovery and plan.discovery.stop_reason and not plan.paper_ids:
                # The last attempt exhausted its local candidates before freezing a pair.
                return Workflow.discover(row["topic"])
            return plan
        if row["snapshot"]:
            # Legacy two-stage reports already froze all their sources.
            plan = Workflow.build([row["topic"]], note="沿用升级前保存的资料快照")
            for step in plan.steps[:2]:
                step.status = "done"
            return plan
        return Workflow.build(local_queries(row["topic"]))

    async def _attempt(self, row, plan, execution):
        lock = asyncio.Lock()

        async def reserve():
            async with lock:
                # Parallel workers never mutate a checkpoint while a thread serializes it.
                frozen = plan.model_copy(deep=True)
                frozen.execution = execution.record()
                await asyncio.to_thread(self._checkpoint, row, frozen)

        execution.reserve = reserve
        try:
            async with asyncio.timeout(execution.remaining()):
                if row["planner"] in ("adaptive", "team") and plan.source == "local" and not row["snapshot"]:
                    await research_team.plan_tasks(row, plan, self.assistant, execution)
                    await reserve()
                if not row["workflow"] and not row["snapshot"] and row["planner"] == "model":
                    await make_plan(row["topic"], plan, self.assistant, execution)
                    await reserve()
                return await self._execute(row, plan, execution)
        except ReportError:
            raise
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                execution.blocked = "time"
            level = logging.INFO if isinstance(exc, (ReportUnavailable, TimeoutError)) else logging.WARNING
            logger.log(level, "Report run interrupted (%s)", type(exc).__name__)
            message = str(exc) if isinstance(exc, ReportUnavailable) else "任务中断，可从已保存的步骤继续"
            if execution.blocked:
                hint = "，请从检查点继续" if execution.blocked == "time" else "，请检查预算设置后再继续"
                message = execution.message + hint
            if not isinstance(exc, ReportUnavailable) or execution.blocked == "time":
                # Timeout can race a worker committing the snapshot or the final result.
                # Recover under the write lock and honor a completion that won the race.
                return await asyncio.to_thread(self._cancel, row["id"], row["attempt"], message,
                                               execution=execution)
            plan.interrupt(message)
            return await asyncio.to_thread(self._checkpoint, row, plan, execution, error=message)
        finally:
            execution.reserve = None

    async def run(self, job_id):
        attempt = uuid4().hex
        claim = asyncio.create_task(asyncio.to_thread(self._claim, job_id, attempt))
        self._live_attempts.add(attempt)
        try:
            try:
                row = await asyncio.shield(claim)
            except asyncio.CancelledError:
                await claim
                await asyncio.to_thread(self._cancel, job_id, attempt)
                raise
            if row["result"]:
                return _view(row)
            plan = self._load_plan(row)
            with self.assistant.tracing.span("radar.report") as span:
                execution = self.assistant.execution(span, calls=plan.calls, report=True)
                try:
                    saved = await self._attempt(row, plan, execution)
                except asyncio.CancelledError:
                    saved = await asyncio.to_thread(self._cancel, job_id, attempt, execution=execution)
                    execution.finish("completed" if saved["result"] else "cancelled")
                    raise
                except Exception:
                    execution.finish("failed")
                    raise
                execution.finish("completed" if saved["result"] else "interrupted")
                return _view(saved)
        finally:
            self._live_attempts.discard(attempt)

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
                 f"生成方式为{job['mode']}，已人工确认。", "", _plain(job["answer"]), ""]
        if job.get("change"):
            lines.extend(report_diff.markdown(job["change"], _plain))
        if job.get("deep"):
            lines.extend(deep_research.markdown(job, _plain))
        if job.get("comparison"):
            lines.extend(paper_comparison.markdown(job, _plain, _local_time))
        lines.extend(["## 本次资料", ""])
        for row in job["sources"]:
            dates = [f"首发 {_local_time(row['published_at'])}"]
            if row["updated_at"]:
                dates.append(f"更新 {_local_time(row['updated_at'])}")
            if row["revision"]:
                dates.append(f"v{row['revision']}")
            address = paper_comparison.source_url(row) if job.get("comparison") else row["url"]
            url = quote(address, safe=":/?&=%#+,;~@")
            lines.extend([f"{row['number']}. {_plain(row['title'])} · {_plain(row['source'])}  ",
                          f"   {' · '.join(dates)}  ", f"   <{url}>", ""])
            if passage := row.get("passage"):
                anchor = quote(passage["url"], safe=":/?&=%#+,;~@")
                lines.extend([f"   {_plain(passage['section'])} · {_plain(passage['locator'])}  ",
                              f"   <{anchor}>", "", f"   {_plain(passage['text'])}", ""])
        return "\n".join(lines)
