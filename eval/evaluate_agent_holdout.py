"""Exercise local research jobs end to end on frozen, isolated workflow scenarios."""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.agent.assistant import Assistant
from app.ingestion.catalog import Source, make_article
from app.paths import DATASETS
from app.storage.store import Store
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs


DATASET = DATASETS / "agent_holdout_v1.json"
SHA256 = "ac3074ecf56716e242a080bc928866277e3881839c3f78d70e9f69a5dae8e515"
GROUPS = {"compare", "window", "empty", "resume", "frozen", "idempotency", "approval"}


def load_holdout():
    raw = DATASET.read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != SHA256:
        raise ValueError("agent-holdout-v1 SHA-256 mismatch. Restore the frozen fixture.")
    data = json.loads(raw)
    docs = {d["id"] for d in data["documents"]}
    cases = data["cases"]
    if len(docs) != len(data["documents"]) or len({q["id"] for q in cases}) != len(cases):
        raise ValueError("Duplicate workflow fixture ID")
    if datetime.fromisoformat(data["as_of"]).tzinfo is None or {q["group"] for q in cases} != GROUPS:
        raise ValueError("Invalid workflow clock or scenario groups")
    for case in cases:
        available = set(case["initial"] + case.get("later", []))
        if not set(case["expected"]) <= available <= docs or (not case["expected"]) != (case["group"] == "empty"):
            raise ValueError(f"Invalid targets in {case['id']}")
    return data


def _article(doc):
    record = make_article(Source("holdout", "Synthetic", "", "papers"), doc["title"], doc["summary"],
                          "https://agent-holdout.invalid/" + doc.get("revises", doc["id"]),
                          doc["published"], updated=doc.get("updated", ""))
    if not record:
        raise ValueError(f"Rejected workflow record {doc['id']}")
    return record


def _workspace(path):
    store = Store(path)
    jobs = ResearchJobs(store, Assistant(store))
    jobs.initialize()
    return jobs


def _ingest(jobs, records, names):
    with jobs.store.connection() as db:
        added, updated = jobs.store._save_articles(db, [records[name] for name in names])
        if added + updated != len(names):
            raise RuntimeError("Fixture ingestion was incomplete")


def _require(condition, reason):
    if not condition:
        raise AssertionError(reason)


@contextmanager
def _conflict(reason):
    try:
        yield
    except ReportError as error:
        _require(error.status_code == 409, reason)
    else:
        raise AssertionError(reason)


def _check_plan(job, case):
    steps = job["steps"]
    subjects = case.get("subjects", [case["topic"]])
    _require([s["tool"] for s in steps] == ["search"] * len(subjects) + ["freeze", "draft", "verify"],
             "missing or redundant workflow step")
    _require({s["query"].casefold() for s in steps if s["tool"] == "search"}
             == {s.casefold() for s in subjects}, "incorrect decomposition")


def _check_interrupted(jobs, job):
    _require(job["status"] == "interrupted" and not job["answer"], "unexpected draft without all sources")
    failed = [s for s in job["steps"] if s["status"] == "failed"]
    _require(len(failed) == 1 and failed[0]["tool"] == "search" and failed[0]["hits"] == 0,
             "expected an empty search, not another failure")
    _require(not any(s["attempts"] for s in job["steps"] if s["tool"] != "search"),
             "downstream work ran before sources were complete")
    with _conflict("approval allowed after interruption"):
        jobs.approve(job["id"])
    with _conflict("export allowed after interruption"):
        jobs.export(job["id"])


async def _scenario(path, records, case):
    jobs = _workspace(path)
    _ingest(jobs, records, case["initial"])
    spec = ReportSpec(topic=case["topic"], days=case["days"], request_id=case["id"], planner="local")
    pending = jobs.create(spec)
    job_id = pending["id"]
    _require(pending["status"] == "pending", "creation did not produce a pending job")
    if case["group"] == "idempotency":
        _require(jobs.create(spec) == pending, "request replay created another job")
        with _conflict("request ID accepted different topic"):
            jobs.create(spec.model_copy(update={"topic": "changed"}))
    if case["group"] == "approval":
        with _conflict("export allowed before first execution"):
            jobs.export(job_id)
        with _conflict("approval allowed before first execution"):
            jobs.approve(job_id)

    job = await jobs.run(job_id)
    _check_plan(job, case)
    if case["group"] in {"resume", "empty"}:
        _check_interrupted(jobs, job)
        if case["group"] == "empty":
            return
        previous = {s["id"]: s for s in job["steps"]}
        _ingest(jobs, records, case["later"])
        jobs = _workspace(path)
        _require(jobs.get(job_id) == job, "restart altered the interrupted checkpoint")
        job = await jobs.run(job_id)
        _check_plan(job, case)
        for step in job["steps"]:
            prior = previous[step["id"]]
            reused = prior["status"] == "done"
            _require(step["reused"] == reused and step["attempts"] == prior["attempts"] + int(not reused),
                     "completed work was repeated or missing work was skipped")

    _require(job["status"] == "review" and job["mode"] == "本地检索", "missing local review draft")
    _require(all(s["status"] == "done" for s in job["steps"]), "unfinished steps in review")
    expected = {records[k]["url"]: records[k]["summary"] for k in case["expected"]}
    observed = {item["url"]: item["summary"] for item in job["sources"]}
    _require(expected == observed and len(observed) == len(job["sources"]), "wrong or duplicate evidence")
    _require(all(text in job["answer"] for text in expected.values()), "source absent from local answer")
    with _conflict("export allowed before approval"):
        jobs.export(job_id)
    if case["group"] == "frozen":
        _ingest(jobs, records, case["later"])
        jobs = _workspace(path)
        _require(any(case["exclude"] in row["summary"] for row in jobs.store.find(demo=False)),
                 "revision not visible in live corpus")
        _require(await jobs.run(job_id) == job, "replay changed the frozen review draft")
    approved = jobs.approve(job_id)
    _require(approved["status"] == "approved", "approval did not persist")
    markdown = jobs.export(job_id)
    _require(all(url in markdown for url in expected), "export omitted an expected source")
    if case["group"] == "frozen":
        _require(case["retain"] in markdown and case["exclude"] not in markdown, "revision leaked into export")
    if case["group"] == "idempotency":
        _require(jobs.create(spec) == approved and await jobs.run(job_id) == approved and len(jobs.list()) == 1,
                 "replay changed a completed job")


async def run(*, verify_only=False):
    data = load_holdout()
    report = {"dataset": data["version"], "sha256": SHA256, "as_of": data["as_of"],
              "documents": len(data["documents"]), "cases": len(data["cases"])}
    if verify_only:
        return report
    records = {d["id"]: _article(d) for d in data["documents"]}
    totals, passed, failures = Counter(), Counter(), []
    with patch("app.workflow.research_jobs._now", return_value=data["as_of"]):
        for case in data["cases"]:
            totals[case["group"]] += 1
            try:
                with TemporaryDirectory(prefix="frontier-agent-holdout-") as tmp:
                    await _scenario(Path(tmp) / "workspace.db", records, case)
            except Exception as error:
                failures.append({"id": case["id"], "type": type(error).__name__, "reason": str(error)})
            else:
                passed[case["group"]] += 1
    groups = {group: {"passed": passed[group], "cases": count} for group, count in totals.items()}
    return {**report, "passed": sum(passed.values()), "groups": groups, "failures": failures}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="只检查指纹、标签与场景分组")
    summary = asyncio.run(run(verify_only=parser.parse_args().verify_only))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary.get("failures"):
        raise SystemExit(1)
