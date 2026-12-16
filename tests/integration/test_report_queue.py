"""Offline queue lifecycle checks with temporary databases and no model calls."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from app.agent.assistant import Assistant
from app.storage.store import Store
from app.workflow.report_queue import ReportQueue
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs


class ReportQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "queue.sqlite3")
        self.assistant = Assistant(self.store)
        self.jobs = ResearchJobs(self.store, self.assistant)
        self.jobs.initialize()
        self.slots = asyncio.BoundedSemaphore(1)
        self.queue = ReportQueue(self.jobs, self.slots, capacity=2)
        self.entered = asyncio.Event()

    async def asyncSetUp(self):
        await self.queue.start()
        self.addAsyncCleanup(self.queue.close)

    async def block(self, *args, **kwargs):
        self.entered.set()
        await asyncio.Event().wait()

    def create(self, key):
        return self.jobs.create(ReportSpec(topic="Agent", request_id=key))["id"]

    async def assert_error(self, code, call):
        with self.assertRaises(ReportError) as exc:
            await call
        self.assertEqual(exc.exception.status_code, code)

    async def settled(self, job_id):
        async with asyncio.timeout(5):
            while (job := await self.queue.get(job_id)).get("queue_state") in ("queued", "running"):
                await asyncio.sleep(0.01)
        return job

    async def test_bounded_fifo_deduplicates_and_paused_work_rejoins_at_tail(self):
        first, second, third = (self.create(str(i)) for i in range(3))
        self.assertEqual(await self.queue.list(), self.jobs.list())
        with patch.object(self.jobs, "run", wraps=self.jobs.run) as run:
            async with self.slots:
                submitted = await asyncio.gather(*[self.queue.enqueue(first) for _ in range(4)])
                self.assertEqual([job["queue_position"] for job in submitted], [1] * 4)
                self.assertEqual((await self.queue.enqueue(second))["queue_position"], 2)
                await self.assert_error(429, self.queue.enqueue(third))
                await self.assert_error(429, self.queue.run_now(third))
                await self.assert_error(409, self.queue.run_now(second))
                self.assertEqual((await self.queue.pause(first))["queue_state"], "paused")
                self.assertEqual((await self.queue.get(second))["queue_position"], 1)
                self.assertEqual((await self.queue.enqueue(first))["queue_position"], 2)
                run.assert_not_called()
            self.assertEqual((await self.settled(first))["status"], "review")
            self.assertEqual(await self.queue.enqueue(second), self.jobs.get(second))
            self.assertEqual([call.args[0] for call in run.await_args_list], [second, first])

    async def test_pause_running_then_resume_without_retrieval(self):
        job_id = self.create("resume")
        with patch.object(self.assistant, "run", side_effect=self.block) as model:
            await self.queue.enqueue(job_id)
            await asyncio.wait_for(self.entered.wait(), 5)
            self.assertEqual((await self.queue.enqueue(job_id))["queue_state"], "running")
            await self.assert_error(409, self.queue.run_now(job_id))
            paused = await self.queue.pause(job_id)
            model.assert_awaited_once()
        self.assertEqual((paused["status"], paused["queue_state"]), ("interrupted", "paused"))
        self.assertIn("已暂停", paused["error"])
        self.assertIn(paused["error"], [step["error"] for step in paused["steps"]])
        self.assertTrue(paused["sources"])
        self.assertFalse(self.slots.locked())
        with patch.object(self.store, "find", side_effect=AssertionError("Unexpected retrieval")):
            resumed = await self.queue.enqueue(job_id)
            self.assertEqual(resumed["error"], "")
            self.assertFalse(any(step["error"] for step in resumed["steps"]))
            review = await self.settled(job_id)
        self.assertEqual(review["sources"], paused["sources"])
        self.assertEqual(review["status"], "review")
        self.assertEqual(await self.queue.run_now(job_id), review)
        await self.assert_error(409, self.queue.cancel(job_id))
        await self.assert_error(409, self.queue.pause(job_id))

    async def test_cancel_is_terminal_for_queued_and_sync_runs_even_after_restart(self):
        running, queued = self.create("running"), self.create("queued")
        with patch.object(self.assistant, "run", side_effect=self.block):
            sync = asyncio.create_task(self.queue.run_now(running))
            await asyncio.wait_for(self.entered.wait(), 5)
            self.assertEqual((await self.queue.enqueue(running))["queue_state"], "running")
            await self.queue.enqueue(queued)
            self.assertEqual((await self.queue.cancel(queued))["status"], "pending")
            stopped = await self.queue.cancel(running)
            self.assertEqual(stopped["status"], "interrupted")
            self.assertIn("已取消", stopped["error"])
            self.assertNotIn("继续", stopped["error"])
            self.assertIn(stopped["error"], [step["error"] for step in stopped["steps"]])
            self.assertEqual((await sync)["queue_state"], "cancelled")
        await self.queue.close()
        self.jobs.initialize()
        await self.queue.start()
        for job_id in (running, queued):
            self.assertEqual((await self.queue.get(job_id))["queue_state"], "cancelled")
            self.assertEqual((await self.queue.cancel(job_id))["queue_state"], "cancelled")
            await self.assert_error(409, self.queue.pause(job_id))
            await self.assert_error(409, self.queue.enqueue(job_id))
            await self.assert_error(409, self.queue.run_now(job_id))

    async def test_two_slots_shared_with_assistant_and_old_live_jobs_remain_visible(self):
        first, second, third = (self.create(str(i)) for i in range(3))
        recent = [await asyncio.to_thread(self.create, f"new-{i}") for i in range(20)]
        await self.queue.close()
        slots = asyncio.BoundedSemaphore(2)
        queue = ReportQueue(self.jobs, slots)
        await queue.start()
        self.addAsyncCleanup(queue.close)
        started = {key: asyncio.Event() for key in (first, second, third)}

        async def hold(job_id):
            started[job_id].set()
            await asyncio.Event().wait()

        with patch.object(self.jobs, "run", side_effect=hold):
            async with slots:  # One assistant request occupies a shared slot.
                await queue.enqueue(first)
                await asyncio.wait_for(started[first].wait(), 5)
                await queue.enqueue(second)
                await queue.enqueue(third)
                jobs = await queue.list()
                self.assertEqual([job["id"] for job in jobs], recent[::-1] + [third, second, first])
                self.assertEqual([job["queue_state"] for job in jobs[-3:]], ["queued", "queued", "running"])
                self.assertFalse(started[second].is_set())
            await asyncio.wait_for(started[second].wait(), 5)
            self.assertFalse(started[third].is_set())
            await queue.pause(first)
            await asyncio.wait_for(started[third].wait(), 5)
            await queue.close()
        async with slots:
            self.assertFalse(slots.locked())

    async def test_shutdown_quiesces_workers_and_slot_waiter_without_auto_resume(self):
        running, queued = self.create("running"), self.create("queued")
        with patch.object(self.assistant, "run", side_effect=self.block):
            await self.queue.enqueue(running)
            await asyncio.wait_for(self.entered.wait(), 5)
            await self.queue.enqueue(queued)
            await asyncio.wait_for(self.queue.close(), 5)
        self.assertFalse(self.slots.locked())
        await self.assert_error(503, self.queue.enqueue(queued))
        self.jobs.initialize()
        with patch.object(self.jobs, "run") as run:
            await self.queue.start()
            self.assertEqual([job["queue_state"] for job in await self.queue.list()], ["paused"] * 2)
            self.assertEqual((await self.queue.get(running))["status"], "interrupted")
            self.assertEqual((await self.queue.get(queued))["status"], "pending")
            run.assert_not_called()

    async def test_crash_recovery_discards_stale_submissions_and_completed_markers(self):
        running, waiting, done = (self.create(str(i)) for i in range(3))
        await self.queue.close()
        self.jobs._claim(running, "crashed")
        await self.jobs.run(done)
        with self.store.connection() as db:
            db.executemany("INSERT INTO report_queue(job_id,state) VALUES (?,'submitted')",
                           [(running,), (waiting,), (done,)])
        self.jobs.initialize()
        with patch.object(self.jobs, "run") as run:
            await self.queue.start()
            self.assertEqual(await self.queue.get(done), self.jobs.get(done))
            self.assertEqual((await self.queue.get(running))["queue_state"], "paused")
            self.assertEqual((await self.queue.get(waiting))["queue_state"], "paused")
            run.assert_not_called()

    async def test_disconnect_during_admission_cannot_overwrite_later_cancellation(self):
        job_id = self.create("disconnect")
        loop = asyncio.get_running_loop()
        resume = Event()
        record = self.queue._record

        def slow_write(key, state):
            if state == "submitted":
                loop.call_soon_threadsafe(self.entered.set)
                self.assertTrue(resume.wait(5))
            if state == "cancelled":
                with self.store.connection() as db:
                    row = db.execute("SELECT state FROM report_queue WHERE job_id=?", (key,)).fetchone()
                    self.assertEqual(row["state"], "paused")
            record(key, state)

        with patch.object(self.queue, "_record", side_effect=slow_write), patch.object(self.jobs, "run") as run:
            sync = asyncio.create_task(self.queue.run_now(job_id))
            await asyncio.wait_for(self.entered.wait(), 5)
            sync.cancel()
            cancel = asyncio.create_task(self.queue.cancel(job_id))
            try:
                await asyncio.sleep(0)
                self.assertFalse(sync.done())
            finally:
                resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await sync
            self.assertEqual((await cancel)["queue_state"], "cancelled")
            run.assert_not_called()
        self.assertFalse(self.slots.locked())
        await self.assert_error(409, self.queue.enqueue(job_id))

    async def test_write_lock_outliving_worker_recovers_from_committed_snapshot(self):
        job_id = self.create("locked")
        connect = self.store.connection
        blocked = asyncio.Event()

        @contextmanager
        def quick_connection():
            with connect() as db:
                db.execute("PRAGMA busy_timeout=20")
                yield db

        async def draft(*args, session, **kwargs):
            self.entered.set()
            await blocked.wait()
            await session.save_draft("This write must fail")

        with patch.object(self.store, "connection", quick_connection), \
                patch.object(self.assistant, "run", side_effect=draft) as model:
            sync = asyncio.create_task(self.queue.run_now(job_id))
            await asyncio.wait_for(self.entered.wait(), 5)
            saved = await self.queue.get(job_id)
            self.assertEqual(saved["status"], "running")
            self.assertTrue(saved["sources"])
            with connect() as writer:
                writer.execute("BEGIN IMMEDIATE")
                with self.assertLogs(level="WARNING"):
                    blocked.set()
                    await self.assert_error(503, sync)
                self.assertEqual(self.jobs.get(job_id)["status"], "running")
                self.assertFalse(self.slots.locked())
                await self.assert_error(503, self.queue.get(job_id))
            repaired, = await self.queue.list()
            self.assertEqual((repaired["status"], repaired["stage"]), ("interrupted", "draft"))
            self.assertEqual(repaired["sources"], saved["sources"])
            self.assertNotIn("queue_state", repaired)
            self.assertNotIn("running", [step["status"] for step in repaired["steps"]])
            model.assert_awaited_once()
        with patch.object(self.store, "find", side_effect=AssertionError("Unexpected retrieval")):
            await self.queue.enqueue(job_id)
            review = await self.settled(job_id)
        self.assertEqual(review["status"], "review")
        self.assertEqual(review["snapshot_at"], saved["snapshot_at"])

    async def test_settle_and_admission_repair_orphans_but_leave_direct_workers_alone(self):
        failed, retry, direct = (self.create(str(i)) for i in range(3))
        busy = sqlite3.OperationalError("database is locked")
        with patch.object(self.jobs, "_checkpoint", side_effect=busy), \
                patch.object(self.jobs, "_cancel", side_effect=busy), self.assertLogs(level="WARNING"):
            await self.assert_error(503, self.queue.run_now(failed))
        self.assertEqual(self.jobs.get(failed)["status"], "interrupted")
        self.jobs._claim(retry, "abandoned")
        self.assertEqual((await self.queue.run_now(retry))["status"], "review")
        with patch.object(self.assistant, "run", side_effect=self.block):
            task = asyncio.create_task(self.jobs.run(direct))
            try:
                await asyncio.wait_for(self.entered.wait(), 5)
                self.assertEqual((await self.queue.get(direct))["status"], "running")
                await self.assert_error(409, self.queue.enqueue(direct))
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_sync_disconnect_and_worker_error_release_slots(self):
        job_id = self.create("sync")
        with patch.object(self.assistant, "run", side_effect=self.block):
            sync = asyncio.create_task(self.queue.run_now(job_id))
            await asyncio.wait_for(self.entered.wait(), 5)
            sync.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await sync
        self.assertEqual(self.jobs.get(job_id)["status"], "interrupted")
        self.assertFalse(self.slots.locked())
        await self.assert_error(404, self.queue.enqueue("missing"))
        with patch.object(self.jobs, "run", side_effect=RuntimeError("executor failed")):
            with self.assertLogs("app.workflow.report_queue", "WARNING"):
                await self.queue.enqueue(job_id)
                await self.settled(job_id)
        self.assertFalse(self.slots.locked())
        self.assertEqual((await self.queue.run_now(job_id))["status"], "review")
