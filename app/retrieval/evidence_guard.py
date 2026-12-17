"""Local evidence sufficiency checks shared by chat, report planning and read-only tools."""
from dataclasses import dataclass
import re
from unicodedata import normalize

from app.retrieval.retrieval import chinese_terms


# Local BGE v2-m3 logits, not calibrated probabilities. No threshold is applied
# to a missing score. Vector distance is measured for the *same* candidate.
MIN_LOGIT = -3.5
MAX_DISTANCE = .52
WORD = re.compile(r"[A-Za-z0-9]+(?:[-._][A-Za-z0-9]+)*")
IGNORED = frozenset("""
    a an the or and to at in for on by is be as are that can with it which why this those
    there does do i have how what did was would from about where when find show give me
    compare explain describe summarize vs versus latest news today yesterday last week new my saved bookmarks
    release releases model models paper papers research study feature work has of
    今天 今日 昨日 昨天 本周 上周 最近 近期 最新 我的 收藏 论文 发布 模型 模型发布 工程 动态
    研究 有没有 那些 哪个 哪款 什么 相关 这篇 其中 资料 一篇 需要 可以 一个 有哪些
    一些 关于 查找 这个 现在 讲讲 怎样 进展 情况 分别 通过 进行 一起 时候 自己 找出 哪篇
""".split())
ALIASES = (
    ("mcp", "模型上下文协议", "model context protocol"),
    ("rag", "检索增强生成", "retrieval augmented generation"),
    ("llm", "大语言模型", "large language model"),
    ("agent", "agents", "智能体", "agentic"),
    ("reranker", "重排序", "重排", "rerank"),
    ("embedding", "向量嵌入", "embeddings"),
    ("开源", "开放权重", "open weights", "open source", "open weight"),
    ("rlhf", "人类反馈强化学习", "reinforcement learning from human feedback"),
)
ALIAS = {name: group for group in ALIASES for name in group}
# Use the same comparison boundaries for the safety screen and the wider candidate policy.
COMPARISON = re.compile(
    r"\b(?:vs|versus|compare|both|respectively)\b|比较|对比|区别|分别|各自|异同|相比|、|又|以及|与|和|对照|再找|再查|再定位|反查",
    re.I,
)
# A metric is useful for ranking, but is not a document identity or a release.
METRIC = re.compile(r"\b(?:top[-_]?\d+|f[012]|p(?:50|90|95|99)|(?:pass|recall|precision|hit|ndcg|mrr)@\d+)\b", re.I | re.ASCII)
TIME = re.compile(r"(?:近|最近|过去)\s*\d{1,3}\s*天")


def _normal(text):
    return normalize("NFKC", text).translate(str.maketrans("‐‑–—", "----"))


def _matches(term, text):
    if not term.isascii():
        return term in text
    body = r"[-_ ]*".join(map(re.escape, re.split(r"[-_ ]+", term)))
    # A version is a complete token. 1.2 does not match 1.20 or 1.2.1.
    return bool(re.search(r"(?<![a-z0-9])" + body + r"(?![a-z0-9]|\.\d)", text))


def _contains(term, text):
    return any(_matches(form, text) for form in ALIAS.get(term, (term,)))


@dataclass(frozen=True)
class Requirements:
    names: frozenset[str]
    versions: frozenset[str]
    terms: frozenset[str]


def requirements(question):
    original = TIME.sub(" ", _normal(question))
    names, versions, terms = set(), set(), set()
    mixed = re.search(r"[\u3400-\u9fff]", original)
    words = WORD.findall(METRIC.sub(" ", original))
    for index, token in enumerate(words):
        key = token.lower()
        if key in IGNORED or len(key) <= 1 or key.isdigit():
            continue
        terms.add(key)
        if re.search(r"\d", token):
            versions.add(key)
            continue
        title_case = token[0].isupper() and (mixed or index or len(words) <= 3 or "vs" in words)
        named = title_case or token.isupper() or re.search(r"[a-z][A-Z]|[-_]", token)
        if named and (key not in ALIAS or token.isupper()):
            names.add(key)
    terms.update(set(chinese_terms(original)) - IGNORED)
    # Chinese segmentation may split a known technical term into several pieces.
    terms.update(name for name in ALIAS if not name.isascii() and name in original)
    return Requirements(frozenset(names), frozenset(versions), frozenset(terms))


def _split_words(text):
    return re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[A-Za-z0-9])[-_](?=[A-Za-z0-9])", " ", text)


