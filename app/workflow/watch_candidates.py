"""Bounded local change detection and evidence selection for one watched topic."""
from datetime import datetime
from hashlib import sha256
from itertools import combinations
import json
import re

from app.workflow import deep_research, evidence_audit, paper_comparison

MAX_CHECKED = 8


def _stamp(row):
    # Bookmark state, search rank and the passage that happened to match are not evidence changes.
    values = [row.get(k) for k in ("title", "summary", "source", "url", "revision", "updated_at",
                                   "published_at", "sha256", "openalex_id", "cites")]
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def records(db, keys):
    """Use the same fingerprint inputs at discovery and at download approval."""
    rows = db.execute("""
        SELECT a.id,a.title,a.summary,a.source,a.url,a.revision,a.updated_at,a.published_at,
               m.openalex_id,m.first_seen_at,d.sha256,d.fetched_at,
               (SELECT json_group_array(openalex_id) FROM paper_references WHERE article_id=a.id) AS refs
        FROM json_each(?) AS ids JOIN articles a ON a.id=ids.value
        JOIN paper_metadata m ON m.article_id=a.id
        LEFT JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
        WHERE a.demo=0 AND a.category='papers' ORDER BY ids.key
    """, (json.dumps(keys),))
    return {r["id"]: dict(r, cites=sorted(w for w in json.loads(r["refs"]) if w != r["openalex_id"]))
            for r in rows}


def fingerprints(window):
    return {key: _stamp(row) for key, row in window.items()}


def scan(store, topic):
    """Read only small candidate records. Do not load full papers on an unchanged check."""
    hits = deep_research.candidates(store, topic, deep_research._terms(topic))
    with store.connection() as db:
        window = records(db, [r["id"] for r in hits])
    # Never pair an old search hit with newer, unchecked content during a concurrent ingest.
    for hit in hits:
        current = window.get(hit["id"])
        if current and any(hit[k] != current[k] for k in ("title", "summary", "url", "revision")):
            raise paper_comparison.ComparisonError("检索期间资料有变，请重新检查主题")
    return window, fingerprints(window)


def baseline(window, snapshot, frozen_at, checked):
    """A follow may refer to an old report. Preserve what it actually read, including missing IDs."""
    if not snapshot:
        return {} if len(window) >= 2 else fingerprints(window)
    cutoff = datetime.fromisoformat(frozen_at)
    unchanged = {}
    for key, row in window.items():
        timestamps = [row["fetched_at"]]
        if key not in checked:
            timestamps.append(row["first_seen_at"])
        if any(t and datetime.fromisoformat(t) >= cutoff for t in timestamps):
            continue
        unchanged[key] = _stamp(row)
    unchanged.update({row["id"]: _stamp(row) for row in snapshot})
    return unchanged


def recommend(window, report):
    """Prioritize missing evidence in selected works, then uncached adjacent work."""
    papers = report.get("comparison", {}).get("papers", [])
    chosen = dict(zip(report.get("paper_ids", []), papers, strict=True))
    options = []
    for key, row in window.items():
        if row["sha256"] or not re.fullmatch(r"https://arxiv\.org/abs/\d{4}\.\d{4,5}", row["url"]):
            continue
        paper = chosen.get(key)
        gaps = []
        if paper:
            if not any(item["value"] for item in paper["results"]) and not paper.get("experiments"):
                gaps.append("定量结果")
            if not paper["limitation"]:
                gaps.append("局限")
            if not paper["method"]:
                gaps.append("方法")
        if gaps:
            reason = "已选论文，优先核对" + "、".join(gaps)
        elif paper:
            reason = "已选论文，补充正文和实验表"
        else:
            reason = "同主题候选，可查找摘要之外的证据"
        item = dict(id=key, revision=row["revision"], title=row["title"], reason=reason)
        options.append(((bool(paper), len(gaps), bool(row["revision"])), item))
    options.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in options[:5]]


def select(store, topic, window, marks, seen, snapshot):
    """Reuse bound excerpts for unchanged IDs. Examine at most eight candidates, including reused ones."""
    prior = {row["id"]: row for row in snapshot}
    retained = [key for key in prior if key in window]
    others = [key for key in window if key not in prior]
    others.sort(key=lambda key: bool(window[key]["sha256"]), reverse=True)
    changed = [key for key in others if marks[key] != seen.get(key)]
    backup = [key for key in others if marks[key] == seen.get(key)]
    if len(window) < 2:
        return [], 0, 0
    reuse = {key: prior[key] for key in retained if _stamp(prior[key]) == marks[key]}
    terms = deep_research._terms(topic)
    keys, rows = [], dict(reuse)
    # Only reopen old alternatives if a revision leaves fewer than two usable papers.
    for group in (retained + changed, backup):
        batch = group[:MAX_CHECKED - len(keys)]
        if not batch:
            continue
        keys.extend(batch)
        pending = [key for key in batch if key not in reuse]
        for i in range(0, len(pending), 5):
            for row in paper_comparison.collect(store, pending[i:i+5], candidates=True):
                if _stamp(row) != marks[row["id"]]:
                    raise paper_comparison.ComparisonError("候选论文已变化，请重新检查主题")
                rows[row["id"]] = row

        # A matched passage may have been dropped by extraction. Repeat topic checks
        # against only evidence that could actually reach a reader.
        pool = [rows[key] for key in keys]
        bound = paper_comparison.compare(pool, keys)["papers"]
        valid = []
        for i, (row, paper) in enumerate(zip(pool, bound, strict=True)):
            if not (paper["method"] or paper["results"] or paper["limitation"] or paper["experiments"]):
                continue
            if deep_research._relevant(terms, row) or any(
                    deep_research._relevant(terms, dict(row, passage=p)) for p in row["passages"]):
                valid.append(i)
        if len(valid) >= 2:
            break

    def rank(indices):
        audit = evidence_audit.audit({"papers": [bound[i] for i in indices]})
        # Do not raise the apparent support by dropping contradictory measurements.
        return (len(audit["conflicts"]), deep_research.coverage(audit), sum(audit["counts"].values()),
                sum(keys[i] in prior for i in indices))

    if len(valid) > deep_research.MAX_PAPERS:
        valid = max(combinations(valid, deep_research.MAX_PAPERS), key=rank)
    return [pool[i] for i in valid], len(keys) - len(reuse), len(reuse)
