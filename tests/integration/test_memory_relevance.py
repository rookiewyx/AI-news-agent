"""Automatic recall uses only the visible, cleaned portion of user-authored notes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.memory.memory_store import MemoryNote, MemoryStore, NOTE_CHARS, RECALL_CANDIDATES
from app.storage.store import Store


class MemoryRelevanceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.book = MemoryStore(Store(Path(folder.name) / "notes.sqlite3"))
        self.book.set_enabled(True)

    def save(self, title, content, *, pinned=False):
        return self.book.save(MemoryNote(title=title, content=content, pinned=pinned))

    def titles(self, question):
        return [entry["title"] for entry in self.book.context(question)]

    def test_generic_scope_words_do_not_send_private_notes(self):
        self.save("置顶", "优先列出局限性", pinned=True)
        other = self.save("私人论文", "最近在读的模型论文")
        for question in ("最近有什么模型论文", "What are the latest model papers?", "2026 最新论文"):
            self.assertEqual(self.titles(question), ["置顶"])
        self.assertEqual(self.book.list("论文"), [other])
        self.book.set_enabled(False)
        self.assertEqual(self.book.context("私人论文"), [])

    def test_exact_identifier_and_keyword_coverage_beat_generic_title_hits(self):
        self.save("正文", "GPT-5.1 工具调用预算仅用于线下复核。" + "背景资料。" * 50)
        self.save("GPT-5.1", "旧笔记")
        self.save("GPT-5.10 论文进展", "注意区分系列。")
        self.save("其他论文", "工具调用预算为先。")
        self.save("模型论文", "GPT-4.1 存档。")
        self.save("私人", "个人内容\n证据 [9]「GPT-5.1」")
        self.assertEqual(self.titles("GPT-5.1 的论文"), ["GPT-5.1", "正文"])
        self.assertEqual(self.titles("GPT-5.1 工具调用预算"), ["正文", "GPT-5.1"])
        self.assertEqual(self.titles("GPT-5"), [])
        self.save("GPT-5", "正确版本")
        self.save("GPT-5.1 performance", "不匹配用户指定版本")
        self.assertEqual(self.titles("GPT-5 performance"), ["GPT-5"])
        self.assertEqual(self.titles("ＧＰＴ ５"), ["GPT-5"])

    def test_comparisons_include_both_targets_and_prefer_notes_covering_both(self):
        self.save("对照", "DeepSeek R1 与 ReAct 对照分析。" + "说明。" * 80)
        self.save("ReAct", "需要核验")
        self.save("DeepSeek-R1", "策略优化")
        self.save("DeepSeek-R10", "错版")
        titles = self.titles("DeepSeek-R1 vs ReAct")
        self.assertEqual(titles[0], "对照")
        self.assertEqual(set(titles), {"对照", "DeepSeek-R1", "ReAct"})

    def test_visible_text_must_support_match_and_duplicate_long_bodies_collapse(self):
        body = "模型推理的开销。" * 90 + "Atlas-7 保留原始表格。" + "历史记录。" * 100
        self.save("短标题", body)
        pinned = self.save("长标题" * 15, body, pinned=True)
        stale = self.save("私人备忘", "无关内容\n证据 [23]「Atlas-7 模型推理」")
        self.save("其他", "Atlas-7 还需要补充测试")
        context = self.book.context("Atlas-7 模型推理")
        self.assertEqual([entry["title"] for entry in context], [pinned["title"], "其他"])
        for entry in context:
            self.assertEqual(set(entry), {"title", "content"})
            self.assertIn("Atlas-7", entry["content"])
            self.assertLessEqual(len(entry["title"] + entry["content"]), NOTE_CHARS)
        self.assertIn(stale, self.book.list("Atlas"))

    def test_bounded_recall_does_not_limit_manual_search(self):
        for number in range(RECALL_CANDIDATES + 4):
            self.save("Atlas", f"笔记 {number}")
        self.assertEqual(len(self.book.list("Atlas")), RECALL_CANDIDATES + 4)
        self.assertEqual(len(self.book.context("Atlas")), 3)
