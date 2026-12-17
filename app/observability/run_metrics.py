"""Aggregate local outcomes by model, prompt and report workflow."""
from collections import Counter
import json
from math import ceil
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent.model_runtime import normalize_usage


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Literal["helpful", "irrelevant", "date", "citation", "other"]


def record_feedback(store, run_id, feedback):
    with store.connection() as db:
        cursor = db.execute(
            """UPDATE runs SET details=json_set(details,'$.feedback',?)
               WHERE kind='assistant' AND json_extract(details,'$.run_id')=?""",
            (feedback.label, run_id),
        )
        return bool(cursor.rowcount)


def _p95(values):
    times = sorted(values)
    return times[ceil(.95 * len(times)) - 1] if times else None


def summary(store):
    with store.connection() as db:
        rows = db.execute(
            """SELECT json_extract(details,'$.model') model, json_extract(details,'$.prompt_version') prompt,
                      json_extract(details,'$.mode') mode, json_extract(details,'$.duration_ms') ms,
                      json_extract(details,'$.tokens') tokens, json_extract(details,'$.feedback') label,
                      json_extract(details,'$.snapshot') snapshot, json_extract(details,'$.runtime') runtime,
                      json_extract(details,'$.first_content_ms') first_ms
               FROM runs WHERE kind='assistant' ORDER BY id DESC LIMIT 100"""
        ).fetchall()
    groups = {}
    for row in rows:
        key = (row["model"] or "", row["prompt"] or "", bool(row["snapshot"]), row["runtime"] or "")
        groups.setdefault(key, []).append(row)

    def summarize(key, group):
        model, prompt, snapshot, runtime = key
        return {"model": model, "prompt_version": prompt, "snapshot": snapshot, "runtime": runtime,
                "first_content_p95_ms": _p95(r["first_ms"] for r in group if r["first_ms"] is not None),
                "runs": len(group), "model_answers": sum(r["mode"] == "模型回答" for r in group),
                "p95_ms": _p95(r["ms"] for r in group if r["ms"] is not None),
                "tokens": sum(r["tokens"] or 0 for r in group),
                "feedback": dict(Counter(r["label"] for r in group if r["label"]))}

    return {"runs": len(rows), "groups": [summarize(k, g) for k, g in groups.items()]}


def _guard_counts(db):
    decisions = ("accept", "abstain", "empty", "browse")
    counts = dict.fromkeys((*decisions, "untracked"), 0)
    if not db.execute("PRAGMA table_info(runs)").fetchone():
        return counts
    rows = db.execute("""
        SELECT CASE WHEN json_type(details, '$.trace') = 'array'
                    THEN json_extract(details, '$.trace') END
        FROM runs WHERE kind = 'assistant' AND
            CASE WHEN json_valid(details) THEN NOT coalesce(json_extract(details, '$.snapshot'), 0) END
        ORDER BY id DESC LIMIT 100
    """)
    for (trace,) in rows:
        # Each ordinary turn contributes at most one decision, including older untracked turns.
        for event in reversed(json.loads(trace or "[]")):
            decision = event.get("guard_decision") if isinstance(event, dict) else None
            if decision in decisions:
                counts[decision] += 1
                break
        else:
            counts["untracked"] += 1
    return counts


def _recent_jobs(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(research_jobs)")}
    if "status" not in columns:
        return
    # Project only the two arrays and legacy totals. Never load drafts, source batches or answers.
    plan = """CASE WHEN json_valid(workflow) THEN json_extract(workflow, '$.steps', '$.calls') END"""
    result = """CASE WHEN json_valid(result) THEN json_extract(result, '$.model_requests', '$.tokens') END"""
    queued = "id" in columns and db.execute("PRAGMA table_info(report_queue)").fetchone()
    yield from db.execute(f"""
        SELECT status, {'q.state' if queued else 'NULL'},
               {plan if 'workflow' in columns else 'NULL'}, {result if 'result' in columns else 'NULL'}
        FROM research_jobs j {'LEFT JOIN report_queue q ON q.job_id = j.id' if queued else ''}
        ORDER BY j.rowid DESC LIMIT 100
    """)


def _job_status(state, queue):
    # A result may commit just before a pause/cancel. Submitted covers waiting and running.
    if state in ("review", "approved"):
        return state
    if queue in ("paused", "cancelled"):
        return queue
    return "queued" if queue == "submitted" and state != "running" else state


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _add_steps(steps, records):
    """Update per-tool totals and report whether this job replanned at least once."""
    replanned = False
    if not isinstance(records, list):
        return False
    for step in records:
        tool = step.get("tool") if isinstance(step, dict) else None
        if not isinstance(tool, str) or tool not in steps:
            continue
        metrics = steps[tool]
        attempts = _count(step.get("attempts"))
        metrics["retries"] += max(attempts - 1, 0)
        metrics["reused"] += step.get("reused") is True
        if isinstance(step.get("replans"), list) and step["replans"]:
            metrics["replans"] += len(step["replans"])
            replanned = True
        if step.get("status") in ("done", "failed"):
            metrics["count"] += 1
            metrics["failed"] += step["status"] == "failed"
            # An inherited snapshot may be marked done without any measured attempt.
            ms = step.get("ms")
            if attempts and type(ms) is int and ms >= 0:
                metrics["times"].append(ms)
    return replanned


def _add_usage(usage, calls, result):
    # Calls accumulate across resumes. Result totals and snapshot run logs repeat that usage.
    if not isinstance(calls, list) or not calls:
        reported, tokens = json.loads(result) if result else (0, 0)
        usage["unknown"] += _count(tokens)
        return _count(reported)
    requests = 0
    for call in calls:
        if not isinstance(call, dict):
            continue
        requests += _count(call.get("requests"))
        breakdown = call.get("usage")
        if isinstance(breakdown, dict):
            for key in usage:
                usage[key] += _count(breakdown.get(key))
    return requests


def workflow_summary(store):
    """Latest 100 report checkpoints and an independent window of 100 ordinary turns."""
    status = dict.fromkeys(("pending", "queued", "running", "paused", "interrupted", "cancelled", "review", "approved"), 0)
    steps = {tool: dict(tool=tool, count=0, failed=0, retries=0, reused=0, replans=0, times=[])
             for tool in ("search", "freeze", "draft", "verify")}
    usage = normalize_usage(0)
    jobs = replanned_jobs = requests = 0
    with store.connection() as db:
        guard = _guard_counts(db)
        for state, queue, plan, result in _recent_jobs(db):
            jobs += 1
            state = _job_status(state, queue)
            if state in status:
                status[state] += 1
            records, calls = json.loads(plan) if plan else ([], [])
            replanned_jobs += _add_steps(steps, records)
            requests += _add_usage(usage, calls, result)

    for metrics in steps.values():
        metrics["p95_ms"] = _p95(metrics.pop("times"))
    totals = {name: sum(step[name] for step in steps.values()) for name in ("retries", "reused", "replans")}
    return {"jobs": jobs, "status": status, "steps": list(steps.values()), **totals,
            "failed_steps": sum(step["failed"] for step in steps.values()),
            "replanned_jobs": replanned_jobs, "replan_rate": replanned_jobs / jobs if jobs else 0,
            "model_requests": requests, "tokens": sum(usage.values()), "usage": usage, "guard": guard}
