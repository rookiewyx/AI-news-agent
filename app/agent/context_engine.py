"""Bound application inputs without rewriting questions, evidence or claim bindings."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent.context_size import compact_json, estimate
from app.retrieval.query_plan import FOLLOWUP

PACKING_VERSION = "extractive-v1"
Operation = Literal["draft", "radar_query", "research_worker", "research_critic", "radar_repair", "radar_verdict", "report_plan"]
# These hints affect dialogue selection only, never retrieval permissions.
_BACKREF = re.compile(r"最早|最初|第一[次轮条]|开头|一开始|之前|前文|先前|前者|后者|上述|刚才|继续|"
                      r"\b(?:original|first|earlier|previous|continue|former|latter)\b", re.I)
_ONGOING = re.compile(r"先前偏好摘要|后续|以后|接下来|始终|每次|一直|全程|本次对话|本轮|默认|请记住|"
                      r"\b(?:always|throughout|remember|from now on)\b", re.I)
_RESET = re.compile(r"换个话题|另一个话题|新话题|不再讨论|忽略之前|"
                    r"\b(?:new topic|switch topics|forget the previous)\b", re.I)


class ContextUsage(BaseModel):
    """Only aggregate sizes may cross the execution log boundary."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation: Operation
    limit: int
    before: int
    after: int
    history_before: int
    history_after: int
    memory_before: int
    memory_after: int
    evidence_before: int
    evidence_after: int
    blocked: bool


@dataclass(frozen=True)
class Packed:
    text: str
    usage: ContextUsage


def _terms(text):
    text = text.casefold()
    names = re.findall(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", text)
    pairs = (s[i:i + 2] for s in re.findall(r"[\u3400-\u9fff]+", text) for i in range(len(s) - 1))
    return set(names).union(pairs) - {"the", "and", "is", "a", "of", "in", "to", "it",
                                      "什么", "哪些", "一个", "如何", "这个", "这篇", "那个", "请问"}


def _excerpt(text, terms, units):
    """Select contiguous sentences. Separated history fragments are explicitly marked."""
    if estimate(text) <= min(96, units):
        return text
    pieces = [p.strip() for p in re.split(r"(?<=[。！？!?\n])|(?<=\. )", text) if p.strip()]
    parts = list(dict.fromkeys(pieces))
    if len(parts) == len(pieces) and estimate(text) <= units:
        return text
    if not parts:
        return ""
    ranked = sorted(range(len(parts)), key=lambda i: (
        len(terms & _terms(parts[i])), bool(_ONGOING.search(parts[i])), i in (0, len(parts) - 1), i),
        reverse=True)
    keep = []
    room = units
    for i in ranked:
        cost = estimate(parts[i]) + 1
        if cost <= room:
            keep.append(i)
            room -= cost
    if keep:
        return "…".join(parts[i] for i in sorted(keep))
    # A single unpunctuated message can span thousands of characters. Keep both
    # ends plus the first explicit match. This function is never used for evidence.
    width = max(1, (units - 2) // 3)
    folded = text.casefold()
    pos = next((folded.find(w) for w in sorted(terms, key=lambda t: (-len(t), t))
                if w in folded), len(text) // 2)
    middle = min(max(width, pos - width // 3), len(text) - 2 * width)
    return text[:width] + "…" + text[middle:middle + width] + "…" + text[-width:]


def _history(messages, question, *, general, room):
    """Rank user-led turns, keep the selected text in chronological order."""
    if not messages or room < 12 or _RESET.search(question):
        return []
    backref = bool(_BACKREF.search(question))
    follow = backref or bool(FOLLOWUP.search(question.strip()))
    terms = _terms(question)
    turns = []
    for item in messages:
        if item["role"] == "user" and _RESET.search(item["content"]):
            turns.clear()
        if item["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(item)
    # Prefer the user's own constraints to repetitions of them in assistant text.
    candidates = []
    for i, turn in enumerate(turns):
        overlap = len(terms & _terms(" ".join(m["content"] for m in turn)))
        age = len(turns) - 1 - i
        ongoing = turn[0]["role"] == "user" and bool(_ONGOING.search(turn[0]["content"]))
        anchor = ongoing or (backref and i == 0)
        if not (anchor or overlap or (follow or general) and age < 3):
            continue
        priority = (age == 0 and (general or follow), anchor, overlap, i)
        candidates.append((priority, i, turn))
    selected, seen = [], set()
    for _, index, turn in sorted(candidates, reverse=True):
        for offset, item in enumerate(turn):
            if room < 12:
                break
            role = item["role"]
            text = item["content"].strip()
            key = (role, " ".join(text.split()))
            if key in seen and role == "user":
                break
            if not text or key in seen:
                continue
            quota = min(room - 10, 640 if role == "user" else 320)
            content = _excerpt(text, terms, quota) if quota >= 24 else text
            message = dict(role=role, content=content)
            cost = estimate(compact_json(message)) + 1
            if cost > room or not content:
                # Never keep an orphaned answer when the associated question was too large.
                if role == "user":
                    break
                continue
            selected.append((index, offset, message))
            seen.add(key)
            room -= cost
    return [m for _, _, m in sorted(selected)]


def pack(operation: Operation, system: str, payload: dict | str, limit: int) -> Packed:
    """Build a model input. Non-dialogue payloads are indivisible and fail closed."""
    system_cost = estimate(system)
    if isinstance(payload, str):
        original = payload
        try:
            data = json.loads(payload)
        except ValueError:
            data = None
    else:
        data = payload
        original = json.dumps(data, ensure_ascii=False)
    before = system_cost + estimate(original)
    content = data if isinstance(data, dict) else {}
    request = content.get("request", {})
    question = request.get("question", content.get("question", ""))
    evidence = request.get("local_evidence", content.get("evidence", content.get("sources", [])))
    memory = content.get("personal_context", [])
    key = "recent_dialogue" if operation == "draft" else "history"
    history = content.get(key, [])
    chosen, notes = [], []
    text = compact_json(content) if isinstance(data, dict) else original
    if operation in ("draft", "radar_query") and isinstance(data, dict):
        mandatory = {k: v for k, v in content.items() if k not in (key, "personal_context")}
        # Keep stable prefix fields before the changing question and runtime metadata.
        def render():
            return compact_json({key: chosen, **({"personal_context": notes} if notes else {}), **mandatory})

        text = render()
        room = limit - system_cost - estimate(text)
        if room > 0:
            general = content.get("profile", {}).get("mode") == "general"
            cap = 1024 if operation == "radar_query" else 2048
            # Leave space for opted-in notes, then reuse any room left by short turns.
            reserved = min(room // 4, 400) if memory else 0
            chosen = _history(history, question, general=general, room=min(cap, room - reserved))
            text = render()
            for note in memory:
                notes.append(note)
                candidate = render()
                if system_cost + estimate(candidate) > limit:
                    notes.pop()
                    continue
                text = candidate
    after = system_cost + estimate(text)
    blocked = after > limit
    usage = ContextUsage(
        operation=operation, limit=limit, before=before, after=0 if blocked else after,
        history_before=len(history), history_after=0 if blocked else len(chosen),
        memory_before=len(memory), memory_after=0 if blocked else len(notes),
        evidence_before=len(evidence), evidence_after=0 if blocked else len(evidence), blocked=blocked,
    )
    return Packed("" if blocked else text, usage)
