"""Offline arXiv excerpt replay through local discovery, review, export and version comparison."""
import asyncio
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.agent.assistant import Assistant
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.paths import DATASETS
from app.storage.store import Store
from app.workflow import fulltext_batches, report_diff, report_queue
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs
from app.workflow.research_watches import ResearchWatches
from eval.evaluate_real_papers import FINGERPRINT


def _corpus():
    text = (DATASETS / "comparison_real_v1.json").read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected arXiv excerpt fixture fingerprint")
    cases = json.loads(text)["cases"]
    # No paper titles or dates were collected. Use only the public identifier
    # in the required title field. Never index case IDs, labels or expectations.
    articles = {c["id"]: make_article(ARXIV_SOURCE, "arXiv " + c["url"].rsplit("/", 1)[1],
                                      c["excerpt"], c["url"], "", plain_text=True) for c in cases}
    return articles, {c["id"]: c for c in cases}


def _blocked(action, key):
    try:
        action(key)
    except ReportError as error:
        return error.status_code == 409
    return False


def _facts_ok(case, paper):
    facts = [f for f in (paper["method"], *paper["results"], paper["limitation"]) if f]
    if (not facts or paper["has_fulltext"] or paper["experiments"]
            or any(f["quote"] != case["excerpt"] or f["url"] != case["url"] or f["ordinal"] != 0 for f in facts)):
        return False
    if case["kind"] == "method":
        return bool(paper["method"]) and not paper["results"]
    if not paper["results"]:
        return False
    points = [f for f in paper["results"] if f["value"]]
    if "expected" not in case:
        return not points  # Neither a relative gain nor a range is a measured point.
    if len(points) != 1:
        return False
    return all((points[0][k].casefold() == v.casefold() if k in ("metric", "dataset") else points[0][k] == v)
               for k, v in case["expected"].items())


