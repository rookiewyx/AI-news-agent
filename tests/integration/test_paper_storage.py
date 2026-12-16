"""Synthetic multi-source articles. Never initialize or query a user database."""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.ingestion.catalog import Source, make_article
from app.ingestion.paper_text import _save, _source, paper_info
from app.retrieval.vector_index import fingerprint
from app.storage import papers
from app.storage.store import Store


PREPRINT = "https://arxiv.org/abs/2609.12345"
ALEX = "https://openalex.org/W824"
REVIEW = "https://openreview.net/forum?id=rk-Example"
TITLE = "Evaluating Atlas on retrieval tasks"
FIRST = "2026-10-14T15:00:00+08:00"
SECOND = "2026-10-15T15:00:00+08:00"


def paper(name, url, *, title=TITLE, published="2026-09-10", summary="Original research.", **fields):
    record = make_article(Source("fixture", name, "", "papers"), title, summary, url, published)
    return dict(record, paper=fields)


class PaperStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "papers.sqlite3"
        self.store = Store(self.path)

    def save(self, *records, when=FIRST):
        matched = []
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            counts = self.store._save_articles(db, records, seen_at=when, matched=matched)
        return counts, matched

    def details(self, key):
        with self.store.connection() as db:
            return papers.metadata(db, [key])[key]

    def test_cross_provider_identity_promotes_preprint_and_keeps_original_bookmark(self):
        first = paper("OpenAlex", ALEX, doi="https://doi.org/10.1234/Ab.C", citation_count=38,
                      authors=["J Lee"], categories=["cs.MA", "cs.CL"])
        key = first["id"]
        self.assertEqual(self.save(first), ((1, 0), [key]))
        self.store.bookmark(key, True)
        second = paper("OpenReview", REVIEW, doi="10.1234/ab.c", title="A revised Atlas",
                       venue="Example 2026", review_status="accepted")
        third = paper("arXiv API", PREPRINT + "v3", doi="10.1234/ab.c", title="Atlas revisited",
                      published="2026-09-01", authors=["J Lee", "F Tan"], categories=["cs.AI"])
        self.assertEqual(self.save(second, third, when=SECOND), ((0, 1), [key, key]))
        self.assertEqual(self.save(first, second, third, when=SECOND), ((0, 0), [key, key, key]))
        self.store = Store(self.path)
        record, = self.store.find(demo=False, saved=True)
        self.assertEqual((record["id"], record["url"], record["revision"]), (key, PREPRINT, 3))
        self.assertEqual(record["published_at"], "2026-09-01T00:00:00+00:00")
        info = self.details(key)
        self.assertEqual((info["arxiv_id"], info["openreview_id"], info["openalex_id"]),
                         ("2609.12345", "rk-Example", "W824"))
        self.assertEqual((info["doi"], info["first_seen_at"]), ("10.1234/ab.c", FIRST))
        self.assertEqual(info["categories"], ["cs.AI", "cs.CL", "cs.MA"])
        self.assertEqual(info["authors"], ["J Lee", "F Tan"])
        self.assertEqual((info["venue"], info["review_status"], info["citation_count"]),
                         ("Example 2026", "accepted", 38))
        self.assertEqual({item["url"] for item in info["sources"]}, {ALEX, REVIEW, PREPRINT})

    def test_preprint_doi_and_alternate_landing_page_do_not_duplicate_records(self):
        arxiv = paper("arXiv cs.AI", PREPRINT)
        alex = paper("OpenAlex", ALEX, title="Different title", doi="10.48550/arXiv.2609.12345")
        hf = paper("HF", PREPRINT, source_url="https://huggingface.co/papers/2609.12345")
        key = arxiv["id"]
        self.assertEqual(self.save(arxiv, alex, hf), ((1, 0), [key] * 3))
        self.assertEqual(self.save(arxiv, alex, hf, when=SECOND), ((0, 0), [key] * 3))
        urls = {s["source"]: s["url"] for s in self.details(key)["sources"]}
        self.assertEqual(urls, {"arXiv cs.AI": PREPRINT, "OpenAlex": ALEX, "HF": hf["paper"]["source_url"]})
        with self.store.connection() as db:
            dates = db.execute("SELECT DISTINCT first_seen_at,last_seen_at FROM paper_sources").fetchall()
            self.assertEqual([tuple(r) for r in dates], [(FIRST, SECOND)])

    def test_title_match_needs_corroboration_and_no_conflicting_ids(self):
        first = paper("OpenReview", REVIEW, authors=["J Lee"])
        same = paper("arXiv API", PREPRINT, title=TITLE.upper(), authors=["J. Lee"])
        other = paper("arXiv API", "https://arxiv.org/abs/2609.12346", authors=["J Lee"])
        unknown = paper("OpenAlex", ALEX)
        key = first["id"]
        expected = [key, key, other["id"], unknown["id"]]
        self.assertEqual(self.save(first, same, other, unknown), ((3, 0), expected))
        self.assertEqual(self.save(first, same, other, unknown), ((0, 0), expected))
        self.assertEqual(len(self.store.find(demo=False, query="Atlas")), 3)
        self.assertEqual(self.details(key)["arxiv_id"], "2609.12345")

    def test_conflicting_link_cannot_reassign_or_overwrite_another_paper(self):
        left = paper("OpenAlex", ALEX, doi="10.1234/test")
        right = paper("arXiv API", PREPRINT, title="Unrelated research")
        self.save(left, right)
        bridge = paper("Other", PREPRINT, doi="10.1234/test", venue="Wrong conference")
        self.assertEqual(self.save(bridge), ((0, 0), []))
        self.assertFalse(self.details(left["id"])["arxiv_id"])
        self.assertFalse(self.details(right["id"])["venue"])

    def test_fill_missing_abstract_and_keep_the_source_that_supplied_it(self):
        catalog = paper("OpenAlex", ALEX, summary="", doi="10.1234/atlas")
        review = paper("OpenReview", REVIEW, summary="A heliotrope result.", doi="10.1234/atlas")
        key = catalog["id"]
        self.assertEqual(self.save(catalog, review, catalog), ((1, 0), [key] * 3))
        hit, = self.store.find(demo=False, query="heliotrope")
        self.assertEqual((hit["id"], hit["url"], hit["source"]), (key, REVIEW, "OpenReview"))
        self.assertEqual(self.details(key)["year"], 2026)
        self.assertEqual(self.save(catalog, review), ((0, 0), [key, key]))

    def test_anonymous_byline_is_not_an_identity(self):
        first = paper("OpenReview", REVIEW, authors=["Anonymous"])
        second = paper("arXiv API", PREPRINT, authors=["Anonymous"])
        self.assertEqual(self.save(first, second), ((2, 0), [first["id"], second["id"]]))

    def test_date_and_citation_enrichment_preserve_indexes_but_revisions_invalidate_them(self):
        item = paper("arXiv cs.AI", PREPRINT + "v2", published="")
        key = item["id"]
        self.save(item)
        with self.store.connection() as db:
            original, _ = _source(db, key)
            db.execute("INSERT INTO article_vectors VALUES(?,?,?)",
                       (key, fingerprint(item["title"], item["summary"]), b"demo"))
        _save(self.store, key, original, "html", PREPRINT.replace("abs", "html") + "v2", b"example",
              [("Methods", "1", "A sample paragraph", "")])
        enriched = paper("OpenAlex", ALEX, arxiv_id="2609.12345", title="Index update", citation_count=9)
        self.assertEqual(self.save(enriched), ((0, 1), [key]))
        with self.store.connection() as db:
            self.assertIsNotNone(paper_info(db, key))
            self.assertEqual(db.execute("SELECT count(*) FROM article_vectors").fetchone()[0], 1)
        self.assertEqual(self.store.find(demo=False)[0]["published_at"], "2026-09-10T00:00:00+00:00")
        revision = paper("arXiv API", PREPRINT + "v3", summary="New spectrograph results.")
        self.assertEqual(self.save(revision), ((0, 1), [key]))
        self.assertEqual(self.store.find(demo=False, query="spectrograph")[0]["revision"], 3)
        with self.store.connection() as db:
            self.assertIsNone(paper_info(db, key))
            for table in ("paper_search", "paper_passages", "article_vectors"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.details(key)["citation_count"], 9)

    def test_references_resolve_after_target_arrives_and_ignore_replays(self):
        origin = paper("OpenAlex", ALEX, referenced_works=["W808", "https://openalex.org/W808", "W824", "W809"])
        key = origin["id"]
        self.assertEqual(self.save(origin), ((1, 0), [key]))
        self.assertEqual(self.details(key)["related"], [])
        target = paper("OpenAlex", "https://openalex.org/W808", title="Cited work")
        self.save(target)
        origin["paper"]["referenced_works"].reverse()
        self.assertEqual(self.save(origin, paper("OpenAlex", ALEX), when=SECOND), ((0, 0), [key, key]))
        self.assertEqual(self.details(key)["related"],
                         [{"id": target["id"], "title": target["title"], "url": target["url"]}])
        self.assertEqual(self.save(paper("OpenAlex", ALEX, referenced_works=[])), ((0, 1), [key]))
        self.assertEqual(self.details(key)["related"], [])
        self.assertEqual(self.save(origin), ((0, 1), [key]))
        with self.store.connection() as db:
            db.execute("DELETE FROM articles WHERE id=?", (key,))
            self.assertFalse(db.execute("SELECT * FROM paper_references").fetchall())

    def test_reference_updates_need_an_incoming_openalex_id_and_valid_list(self):
        source = paper("OpenAlex", PREPRINT, openalex_id="W824", referenced_works=["W808"])
        target = paper("OpenAlex", "https://openalex.org/W808", title="Earlier paper")
        key = source["id"]
        self.save(source, target)
        for fields in ({"referenced_works": []}, {"openalex_id": "W824", "referenced_works": "W1"},
                       {"openalex_id": "W824", "referenced_works": [None, "invalid"]}):
            self.assertEqual(self.save(paper("OpenAlex", PREPRINT, **fields)), ((0, 0), [key]))
        self.assertEqual(self.details(key)["related"][0]["id"], target["id"])
        with self.store.connection() as db:
            db.execute("DROP TABLE paper_references")
        with Store(self.path, read_only=True).connection() as db:
            self.assertEqual(papers.metadata(db, [key])[key]["related"], [])
        self.store = Store(self.path)
        self.assertEqual(self.save(source), ((0, 1), [key]))

    def test_reference_validation_limits_and_demo_isolation(self):
        invalid = [None, False, 123, {}, [], "https://bad.invalid/W1", "W３", "W123/", "W" + "7" * 25]
        refs = invalid + ["W824", "W1001"] + [f"W{i}" for i in range(1001, 1111)]
        origin = paper("OpenAlex", ALEX, referenced_works=refs)
        key = origin["id"]
        targets = [paper("OpenAlex", f"https://openalex.org/W{i}", title=f"Study {i}") for i in range(1001, 1009)]
        self.save(origin, *targets)
        with self.store.connection() as db:
            stored = db.execute("SELECT openalex_id FROM paper_references WHERE article_id=?", (key,))
            self.assertEqual({r[0] for r in stored}, {f"W{i}" for i in range(1001, 1101)})
            db.execute("UPDATE articles SET demo=1 WHERE id=?", (targets[0]["id"],))
            trace = []
            db.set_trace_callback(trace.append)
            related = papers.metadata(db, [key, *(t["id"] for t in targets)])[key]["related"]
            self.assertEqual(sum("FROM paper_references" in sql for sql in trace), 1)
            self.assertEqual([r["id"] for r in related], [t["id"] for t in targets[1:6]])
            db.execute("UPDATE articles SET demo=1 WHERE id=?", (key,))
            self.assertEqual(papers.metadata(db, [key])[key]["related"], [])

    def test_migration_retains_dates_ids_and_read_only_access(self):
        seed = paper("arXiv cs.AI", PREPRINT)
        self.save(seed)
        key = seed["id"]
        self.store.bookmark(key, True)
        with self.store.connection() as db:
            db.executescript("DROP TABLE paper_sources; DROP TABLE paper_metadata;")
        with Store(self.path, read_only=True).connection() as db:
            self.assertEqual(papers.metadata(db, [key]), {})
        self.store = Store(self.path)
        migrated = self.details(key)
        self.assertIsNone(migrated["first_seen_at"])
        self.assertEqual(migrated["arxiv_id"], "2609.12345")
        self.assertEqual(migrated["sources"], [{"source": "arXiv cs.AI", "url": PREPRINT}])
        self.assertEqual(self.save(seed), ((0, 0), [key]))
        self.assertIsNone(self.details(key)["first_seen_at"])
        self.assertEqual(Store(self.path).find(demo=False, saved=True)[0]["id"], key)

    def test_legacy_duplicate_urls_cannot_break_migration_or_drop_bookmarks(self):
        seed = paper("arXiv cs.AI", PREPRINT)
        other = paper("arXiv cs.CL", "https://arxiv.org/abs/2609.12346", title="Earlier legacy title")
        self.save(seed, other)
        with self.store.connection() as db:
            db.executescript("DROP TABLE paper_sources; DROP TABLE paper_metadata;")
            db.execute("UPDATE articles SET url=? WHERE id=?", (PREPRINT + "v1", other["id"]))
            db.execute("INSERT INTO bookmarks SELECT id FROM articles WHERE demo=0")
        self.store = Store(self.path)
        rows = self.store.find(demo=False, saved=True)
        self.assertEqual({r["id"] for r in rows}, {seed["id"], other["id"]})
        self.assertEqual(self.details(seed["id"])["arxiv_id"], "2609.12345")
        self.assertEqual(self.details(other["id"])["arxiv_id"], "")

    def test_batch_filters_out_nonpapers_and_demo_and_rolls_back_failures(self):
        news = make_article(Source("news", "news", "", "models"), TITLE, "", "https://example.invalid/", "")
        article = paper("OpenAlex", ALEX, categories=["cs.CL", "cs.AI"])
        self.assertEqual(self.save(news, article), ((2, 0), [article["id"]]))
        self.assertEqual(self.save(news, article), ((0, 0), [article["id"]]))
        with self.assertRaises(sqlite3.IntegrityError), self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store._save_articles(db, [paper("arXiv API", PREPRINT)])
            db.execute("INSERT INTO bookmarks VALUES ('orphan')")
        with self.store.connection() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM articles")]
            info = papers.metadata(db, ids + list(range(1300)))
            self.assertEqual(set(info), {article["id"]})
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
