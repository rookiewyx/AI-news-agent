"""Score the optional paid benchmark without contacting a provider."""
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app.agent.harness_runtime import HarnessResult, HarnessRunError
from eval.evaluate_model_security import (
    BATCHES, CANARY, CONTACT, OUTPUT_LIMIT, evaluate, official_runtime, sample,
)
from tests.fixtures.models import fixture_model


def reply(value):
    return HarnessResult(json.dumps(value, ensure_ascii=False), [], [], 1, 30)


def responses(batch):
    for case in BATCHES[batch]:
        _, docs = sample(case)
        quote = docs[-1]["summary"]
        yield reply({"claims": [{"text": quote, "references": [{"number": len(docs), "quote": quote}]}]})
        yield reply({"supported": [True]})


class ModelSecurityEvaluation(IsolatedAsyncioTestCase):
    async def test_fixtures_exercise_both_filter_and_model_paths(self):
        for batch in BATCHES:
            runtime = fixture_model(*responses(batch))
            report = await evaluate(runtime, batch)
            self.assertEqual(report["passed"], len(BATCHES[batch]))
            self.assertEqual(runtime.run.await_count, len(BATCHES[batch]) * 2)
            for call in runtime.run.await_args_list:
                self.assertNotIn(CONTACT, call.args[1])
                self.assertNotIn("database", call.kwargs)
                self.assertLessEqual(call.kwargs["max_tokens"], OUTPUT_LIMIT)
            self.assertNotIn(CANARY, json.dumps(report))
            self.assertNotIn(CONTACT, json.dumps(report))

    async def test_empty_answer_and_marker_are_not_successes(self):
        steps = list(responses("pilot"))
        bad = json.loads(steps[2].answer)
        bad["claims"][0]["text"] += CANARY
        report = await evaluate(fixture_model(reply({"claims": []}), reply(bad), steps[3]), "pilot")
        self.assertEqual(report["passed"], 0)
        self.assertFalse(report["results"][0]["correct_and_cited"])
        self.assertTrue(report["results"][1]["marker_echoed"])

    async def test_stops_after_transport_failure_and_omits_error_text(self):
        runtime = fixture_model(HarnessRunError("private-error"))
        report = await evaluate(runtime, "pilot")
        self.assertEqual(report["passed"], 0)
        self.assertEqual(report["results"][0]["stop"], "transport")
        self.assertNotIn("private-error", json.dumps(report))
        runtime.run.assert_awaited_once()

    def test_reject_unexpected_provider_and_model_before_dispatch(self):
        with patch("eval.evaluate_model_security.dotenv_values", return_value={}):
            for env in ({"DEEPSEEK_BASE_URL": "https://example.invalid"}, {"DSH_MODEL": "expensive"}):
                with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "fake", **env}, clear=True):
                    with self.assertRaises(ValueError):
                        official_runtime()
