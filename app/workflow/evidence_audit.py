"""Coverage of bound excerpts and review flags for comparable experimental rows."""
from collections import defaultdict
from decimal import Decimal
import re


_FIELDS = {"papers": "论文数量", "fulltext": "全文", "method": "方法", "result": "定量结果", "limitation": "局限"}
_LEVELS = {"strong": "支撑较强", "partial": "部分支撑", "weak": "支撑较弱"}
_MISSING = {"", "-", "—", "–", "?", "n/a", "na", "none", "unknown", "unspecified", "未注明", "未知", "无"}
_GENERIC = re.compile(r"(?:ours?|this|proposed|baseline|base|private|custom)\b|本文|本研究|我们|基线|所提|自建", re.I)
_NUMBER = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?")


def _measured(point):
    # A verbatim result sentence may describe a target, range or relative gain.
    return bool(point.get("metric") and _NUMBER.fullmatch(point.get("value") or ""))


def _conditions(row):
    """Allow reordered columns, but never collapse duplicate or unspecified fields."""
    labels = set()
    for item in row["conditions"]:
        key, _, value = item.partition(" = ")
        name = key.strip().casefold()
        if not name or name in labels or value.strip().casefold() in _MISSING:
            return ()
        labels.add(name)
    return tuple(sorted(row["conditions"]))


def _conflicts(papers):
    # Keep the extractor's identifiers verbatim, including model and dataset
    # versions, capitalization, cutoffs and units. Prose has no protocol binding.
    groups = defaultdict(lambda: defaultdict(dict))
    for paper in papers:
        for row in paper.get("experiments", []):
            model, dataset = row["model"], row["dataset"]
            if (row.get("unknown_columns") or not (conditions := _conditions(row))
                    or any(v.strip().casefold() in _MISSING or _GENERIC.match(v) for v in (model, dataset))):
                continue
            for point in row["metrics"]:
                if not _measured(point) or point["unit"] not in {"%", "ms", "s"}:
                    continue  # Unlabelled scores may use 0–1 or 0–100.
                key = model, dataset, point["metric"], point["unit"], conditions
                number = paper["number"]
                groups[key][number].setdefault(Decimal(point["value"]), dict(
                    number=number, value=point["value"], ordinal=row["ordinal"]))

    for (model, dataset, metric, unit, conditions), by_paper in groups.items():
        # Multiple distinct values within one paper may represent unlabelled variants.
        if len(by_paper) < 2 or any(len(scores) != 1 for scores in by_paper.values()):
            continue
        if len({next(iter(scores)) for scores in by_paper.values()}) > 1:
            yield dict(model=model, dataset=dataset, metric=metric, unit=unit, conditions=list(conditions),
                       values=[next(iter(scores.values())) for scores in by_paper.values()])


def audit(comparison):
    """Score coverage by distinct source numbers, never by row or citation count."""
    papers = comparison["papers"]
    sources = {key: set() for key in _FIELDS}
    for paper in papers:
        number = paper["number"]
        sources["papers"].add(number)
        if paper["has_fulltext"]:
            sources["fulltext"].add(number)
        for field in ("method", "limitation"):
            if paper[field]:
                sources[field].add(number)
        if (any(map(_measured, paper["results"]))
                or any(_measured(point) for row in paper.get("experiments", []) for point in row["metrics"])):
            sources["result"].add(number)

    counts = {key: len(ids) for key, ids in sources.items()}
    gaps = [label for key, label in _FIELDS.items() if counts[key] < 2]
    conflicts = list(_conflicts(papers))
    reasons = ["每项至少需要两篇论文，单篇中的多条记录只计一次。全文仅表示当前版本有解析缓存。"]
    if any(p.get("experiments") for p in papers):
        reasons.append("仅核对明确标出相同条件和单位的实验行，跳过含未知列的表格。未披露的训练参数仍可能不同。")
    if conflicts:
        gaps.append("数值分歧")
        reasons.append("表格中相同标注下的数值有差异，需复核基线、实验设置和原文。")
    if counts["method"] < 2 or counts["result"] < 2 or counts["papers"] < 2:
        level = "weak"
        reasons.append("方法或定量结果的覆盖不足，难以支撑跨论文对比。")
    elif gaps:
        level = "partial"
        reasons.append("方法和定量结果已有多篇记录，仍有缺口待核查。")
    else:
        level = "strong"
        reasons.append("各项均达到覆盖要求，未检出需复核的数值分歧。")
    reasons.append("等级仅反映摘录覆盖与待复核项，不能说明这些内容支持某个具体结论或证明性能优劣。")
    return dict(level=level, label=_LEVELS[level], reasons=reasons, gaps=gaps, counts=counts, conflicts=conflicts)


def markdown(audit, escape):
    """Render the approved audit with the same paper numbers as the table excerpts."""
    coverage = " · ".join(f"{label} {audit['counts'][key]} 篇" for key, label in _FIELDS.items())
    lines = ["", "## 证据支撑度", "", escape(audit["label"]), "", coverage, "",
             *(f"- {escape(text)}" for text in audit["reasons"])]
    if audit["gaps"]:
        lines.extend(["", "待补充或复核项目为" + escape("、".join(audit["gaps"])) + "。"])
    if audit["conflicts"]:
        lines.extend(["", "### 待复核数值分歧", ""])
    for group in audit["conflicts"]:
        labels = [group["model"], group["dataset"], group["metric"], *group["conditions"]]
        values = [f"[{v['number']}] {escape(v['value'] + group['unit'])}" for v in group["values"]]
        lines.append("- " + escape(" · ".join(labels)) + "，分别为 " + "、".join(values) + "。")
    return lines
