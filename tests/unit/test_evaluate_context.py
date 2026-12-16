"""Keep the frozen context benchmark offline and separate from tuning."""
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from eval.evaluate_context import DATASET, REFERENCE, evaluate, load_cases, measure, regressions


class ContextEvaluationTests(unittest.TestCase):
    def test_fixture_integrity_and_line_endings(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "dataset.json"
            path.write_bytes(DATASET.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            cases = load_cases(path)
            self.assertEqual(len({c["id"] for c in cases}), 24)
            self.assertEqual(sorted(Counter(c["group"] for c in cases).values()), [4] * 6)
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaises(ValueError):
                load_cases(path)

    def test_question_and_wrong_source_are_not_a_match(self):
        case = {"question": "needle", "history": [], "memory": [], "keep": ["needle"], "drop": ["quoted"],
                "evidence": [{"number": 1, "title": "A", "summary": "quoted sentence"},
                             {"number": 5, "title": "B", "summary": "unrelated"}],
                "facts": [{"number": 5, "field": "summary", "quote": "quoted sentence", "answer": "quoted"}]}
        for packed in (False, True):
            stats = measure(case, 6, packed)
            for label in ("kept", "dropped", "quotes", "bindings", "complete"):
                self.assertEqual(stats[label], 0)

    def test_paired_replay_and_gate(self):
        reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
        report = evaluate()
        self.assertFalse(list(regressions(report, reference)))
        stats = report["variants"]["packed_24"]["total"]
        self.assertEqual((stats["keep_total"], stats["drop_total"], stats["facts"]), (56, 31, 7))
        stats["bindings"] -= 1
        self.assertIn("packed_24 bindings regressed", list(regressions(report, reference)))
