"""Long-term memory checks with local temporary SQLite databases only."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pydantic import ValidationError

from app.memory.memory_store import MemoryNote, MemoryStore, NoteError
from app.storage.store import Store


class MemoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "radar.sqlite3"
        self.store = Store(self.path)
        self.memory = MemoryStore(self.store)

    def test_suggest_expire_and_reject_outdated_edits(self):
        self.assertIsNone(self.memory.suggest("以后请用表格回答"))
        self.memory.set_enabled(True)
        proposal = self.memory.suggest("以后请用表格回答。今天有哪些论文？")
        self.assertEqual(proposal["kind"], "procedural")
        self.assertEqual(self.memory.list(), [])
        note = self.memory.save(MemoryNote(**proposal, ttl_days=1, pinned=True))
        self.assertTrue(self.memory.context("RAG"))
        with self.store.connection() as db:
            db.execute("UPDATE memory_notes SET expires_at='2020-01-01',updated_at='2020-01-01'")
        self.assertEqual(self.memory.context("表格"), [])
        self.assertEqual(self.memory.list()[0]["kind"], "procedural")
        with self.assertRaises(NoteError):
            self.memory.save(MemoryNote(**proposal, expected_update=note["updated_at"]), note["id"])

    def test_semantic_recall_opt_in_excludes_private_notes_and_version_questions(self):
        from unittest.mock import Mock
        self.memory.set_enabled(True)
        self.memory.save(MemoryNote(title="偏好", content="颜色尽量柔和", semantic_recall=True))
        self.memory.save(MemoryNote(title="私人", content="绝不能发送", semantic_recall=True,
                                    exclude_from_recall=True))
        self.memory.save(MemoryNote(title="手记", content="仅词面匹配"))
        index = self.store.vector_index = Mock()
        index.encode.return_value = [[0.1, 1.0], [0.1, 1.0]]
        notes = self.memory.context("向量检索")
        self.assertEqual([n["title"] for n in notes], ["偏好"])
        self.assertEqual(len(index.encode.call_args.args[0]), 2)
        self.assertEqual(self.memory.context("Qwen-99"), [])
        index.encode.assert_called_once()

    def test_assistant_preference_is_only_a_draft_and_never_saved_automatically(self):
        import asyncio
        from app.agent.assistant import Assistant, Question

        self.memory.set_enabled(True)
        assistant = Assistant(self.store, memory=self.memory)
        request = Question(question="以后请用表格回答。", mode="general")
        result = asyncio.run(assistant.run(request))
        self.assertEqual(result["memory_suggestion"]["kind"], "procedural")
        self.assertEqual(self.memory.list(), [])
        self.memory.set_enabled(False)
        self.assertNotIn("memory_suggestion", asyncio.run(assistant.run(request)))

    def test_pins_leave_room_for_topical_note(self):
        self.memory.set_enabled(True)
        self.memory.save(MemoryNote(title="评测", content="RAG 重点关注召回率"))
        for i in range(3):
            self.memory.save(MemoryNote(title="习惯", content=f"采用格式编号 {i}", pinned=True))
        self.assertIn("评测", [x["title"] for x in self.memory.context("RAG")])

    def test_manual_notes_survive_restart_recall_is_opt_in(self):
        self.assertFalse(self.memory.enabled())
        note = self.memory.save(MemoryNote(title="个人偏好", content="回答尽量使用简短表格", pinned=True))
        self.assertEqual(self.memory.context("RAG"), [])
        self.assertEqual(self.memory.list(), [note])
        self.memory.set_enabled(True)
        reopened = MemoryStore(Store(self.path))
        self.assertEqual(reopened.context("RAG"), [{"title": note["title"], "content": note["content"]}])
        reopened.set_enabled(False)
        self.assertFalse(self.memory.enabled())
        self.assertEqual(self.memory.context("RAG"), [])
        self.assertEqual(self.memory.list(), [note])
        self.assertEqual(self.store.runs(), [])
        self.assertEqual(self.store.find(demo=True, query="简短表格"), [])

    def test_chinese_search_edit_and_delete_update_both_indexes(self):
        self.memory.set_enabled(True)
        saved = self.memory.save(MemoryNote(title="模型推理", content="对比前缀缓存和连续批处理"))
        self.assertEqual(self.memory.context("前缀缓存如何复用？")[0]["title"], "模型推理")
        self.assertEqual(self.memory.list("前缀缓存"), [saved])
        updated = self.memory.save(MemoryNote(title="Agent", content="工具调用预算"), saved["id"])
        self.assertEqual(saved["created_at"], updated["created_at"])
        self.assertEqual(self.memory.context("前缀缓存"), [])
        self.assertEqual(self.memory.list("agent"), [updated])
        self.assertTrue(self.memory.delete(saved["id"]))
        self.assertFalse(self.memory.delete(saved["id"]))
        self.assertEqual(self.memory.context("agent"), [])
        self.assertEqual(self.memory.list(), [])
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_search").fetchone()[0], 0)
        with self.assertRaises(NoteError) as exc:
            self.memory.save(MemoryNote(title="test", content="removed"), saved["id"])
        self.assertEqual(exc.exception.status_code, 404)

    def test_duplicate_create_and_conflicting_edits(self):
        note = MemoryNote(title="ＲＡＧ", content="首选   Reranker")
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(self.memory.save, [note] * 4))
        self.assertTrue(all(row == rows[0] for row in rows))
        self.assertEqual(self.memory.save(MemoryNote(title="rag", content="首选 reranker")), rows[0])
        other = self.memory.save(MemoryNote(title="BERT", content="优先评测"))
        with self.assertRaises(NoteError) as exc:
            self.memory.save(note, other["id"])
        self.assertEqual(exc.exception.status_code, 409)
        self.assertEqual(self.memory.list("BERT"), [other])
        self.assertEqual(self.memory.list("RAG"), [rows[0]])

    def test_pins_recency_budget_and_old_citation_stripping(self):
        self.memory.set_enabled(True)
        self.memory.save(MemoryNote(title="表格 [9]", content="中文回答 [1]\n证据 [1]「旧原文」", pinned=True))
        self.memory.save(MemoryNote(title="格式", content="中文回答", pinned=True))
        self.memory.save(MemoryNote(title="旧偏好", content="关注多模态", pinned=True))
        self.memory.save(MemoryNote(title="题" * 120, content="词" * 500 + "BERT" + "词" * 800))
        self.memory.save(MemoryNote(title="无关", content="批处理性能"))
        recalled = self.memory.context("BERT")
        self.assertEqual(len(recalled), 3)
        self.assertEqual([n["title"] for n in recalled[:2]], ["旧偏好", "格式"])
        self.assertIn("BERT", recalled[2]["content"])
        self.assertLessEqual(sum(len(n["title"] + n["content"]) for n in recalled), 1200)
        self.assertEqual(len(self.memory.context("unrelated")), 2)
        self.assertIn("旧原文", self.memory.list("表格")[0]["content"])

    def test_excludes_stale_evidence_but_keeps_user_text(self):
        self.memory.set_enabled(True)
        self.memory.save(MemoryNote(title="记忆 ［15］", content="喜欢短回答 [3]\n证据 [3]「已过期的内容」", pinned=True))
        self.memory.save(MemoryNote(title="证据", content="证据 [6]「不复用」", pinned=True))
        self.assertEqual(self.memory.context(""), [{"title": "记忆", "content": "喜欢短回答"}])
        self.assertEqual(self.memory.list('"""*(){}'), [])

    def test_recent_preference_wins_equal_relevance_and_disabled_stops_recall(self):
        self.memory.set_enabled(True)
        for token in ["alpha", "bravo", "delta", "omega"]:
            self.memory.save(MemoryNote(title="benchmark", content=token))
        with self.store.connection() as db:
            db.execute("UPDATE memory_notes SET updated_at='2020-01-01T00:00:00+08:00' WHERE content='omega'")
        recent = self.memory.context("Benchmark")
        self.assertEqual([entry["content"] for entry in recent], ["delta", "bravo", "alpha"])
        self.assertEqual(self.memory.context("无关问题"), [])
        self.memory.set_enabled(False)
        self.assertEqual(self.memory.context("benchmark"), [])
        self.assertEqual(len(self.memory.list("benchmark")), 4)

    def test_read_only_open_never_creates_or_changes_notes(self):
        other_path = self.path.with_name("legacy.db")
        Store(other_path)
        legacy = MemoryStore(Store(other_path, read_only=True))
        self.assertEqual(legacy.list(), [])
        self.assertFalse(legacy.enabled())
        self.assertEqual(legacy.context("test"), [])
        self.memory.save(MemoryNote(title="query", content="local"))
        reader = MemoryStore(Store(self.path, read_only=True))
        self.assertEqual(reader.list(), self.memory.list())
        for method, arg in [(reader.save, MemoryNote(title="a", content="b")),
                            (reader.set_enabled, True), (reader.delete, self.memory.list()[0]["id"])]:
            with self.assertRaises(NoteError) as exc:
                method(arg)
            self.assertEqual(exc.exception.status_code, 403)

    def test_reject_oversize_or_blank_note(self):
        for bad in [{"title": "  "}, {"content": " \n\t"}, {"title": "a\nb"}, {"title": "t" * 121},
                    {"content": "ab\x00cd"}, {"content": "c" * 3001}, {"pinned": "yes"}, {"metadata": []}]:
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                MemoryNote.model_validate({"title": "note", "content": "ok"} | bad)
        self.assertEqual(MemoryNote(title="  q  ", content=" a \n").content, "a")
