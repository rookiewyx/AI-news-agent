"""Coverage of bound excerpts and review flags for comparable experimental rows."""
from collections import defaultdict
from decimal import Decimal
from itertools import combinations, zip_longest
import re
from typing import NamedTuple


_FIELDS = {"papers": "论文数量", "fulltext": "全文", "method": "方法", "result": "定量结果", "limitation": "局限"}
_LEVELS = {"strong": "支撑较强", "partial": "部分支撑", "weak": "支撑较弱"}
_MISSING = {"", "-", "--", "—", "–", "?", "n/a", "na", "n.a.", "none", "nan", "unknown", "unspecified",
            "not reported", "not specified", "未注明", "未说明", "未知", "无"}
_GENERIC = re.compile(r"(?:ours?|this|proposed|baseline|base|private|custom)\b|本文|本研究|我们|基线|所提|自建", re.I)
_NUMBER = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6})?")
_EXAMPLE_LIMIT = 8
_STATUS = {"blocked": "未对齐", "match": "列明条件及数值相同", "conflict": "列明条件相同，数值有分歧"}


def _measured(point):
    # A verbatim result sentence may describe a target, range or relative gain.
    return bool(point.get("metric") and _NUMBER.fullmatch(point.get("value") or ""))


def _identified(value):
    return value.strip().casefold() not in _MISSING and not _GENERIC.match(value.strip())


def _issues(row):
    """Keep uncertain measurements visible without treating unknowns as matching conditions."""
    for field, name in (("model", "模型"), ("dataset", "数据集")):
        if not _identified(row[field]):
            yield name + "未明确"
    if row.get("unknown_columns"):
        yield "表格含未识别的列"
    if not row["conditions"]:
        yield "未列明评测条件"
    labels = set()
    for item in row["conditions"]:
        key, _, value = item.partition(" = ")
        name = key.strip().casefold()
        if not name or value.strip().casefold() in _MISSING:
            yield "评测条件不完整"
        if name in labels:
            yield "评测条件字段重复"
        labels.add(name)


class _Protocol(NamedTuple):
    model: str
    dataset: str
    metric: str
    unit: str
    conditions: tuple[str, ...]

    def public(self):
        return self._asdict() | {"conditions": list(self.conditions)}


class _Reading(NamedTuple):
    protocol: _Protocol
    flags: tuple[str, ...]
    score: Decimal
    ref: dict
    selectors: tuple

    def public(self):
        return self.protocol.public() | self.ref


def _groups(papers):
    # Conflicts and alignment explanations share the same exact grouping. Prose
    # has no protocol binding. Only condition order and decimal padding are immaterial.
    groups = defaultdict(lambda: defaultdict(dict))
    for paper in papers:
        for row in paper.get("experiments", []):
            issues = tuple(dict.fromkeys(_issues(row)))
            conditions = tuple(sorted(row["conditions"]))
            for point in row["metrics"]:
                if not _measured(point):
                    continue
                key = _Protocol(row["model"], row["dataset"], point["metric"], point["unit"], conditions)
                flags = issues if key.unit in {"%", "ms", "s"} else (*issues, "单位未明确")
                number = paper["number"]
                groups[key, flags][number].setdefault(Decimal(point["value"]), dict(
                    number=number, value=point["value"], ordinal=row["ordinal"], column=point["column"],
                    locator=row.get("locator", "")))
    return groups


def _selectors(key, flags):
    """Only the first signature can align two points. The rest find near misses for explanation."""
    model, dataset, metric, unit, conditions = key
    # Missing fields cannot serve as a shared label even when suggesting a near miss.
    has_model, has_dataset = _identified(model), _identified(dataset)
    if not (has_model or has_dataset):
        return ()
    selectors = [(key, flags), key, (model, dataset, metric, conditions), (model, dataset, metric, unit),
                 (model, dataset, metric)]
    if has_model:
        selectors.append((model, None, metric))
    if has_dataset:
        selectors.append((None, dataset, metric))
    if has_model and has_dataset:
        selectors.append((model, dataset, None))
    return tuple(selectors)


def _differences(left, right):
    for field, reason in (("model", "模型或版本不同"), ("dataset", "数据集或版本不同"),
                          ("metric", "指标或截断位不同"), ("unit", "单位不同")):
        if getattr(left, field) != getattr(right, field):
            yield reason
    if left.conditions != right.conditions:
        a, b = ([s.partition(" = ")[0] for s in key.conditions] for key in (left, right))
        yield "评测条件字段不同" if a != b else "评测条件取值不同"


def _pairs(readings):
    """One indexed probe per reading and other paper, never a product of table cells."""
    records, indices = defaultdict(list), defaultdict(dict)
    for reading in readings:
        number = reading.ref["number"]
        records[number].append(reading)
        for selector in reading.selectors:
            indices[number].setdefault(selector, reading)
    for a, b in combinations(records, 2):
        seen = set()
        for source, target in ((a, b), (b, a)):
            index = indices[target]
            for reading in records[source]:
                # Choose the closest label match in both directions, never the best score.
                other = next((index[s] for s in reading.selectors if s in index), None)
                if other is None:
                    continue
                left, right = (reading, other) if source == a else (other, reading)
                pair = (left.protocol, left.flags, left.score), (right.protocol, right.flags, right.score)
                if pair not in seen:
                    seen.add(pair)
                    yield left, right


