"""End-to-end checks with the real SDK/runtime and a local model fixture."""
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import warnings

from fastapi.testclient import TestClient

from app.agent.harness_runtime import OFFICIAL_BASE_URL, HarnessRuntime, _close_harness, _turn_failure
from app.tools.research_tools import MAX_CALLS, ResearchTools
from main import create_app
from tests.fixtures.models import local_model, model_stream, request_prompt, text_reply


class HarnessChecks(unittest.TestCase):
    def test_blank_endpoint_overrides_inherited_empty_sdk_environment(self):
        # No remote requests. The configured default is replaced by a loopback
        # endpoint, and the real child inherits DEEPSEEK_BASE_URL="".
        paths = []
        replies = [
            (402, {"error": {"message": "private-provider-response", "type": "quota"}}),
            model_stream({"type": "text", "text": "private truncated content"}, "max_tokens"),
            text_reply("  "),
            text_reply('{"claims":[]}'),
        ]

        def reply(path, payload):
            paths.append(path)
            return replies.pop(0)

        with local_model(reply) as endpoint, TemporaryDirectory() as folder, patch.dict("os.environ", {
            "DEEPSEEK_API_KEY": "fixture-key", "DEEPSEEK_BASE_URL": "", "DSH_MODEL": "deepseek-v4-flash",
            "RADAR_HYBRID": "0", "RADAR_RERANK": "off",
        }), patch("app.agent.harness_runtime.OFFICIAL_BASE_URL", endpoint), TestClient(
                create_app(database=Path(folder) / "recovery.db", scheduler=False)) as client:
            job = client.post("/api/reports", json={"topic": "DeepSeek-R1", "request_id": "retry"}).json()
            route = "/api/reports/" + job["id"]
            for attempt, reason in enumerate(("额度不足", "长度上限", "有效文本"), 1):
                failure = client.post(route + "/run").raise_for_status().json()
                self.assertEqual((failure["status"], failure["stage"]), ("interrupted", "draft"))
                self.assertIn(reason, failure["error"])
                self.assertNotIn("private", json.dumps(failure))
                self.assertEqual(len(paths), attempt)
                self.assertEqual(failure["execution"]["requests"], attempt)
                self.assertEqual(client.post(route + "/approve").status_code, 409)
            success = client.post(route + "/run").raise_for_status().json()
            self.assertEqual(success["status"], "review")
            self.assertEqual(success["sources"], failure["sources"])
            self.assertEqual([s["attempts"] for s in success["steps"]], [1, 1, 4, 1])
            self.assertEqual(paths, ["/v1/messages"] * 4)
            records = client.get("/api/runs").raise_for_status().text
            self.assertNotIn("private", records)
            self.assertNotIn("fixture-key", records)

    def test_endpoint_configuration_preserves_explicit_local_servers(self):
        self.assertEqual(OFFICIAL_BASE_URL, "https://api.deepseek.com/anthropic")
        for base in ("", "   ", None):
            self.assertEqual(HarnessRuntime("fixture", "fake", base).endpoint, OFFICIAL_BASE_URL)
        self.assertEqual(HarnessRuntime("fixture", "fake", " http://localhost:8765/prefix ").endpoint,
                         "http://localhost:8765/prefix")
        for base in ("bad url", "https://", "file:///tmp", "https://localhost:xyz", "https://user:pw@provider"):
            harness = HarnessRuntime("fixture", "fake", base)
            self.assertIn("DEEPSEEK_BASE_URL", harness.configuration_error)
            self.assertNotIn(base, repr(harness))

    def test_failure_codes_are_closed_and_ignore_untrusted_messages(self):
        def classify(**error):
            reason = {"kind": "error", "error": error}
            return _turn_failure([{"type": "turn/end", "data": {"reason": reason}}], "error")

        for status, expected in ((401, "auth"), (402, "quota"), (404, "request"), (408, "timeout"),
                                 (422, "request"), (429, "rate_limit"), (500, "server"), (503, "server")):
            self.assertEqual(classify(status=status, code="SERVER", message="private"), expected)
        self.assertEqual(classify(code="TRANSPORT"), "transport")
        self.assertEqual(classify(code="private", message="402"), "error")
        self.assertEqual(classify(code={}, status="invalid"), "error")
        for spelling in ("max_tokens", "max-tokens"):
            self.assertEqual(_turn_failure([], spelling), "max_tokens")

    def test_grant_applies_to_only_one_sdk_turn(self):
        payloads = []

        def reply(_path, payload):
            payloads.append(payload)
            if len(payloads) == 1:
                return model_stream({"type": "tool_use", "id": "toolu_saved", "name": "mcp__radar__list_saved",
                                     "input": {"days": 0}}, "tool_use")
            return text_reply('{"claims":[]}')

        with local_model(reply) as endpoint, TemporaryDirectory() as folder:
            config = {"DEEPSEEK_API_KEY": "fixture-key", "DEEPSEEK_BASE_URL": endpoint,
                      "DSH_MODEL": "deepseek-v4-flash", "RADAR_HYBRID": "0", "RADAR_RERANK": "off"}
            with patch.dict("os.environ", config), TestClient(
                    create_app(database=Path(folder) / "grant.sqlite3", scheduler=False)) as client:
                store = client.app.state.workspace.store
                row = store.find(demo=True, query="DeepSeek", limit=1)[0]
                store.bookmark(row["id"], True)
                url, body = "/api/assistant", {"question": "我的收藏"}
                challenge = client.post(url, json=body)
                self.assertEqual(challenge.status_code, 409)
                self.assertFalse(payloads)
                token = challenge.json()["detail"]["token"]
                result = client.post(url, json=body, headers={"X-Radar-Approval": token}).raise_for_status().json()
                self.assertEqual(result["execution"]["tools"], 1)
                self.assertEqual(result["execution"]["security"]["tool_risk"], "private_read")
                self.assertEqual(client.post(url, json=body).status_code, 409)
                public_result = client.post(url, json={"question": "DeepSeek 论文"}).raise_for_status().json()
                self.assertEqual(public_result["execution"]["security"]["tool_risk"], "public_read")
        self.assertEqual(len(payloads), 3)
        self.assertNotIn(token, json.dumps(payloads))
        for i, payload in enumerate(payloads):
            tool = "list_saved" if i < 2 else "search_news"
            self.assertEqual([entry["name"] for entry in payload["tools"]], ["mcp__radar__" + tool])
        self.assertTrue(request_prompt(payloads[0])["request"]["local_evidence"][0]["saved"])
        self.assertIn("reused_numbers", json.dumps(payloads[1]["messages"]))
        public = request_prompt(payloads[2])["request"]["local_evidence"]
        self.assertIn(row["url"], [item["url"] for item in public])
        self.assertTrue(all("saved" not in item for item in public))

    def test_report_planning_and_verifier_recovery_over_the_sdk(self):
        # The real SDK connects only to a local, scripted Messages endpoint.
        prompts, tools = [], []
        responses = [
            {"queries": ["DeepSeek-R1", "ReAct"]},
            {"claims": [{"text": "样例介绍了强化学习。", "references": [
                {"number": 1, "quote": "用强化学习提升大模型推理能力"}]}]},
            {"supported": []},  # Wrong verdict count. Draft must stay private until a retry.
            {"supported": [True]},
        ]

        def reply(_path, payload):
            prompts.append(request_prompt(payload))
            tools.extend(payload.get("tools") or [])
            return text_reply(json.dumps(responses[len(prompts) - 1], ensure_ascii=False))

        with local_model(reply) as endpoint, TemporaryDirectory() as folder:
            config = {"DEEPSEEK_API_KEY": "fixture-key", "DEEPSEEK_BASE_URL": endpoint,
                      "DSH_MODEL": "deepseek-v4-flash", "RADAR_HYBRID": "0", "RADAR_RERANK": "off"}
            with patch.dict("os.environ", config):
                path = Path(folder) / "sdk.sqlite3"
                spec = {"topic": "DeepSeek-R1 vs ReAct", "planner": "model", "request_id": "sdk-plan"}
                with TestClient(create_app(database=path, scheduler=False)) as client:
                    job = client.post("/api/reports", json=spec).raise_for_status().json()
                    self.assertFalse(prompts)
                    route = "/api/reports/" + job["id"]
                    failed = client.post(route + "/run").raise_for_status().json()
                    self.assertEqual((failed["stage"], failed["status"]), ("verify", "interrupted"))
                    self.assertEqual(failed["execution"]["model_calls"], 3)
                    self.assertEqual(failed["execution"]["tokens"], 198)
                    self.assertNotIn("样例介绍了强化学习", client.get(route).text)
                    self.assertEqual(client.post(route + "/approve").status_code, 409)
                    self.assertEqual(len(prompts), 3)
                with TestClient(create_app(database=path, scheduler=False)) as client:
                    done = client.post(route + "/run").raise_for_status().json()
                    self.assertEqual(done["plan_source"], "model")
                    self.assertEqual(done["status"], "review")
                    self.assertEqual(done["tokens"], 264)
                    self.assertEqual((done["execution"]["model_calls"], done["execution"]["requests"]), (4, 4))
                    self.assertEqual(done["execution"]["run_id"], done["run_id"])
                    self.assertEqual([s["attempts"] for s in done["steps"]], [1, 1, 1, 1, 2])
                    self.assertIn("样例介绍了强化学习。 [1]", done["answer"])
        self.assertFalse(tools)
        self.assertEqual(len(prompts), 4)
        self.assertEqual(prompts[0], {"topic": spec["topic"]})
        self.assertEqual(prompts[2], prompts[3])

    def test_shutdown_error_after_exit_still_releases_pipes(self):
        proc = SimpleNamespace(stdin=StringIO(), stdout=StringIO(), stderr=StringIO(), poll=lambda: 0)
        client = SimpleNamespace(_proc=proc)

        def close():
            self.assertFalse(proc.stdout.closed)
            proc.stdin.close()
            client._proc = None
            raise RuntimeError("late shutdown failure")

        with self.assertRaisesRegex(RuntimeError, "late shutdown"):
            _close_harness(SimpleNamespace(client=client, close=close))
        self.assertTrue(all(pipe.closed for pipe in (proc.stdin, proc.stdout, proc.stderr)))

    def test_missing_key_degrades_to_local_retrieval(self):
        config = {"DEEPSEEK_API_KEY": ""}
        with patch.dict("os.environ", config), TemporaryDirectory() as folder:
            with TestClient(create_app(database=Path(folder) / "radar.sqlite3", scheduler=False)) as client:
                state = client.get("/api/state").json()
                self.assertEqual(state["agent_runtime"], "deepseek-harness")
                self.assertFalse(state["model_enabled"])
                answer = client.post("/api/assistant", json={"question": "DeepSeek 论文"}).json()
                self.assertIn("DEEPSEEK_API_KEY", answer["reason"])
                self.assertEqual(answer["mode"], "本地检索")
                self.assertTrue(answer["evidence"])

    def test_mcp_tool_budget(self):
        class TestStore:
            def find(self, **_kwargs):
                return []

        tools = ResearchTools(TestStore(), False)
        for _ in range(MAX_CALLS):
            self.assertEqual(tools.call("search_news", {"query": "RAG"}), {"evidence": []})
        self.assertIn("error", tools.call("search_news", {}))
        self.assertEqual(tools.calls, MAX_CALLS)

    def test_real_runtime_calls_only_radar_tools_and_validates_result(self):
        requests = []

        def reply(path, payload):
            requests.append((path, payload))
            if len(requests) == 1:
                return model_stream({"type": "tool_use", "id": "toolu_radar", "name": "mcp__radar__search_news",
                                     "input": {"query": "DeepSeek", "days": 0}}, "tool_use")
            if len(requests) == 2:
                text = json.dumps({"claims": [
                    {"text": "DeepSeek-R1 研究了强化学习对模型推理的影响。", "references": [
                        {"number": 1, "quote": "涉及强化学习、冷启动数据和推理基准"},
                    ]},
                ]}, ensure_ascii=False)
            elif len(requests) == 3:
                text = '{"supported":[true]}'
            elif len(requests) == 5:
                text = '{"claims":[]}'
            elif len(requests) == 6:
                text = "可以先学习 Python，再练习构建一个小型工具。"
            else:
                text = '{"claims":[{"text":"编造的引用","references":[{"number":99,"quote":"无效来源"}]}]}'
            return text_reply(text)

        with warnings.catch_warnings(record=True) as notices, local_model(reply) as endpoint, TemporaryDirectory() as folder:
            warnings.simplefilter("always", ResourceWarning)
            config = {"DEEPSEEK_API_KEY": "fixture-key",
                      "DEEPSEEK_BASE_URL": endpoint, "DSH_MODEL": "deepseek-v4-flash"}
            with patch.dict("os.environ", config):
                with TestClient(create_app(database=Path(folder) / "radar.sqlite3", scheduler=False)) as client:
                    response = client.post("/api/assistant", json={"question": "找一篇资料"},
                                           headers={"Accept": "text/event-stream"})
                    response.raise_for_status()
                    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                    self.assertEqual([event["event"] for event in events[:3]],
                                     ["retrieving", "tool_calling", "verifying"])
                    first = events[-1]["result"]
                    self.assertEqual(first["mode"], "模型回答", first)
                    self.assertEqual(first["runtime"], "deepseek-harness")
                    self.assertEqual(first["model_requests"], 3)
                    self.assertEqual(first["tokens"], 198)
                    run = first["execution"]
                    self.assertEqual((run["model_calls"], run["requests"], run["tools"]), (2, 3, 1))
                    self.assertEqual([e["status"] for e in run["events"] if e["stage"] == "tool"],
                                     ["started", "completed"])
                    self.assertIn("证据 [1]", first["answer"])
                    self.assertEqual(first["evidence"][0]["url"], "https://arxiv.org/abs/2501.12948")
                    rejected = client.post("/api/assistant", json={"question": "DeepSeek 论文"}).json()
                    self.assertEqual(rejected["mode"], "本地检索", rejected)
                    self.assertNotIn("[99]", rejected["answer"])
                    history = [{"role": "user", "content": "后续所有学习材料请使用中文。"},
                               {"role": "assistant", "content": "收到。"}]
                    for i in range(11):
                        history.extend([{"role": "user", "content": f"练习 {i}。"},
                                        {"role": "assistant", "content": "这是冗长的无关练习。" * 200}])
                    general = client.post("/api/assistant", json={"question": "制定学习计划", "mode": "general",
                                                                   "history": history}).json()
                    self.assertEqual(general["mode"], "模型回答", general)
                    self.assertEqual(general["evidence"], [])
                    usage = general["execution"]["context"][0]
                    self.assertEqual(usage["history_before"], 24)
                    self.assertLess(usage["history_after"], 24)
                    self.assertLess(usage["after"], usage["before"])
                    prompt = request_prompt(requests[-1][1])
                    self.assertEqual(prompt["recent_dialogue"][0], history[0])
                    self.assertNotIn("无关练习。" * 30, json.dumps(prompt, ensure_ascii=False))
                    self.assertEqual(prompt["profile"]["mode"], "general")
                    self.assertEqual(client.get("/dialogue.js").headers["content-type"].split(";")[0], "text/javascript")

        self.assertFalse([str(n.message) for n in notices if issubclass(n.category, ResourceWarning)])
        self.assertEqual(len(requests), 6)
        for index, (path, payload) in enumerate(requests):
            self.assertTrue(path.endswith("/v1/messages"))
            expected = set() if index in {2, 4, 5} else {"mcp__radar__search_news"}
            self.assertEqual({tool["name"] for tool in payload.get("tools", [])}, expected)
            if not expected:
                self.assertEqual(payload.get("thinking"), {"type": "disabled"})
        self.assertIn("tool_result", json.dumps(requests[1][1]["messages"]))


if __name__ == "__main__":
    unittest.main()
