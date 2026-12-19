"""Offline model-source classification, ingestion and model-tab search checks."""
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from app.ingestion.catalog import MODEL_SOURCES, parse_feed, parse_releases
from app.storage.store import Store


def evaluate():
    dataset = Path(__file__).with_name("datasets") / "model_releases_v1.json"
    data = json.loads(dataset.read_text(encoding="utf-8"))
    sources = {source.key: source for source in MODEL_SOURCES}
    items = "".join(f"<item><title>{escape(title)}</title><link>https://example.org/{i}</link>"
                    "<pubDate>2026-01-01</pubDate></item>" for i, (title, _) in enumerate(data["rss"]))
    mixed = parse_feed(f"<rss>{items}</rss>".encode(), sources["openai"])
    categories = {row["title"]: row["category"] for row in mixed}
    correct = sum(categories.get(title) == label for title, label in data["rss"])
    samples = {k: data[k].encode() for k in ("deepseek", "anthropic")}
    for key, name in data["registry"].items():
        samples[key] = json.dumps([dict(id=name, private=False, createdAt="2026-02-01T00:00:00Z")]).encode()
    batches = {"openai": mixed, **{k: parse_releases(payload, sources[k]) for k, payload in samples.items()}}
    results = [(dict(asdict(sources[k]), state="ok", count=len(rows)), rows) for k, rows in batches.items()]
    hits = positives = empty = negatives = 0
    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "models.sqlite3")
        store.refresh_report(results, 0, "models")
        again = store.refresh_report(results, 0, "models")
        for query, title, day in data["queries"]:
            rows = store.find(demo=False, category="models", model_browser=True, query=query, limit=5)
            if title is None:
                negatives += 1
                empty += not rows
            else:
                positives += 1
                hits += any(title in row["title"] and row["published_at"][:10] == day for row in rows)
    return {"rss_classification": (correct, len(data["rss"])), "hit_at_5": (hits, positives),
            "negative_empty": (empty, negatives), "replay_writes": (again["added"] + again["updated"], 0)}


if __name__ == "__main__":
    scores = evaluate()
    print(json.dumps(scores))
    if any(actual != target for actual, target in scores.values()):
        raise SystemExit(1)
