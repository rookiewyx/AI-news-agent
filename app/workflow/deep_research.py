"""Bounded, local paper discovery. Only host-defined terms can steer a follow-up."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.retrieval.evidence_guard import _contains, _normal, alternate_query, requirements
from app.security.content import risky_evidence
from app.workflow import paper_comparison


MAX_ROUNDS = 3
MAX_PAPERS = 5
SEED_SIZE = 2
FOLLOWUP_SIZE = 3
WINDOW = 40
# A hint only changes candidate order. Acceptance always requires the original topic
# and bound evidence, even for a title or abstract that changed since the search.
_HINTS = {
    "定量结果": "accuracy F1 recall latency 准确率 召回率",
    "局限": "limitations limited cannot 局限 受限",
    "方法": "method propose introduce 方法 提出",
    "全文": "",
    "论文数量": "",
}
_ALIASES = {
    "记忆": "memory", "规划": "planning", "工具调用": "tool calling",
    "评测": "evaluation", "推理": "reasoning", "多智能体": "multi-agent",
}


class Round(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: int
    focus: str
    checked: int
    selected: int
    gaps: list[str]


class Discovery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rounds: list[Round] = Field(default_factory=list, max_length=MAX_ROUNDS)
    checked_ids: list[str] = Field(default_factory=list, max_length=SEED_SIZE + (MAX_ROUNDS - 1) * FOLLOWUP_SIZE)
    stop_reason: str = ""

    def target(self):
        if not self.rounds:
            return ""
        # Give another gap a turn when the previous search only partially filled one.
        pending = [g for g in _HINTS if g in self.rounds[-1].gaps]
        return next((g for g in pending if self.rounds[-1].focus != f"补查{g}"), pending[0] if pending else "")

    def focus(self):
        return f"补查{self.target()}" if self.rounds else "按主题查找论文"

    def record(self, checked, rows, audit):
        self.checked_ids.extend(checked)
        self.rounds.append(Round(number=len(self.rounds) + 1, focus=self.focus(),
                                 checked=len(checked), selected=len(rows), gaps=audit["gaps"]))
        if audit["conflicts"]:
            self.stop_reason = "发现待复核的数值分歧，请核对原表和评测条件"
        elif not audit["gaps"]:
            self.stop_reason = "各项证据均覆盖至少两篇论文，提前结束补查"
        elif len(rows) >= MAX_PAPERS:
            self.stop_reason = "已选满五篇论文，保留尚未补齐的缺口"
        elif len(self.rounds) > 1 and len(rows) == self.rounds[-2].selected:
            self.stop_reason = "本轮未找到能补充缺口的新证据"
        elif len(self.rounds) >= MAX_ROUNDS:
            self.stop_reason = "已完成三轮检索，保留尚未补齐的缺口"


def _terms(topic):
    terms = set(requirements(topic).terms)
    terms.update(k for k in _ALIASES if k in topic)
    # Chinese search segmentation can produce both 智能 and 智能体.
    return sorted(t for t in terms if t.isascii() or not any(t != other and t in other for other in terms))


def _relevant(terms, row):
    """One subject, all its keywords. Never accept a match solely on a tag or a hint."""
    passage = row.get("passage") or {}
    body = _normal(" ".join([row["title"], row["summary"], passage.get("section", ""),
                             passage.get("text", "")])).casefold()
    # Keep phrases intact. Re-segmenting 智能体 or tool calling as a new question
    # would allow a partial match on 智能 or tool alone.
    return bool(terms) and all(_contains(t, body) or (t in _ALIASES and _contains(_ALIASES[t], body))
                               for t in terms)


def candidates(store, topic, terms, *, target="", skip=(), expand=True):
    """Use the same local-only scope and exact subject checks when monitoring a topic."""
    hint = _HINTS.get(target, "")
    base = " ".join([topic, *(_ALIASES[t] for t in terms if t in _ALIASES)])
    expanded = alternate_query(base) or base
    queries = [f"{expanded} {hint}".strip(), base] if expand else [base]
    by_id = {}
    for query in dict.fromkeys(queries):
        hybrid = bool(getattr(store, "vector_index", None))
        for row in store.find(query=query, demo=False, category="papers", hybrid=hybrid, rerank=hybrid, limit=WINDOW):
            if (row["id"] not in skip and row["id"] not in by_id
                    and not risky_evidence(row) and _relevant(terms, row)):
                by_id[row["id"]] = row

    def priority(row):
        text = " ".join([row["title"], row["summary"], row.get("passage", {}).get("text", "")]).casefold()
        return any(word.casefold() in text for word in hint.split()), bool(row.get("paper"))

    matches = list(by_id.values())
    if target:
        matches.sort(key=priority, reverse=True)
    return matches[:WINDOW]


def _search(store, topic, state, terms):
    target = state.target()
    matches = candidates(store, topic, terms, target=target, skip=state.checked_ids, expand=bool(target))
    return [r["id"] for r in matches[:FOLLOWUP_SIZE if target else SEED_SIZE]]


def coverage(audit):
    return sum(min(2, count) for count in audit["counts"].values())


def run_round(store, topic, state, previous):
    """Keep earlier revisions. A rejected candidate cannot consume a report slot."""
    terms = _terms(topic)
    ids = _search(store, topic, state, terms)
    candidates = paper_comparison.collect(store, ids, candidates=True) if ids else []
    rows = list(previous)
    audit = paper_comparison.compare(rows, [r["id"] for r in rows])["audit"]
    for row in candidates:
        if not (_relevant(terms, row) or any(_relevant(terms, dict(row, passage=p)) for p in row["passages"])):
            continue
        trial = rows + [row]
        comparison = paper_comparison.compare(trial, [r["id"] for r in trial])
        paper = comparison["papers"][-1]
        if not (paper["method"] or paper["results"] or paper["limitation"] or paper["experiments"]):
            continue
        proposed = comparison["audit"]
        if coverage(proposed) > coverage(audit) or proposed["conflicts"]:
            rows, audit = trial, proposed
            if len(rows) == MAX_PAPERS or audit["conflicts"]:
                break
    return ids, rows, audit


def markdown(job, escape):
    lines = ["## 本地补查记录", ""]
    for item in job["rounds"]:
        gaps = "、".join(item["gaps"]) or "无"
        lines.append(f"- 第 {item['number']} 轮 · {escape(item['focus'])}，检查 {item['checked']} 篇，"
                     f"累计选入 {item['selected']} 篇，待补充或复核项目为{escape(gaps)}。")
    return [*lines, "", escape(job["stop_reason"]), ""]