def alternate_query(question):
    """One host-generated alternative. Never add dates, permissions or model-supplied text."""
    text = _normal(question).strip()
    aliases = []
    for group in ALIASES:
        if any(_matches(term, text.casefold()) for term in group):
            aliases.extend(term for term in group if not _matches(term, text.casefold()))
    if aliases:
        expanded = " ".join([text, *aliases])[:300]
        return expanded if len(expanded) > len(text) else ""
    # FTS indexes e.g. 'Atlas R1' separately from 'AtlasR1'.
    split = _split_words(text)
    expanded = f"{text} {split}"
    return expanded if split != text and len(expanded) <= 300 else ""


def guard_rows(question, rows, stats=None, *, separate_targets=False, max_distance=MAX_DISTANCE,
               min_logit=MIN_LOGIT, reserve_and_fill=0):
    """Only trust visible citation text, never topic tags, memory or the source URL."""
    stats = stats if stats is not None else {}
    rows = rows or []
    scores = stats.pop("cross_scores", [])
    distances = stats.pop("page_distances", [])

    def finish(matches, decision, reason):
        stats.update(guard_decision=decision, guard_reason=reason, guard_filtered=len(rows) - len(matches))
        return matches

    if not question.strip():
        return finish(rows, "browse", "scope_only")
    if not rows:
        return finish([], "empty", "no_candidates")
    req = requirements(question)
    accepted, covered = [], set()
    reserved, ranked = [], []
    required = req.names | req.versions
    # A comparison may have one versioned subject and one plain name.
    comparison = COMPARISON.search(question)
    # Keep a standalone version attached to its named owner even within comparisons.
    normalized = _normal(question).casefold()
    owners = {name: {version for version in req.versions if version[0].isdigit() and re.search(
        rf"(?<![a-z0-9]){re.escape(name)}\s+{re.escape(version)}(?![a-z0-9]|\.\d)", normalized)}
        for name in req.names}
    if len(owners) == 1 and any(owners.values()):
        # "Tool 1.3 and 1.4" has an implicit second owner.
        next(iter(owners.values())).update(v for v in req.versions if v[0].isdigit())
    variants = {token.lower(): _split_words(token).lower() for token in WORD.findall(_normal(question))
                if token.lower() in required}
    for rank, row in enumerate(rows):
        passage = row.get("passage") or {}
        body = _normal(" ".join([row["title"], row["summary"], passage.get("section", ""),
                                 passage.get("text", "")])).casefold()
        hits = {key for key in req.terms if _contains(key, body)
                or (key in variants and _matches(variants[key], body))}
        original_hits = hits & required
        for owner, versions in owners.items():
            if versions and not hits.intersection(versions):
                hits.discard(owner)
        for version in req.versions & hits:
            named = {owner for owner, versions in owners.items() if version in versions}
            if named and not hits.intersection(named):
                hits.discard(version)
        if reserve_and_fill:
            # A different release of a named owner cannot fill in for the requested release.
            if original_hits and not hits & required:
                continue
            ranked.append(row)
            if hits & required - covered:
                reserved.append(row)
                covered.update(hits & required)
            continue
        if (comparison or separate_targets) and required:
            if not hits & required:
                continue
        elif (req.names and not hits & req.names) or (req.versions and not hits & req.versions):
            continue
        score = scores[rank] if rank < len(scores) else None
        distance = distances[rank] if rank < len(distances) else None
        near = distance is not None and distance <= max_distance
        # Marginal cross-encoder scores need a second signal. A distant match
        # on a generic scope term is insufficient to justify a citation.
        semantic = near if score is None else score >= min_logit and (score >= -1.5 or near or bool(hits))
        # Without semantic support, incidental matches on common words are weak.
        lexical = len(hits) >= (2 if len(req.terms) >= 4 else 1)
        alias = any(term in ALIAS and question.casefold().strip() == term for term in hits)
        if hits & required or alias or lexical or semantic or not req.terms:
            accepted.append(row)
            covered.update(hits)
    if reserve_and_fill and not required - covered and len(reserved) <= reserve_and_fill:
        rest = [row for row in ranked if row not in reserved]
        accepted = (reserved + rest)[:reserve_and_fill]
        stats.update(reserved=len(reserved), filled=len(accepted) - len(reserved))
    if required - covered or (reserve_and_fill and len(reserved) > reserve_and_fill):
        return finish([], "abstain", "missing_target")
    if not accepted:
        return finish([], "abstain", "low_support")
    return finish(accepted, "accept", "supported")
