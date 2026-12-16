"""Fault injection at the shared model boundary, no remote credentials."""
import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from app.agent.agent_runtime import EVENT_LIMIT, Execution, ExecutionLimits
from app.agent.assistant import Assistant, Question
from app.agent.harness_runtime import HarnessResult, HarnessRunError, HarnessRuntime, InvocationMeter, normalize_usage
from app.improvement.experience import experience_summary
from app.observability.telemetry import Tracing
from app.storage.store import Store
from app.tools.radar_mcp import make_server
from app.tools.research_tools import MAX_CALLS
from app.workflow.research_jobs import ReportSpec, ResearchJobs


def result(text, tokens=5):
    return HarnessResult(text, [], [], 1, tokens)


def model(*replies):
    return SimpleNamespace(configuration_error="", model="fixture", run=AsyncMock(side_effect=replies))


DRAFT = json.dumps({"claims": [{"text": "private draft", "references": [
    {"number": 1, "quote": "统一快速回答和深度推理"}]}]}, ensure_ascii=False)
SUPPORTED = '{"supported":[true]}'


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "execution.sqlite3")

    def reports(self, harness, **kwargs):
        jobs = ResearchJobs(self.store, Assistant(self.store, harness, **kwargs))
        jobs.initialize()
        return jobs

    def test_limits_cannot_raise_tool_ceiling_or_accept_invalid_settings(self):
        with patch.dict("os.environ", {"RADAR_BUDGET_TOOLS": "0", "RADAR_BUDGET_TOKENS": "800"}):
            limits = ExecutionLimits.from_env()
            self.assertEqual((limits.tools, limits.tokens), (0, 800))
        for value in ("-1", str(MAX_CALLS + 1), "None", "1.5"):
            with patch.dict("os.environ", {"RADAR_BUDGET_TOOLS": value}), self.assertRaises(ValueError):
                ExecutionLimits.from_env()
        with self.assertRaises(ValidationError):
            ExecutionLimits(model_calls=True)

    async def test_ordinary_turn_clamps_output_and_hides_unverified_answer_on_stop(self):
        harness = model(result(DRAFT, 25))
        assistant = Assistant(self.store, harness, limits=ExecutionLimits(tokens=20, tools=0))
        reply = await assistant.run(Question(question="GPT-5"))
        self.assertEqual(reply["mode"], "本地检索")
        self.assertNotIn("private draft", json.dumps(reply, ensure_ascii=False))
        self.assertIn("预算", reply["reason"])
        self.assertEqual(reply["execution"]["blocked"], "tokens")
        self.assertEqual(reply["execution"]["tokens"], 25)
        self.assertEqual(reply["execution"]["status"], "fallback")
        self.assertEqual(harness.run.await_count, 1)
        sent = harness.run.await_args.kwargs
        self.assertNotIn("database", sent)
        self.assertEqual(sent["max_tokens"], 20)
        self.assertEqual(reply["execution"], self.store.runs()[0]["details"]["execution"])
        signals = {s["code"] for s in experience_summary(self.store)["signals"]}
        self.assertIn("budget_blocked", signals)
        self.assertNotIn("verifier_unavailable", signals)

    async def test_report_budget_spans_planning_verification_and_restart(self):
        harness = model(result('{"queries":["GPT-5"]}'), result(DRAFT), result(SUPPORTED))
        jobs = self.reports(harness, limits=ExecutionLimits(model_calls=2))
        key = jobs.create(ReportSpec(topic="GPT-5", request_id="a", planner="model"))["id"]
        stopped = await jobs.run(key)
        self.assertEqual((stopped["status"], stopped["stage"]), ("interrupted", "verify"))
        self.assertEqual(stopped["execution"]["blocked"], "model_calls")
        self.assertEqual(stopped["execution"]["tokens"], 10)
        self.assertEqual(stopped["execution"]["model_calls"], 2)
        self.assertNotIn("private draft", json.dumps(stopped))
        self.assertEqual([s["code"] for s in experience_summary(self.store)["signals"]], ["budget_blocked"])
        self.assertFalse(self.store.runs())
        again = await self.reports(harness, limits=ExecutionLimits(model_calls=2)).run(key)
        self.assertEqual(again["execution"]["blocked"], "model_calls")
        self.assertEqual(harness.run.await_count, 2)
        ready = await self.reports(harness, limits=ExecutionLimits(model_calls=3)).run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual(ready["tokens"], 15)
        self.assertEqual(ready["execution"]["model_calls"], 3)
        self.assertNotEqual(ready["run_id"], stopped["execution"]["run_id"])
        self.assertEqual(ready["execution"], self.store.runs()[0]["details"]["execution"])
        self.assertIn(("draft", "reused"), [(e["stage"], e["status"]) for e in ready["execution"]["events"]])
        self.assertNotIn("private draft", json.dumps(self.store.runs()))

    async def test_inflight_reservation_survives_cancel_and_never_replans_on_restart(self):
        started = asyncio.Event()

        async def stall(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        harness = model()
        harness.run.side_effect = stall
        jobs = self.reports(harness, limits=ExecutionLimits(model_calls=1))
        key = jobs.create(ReportSpec(topic="GPT-5", request_id="b", planner="model"))["id"]
        task = asyncio.create_task(jobs.run(key))
        await asyncio.wait_for(started.wait(), timeout=4)
        reserved = jobs.get(key)["execution"]
        self.assertEqual((reserved["model_calls"], reserved["status"]), (1, "running"))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(jobs.get(key)["execution"]["status"], "interrupted")
        resumed = await self.reports(harness, limits=ExecutionLimits(model_calls=1)).run(key)
        self.assertEqual(resumed["plan_source"], "local")
        self.assertEqual(resumed["execution"]["blocked"], "model_calls")
        harness.run.assert_awaited_once()

    async def test_subscribers_are_read_only_and_failures_isolated_per_turn(self):
        seen = {}

        def broken(_, event):
            event.stage = "draft"

        def capture(run_id, event):
            seen.setdefault(run_id, []).append(event)

        assistant = Assistant(self.store, hooks=(broken, capture))
        with self.assertLogs("app.agent.agent_runtime", level="WARNING") as logs:
            replies = await asyncio.gather(*(assistant.run(Question(question=q)) for q in ("private one", "private two")))
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(len(seen), 2)
        for reply in replies:
            execution = reply["execution"]
            self.assertEqual(execution["hook_errors"], 1)
            events = seen[reply["run_id"]]
            self.assertEqual([e.seq for e in events], list(range(1, len(events) + 1)))
            self.assertEqual([(e.stage, e.status) for e in events if e.stage == "run"],
                             [("run", "started"), ("run", "completed")])
            self.assertNotIn("private", json.dumps(execution))

    async def test_local_report_records_both_excerpt_and_confirmed_sources(self):
        async def invalid_hook(_, event):
            self.fail("an async hook must not be scheduled")

        jobs = self.reports(None, hooks=(invalid_hook,))
        key = jobs.create(ReportSpec(topic="GPT-5", request_id="local"))["id"]
        with self.assertLogs("app.agent.agent_runtime", level="WARNING"):
            report = await jobs.run(key)
        run = report["execution"]
        self.assertEqual((run["model_calls"], run["hook_errors"]), (0, 1))
        self.assertEqual([(e["stage"], e["status"]) for e in run["events"][-2:]],
                         [("excerpt", "completed"), ("sources", "completed")])

    async def test_closing_stream_cancels_execution_once_and_does_not_log_success(self):
        observed = []
        assistant = Assistant(self.store, hooks=(lambda _, e: observed.append(e),))
        stream = assistant.stream(Question(question="GPT-5"))
        await anext(stream)
        await stream.aclose()
        self.assertEqual([e.status for e in observed if e.stage == "run"], ["started", "cancelled"])
        self.assertFalse(self.store.runs())

    async def test_cancelled_model_does_not_turn_into_a_successful_local_answer(self):
        events = []
        assistant = Assistant(self.store, model(asyncio.CancelledError()), hooks=(lambda _, e: events.append(e),))
        with self.assertRaises(asyncio.CancelledError):
            await assistant.run(Question(question="GPT-5"))
        self.assertEqual([e.status for e in events if e.stage == "run"], ["started", "cancelled"])
        self.assertFalse(self.store.runs())

    async def test_disconnect_during_run_commit_keeps_observers_and_database_in_sync(self):
        events = []
        assistant = Assistant(self.store, hooks=(lambda _, e: events.append(e),))
        entered = asyncio.Event()
        release = Event()
        log = self.store.log
        loop = asyncio.get_running_loop()

        def slow_commit(*args):
            loop.call_soon_threadsafe(entered.set)
            self.assertTrue(release.wait(5))
            log(*args)

        with patch.object(self.store, "log", side_effect=slow_commit):
            task = asyncio.create_task(assistant.run(Question(question="GPT-5")))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        saved, = self.store.runs()
        self.assertEqual(saved["details"]["execution"]["status"], "completed")
        self.assertEqual([e.status for e in events if e.stage == "run"], ["started", "completed"])

    async def test_report_timeout_before_and_after_commit_always_uses_durable_state(self):
        for field, committed in (("snapshot", False), ("result", False), ("result", True)):
            with self.subTest(field=field, committed=committed):
                jobs = self.reports(None)
                key = jobs.create(ReportSpec(topic="GPT-5", request_id=field + str(committed)))["id"]
                checkpoint = jobs._checkpoint

                def race(*args, **kwargs):
                    if field not in kwargs:
                        return checkpoint(*args, **kwargs)
                    if committed:
                        checkpoint(*args, **kwargs)
                    raise TimeoutError()

                with patch.object(jobs, "_checkpoint", side_effect=race):
                    view = await jobs.run(key)
                if committed:
                    self.assertEqual(view["status"], "review")
                    self.assertEqual(view["execution"]["status"], "completed")
                else:
                    self.assertEqual(view["status"], "interrupted")
                    self.assertEqual(view["execution"]["blocked"], "time")
                    self.assertEqual(view["stage"], "collect" if field == "snapshot" else "verify")
                    self.assertFalse(view["answer"])
                self.assertEqual((await jobs.run(key))["status"], "review")

    async def test_cancelled_report_uses_known_tokens_without_publishing_a_draft(self):
        harness = model()

        async def cancel(*args, **kwargs):
            kwargs["meter"].latest = (1, normalize_usage(8))
            raise asyncio.CancelledError()

        harness.run.side_effect = cancel
        jobs = self.reports(harness, limits=ExecutionLimits(tokens=8))
        key = jobs.create(ReportSpec(topic="GPT-5", request_id="partial"))["id"]
        with self.assertRaises(asyncio.CancelledError):
            await jobs.run(key)
        view = jobs.get(key)
        self.assertEqual(view["execution"]["tokens"], 8)
        self.assertFalse(view["answer"])
        self.assertEqual((await jobs.run(key))["execution"]["blocked"], "tokens")
        harness.run.assert_awaited_once()

    async def test_limit_survives_mcp_reconnect_and_invalid_call_consumes_budget(self):
        path = self.store.path.with_suffix(".json")
        path.write_text(json.dumps({"database": str(self.store.path), "demo": True, "evidence": [],
                                    "trace": [], "tool_limit": 1}), encoding="utf-8")
        first = await make_server(path).call_tool("search_news", {"days": True})
        self.assertEqual(first.structuredContent["code"], "invalid_arguments")
        second = await make_server(path).call_tool("search_news", {})
        self.assertEqual(second.structuredContent["code"], "budget_exhausted")
        self.assertEqual(second.structuredContent["remaining_calls"], 0)

    async def test_meter_keeps_usage_on_sdk_failure_without_double_counting(self):
        subscription = MagicMock()
        sdk = MagicMock()
        sdk.start_session.return_value.id = "one"
        sdk.client.subscribe_session_notifications.return_value.__enter__.return_value = subscription

        def event(kind, **data):
            return SimpleNamespace(method="session.event", payload={
                "sessionId": "one", "event": {"type": kind, "data": data}})

        subscription.next.side_effect = [
            event("step/start"), event("request/usage", usage={"total_tokens": 12}),
            event("step/end", usage={"total_tokens": 12}), event("step/start"),
            event("llm/usage", usage={"input": 1, "output": 2}), OSError("disconnected"),
        ]
        meter = InvocationMeter()
        with self.assertRaises(OSError):
            HarnessRuntime._collect(sdk, "private", None, 2, Event(), meter)
        self.assertEqual(meter.latest, (2, normalize_usage(15, {"input": 1, "output": 2})))

        async def interrupted(*args, **kwargs):
            kwargs["meter"].latest = meter.latest
            raise HarnessRunError("unavailable")

        harness = model()
        harness.run.side_effect = interrupted
        run = Execution(ExecutionLimits(tokens=15))
        for _ in range(2):
            with self.assertRaises(HarnessRunError):
                await run.invoke(harness, "draft", "private", "private")
        self.assertEqual((run.record().requests, run.record().tokens, run.blocked), (2, 15, "tokens"))
        harness.run.assert_awaited_once()

    async def test_expired_deadline_and_event_bound(self):
        harness = model()
        run = Execution(ExecutionLimits())
        for _ in range(EVENT_LIMIT + 3):
            run.emit("search", "started")
        run.deadline = 0
        with self.assertRaises(HarnessRunError):
            await run.invoke(harness, "draft", "", "")
        self.assertEqual(len(run.record().events), EVENT_LIMIT)
        self.assertEqual(run.record().blocked, "time")
        harness.run.assert_not_awaited()

    @unittest.skipUnless(find_spec("opentelemetry") and find_spec("opentelemetry.sdk"), "optional telemetry")
    async def test_report_hooks_share_trace_and_never_export_topic_or_draft(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        jobs = self.reports(model(result(DRAFT), result(SUPPORTED)), tracing=Tracing(provider))
        key = jobs.create(ReportSpec(topic="GPT-5", request_id="trace"))["id"]
        done = await jobs.run(key)
        spans = exporter.get_finished_spans()
        self.assertEqual({f"{s.context.trace_id:032x}" for s in spans}, {done["trace_id"]})
        report = next(s for s in spans if s.name == "radar.report")
        self.assertIn("radar.freeze", [event.name for event in report.events])
        self.assertEqual(report.events[-1].attributes["radar.status"], "completed")
        for raw in ("GPT-5", "private draft"):
            self.assertNotIn(raw, str([e.attributes for s in spans for e in s.events]))
