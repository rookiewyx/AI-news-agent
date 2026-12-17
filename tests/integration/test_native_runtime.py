"""No live credentials. Exercise provider boundaries, the real tool store and the SSE consumer."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.agent.agent_runtime import Execution, ExecutionLimits
from app.agent.assistant import Assistant, Question
from app.agent.model_runtime import InvocationMeter, ModelRunError, configured_runtime
from app.agent.openai_runtime import OpenAICompatibleRuntime
from app.api import create_app
from app.security.privacy import MASK, RedactedStream, redact_payload
from app.storage.store import Store
from app.tools.research_tools import RetrievalScope
from eval.evaluate_runtime import completion, reply
from tests.fixtures.models import local_model

QUESTION = Question(question="找一篇资料")
GENERAL = Question(mode="general", question="请简述")
CLAIM = {"text": "DeepSeek-R1 研究了强化学习。", "references": [
    {"number": 1, "quote": "涉及强化学习、冷启动数据和推理基准"}]}


def frame(text, finish=None, **extra):
    return ("data: " + json.dumps({"choices": [{"finish_reason": finish,
                                                "delta": {"content": text, "reasoning_content": "private-thought"}}],
                                   **extra}) + "\n\n").encode()


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(root) / "fixture.db")
        self.requests = []

    async def runtime(self, handler):
        async def respond(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fake")
            payload = json.loads(request.content)
            self.requests.append(payload)
            return await handler(payload)

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        return OpenAICompatibleRuntime(client, "fake", model="main", fast_model="fast")

    async def test_research_tools_verification_and_early_claim_before_repair(self):
        release = asyncio.Event()

        async def handler(body):
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertNotIn("stream", body)
            step = len(self.requests)
            if step == 1:
                self.assertEqual([x["function"]["name"] for x in body["tools"]], ["search_news"])
                return httpx.Response(200, json=reply("/chat/completions", body))
            if step == 2:
                result = json.loads(body["messages"][-1]["content"])
                self.assertEqual(result["code"], "ok")
                self.assertNotIn("saved", result["evidence"][0])
                self.assertNotIn("tools", body)
                claims = [CLAIM, {"text": "未通过的草稿", "references": CLAIM["references"]}]
                return httpx.Response(200, json=completion(json.dumps({"claims": claims})))
            self.assertNotIn("tools", body)
            if step == 3:
                return httpx.Response(200, json=completion('{"supported":[true,false]}'))
            await release.wait()
            return httpx.Response(200, json=completion('{"claims":[]}'))

        assistant = Assistant(self.store, await self.runtime(handler), limits=ExecutionLimits(tools=1))
        stream = assistant.stream(QUESTION)
        async with asyncio.timeout(8):
            events = []
            async for event in stream:
                events.append(event)
                if event["event"] == "token":
                    self.assertIn("证据 [1]", event["text"])
                    release.set()
        self.assertNotIn("未通过的草稿", json.dumps(events, ensure_ascii=False))
        answer = events[-1]["result"]
        self.assertEqual(answer["answer"], "".join(e.get("text", "") for e in events))
        self.assertEqual([b["model"] for b in self.requests], ["main", "main", "fast", "main"])
        self.assertEqual((answer["model_requests"], answer["tokens"], answer["execution"]["tools"]), (4, 264, 1))
        self.assertEqual(answer["calls"][1]["model"], "fast")
        self.assertEqual(answer["runtime"], "deepseek-native")

    async def test_authorized_exploration_uses_individual_queries_then_verifies(self):
        from unittest.mock import Mock
        from app.ingestion.catalog import Source, make_article

        rows = [make_article(Source("test", "Synthetic", "", "papers"), name, summary,
                             f"https://example.invalid/{i}", "2025-01-01") for i, (name, summary) in enumerate([
                                 ("Orion", "Orion uses the RiverBench benchmark"),
                                 ("RiverBench", "The suite contains 400 samples")])]
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, rows)], 0, "test")
        memory = Mock()
        memory.context.return_value = [{"title": "private", "content": "never-send-this"}]
        memory.suggest.return_value = None

        async def handler(body):
            step = len(self.requests)
            self.assertNotIn("never-send-this", json.dumps(body))
            if step == 1:
                self.assertIn("search_news", body["messages"][0]["content"])
                self.assertEqual(json.loads(body["messages"][1]["content"])["request"]["local_evidence"], [])
            if step <= 2:
                query = ("Orion", "RiverBench")[step-1]
                calls = [{"id": f"s{step}", "type": "function", "function": {
                    "name": "search_news", "arguments": json.dumps({"query": query, "days": 0})}}]
                return httpx.Response(200, json=completion(None, calls=calls, finish="tool_calls"))
            if step == 3:
                self.assertNotIn("tools", body)
                claim = {"text": "Orion 采用的测试集有 400 个样本。", "references": [
                    {"number": 1, "quote": "Orion uses the RiverBench benchmark"},
                    {"number": 2, "quote": "The suite contains 400 samples"}]}
                return httpx.Response(200, json=completion(json.dumps({"claims": [claim]})))
            return httpx.Response(200, json=completion('{"supported":[true],"answers_question":true}'))

        assistant = Assistant(self.store, await self.runtime(handler), memory=memory, limits=ExecutionLimits(tools=2))
        def initial_miss(plan, hybrid, diagnostics):
            diagnostics.update(guard_decision="abstain", guard_reason="missing_target", policy_id="standard")
            return []

        with patch.object(assistant, "_research_search", side_effect=initial_miss):
            result = await assistant.run(Question(question="Orion 采用的测试集包含多少个样本？"))
        self.assertEqual(result["mode"], "模型回答")
        self.assertEqual([e["title"] for e in result["evidence"]], ["Orion", "RiverBench"])
        self.assertEqual(result["execution"]["tools"], 2)
        self.assertTrue(result["trace"][0]["exploring"])
        self.assertNotIn("RiverBench", json.dumps(self.store.runs()))

    async def test_low_support_exploration_cannot_publish_an_invented_reference(self):
        async def handler(body):
            self.assertEqual([t["function"]["name"] for t in body["tools"]], ["search_news"])
            return httpx.Response(200, json=completion(json.dumps({"claims": [CLAIM]})))

        assistant = Assistant(self.store, await self.runtime(handler), limits=ExecutionLimits(tools=1))
        def initial_miss(plan, hybrid, diagnostics):
            diagnostics.update(guard_decision="abstain", guard_reason="low_support", policy_id="standard")
            return []

        with patch.object(assistant, "_research_search", side_effect=initial_miss):
            result = await assistant.run(Question(question="语义记忆中的向量检索"))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result["evidence"], [])
        self.assertNotIn("强化学习", result["answer"])
        self.assertIn("补查", result["reason"])

    async def test_joint_answer_withheld_until_one_repair_and_reaudit(self):
        second = dict(CLAIM, text="还涉及冷启动数据。")
        async def handler(body):
            step = len(self.requests)
            if step == 1:
                return httpx.Response(200, json=completion(json.dumps({"claims": [CLAIM]})))
            if step == 2:
                return httpx.Response(200, json=completion('{"supported":[true],"answers_question":false}'))
            if step == 3:
                self.assertNotIn("tools", body)
                return httpx.Response(200, json=completion(json.dumps({"claims": [second]})))
            self.assertEqual(step, 4)
            self.assertEqual(len(json.loads(body["messages"][-1]["content"])["claims"]), 2)
            return httpx.Response(200, json=completion('{"supported":[true,true],"answers_question":true}'))

        assistant = Assistant(self.store, await self.runtime(handler))
        events = []
        async for event in assistant.stream(Question(question="DeepSeek-R1 涉及什么方法和数据？")):
            if event["event"] == "token":
                self.assertEqual(len(self.requests), 4)
            events.append(event)
        result = events[-1]["result"]
        self.assertIn(CLAIM["text"], result["answer"])
        self.assertIn(second["text"], result["answer"])
        self.assertEqual(len(self.requests), 4)

    async def test_still_off_topic_after_joint_audit_never_emits_pending_facts(self):
        async def handler(body):
            step = len(self.requests)
            if step in (1, 3):
                item = CLAIM if step == 1 else dict(CLAIM, text="涉及冷启动。")
                return httpx.Response(200, json=completion(json.dumps({"claims": [item]})))
            self.assertIn(step, (2, 4))
            verdict = {"supported": [True] * (step // 2), "answers_question": False}
            return httpx.Response(200, json=completion(json.dumps(verdict)))

        assistant = Assistant(self.store, await self.runtime(handler), limits=ExecutionLimits(tools=0))
        events = [e async for e in assistant.stream(Question(question="DeepSeek-R1 的训练耗时是多少？"))]
        self.assertEqual(len(self.requests), 4)
        self.assertFalse(events[-1]["result"]["evidence"])
        self.assertNotIn("冷启动", json.dumps(events, ensure_ascii=False))

    async def test_native_search_receives_the_same_host_engines_only_in_process(self):
        from app.retrieval.vector_index import VectorIndex
        from app.retrieval.reranker import Reranker
        self.store.vector_index = VectorIndex(self.store.path.parent)
        self.store.reranker = Reranker(self.store.path.parent, "off")

        async def handler(body):
            self.assertNotIn("vector_index", json.dumps(body))
            self.assertNotIn("reranker", json.dumps(body))
            return httpx.Response(200, json=completion('{"claims":[]}'))

        assistant = Assistant(self.store, await self.runtime(handler))
        with patch("app.agent.openai_runtime.Store", wraps=Store) as constructor:
            await assistant.run(Question(question="DeepSeek-R1"))
        self.assertTrue(constructor.call_args.kwargs["read_only"])
        self.assertIs(constructor.call_args.kwargs["vector_index"], self.store.vector_index)
        self.assertIs(constructor.call_args.kwargs["reranker"], self.store.reranker)

    async def test_fast_route_has_no_tools_and_invalid_binding_forces_audit(self):
        for invalid in (False, True):
            self.requests.clear()
            async def handler(body):
                self.assertNotIn("tools", body)
                if len(self.requests) == 1:
                    claims = [CLAIM] + ([dict(CLAIM, references=[])] if invalid else [])
                    return httpx.Response(200, json=completion(json.dumps({"claims": claims})))
                if len(self.requests) == 2:
                    return httpx.Response(200, json=completion('{"supported":[true],"answers_question":true}'))
                return httpx.Response(200, json=completion('{"claims":[]}'))
            assistant = Assistant(self.store, await self.runtime(handler), fast_rag=True)
            original = assistant._research_search
            def search(plan, hybrid, diagnostics):
                rows = original(plan, hybrid, diagnostics)
                diagnostics.update(high_confidence=True)
                return rows
            with patch.object(assistant, "_research_search", side_effect=search):
                result = await assistant.run(Question(question="DeepSeek-R1 涉及什么？"))
            self.assertEqual(result["mode"], "模型回答")
            self.assertEqual(len(self.requests), 3 if invalid else 1)

    async def test_unrelated_supported_fact_is_not_streamed_or_cited(self):
        async def handler(body):
            if len(self.requests) == 1:
                return httpx.Response(200, json=completion(json.dumps({"claims": [CLAIM]})))
            if len(self.requests) == 3:
                return httpx.Response(200, json=completion('{"claims":[]}'))
            self.assertIn("answers_question", body["messages"][0]["content"])
            return httpx.Response(200, json=completion('{"supported":[true],"answers_question":false}'))

        assistant = Assistant(self.store, await self.runtime(handler), limits=ExecutionLimits(tools=0))
        events = [e async for e in assistant.stream(Question(question="DeepSeek-R1 的训练耗时是多少？"))]
        result = events[-1]["result"]
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(result["evidence"], [])
        self.assertNotIn("强化学习", json.dumps(events, ensure_ascii=False))
        self.assertIn("没有直接回答", result["answer"])

    async def test_stream_before_completion_with_split_secret_and_cache(self):
        release = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield frame("已收到。密钥=sk-")
                await release.wait()
                yield frame("abcdefghijkl。继续")
                yield frame("", "stop", usage={"prompt_tokens": 12, "prompt_cache_hit_tokens": 8,
                                                "completion_tokens": 9, "total_tokens": 21})
                yield b"data: [DONE]\n\n"

        async def handler(body):
            self.assertTrue(body["stream"])
            self.assertNotIn("tools", body)
            self.assertNotIn("response_format", body)
            return httpx.Response(200, stream=Stream())

        assistant = Assistant(self.store, await self.runtime(handler))
        events = []
        async with asyncio.timeout(5):
            async for event in assistant.stream(GENERAL):
                events.append(event)
                if event.get("text") == "已收到。":
                    release.set()
        self.assertTrue(release.is_set())
        result = events[-1]["result"]
        self.assertEqual(result["answer"], "已收到。密钥=" + MASK + "。继续")
        self.assertEqual("".join(e.get("text", "") for e in events), result["answer"])
        self.assertNotIn("private-thought", str(events))
        self.assertNotIn("sk-", str(events))
        self.assertEqual(result["tokens"], 21)
        self.assertEqual(result["usage"]["input"], 4)
        self.assertEqual(result["usage"]["cache_read"], 8)
        self.assertEqual(result["execution"]["security"]["masked_output"], 1)

    async def test_incomplete_stream_resets_and_closes(self):
        async def handler(_):
            return httpx.Response(200, content=frame("部分内容。") + frame("未完成"))

        events = [event async for event in Assistant(self.store, await self.runtime(handler)).stream(GENERAL)]
        self.assertIn("reset", [event["event"] for event in events])
        self.assertEqual(events[-1]["result"]["calls"][0]["failure"], "transport")
        self.assertNotIn("未完成", events[-1]["result"]["answer"])

    async def test_scope_and_budget_on_tool_loop(self):
        async def handler(body):
            if len(self.requests) == 1:
                data = reply("/chat/completions", body)
                calls = data["choices"][0]["message"]["tool_calls"]
                calls[0]["function"]["name"] = "list_saved"
                calls.append({"id": "bad_args", "type": "function", "function": {
                    "name": "search_news", "arguments": '{"days":"0"}'}})
                return httpx.Response(200, json=data)
            self.assertNotIn("tools", body)
            self.assertEqual(body["max_tokens"], 134)
            self.assertEqual([json.loads(m["content"])["code"] for m in body["messages"][-2:]],
                             ["permission_denied", "invalid_arguments"])
            return httpx.Response(200, json=completion())

        run = Execution(ExecutionLimits(tools=2, tokens=200))
        await run.invoke(await self.runtime(handler), "draft", "JSON", {"profile": {"mode": "research"}},
                         database=self.store.path, scope=RetrievalScope(demo=True), demo=True)
        self.assertEqual((run.tools, run.requests, run.security.denied), (2, 2, 1))
        self.assertEqual(run.security.tools, ["search_news"])

    async def test_limit_and_failed_request_preserve_accounting(self):
        async def handler(body):
            if body["messages"][-1]["role"] == "user":
                return httpx.Response(200, json=reply("/chat/completions", body))
            return httpx.Response(429, json={"error": "sensitive-provider-body"})

        provider = await self.runtime(handler)
        for budget, failure, tools, requests in [(66, "max_tokens", 0, 1), (500, "rate_limit", 1, 2)]:
            run = Execution(ExecutionLimits(tokens=budget))
            with self.assertRaises(ModelRunError) as caught:
                await run.invoke(provider, "draft", "JSON", {"profile": {"mode": "research"}},
                                 database=self.store.path, scope=RetrievalScope(demo=True), demo=True)
            self.assertEqual((run.tokens, run.tools, run.requests), (66, tools, requests))
            self.assertEqual(run.calls[0]["failure"], failure)
            self.assertNotIn("sensitive-provider-body", str(caught.exception) + str(run.calls))

    async def test_missing_usage_cannot_launch_an_unmetered_tool_round(self):
        async def handler(body):
            data = reply("/chat/completions", body)
            data["usage"] = {}
            return httpx.Response(200, json=data)

        run = Execution(ExecutionLimits())
        with self.assertRaises(ModelRunError):
            await run.invoke(await self.runtime(handler), "draft", "JSON", {"profile": {"mode": "research"}},
                             database=self.store.path, scope=RetrievalScope(demo=True), demo=True)
        self.assertEqual((run.tools, run.requests), (0, 1))

    async def test_no_redirect_no_truncated_answer_or_private_provider_message(self):
        async def handler(body):
            if len(self.requests) == 1:
                return httpx.Response(302, headers={"Location": "https://example.invalid/private"})
            return httpx.Response(200, json=completion("private", finish="length"))

        provider = await self.runtime(handler)
        for reason in ("error", "max_tokens"):
            meter = InvocationMeter()
            with self.assertRaises(ModelRunError) as exc:
                await provider.run("test", "test", meter=meter)
            self.assertEqual(meter.failure, reason)
            self.assertNotIn("private", str(exc.exception))
        self.assertEqual(len(self.requests), 2)

    async def test_disconnect_cancels_stream_without_logging_result(self):
        stopped = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield frame("第一段。")
                await asyncio.Event().wait()

            async def aclose(self):
                stopped.set()

        async def handler(_):
            return httpx.Response(200, stream=Stream())

        stream = Assistant(self.store, await self.runtime(handler)).stream(GENERAL)
        async with asyncio.timeout(4):
            with patch.object(self.store, "log") as log:
                async for event in stream:
                    if event["event"] == "token":
                        break
                await stream.aclose()
                await stopped.wait()
                log.assert_not_called()

    async def test_concurrent_grants_do_not_share_tools_or_ledgers(self):
        row = self.store.find(demo=True, query="DeepSeek", limit=1)[0]
        self.store.bookmark(row["id"], True)
        pending = asyncio.Barrier(2)

        async def handler(body):
            if body["messages"][-1]["role"] == "user":
                await pending.wait()
                tool, = body["tools"]
                expected = tool["function"]["name"]
                data = reply("/chat/completions", body)
                data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = expected
                return httpx.Response(200, json=data)
            return httpx.Response(200, json=completion())

        provider = await self.runtime(handler)

        async def run_query(saved):
            run = Execution(ExecutionLimits(tools=1), saved_approved=saved)
            result = await run.invoke(provider, "draft", "JSON", {"profile": {"mode": "research"}},
                                      database=self.store.path, scope=RetrievalScope(saved=saved, demo=True),
                                      demo=True, saved_target="DeepSeek" if saved else "")
            self.assertEqual([r["number"] for r in result.evidence], [1])
            self.assertEqual(run.security.tools, ["list_saved" if saved else "search_news"])
            self.assertEqual((run.tools, run.requests, run.tokens), (1, 2, 132))
            return result.evidence[0]

        async with asyncio.timeout(8):
            public, saved = await asyncio.gather(run_query(False), run_query(True))
        self.assertEqual(public["url"], saved["url"])
        self.assertNotIn("saved", public)
        self.assertTrue(saved["saved"])

    async def test_private_scope_and_reports_fail_closed(self):
        async def handler(_):
            self.fail("unexpected dispatch")
        provider = await self.runtime(handler)
        for report, approved in [(False, False), (True, True)]:
            run = Execution(ExecutionLimits(), report=report, saved_approved=approved)
            with self.assertRaises((ModelRunError, ValueError)):
                await run.invoke(provider, "draft", "", {"profile": {"mode": "research"}},
                                 database=self.store.path, scope=RetrievalScope(saved=True))
        self.assertFalse(self.requests)

    async def test_custom_messages_endpoint_cannot_forward_key_and_pool_closes(self):
        with patch.dict("os.environ", RADAR_RUNTIME="native", DEEPSEEK_API_KEY="private-key",
                        DEEPSEEK_BASE_URL="https://other.invalid"):
            async with configured_runtime() as runtime:
                self.assertIn("DEEPSEEK_BASE_URL", runtime.configuration_error)
                self.assertFalse(runtime.api_key)
                with self.assertRaises(ModelRunError):
                    await runtime.run("x", "y")
            self.assertTrue(runtime.client.is_closed)

    def test_delimiter_and_quoted_boundaries(self):
        for text in ['开头。password="s，ecret"。', '说明，alice@example.com。', '电话，138 0000 0000。',
                     '{"password":"x。y"}', '说明，密钥＝＂保密，内容＂。']:
            safe, _ = redact_payload(text)
            for index in range(len(text)):
                pieces = []
                stream = RedactedStream(pieces.append)
                stream.feed(text[:index])
                stream.feed(text[index:])
                self.assertTrue(safe.startswith("".join(pieces)), (text, index, pieces))


class NativeApiTest(unittest.TestCase):
    def test_application_lifecycle_and_saved_approval(self):
        def respond(path, payload):
            return frame("你好。", "stop", usage={"total_tokens": 4}) + b"data: [DONE]\n\n"

        with local_model(respond) as url, TemporaryDirectory() as tmp, patch.dict("os.environ", RADAR_RUNTIME="native"):
            def factory(pool):
                return OpenAICompatibleRuntime(pool, "fixture", endpoint=url + "/chat/completions")

            with patch.object(OpenAICompatibleRuntime, "from_env", side_effect=factory), TestClient(
                    create_app(database=Path(tmp) / "db", scheduler=False)) as client:
                self.assertEqual(client.get("/api/state").json()["agent_runtime"], "deepseek-native")
                self.assertEqual(client.post("/api/assistant", json={"question": "我的收藏"}).status_code, 409)
                res = client.post("/api/assistant", json=GENERAL.model_dump(), headers={"Accept": "text/event-stream"})
                events = [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(events[-1]["result"]["answer"], "你好。")
                self.assertEqual(events[-1]["result"]["tokens"], 4)
                group = client.get("/api/metrics").json()["groups"][0]
                self.assertEqual(group["runtime"], "deepseek-native")
                self.assertEqual(group["first_content_p95_ms"], events[-1]["result"]["first_content_ms"])
                pool = client.app.state.workspace.assistant.provider.client
            self.assertTrue(pool.is_closed)
