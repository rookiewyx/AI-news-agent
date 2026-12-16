"""Offline coverage of a labelled reading list. No API calls and no user DB writes."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from app.ingestion.catalog import ARXIV_FEEDS, SOURCES, make_article
from app.ingestion.paper_providers import PROVIDERS
from app.paths import DATASETS
from app.storage import paper_library
from app.storage.papers import IDENTIFIERS
from app.storage.store import Store


def measure(store, targets):
    """Each target is one (query, identifier) pair. Absent papers count as misses."""
    if not isinstance(targets, list) or not targets:
        raise ValueError("请提供非空目标列表")
    covered = hits = 0
    with store.connection() as db:
        for case in targets:
            fields = set(case).intersection(IDENTIFIERS) if isinstance(case, dict) else set()
            if (len(fields) != 1 or set(case) != fields | {"query"}
                    or not all(isinstance(v, str) and v.strip() for v in case.values())
                    or len(case["query"]) > 200):
                raise ValueError("每项需要 query 和一个非空的论文标识字段")
            key = fields.pop()
            value = case[key].strip()
            if key == "doi":
                value = value.lower()
            row = db.execute(f"""SELECT m.article_id FROM paper_metadata m JOIN articles a ON a.id=m.article_id
                                  WHERE m.{key}<>'' AND m.{key}=? AND a.demo=0 AND a.category='papers'""",
                             (value,)).fetchone()
            if row:
                covered += 1
                page = paper_library.browse(store, case["query"], "relevance", 0, 5)
                hits += any(article["id"] == row[0] for article in page["items"])
    return {"targets": len(targets), "covered": covered, "hit_at_5": hits}


def _article(row):
    source, identifier, title, summary, metadata = row
    providers = {**ARXIV_FEEDS, **PROVIDERS, "hf": next(s for s in SOURCES if s.key == "hf-papers")}
    if source == "openalex":
        url = "https://openalex.org/" + identifier
    elif source == "openreview":
        url = "https://openreview.net/forum?id=" + identifier
    else:
        url = "https://arxiv.org/abs/" + identifier
    article = make_article(providers[source], title, summary, url, "2023-01-06")
    return article | {"paper": metadata}


def regression(store):
    text = (DATASETS / "papers_v1.json").read_text(encoding="utf-8")
    data = json.loads(text)
    rows, targets, expected = data["rows"], data["targets"], data["expected"]
    baseline = [_article(r) for r in rows if r[0] in ("hf", "cs.AI")]
    rest = [_article(r) for r in rows if r[0] not in ("hf", "cs.AI")]
    with store.connection() as db:
        store._save_articles(db, baseline)
    before = measure(store, targets)
    with store.connection() as db:
        store._save_articles(db, rest)
    after = measure(store, targets)
    metrics = paper_library.quality(store)
    with store.connection() as db:
        added, changed = store._save_articles(db, baseline + rest)
    actual = {key: metrics[key] for key in ("total", "overlap", "with_doi", "with_authors")}
    passed = (actual | {"first_covered": before["covered"]} == expected
              and after["covered"] == after["hit_at_5"] == len(targets) and added == changed == 0)
    return {"sha256": sha256(text.encode()).hexdigest(), "observations": len(rows),
            "initial": before, "expanded": after, "metadata": actual,
            "replay_changes": added + changed, "passed": passed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="只读已迁移的 SQLite 论文库")
    parser.add_argument("--targets", type=Path, help="目标论文 JSON 列表")
    args = parser.parse_args()
    if args.database or args.targets:
        if not (args.database and args.targets):
            parser.error("--database 和 --targets 需要同时提供")
        try:
            cases = json.loads(args.targets.read_text(encoding="utf-8-sig"))
            result = measure(Store(args.database, read_only=True), cases)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.error(f"请检查已迁移的数据库及目标清单格式。{exc}")
    else:
        with TemporaryDirectory() as folder:
            result = regression(Store(Path(folder) / "fixture.db"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("passed", True):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