def _review(papers):
    conflicts, readings = [], []
    for (key, flags), group in _groups(papers).items():
        # Multiple distinct values within one paper can indicate unlabelled
        # variants. Never align the remaining papers in that group either.
        if any(len(scores) > 1 for scores in group.values()):
            flags = (*flags, "同篇论文在相同标注下有多个数值")
        if not flags and len({next(iter(scores)) for scores in group.values()}) > 1:
            refs = [next(iter(scores.values())) for scores in group.values()]
            values = [{k: ref[k] for k in ("number", "value", "ordinal")} for ref in refs]
            conflicts.append(key.public() | {"values": values})
        selectors = _selectors(key, flags)
        for scores in group.values():
            readings.extend(_Reading(key, flags, score, ref, selectors) for score, ref in scores.items())

    counts = dict.fromkeys(_STATUS, 0)
    examples = {status: [] for status in _STATUS}
    for left, right in _pairs(readings):
        if left.flags or right.flags or left.protocol != right.protocol:
            status = "blocked"
        else:
            status = "match" if left.score == right.score else "conflict"
        counts[status] += 1
        if len(examples[status]) < _EXAMPLE_LIMIT:
            reasons = dict.fromkeys((*left.flags, *right.flags, *_differences(left.protocol, right.protocol)))
            examples[status].append(dict(status=status, reasons=list(reasons), left=left.public(), right=right.public()))
    # Round-robin preserves uncommon outcomes even if a table has many matching cells.
    sample = [item for group in zip_longest(*examples.values()) for item in group if item]
    return conflicts, dict(aligned=counts["match"] + counts["conflict"], blocked=counts["blocked"],
                           examples=sample[:_EXAMPLE_LIMIT])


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
    conflicts, alignment = _review(papers)
    reasons = ["每项至少需要两篇论文，单篇中的多条记录只计一次。全文仅表示当前版本有解析缓存。"]
    tables = {p["number"] for p in papers if p.get("experiments")}
    if len(tables) == 1:
        reasons.append("只有一篇论文有可定位的实验行，无法跨论文核对评测条件。")
    elif tables and not alignment["examples"]:
        reasons.append("没有找到模型、数据集、指标中至少两项标签相同的跨论文实验行。")
    elif tables:
        reasons.append("只对齐明确标出相同模型、数据集、指标、单位和评测条件的实验行。未披露的训练参数仍可能不同。")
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
    return dict(level=level, label=_LEVELS[level], reasons=reasons, gaps=gaps, counts=counts,
                conflicts=conflicts, alignment=alignment)


def markdown(audit, escape):
    """Render the approved audit with the same paper numbers as the table excerpts."""
    coverage = " · ".join(f"{label} {audit['counts'][key]} 篇" for key, label in _FIELDS.items())
    lines = ["", "## 证据支撑度", "", escape(audit["label"]), "", coverage, "",
             *(f"- {escape(text)}" for text in audit["reasons"])]
    if audit["gaps"]:
        lines.extend(["", "待补充或复核项目为" + escape("、".join(audit["gaps"])) + "。"])
    alignment = audit.get("alignment")
    if alignment and alignment["examples"]:
        lines.extend(["", "### 跨论文实验条件对齐", "",
                      f"已对齐 {alignment['aligned']} 对，未对齐 {alignment['blocked']} 对。"
                      f"以下列出 {len(alignment['examples'])} 对，仅核对表中列明的条件，不能据此排名。", "",
                      "每个测量在另一篇论文中按标签寻找最接近的记录，模型、数据集、指标至少两项相同才配对。"
                      "数值分歧也计入条件对齐的记录。", ""])
        for item in alignment["examples"]:
            label = " · ".join([_STATUS[item["status"]], *item["reasons"]])
            lines.append("- " + escape(label))
            for point in (item["left"], item["right"]):
                location = point["locator"] or f"片段 {point['ordinal']}"
                labels = [point["model"], point["dataset"] or "数据集未标明", *point["conditions"],
                          f"{point['metric']} {point['value']}{point['unit']}", location, f"第 {point['column']} 列"]
                lines.append(f"  - [{point['number']}] " + escape(" · ".join(labels)))
    if audit["conflicts"]:
        lines.extend(["", "### 待复核数值分歧", ""])
    for group in audit["conflicts"]:
        labels = [group["model"], group["dataset"], group["metric"], *group["conditions"]]
        values = [f"[{v['number']}] {escape(v['value'] + group['unit'])}" for v in group["values"]]
        lines.append("- " + escape(" · ".join(labels)) + "，分别为 " + "、".join(values) + "。")
    return lines
