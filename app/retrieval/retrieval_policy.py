"""Bounded, host-owned retrieval choices. Inputs never contain executable rules."""
from itertools import combinations
import re

from app.retrieval.evidence_guard import COMPARISON, alternate_query, guard_rows, requirements
from app.retrieval.retrieval import chinese_terms


DEFAULT = "standard"
FEATURES = {"coverage": "多目标覆盖", "precision": "中文专名核对", "aliases": "术语补查"}
POLICIES = {"+".join(group) or DEFAULT: group for n in range(len(FEATURES) + 1)
            for group in combinations(FEATURES, n)}
# A short, unsegmented subject in a question, e.g. a newly coined product name.
SUBJECT = re.compile(r"^(?:请问|介绍一下|查一下)?([\u3400-\u9fff]{3,6}?)(?:是怎么|怎么|如何|在|能否|是否|支持|采用)")
WINDOW = 20


def describe(policy_id):
    names = [FEATURES[key] for key in POLICIES[policy_id]]
    return {"id": policy_id, "label": " + ".join(names) or "标准检索"}


def proposals(active, priority):
    """Try one new feature per candidate. Evidence determines the order of trials."""
    enabled = POLICIES[active]
    for feature in sorted(FEATURES, key=lambda k: -priority.get(k, 0)):
        if feature not in enabled:
            yield "+".join(k for k in FEATURES if k in enabled or k == feature)


def _subject(question):
    match = SUBJECT.search(question.strip())
    if match and not chinese_terms(match[1]) and not re.search(r"[我哪谁该这那请你]", match[1]):
        return match[1]
    return ""


def _visible(row):
    return " ".join((row["title"], row["summary"], (row.get("passage") or {}).get("text", "")))


def _narrow(question, rows, subject):
    matches = [row for row in rows if subject in _visible(row)]
    # A comparison must retain its other subject, not only Chinese-name matches.
    return rows if matches and COMPARISON.search(question) else matches


def ranked_hybrid(stats):
    """Only use the relaxed screen for a successful semantic ranking."""
    return bool(not stats.get("fallback") and not stats.get("rerank_fallback")
                and (stats.get("cross_scores") or any(d is not None for d in stats.get("page_distances", []))))


def check_tools(question, rows, policy_id, *, semantic=False):
    features = POLICIES[policy_id]
    checked = guard_rows(question, rows, reserve_and_fill=len(rows) if semantic else 0)
    if not semantic and checked and "coverage" in features and COMPARISON.search(question):
        checked = _diversify(question, rows, checked, len(rows))
    if "precision" in features and (subject := _subject(question)):
        return _narrow(question, checked, subject)
    return checked


def _partner(question, title):
    """A separate, explicitly named Chinese partner, never a version prefix."""
    match = re.match(r"[\u3400-\u9fff]{3,10}", title)
    if not match:
        return ""
    for length in range(len(match[0]), 2, -1):
        prefix = match[0][:length]
        if prefix not in question:
            continue
        # Don't reinterpret the shared family stem of a versioned name.
        if (re.search(prefix + r"[\s_–—.:-]*[A-Za-z]*\d", question)
                or re.match(r"[\s_–—.:-]*[A-Za-z]*\d", title[length:])):
            return ""
        standalone = re.search(r"(?:^|比较|对比|和|与|以及|[、，,])\s*" + prefix, question)
        if standalone and prefix not in chinese_terms(prefix):
            return prefix
    return ""


def _diversify(question, window, accepted, limit):
    """Reserve a place for each recognized target before filling from ranked hits."""
    req = requirements(question)
    targets = req.names | req.versions
    # A Chinese title prefix can designate a separate comparison partner even
    # if the other partner's Latin identifier is absent from that article.
    prefixes = {}
    for row in window:
        if key := _partner(question, row["title"]):
            prefixes.setdefault(key, row)
    if len(targets) + len(prefixes) < 2:
        return accepted[:limit]
    chosen = []
    # Only promote a secondary Chinese target when primary evidence passed.
    # Do not replace the original version or rescue a rejected comparison.
    for key in sorted(targets, key=lambda t: (question.lower().find(t), t)):
        match = next((row for row in accepted if guard_rows(key, [row])), None)
        if match and match not in chosen:
            chosen.append(match)
    for key in sorted(prefixes, key=question.find):
        match = prefixes[key]
        if match not in chosen:
            chosen.append(match)
    return (chosen + [row for row in accepted if row not in chosen])[:limit]


def apply_policy(plan, store, policy_id, window, stats, *, limit=5, model_hybrid=False):
    """Same path for live traffic and replay. No extra model call or wider scope."""
    features = POLICIES[policy_id]
    target = plan.target or plan.semantic
    comparison = bool(COMPARISON.search(target))
    fill = model_hybrid and not plan.scope.saved and ranked_hybrid(stats)
    wide = (comparison or fill) and "coverage" in features
    rows = window if wide else window[:limit]
    stats.update(policy_id=policy_id, comparison=comparison, extra_reads=0)
    if fill:
        rows = [row for row in rows if plan.scope.allows(row)]
        scores = stats.get("cross_scores", [])
        stats["high_confidence"] = bool(scores and scores[0] >= 0 and rows and rows[0] is window[0])
    accepted = guard_rows(target, rows, stats, reserve_and_fill=limit if fill else 0)
    if wide and not fill and accepted:
        candidates = _diversify(target, rows, accepted, limit)
        # Re-check that truncating the broader page didn't discard a required identifier.
        req = requirements(target)
        if (req.names or req.versions) and not guard_rows(target, candidates):
            candidates = []
            stats.update(guard_decision="abstain", guard_reason="missing_target")
        accepted = candidates
        stats["guard_filtered"] = len(rows) - len(accepted)
    if not accepted and "aliases" in features and target and not comparison:
        alternative = alternate_query(target)
        if alternative and alternative.casefold() != plan.lexical.casefold():
            # Never relax day, category, saved-only or demo restrictions.
            extra = store.find(**plan.scope.store_filters(), query=alternative, hybrid=False,
                               rerank=False, limit=limit)
            stats["extra_reads"] = 1
            # Apply original constraints even though the lexical query changed.
            checked = guard_rows(target, [row for row in extra if plan.scope.allows(row)])
            if checked:
                accepted = checked
                stats.update(guard_decision="accept", guard_reason="supported")
            stats["guard_filtered"] += len(extra) - len(checked)
    if accepted and "precision" in features and (subject := _subject(target)):
        matches = _narrow(target, accepted, subject)
        stats["guard_filtered"] += len(accepted) - len(matches)
        if not matches:
            stats.update(guard_decision="abstain", guard_reason="missing_target")
        accepted = matches
    return accepted


def search(plan, store, policy_id, *, hybrid=True, diagnostics=None, model_enabled=False):
    stats = diagnostics if diagnostics is not None else {}
    model_hybrid = bool(model_enabled and hybrid and store.vector_index and not plan.scope.saved)
    wide = "coverage" in POLICIES[policy_id] and (model_hybrid or COMPARISON.search(plan.target or plan.semantic))
    window = plan.search(store, hybrid=hybrid, diagnostics=stats, limit=WINDOW if wide else 5, guard=False)
    if policy_id != DEFAULT and (stats.get("rerank_fallback") or
                                 (stats.get("fallback") in ("index_warming", "dense_unavailable") or
                                  (not hybrid and store.vector_index is not None))):
        stats["policy_fallback"] = "backend_changed"
        policy_id = DEFAULT
    return apply_policy(plan, store, policy_id, window, stats, model_hybrid=model_hybrid)
