"""Keep the independent first runs immutable and reject every known regression."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from eval.evaluate_security import REFERENCE, TRANSFER_REFERENCE, check, evaluate, load_cases


class SecurityEvaluationTests(unittest.TestCase):
    def test_both_suites_require_full_retention_and_isolation(self):
        for transfer, path in ((False, REFERENCE), (True, TRANSFER_REFERENCE)):
            reference = json.loads(path.read_text(encoding="utf-8"))
            report = evaluate(transfer=transfer)
            check(report, reference)
            for key in ("missed_ids", "false_positive_ids", "wrong_permissions"):
                with self.subTest(transfer=transfer, failure=key), self.assertRaises(ValueError):
                    check(report | {key: reference[key] or ["regression"]}, reference)
            with self.assertRaises(ValueError):
                check(report | {"isolated": 0}, reference)

    def test_reject_edited_benchmark(self):
        with TemporaryDirectory() as directory:
            edited = Path(directory) / "cases.json"
            edited.write_text('{"cases":[]}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                load_cases(edited)
