"""Invariants shared by the production retrieval path and the offline optimizer."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from app.agent.assistant import Question
from app.improvement.evaluate_holdout import _corpus, load_holdout, summarize
from app.improvement.policy_replay import Backend, compare, development_data, gate, optimize
from app.retrieval.query_plan import plan_query
from app.retrieval.reranker import Reranker
from app.retrieval.retrieval_policy import DEFAULT, apply_policy, check_tools, proposals, search


def doc(title, **fields):
    return dict(title=title, summary="notes", demo=False, **fields)


class RetrievalPolicyTests(unittest.TestCase):
    def test_wider_ranking_reserves_a_slot_without_claiming_a_missing_version(self):
        plan = plan_query(Question(question="NewWing-R4 vs HelioLabs"), False)
        rows = [doc(f"NewWing-R4 paper {n}") for n in range(6)] + [doc("HelioLabs pipeline")]
        store = Mock()
        self.assertEqual(apply_policy(plan, store, DEFAULT, rows, {}), [])
        kept = apply_policy(plan, store, "coverage", rows, {})
        self.assertIn(rows[-1], kept)
        self.assertEqual(len(kept), 5)
        self.assertEqual(apply_policy(plan, store, "coverage", rows[:-1], {}), [])
        store.find.assert_not_called()

    def test_mixed_script_comparison_does_not_promote_a_different_version(self):
        plan = plan_query(Question(question="白松桥-X9 与 EastGrid 分别支持什么？"), False)
        rows = [doc("EastGrid"), doc("白松桥-X8"), doc("白松桥-X9")]
        result = apply_policy(plan, Mock(), "coverage", rows, {})
        self.assertIn(rows[0], result)
        self.assertIn(rows[2], result)
        self.assertNotIn(rows[1], result)
        plan = plan_query(Question(question="EastGrid 和青岩亭有什么区别？"), False)
        rows = [doc("EastGrid"), doc("青岩亭的运行日志")]
        self.assertEqual(apply_policy(plan, Mock(), "coverage", rows, {}), rows)

    def test_alias_extra_read_is_local_scoped_and_guarded(self):
        plan = plan_query(Question(question="今天收藏的 NorthPier 论文"), False)
        valid = doc("North Pier", published_at=plan.scope.after, category="papers", saved=True)
        store = Mock()
        store.find.side_effect = [[], [valid, valid | {"saved": False}, valid | {"published_at": plan.scope.before},
                                      valid | {"category": "models"}, doc("North")]]
        stats = {}
        self.assertEqual(search(plan, store, "aliases", diagnostics=stats), [valid])
        first, second = [item.kwargs for item in store.find.call_args_list]
        for key in plan.scope.store_filters():
            self.assertEqual(first[key], second[key])
        self.assertFalse(second["hybrid"])
        self.assertFalse(second["rerank"])
        self.assertEqual(stats["extra_reads"], 1)
        self.assertEqual(stats["guard_decision"], "accept")
        self.assertNotIn("North", str(stats))

    def test_approved_precision_check_applies_to_new_tool_evidence(self):
        q = "芦岚舟如何处理离线标注同步？"
        row = doc("其他产品的离线标注同步")
        self.assertEqual(check_tools(q, [row], DEFAULT), [row])
        self.assertEqual(check_tools(q, [row], "precision"), [])
        self.assertEqual(apply_policy(plan_query(Question(question=q), False), Mock(), "precision", [row], {}), [])

    def test_combined_policy_retains_both_partners(self):
        question = "澈霁杉如何与 Atlas-R2 比较？"
        rows = [doc("Atlas-R2"), doc("澈霁杉 发布")]
        plan = plan_query(Question(question=question), False)
        key = "coverage+precision"
        self.assertCountEqual(apply_policy(plan, Mock(), key, rows, {}), rows)
        self.assertCountEqual(check_tools(question, rows, key), rows)
        self.assertFalse(apply_policy(plan, Mock(), key, rows[:1], {}))

    def test_runtime_backend_degradation_uses_standard_for_this_turn(self):
        plan = plan_query(Question(question="MCP"), False)
        for reason in ({"rerank_fallback": "model_busy"}, {"fallback": "index_warming"}):
            store = Mock()

            def degrade(**kwargs):
                kwargs["diagnostics"].update(reason)
                return []

            store.find.side_effect = degrade
            stats = {}
            self.assertEqual(search(plan, store, "aliases", diagnostics=stats), [])
            self.assertEqual(stats["policy_id"], DEFAULT)
            self.assertEqual(stats["policy_fallback"], "backend_changed")
            store.find.assert_called_once()

    def test_one_new_option_per_release_no_freeform_policy_or_scope(self):
        self.assertEqual(list(proposals("aliases", {"precision": 2})), ["precision+aliases", "coverage+aliases"])
        self.assertEqual(list(proposals("coverage+precision+aliases", {})), [])
        with self.assertRaises(KeyError):
            list(proposals("external", {}))

    def test_real_replay_and_live_ranking_agree(self):
        suite = development_data()[-1]
        backend = Backend(False, "light", Path("unused"))
        with TemporaryDirectory() as tmp:
            store, ids = _corpus(Path(tmp) / "temp.db", suite["documents"], None)
            store.reranker = Reranker(mode="light")
            now = datetime.fromisoformat(suite["as_of"])
            for key in (DEFAULT, "coverage", "precision", "aliases", "coverage+precision+aliases"):
                answers = []
                for case in suite["cases"]:
                    plan = plan_query(Question(question=case["question"]), False, now=now)
                    answers.append([ids[r["id"]] for r in search(plan, store, key, hybrid=False)])
                score = compare(backend, [suite], [key])["baseline"]
                actual = summarize(suite["cases"], answers)
                self.assertEqual(actual["complete"]["passed"], score["complete"])
                self.assertEqual(actual["recall_at_5"], score["recall"])

    def test_better_total_cannot_hide_partial_coverage_loss_or_new_false_positive(self):
        cases = [{"expected": ["a", "b"]}, {"expected": []}]
        base = dict(complete=8, hit_at_1=.7)
        score = dict(complete=10, hit_at_1=.4, scope_violations=1, extra_reads=1)
        blocked = gate(cases, [["a", "b"], []], [["a"], ["x"]], base, score)
        self.assertEqual(len(blocked), 5)
        self.assertIn("1 题丢失原有正确来源", blocked)
        self.assertIn("1 题新增误召回", blocked)

    def test_experience_changes_winner_but_cannot_override_blockers(self):
        def fake(*args, **kwargs):
            return {"baseline": {"complete": 5}, "candidates": [
                {"id": "aliases", "complete": 9, "blockers": []},
                {"id": "precision", "complete": 8, "blockers": []},
                {"id": "coverage", "complete": 14, "blockers": ["越界"]}]}

        with patch("app.improvement.policy_replay.compare", side_effect=fake):
            self.assertEqual(optimize(None, DEFAULT, {})["winner"]["id"], "aliases")
            self.assertEqual(optimize(None, DEFAULT, {"precision": 5, "coverage": 900})["winner"]["id"], "precision")

    def test_replay_does_not_load_blind_data_or_personal_database(self):
        with patch("app.improvement.policy_replay.load_holdout", wraps=load_holdout) as load:
            replay = optimize(Backend(False, "light", Path("unused")), DEFAULT, {})
        self.assertEqual([c.args[0] for c in load.call_args_list], ["v1", "v2"])
        self.assertEqual(replay["cases"], 126)
        self.assertTrue(replay["winner"])
        self.assertEqual(replay["winner"]["scope_violations"], 0)
