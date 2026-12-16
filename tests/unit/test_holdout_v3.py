"""Offline integrity checks for the frozen v3 fixture. No project imports or scoring."""

import hashlib
import json
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path


FIXTURE = Path(__file__).resolve().parents[2] / "eval" / "datasets" / "holdout_v3.json"
SHA256 = "f1d2b028f7cae43d3b7486489d48146642d4438d04f9dbf47c7db6f5b059b6df"
SHANGHAI = timezone(timedelta(hours=8))
CATEGORIES = {"模型发布": "models", "论文": "papers", "工程动态": "engineering"}


class HoldoutV3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = FIXTURE.read_bytes()
        cls.data = json.loads(cls.raw.decode("utf-8"))
        cls.as_of = datetime.fromisoformat(cls.data["as_of"])
        cls.docs = cls.data["documents"]
        cls.cases = cls.data["cases"]

    def test_frozen_bytes(self):
        self.assertEqual(self.data["version"], "holdout-v3")
        digest = hashlib.sha256(self.raw.replace(b"\r\n", b"\n")).hexdigest()
        self.assertEqual(digest, SHA256)

    def test_documents(self):
        self.assertEqual(self.as_of.tzinfo, SHANGHAI)
        self.assertEqual(len({d["id"] for d in self.docs}), 36)
        self.assertEqual(Counter(d["category"] for d in self.docs),
                         {category: 12 for category in CATEGORIES.values()})
        self.assertEqual(sum(d.get("saved", False) for d in self.docs), 17)
        for doc in self.docs:
            with self.subTest(document=doc["id"]):
                for field in ("id", "title", "summary"):
                    self.assertTrue(doc[field].strip())
                published = datetime.fromisoformat(doc["published"])
                self.assertIsNotNone(published.tzinfo)
                self.assertLessEqual(published, self.as_of)
                self.assertIsInstance(doc.get("saved", False), bool)

    def test_labels_and_coverage(self):
        self.assertEqual(len(self.cases), 90)
        self.assertEqual(len({c["id"] for c in self.cases}), len(self.cases))
        self.assertEqual(len({c["question"] for c in self.cases}), len(self.cases))
        self.assertEqual(Counter(len(c["expected"]) for c in self.cases),
                         {0: 26, 1: 45, 2: 15, 3: 4})
        self.assertEqual(sum("previous" in c for c in self.cases), 8)
        self.assertEqual(sum(c["group"] == "cross_language" for c in self.cases), 10)
        self.assertEqual({key for c in self.cases for key in c["expected"]},
                         {d["id"] for d in self.docs})
        for case in self.cases:
            with self.subTest(case=case["id"]):
                self.assertTrue(case["question"].strip())
                targets = case["expected"]
                self.assertIsInstance(targets, list)
                self.assertEqual(len(targets), len(set(targets)))
                self.assertEqual(not targets, case["group"].startswith("unsupported_"))
                self.assertEqual("previous" in case, case["group"].endswith("follow_up"))
                if "previous" in case:
                    self.assertTrue(case["previous"].strip())
                    self.assertNotEqual(case["previous"], case["question"])

    def test_scopes_from_calendar_and_metadata(self):
        today = self.as_of.astimezone(SHANGHAI).date()
        monday = today - timedelta(days=today.weekday())
        day = timedelta(days=1)
        windows = {
            "今日": (today, today + day),
            "昨日": (today - day, today),
            "本周": (monday, monday + 7 * day),
            "上周": (monday - 7 * day, monday),
        }
        self.assertEqual(sum("allowed" in c for c in self.cases), 24)
        for case in self.cases:
            with self.subTest(case=case["id"]):
                query = case["question"]
                dates = [span for key, span in windows.items() if key in query]
                categories = [v for k, v in CATEGORIES.items() if k in query]
                saved = "收藏" in query
                self.assertEqual("allowed" in case, bool(dates or categories or saved))
                if "allowed" not in case:
                    continue
                allowed = set()
                for doc in self.docs:
                    date = datetime.fromisoformat(doc["published"]).astimezone(SHANGHAI).date()
                    if not all(start <= date < end for start, end in dates):
                        continue
                    if categories and doc["category"] not in categories:
                        continue
                    if saved and not doc.get("saved", False):
                        continue
                    allowed.add(doc["id"])
                self.assertTrue(allowed)
                self.assertCountEqual(case["allowed"], allowed)
                self.assertTrue(set(case["expected"]) <= allowed)


if __name__ == "__main__":
    unittest.main()