async def _replay(store):
    articles, cases = _corpus()
    harness = SimpleNamespace(configuration_error="", model="offline",
                              run=AsyncMock(side_effect=AssertionError("Unexpected model call")))
    jobs = ResearchJobs(store, Assistant(store, harness))
    jobs.initialize()
    totals, hits, misses = Counter(), Counter(), {}

    def check(name, metric, ok):
        totals[metric] += 1
        hits[metric] += int(bool(ok))
        if not ok:
            misses.setdefault(name, []).append(metric)

    def ingest(keys):
        with store.connection() as db:
            store._save_articles(db, [articles[key] for key in keys])

    async def research(name, topic, expected=(), *, insufficient=0):
        key = jobs.create(ReportSpec(topic=topic, deep=True, request_id=name))["id"]
        before = harness.run.await_count
        result = await jobs.run(key)
        execution = result["execution"]
        check(name, "no_model", harness.run.await_count == before and execution["model_calls"] == 0
              and execution["requests"] == 0 and execution["tokens"] == 0)
        check(name, "approval_gate", _blocked(jobs.export, key))
        if not expected:
            check(name, "abstained", result["status"] == "interrupted" and result.get("stop_reason")
                  and result["rounds"][-1]["selected"] == insufficient and not result["sources"]
                  and not result["answer"] and not result.get("comparison") and _blocked(jobs.approve, key))
            return result, ""

        ids = [articles[k]["id"] for k in expected]
        check(name, "selection", result["status"] == "review" and bool(result["answer"])
              and Counter(result.get("paper_ids", [])) == Counter(ids)
              and len(result["sources"]) == len(result.get("comparison", {}).get("papers", [])) == len(ids))
        if result["status"] != "review":
            return result, ""

        comparison = result["comparison"]
        audit = comparison["audit"]
        check(name, "coverage", audit["level"] == "weak" and "全文" in audit["gaps"]
              and audit["counts"]["result"] == sum(cases[k]["kind"] == "measurement" for k in expected)
              and not comparison["shared_metrics"] and not audit["conflicts"])
        approved = jobs.approve(key)
        markdown = jobs.export(key)
        check(name, "approved_export", approved["status"] == "approved" and bool(markdown)
              and set(c["url"] for c in cases.values() if c["url"] in markdown) == {cases[k]["url"] for k in expected})
        for k in expected:
            case, paper_id = cases[k], articles[k]["id"]
            if paper_id not in result["paper_ids"]:
                check(name + "/" + k, "binding", False)
                continue
            i = result["paper_ids"].index(paper_id)
            source = result["sources"][i]
            paper = comparison["papers"][i]
            linked_quote = f"{case['excerpt']} <{case['url']}>"
            check(name + "/" + k, "binding", source["number"] == paper["number"] == i + 1
                  and source["summary"] == case["excerpt"] and not source["demo"]
                  and source["url"] + "v" + str(source["revision"]) == case["url"]
                  and _facts_ok(case, paper) and linked_quote in " ".join(markdown.split()))
        return approved, markdown

    ingest(k for k in articles if k not in {"R05", "R07"})
    first, original = await research("accuracy-before", "accuracy", ("R06", "R10"))
    # Reuse the approved baseline. A watch preserves prior evidence that a fresh search can omit.
    with store.connection() as db:
        db.execute(report_queue.SCHEMA)
        db.executescript(fulltext_batches.SCHEMA)
    watches = ResearchWatches(jobs, asyncio.Semaphore(1))
    watches.initialize()
    if original:
        watch = await watches.create(first["id"])
    ingest(["R07"])
    if original:
        watches.notify()
        await watches.worker
        updated = (await watches.list(watch["id"]))[0]
        latest = updated["versions"][0]
        draft = jobs.get(latest["report_id"])
        delta = latest["diff"] or {}
        expected = {articles[k]["id"] for k in ("R06", "R07", "R10")}
        check("accuracy-watch", "watch_update",
              len(updated["versions"]) == 2 and set(draft["paper_ids"]) == expected
              and draft["rounds"][0]["checked"] == 1 and draft["execution"]["model_calls"] == 0
              and not harness.run.await_count and draft["status"] == "review" and _blocked(jobs.export, draft["id"])
              and [item["id"] for item in delta.get("added", [])] == [articles["R07"]["id"]]
              and not delta["removed"] and delta["resolved"] == ["定量结果"])
        repeated = await watches.manage(watch["id"], "check")
        check("accuracy-watch", "watch_idempotency", repeated["versions"] == updated["versions"])
    await watches.close()
    second, _ = await research("accuracy-after", "accuracy", ("R06", "R07"))
    if original and second["status"] == "approved":
        diff = report_diff.compare(first, second)
        check("accuracy-after", "version_delta",
              [row["id"] for row in diff["added"]] == [articles["R07"]["id"]]
              and [row["id"] for row in diff["removed"]] == [articles["R10"]["id"]]
              and diff["resolved"] == ["定量结果"] and not diff["opened"] and not diff["changed"])
        check("accuracy-before", "frozen_export", original == jobs.export(first["id"]))

    ingest(["R05"])
    await research("prompting", "chain-of-thought prompting", ("R03", "R04"))
    await research("success", "success rate", ("R04", "R08"))
    await research("gsm8k", "GSM8K", ("R07", "R10"))
    await research("one-source", "HumanEval", insufficient=1)
    await research("terms-in-different-papers", "GSM8K HumanEval")
    await research("no-source", "quantum entanglement")
    scores = {k: {"hits": hits[k], "total": totals[k]} for k in sorted(totals)}
    return {"dataset_sha256": FINGERPRINT, "scope": "local research on short arXiv excerpts",
            "papers": len(articles), "jobs": totals["no_model"], "scores": scores,
            "misses": misses, "passed": not misses}


def evaluate():
    with TemporaryDirectory() as folder:
        return asyncio.run(_replay(Store(Path(folder) / "research.sqlite3")))


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
