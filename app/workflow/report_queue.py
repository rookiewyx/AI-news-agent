"""Single-process FIFO for reports. Restart always requires explicit consent to run."""
import asyncio
from collections import deque
from contextlib import contextmanager
import logging
import sqlite3
from typing import NamedTuple

from app.tools.research_tools import is_retryable_store_error
from app.workflow.research_jobs import RESTARTED, STOPPED, ReportError, ResearchJobs


logger = logging.getLogger(__name__)
STOP_MESSAGES = {
    "paused": "任务已暂停，可手动继续",
    "cancelled": "任务已取消，如需重新执行请新建任务",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS report_queue (
    job_id TEXT PRIMARY KEY REFERENCES research_jobs(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK(state IN ('submitted','paused','cancelled'))
)
"""


@contextmanager
def _store_errors():
    try:
        yield
    except sqlite3.OperationalError as error:
        if is_retryable_store_error(error):
            raise ReportError(503, "本地数据库正忙，请稍后刷新任务进度") from None
        raise


def _view(job, state, position=None):
    job.update(queue_state=state, queue_position=position)
    # The same interruption is stored on the job and on its unfinished step.
    # Preserve unrelated execution errors and clear stale hints when requeued.
    message = STOP_MESSAGES.get(state, "")
    for item in (job, *job["steps"]):
        if item["error"] == RESTARTED and state == "paused":
            continue
        if item["error"] in (STOPPED, RESTARTED, "任务已取消，可手动继续", *STOP_MESSAGES.values()):
            item["error"] = message
    if not job["error"]:
        job["error"] = message
    return job


async def _finish(change):
    # Disconnects cannot stop a SQLite thread. Keep the queue lock until it
    # finishes so a later cancellation cannot be overwritten by a stale write.
    task = asyncio.create_task(change)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class _Run(NamedTuple):
    worker: asyncio.Task
    finished: asyncio.Task

    def cancel(self):
        # A second cancel could interrupt the worker's checkpoint cleanup.
        if not self.worker.cancelling():
            self.worker.cancel()


class ReportQueue:
    def __init__(self, jobs: ResearchJobs, slots: asyncio.Semaphore, *, capacity=8):
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.jobs = jobs
        self.slots = slots
        self.capacity = capacity
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._waiting = deque()
        self._active: dict[str, _Run] = {}
        self._dispatcher = None

    def _recover(self):
        # A submitted row covers both waiting and executing. Only this process
        # may dispatch it, so a crash can never authorize another model call.
        with self.jobs.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
            db.execute("""DELETE FROM report_queue WHERE job_id IN
                          (SELECT id FROM research_jobs WHERE status IN ('review','approved'))""")
            db.execute("UPDATE report_queue SET state='paused' WHERE state='submitted'")

    async def start(self):
        async with self._lock:
            if self._dispatcher is None:
                await asyncio.to_thread(self._recover)
                self._dispatcher = asyncio.create_task(self._dispatch(), name="report-dispatch")

    async def close(self):
        async with self._lock:
            if self._dispatcher is None:
                return
            dispatcher, self._dispatcher = self._dispatcher, None
            dispatcher.cancel()
            self._waiting.clear()
            self._wake.clear()
            for run in self._active.values():
                run.cancel()
            finished = [run.finished for run in self._active.values()]
            try:
                await asyncio.to_thread(self._recover)
            except sqlite3.Error as error:
                logger.warning("Report shutdown checkpoint failed (%s)", type(error).__name__)
        await asyncio.gather(dispatcher, *finished, return_exceptions=True)

    def _record(self, job_id, state):
        with self.jobs.store.connection() as db:
            if state is None:
                # A write lock may outlive both the checkpoint and its fallback
                # interruption. Repair them atomically with queue cleanup, or
                # let a later read retry without stalling other queue requests.
                db.execute("PRAGMA busy_timeout=100")
                db.execute("BEGIN IMMEDIATE")
                self.jobs.interrupt_orphan(db, job_id)
                # A completed result can win the race with pause or cancel.
                db.execute("""DELETE FROM report_queue WHERE job_id=? AND (state='submitted' OR EXISTS
                              (SELECT 1 FROM research_jobs WHERE id=job_id AND result IS NOT NULL))""",
                           (job_id,))
                return
            changed = db.execute("""INSERT INTO report_queue(job_id,state)
                                    SELECT id,? FROM research_jobs
                                    WHERE id=? AND status NOT IN ('review','approved')
                                    ON CONFLICT(job_id) DO UPDATE SET state=excluded.state""", (state, job_id))
            if not changed.rowcount:
                raise ReportError(409, "简报已经生成，请刷新进度")

    def _records(self, job_id, live):
        jobs = self.jobs.list(include=live) if job_id is None else [self.jobs.get(job_id)]
        if not jobs:
            return jobs, {}
        with self.jobs.store.connection() as db:
            ids = ",".join("?" for _ in jobs)
            states = dict(db.execute(f"SELECT job_id,state FROM report_queue WHERE job_id IN ({ids})",
                                     [job["id"] for job in jobs]))
        for index, job in enumerate(jobs):
            key = job["id"]
            if key not in live and (job["status"] == "running" or states.get(key) == "submitted"):
                self._record(key, None)
                jobs[index] = self.jobs.get(key)
                if states.get(key) == "submitted":
                    states.pop(key)
        return jobs, states

    async def _read(self, job_id=None):
        live = (*self._active, *self._waiting)
        with _store_errors():
            jobs, states = await _finish(asyncio.to_thread(self._records, job_id, live))
        for job in jobs:
            key = job["id"]
            state = states.get(key)
            if not state or job["status"] in ("review", "approved"):
                continue
            position = None
            if state == "submitted":
                if key in self._waiting:
                    state, position = "queued", self._waiting.index(key) + 1
                else:
                    state = "running" if key in self._active else "paused"
            _view(job, state, position)
        return jobs

    async def get(self, job_id):
        async with self._lock:
            return (await self._read(job_id))[0]

    async def list(self):
        async with self._lock:
            return await self._read()

    def _require_open(self):
        if self._dispatcher is None:
            raise ReportError(503, "研究任务队列已关闭")

    async def _admit(self, job_id, *, immediate):
        async with self._lock:
            self._require_open()
            job = (await self._read(job_id))[0]
            if job["status"] in ("review", "approved"):
                return job
            state = job.get("queue_state")
            if state == "cancelled":
                raise ReportError(409, "研究任务已取消，请新建任务")
            if not immediate and state in ("queued", "running"):
                return job
            if job_id in self._active or job_id in self._waiting or job["status"] == "running":
                raise ReportError(409, "研究任务已提交或正在停止，请刷新进度")
            if immediate:
                if self._waiting or self.slots.locked():
                    raise ReportError(429, "助手正在处理请求，请稍后再试")
                await self.slots.acquire()
            elif len(self._waiting) >= self.capacity:
                raise ReportError(429, "研究任务队列已满，请稍后再试")
            try:
                with _store_errors():
                    await _finish(asyncio.to_thread(self._record, job_id, "submitted"))
            except BaseException as error:
                if immediate:
                    self.slots.release()
                if isinstance(error, asyncio.CancelledError):
                    # The write completed, but no worker will receive this job.
                    await asyncio.to_thread(self._record, job_id, "paused")
                raise
            if immediate:
                return self._launch(job_id)
            self._waiting.append(job_id)
            self._wake.set()
            return _view(job, "queued", len(self._waiting))

    async def enqueue(self, job_id):
        return await self._admit(job_id, immediate=False)

    async def run_now(self, job_id):
        admitted = await self._admit(job_id, immediate=True)
        if isinstance(admitted, dict):
            return admitted
        try:
            await asyncio.shield(admitted.finished)
        except asyncio.CancelledError:
            admitted.cancel()
            await admitted.finished
            raise
        with _store_errors():
            return await self.get(job_id) if admitted.worker.cancelled() else admitted.worker.result()

    async def pause(self, job_id):
        return await _finish(self._stop(job_id, "paused"))

    async def cancel(self, job_id):
        return await _finish(self._stop(job_id, "cancelled"))

    async def _stop(self, job_id, state):
        async with self._lock:
            self._require_open()
            job = (await self._read(job_id))[0]
            if job.get("queue_state") == "cancelled" and state != "cancelled":
                raise ReportError(409, "研究任务已取消，请新建任务")
            with _store_errors():
                await asyncio.to_thread(self._record, job_id, state)
            if job_id in self._waiting:
                self._waiting.remove(job_id)
                if not self._waiting:
                    self._wake.clear()
            active = self._active.get(job_id)
            if active:
                active.cancel()
        if active:
            await active.finished
        return await self.get(job_id)

    async def _dispatch(self):
        while True:
            await self._wake.wait()
            await self.slots.acquire()
            launched = False
            try:
                async with self._lock:
                    # The head may have been paused while all slots were busy.
                    if self._waiting:
                        self._launch(self._waiting.popleft())
                        launched = True
                    if not self._waiting:
                        self._wake.clear()
            finally:
                if not launched:
                    self.slots.release()

    def _launch(self, job_id):
        worker = asyncio.create_task(self.jobs.run(job_id), name=f"report-{job_id}")
        # A task cancelled before its first instruction cannot run a finally block.
        finished = asyncio.create_task(self._settle(job_id, worker))
        self._active[job_id] = _Run(worker, finished)
        return self._active[job_id]

    async def _settle(self, job_id, worker):
        try:
            await worker
        except asyncio.CancelledError:
            pass
        except Exception as error:
            logger.warning("Report worker failed (%s)", type(error).__name__)
        finally:
            async with self._lock:
                self._active.pop(job_id)
                self.slots.release()
                try:
                    await asyncio.to_thread(self._record, job_id, None)
                except sqlite3.Error as error:
                    logger.warning("Report cleanup failed (%s)", type(error).__name__)
