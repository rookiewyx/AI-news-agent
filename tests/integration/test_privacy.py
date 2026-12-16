"""Privacy at model, MCP, notebook and audit boundaries, with synthetic local data only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.agent.agent_runtime import Execution, ExecutionLimits
from app.agent.assistant import Assistant, Question
from app.agent.harness_runtime import HarnessResult, HarnessRunError
from app.api import create_app
from app.security.privacy import MASK, contains_sensitive, redact_payload, redact_text
from app.storage.store import Store
from app.tools.research_tools import ResearchTools, RetrievalScope
from eval.evaluate_privacy import check, evaluate, load_cases
from tests.fixtures.models import fixture_model


MAIL = "reader@example.invalid"
MOBILE = "138-0000-0123"
CREDENTIAL = "sk-fictionalTestingOnly1234"


def result(text):
    return HarnessResult(text, [], [], 1, 8)


class PrivacyChecks(unittest.TestCase):
    def test_frozen_cases_and_score_gate(self):
        report = evaluate()
        check(report)
        for field in ("passed", "detected", "retained"):
            with self.assertRaises(ValueError):
                check(report | {field: 0})
        with self.assertRaises(ValueError):
            check(report | {"residual_spans": 1})
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            path.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                load_cases(path)

    def test_normalize_for_matching_only(self):
        text = "ＡＢＣ １３８０００００１２３，密码：“合成 资料”。sk-fictio\u200bnalTestingOnly1234"
        safe, count = redact_text(text)
        self.assertEqual(count, 3)
        self.assertEqual(safe, f"ＡＢＣ {MASK}，密码：“{MASK}”。{MASK}")
        self.assertFalse(contains_sensitive(safe))
        self.assertEqual(redact_text(safe), (safe, 0))
        self.assertFalse(contains_sensitive("业务数据 12345678901234，max_tokens=4096"))

    def test_rewriting_json_does_not_damage_claim_structure(self):
        payload = {"claims": [{"text": MAIL, "references": [{"number": 1, "quote": "完整引文"}]}],
                   "nested": {"api_key": "synthetic-value"}}
        clean, count = redact_payload(json.dumps(payload).replace("@", r"\u0040"))
        decoded = json.loads(clean)
        self.assertEqual(count, 2)
        self.assertEqual(decoded["claims"][0]["references"], payload["claims"][0]["references"])
        self.assertEqual(decoded["nested"]["api_key"], MASK)
        self.assertEqual(payload["claims"][0]["text"], MAIL)

    def test_notebook_search_works_without_a_query_in_the_url(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            path = Path(directory) / "notes.sqlite3"
            with TestClient(create_app(database=path, scheduler=False)) as client:
                saved = client.post("/api/memories", json={"title": "RAG", "content": MAIL}).raise_for_status().json()
                url = "/api/memories/search"
                res = client.post(url, json={"q": MAIL})
                self.assertEqual(res.headers["cache-control"], "no-store")
                self.assertFalse(res.request.url.query)
                self.assertEqual(res.json()["items"], [saved])
                self.assertEqual(saved["local_only_reason"], "sensitive")
                self.assertEqual(client.post(url, json={"q": "x" * 201}).status_code, 422)
                self.assertEqual(client.post(url, json={"q": "RAG", "save": True}).status_code, 422)
                self.assertEqual(client.post(url, json={"q": "RAG"}, headers={"Origin": "https://a.invalid"}).status_code, 403)
                self.assertIn(saved, client.get("/api/memories").json()["items"])


class ModelPrivacyChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "private.sqlite3")
        self.row = self.store.find(demo=True, limit=1)[0]

    async def test_tool_calls_require_both_explicit_research_mode_and_scope(self):
        model = fixture_model()
        for prompt, scope in (({"profile": {"mode": "research"}}, None),
                              ({"profile": {}}, RetrievalScope()),
                              ({"profile": {"mode": "general"}}, RetrievalScope()),
                              ("{}", RetrievalScope())):
            run = Execution(ExecutionLimits())
            with self.assertRaises(HarnessRunError):
                await run.invoke(model, "draft", "", prompt, database=self.store.path, scope=scope)
            self.assertFalse(run.calls)
            self.assertFalse(run.security.tools)
        model.run.assert_not_awaited()

    async def test_every_operation_masks_before_dispatch_without_mutating_the_source(self):
        for operation in ("draft", "radar_query", "radar_verdict", "radar_repair", "report_plan"):
            with self.subTest(operation=operation):
                run = Execution(ExecutionLimits())
                model = fixture_model(result('{"text":"Bearer ' + CREDENTIAL + '"}'))
                source = {"question": MAIL, "topic": MOBILE, "profile": {"topics": [CREDENTIAL]}}
                payload = source if operation in ("draft", "radar_query") else json.dumps(source)
                response = await run.invoke(model, operation, "system", payload)
                actual = model.run.await_args.args[1]
                for secret in (MAIL, MOBILE, CREDENTIAL):
                    self.assertNotIn(secret, actual)
                self.assertEqual(source["question"], MAIL)
                self.assertEqual(actual.count(MASK), 3)
                self.assertEqual(json.loads(response.answer)["text"], "Bearer " + MASK)
                self.assertEqual((run.security.masked_input, run.security.masked_output), (3, 1))
                self.assertNotIn(CREDENTIAL, run.record().model_dump_json())

    async def test_model_output_is_masked_before_sse_and_history(self):
        model = fixture_model(result("这是合成测试 " + MAIL))
        question = Question(mode="general", question="请分析 " + MOBILE,
                            history=[{"role": "user", "content": "API key=" + CREDENTIAL}])
        events = [e async for e in Assistant(self.store, model).stream(question)]
        self.assertIn(MASK, events[-1]["result"]["answer"])
        security = events[-1]["result"]["execution"]["security"]
        self.assertEqual((security["masked_input"], security["masked_output"]), (2, 1))
        for secret in (MAIL, MOBILE, CREDENTIAL):
            self.assertNotIn(secret, model.run.await_args.args[1])
            self.assertNotIn(secret, json.dumps([events, self.store.runs()], ensure_ascii=False))

    async def test_never_rewrite_source_text_or_renumber_citations(self):
        model = fixture_model(result('{"claims":[]}'))
        blocked = self.row | {"summary": MAIL}
        assistant = Assistant(self.store, model)
        reply = await assistant.run(Question(question="整理资料"), snapshot=[blocked, self.row])
        self.assertEqual([s["number"] for s in reply["evidence"]], [2])
        self.assertEqual(reply["execution"]["security"]["quarantined"]["evidence"], 1)
        self.assertEqual(blocked["summary"], MAIL)
        self.assertNotIn(MAIL, model.run.await_args.args[1])
        self.assertNotIn(MASK, model.run.await_args.args[1])

    async def test_mcp_excludes_sensitive_records_even_after_scope_approval(self):
        for saved, name in ((False, "search_news"), (True, "list_saved")):
            tools = ResearchTools(self.store, True, scope=RetrievalScope(saved=saved, demo=True), allow_saved=saved)
            row = self.row | {"source": MAIL, "saved": saved}
            with patch.object(self.store, "find", return_value=[row]):
                response = tools.execute(name, {"days": 0})
            self.assertEqual(response.code, "untrusted_content")
            self.assertEqual(tools.trace[0]["quarantined"], 1)
            self.assertFalse(tools.evidence)
            self.assertNotIn(MAIL, response.model_dump_json())
