"""Aggregate local outcomes by model and prompt. Feedback never stores conversation text."""
from collections import Counter
from math import ceil
from typing import Literal

from pydantic import BaseModel, ConfigDict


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


def summary(store):
    with store.connection() as db:
        rows = db.execute(
            """SELECT json_extract(details,'$.model') model, json_extract(details,'$.prompt_version') prompt,
                      json_extract(details,'$.mode') mode, json_extract(details,'$.duration_ms') ms,
                      json_extract(details,'$.tokens') tokens, json_extract(details,'$.feedback') label,
                      json_extract(details,'$.snapshot') snapshot
               FROM runs WHERE kind='assistant' ORDER BY id DESC LIMIT 100"""
        ).fetchall()
    groups = {}
    for row in rows:
        key = (row["model"] or "", row["prompt"] or "", bool(row["snapshot"]))
        groups.setdefault(key, []).append(row)

    def summarize(key, group):
        model, prompt, snapshot = key
        times = sorted(r["ms"] for r in group if r["ms"] is not None)
        return {"model": model, "prompt_version": prompt, "snapshot": snapshot,
                "runs": len(group), "model_answers": sum(r["mode"] == "模型回答" for r in group),
                "p95_ms": times[ceil(.95 * len(times)) - 1] if times else None,
                "tokens": sum(r["tokens"] or 0 for r in group),
                "feedback": dict(Counter(r["label"] for r in group if r["label"]))}

    return {"runs": len(rows), "groups": [summarize(k, g) for k, g in groups.items()]}
