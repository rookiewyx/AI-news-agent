"""Compare frozen local reports by paper identity, independent of citation order."""
from decimal import Decimal


def _measurement(point):
    value = point.get("value")
    return point.get("metric"), point.get("unit"), Decimal(value) if value else None


def _table(row):
    # Recognized cells retain their meaning when columns move. For an unknown
    # qualifier we need the original header and text to detect a changed setting.
    extra = (row.get("header_quote"), row.get("quote")) if row.get("unknown_columns") else None
    return (row["model"], row["dataset"], tuple(sorted(row["conditions"])),
            frozenset(map(_measurement, row["metrics"])), extra)


def _profile(source, paper):
    # Locator, excerpt ordinal and table column are local to one rendering.
    return {
        "标题": source["title"],
        "版本": source.get("revision") or 0,
        "首发时间": source.get("published_at"),
        "摘要": source.get("summary", ""),
        "全文": paper.get("has_fulltext", False),
        "方法": (paper.get("method") or {}).get("quote"),
        "实验结果": {(r["quote"], r.get("dataset"), _measurement(r)) for r in paper.get("results", [])},
        "实验表": set(map(_table, paper.get("experiments", []))),
        "局限": (paper.get("limitation") or {}).get("quote"),
        "引用关系": set(),
    }


def _snapshot(job):
    comparison = job.get("comparison") or {}
    ids, sources = job.get("paper_ids") or [], job.get("sources", [])
    papers = comparison.get("papers", [])
    if not ids or len(set(ids)) != len(ids) or len(ids) != len(sources) or len(ids) != len(papers):
        return {}, {}, set()
    profiles, numbers = {}, {}
    for index, (key, source, paper) in enumerate(zip(ids, sources, papers, strict=True), 1):
        number = paper.get("number", index)
        if number in numbers or source.get("number", number) != number:
            return {}, {}, set()
        numbers[number] = key
        profiles[key] = _profile(source, paper)

    # The report only displays edges between selected papers. Bind both ends
    # to stable IDs so a reordered bibliography cannot change those edges.
    for edge in comparison.get("references", []):
        citing = numbers[edge["from_number"]]
        profiles[citing]["引用关系"].add(numbers[edge["to_number"]])

    audit = comparison.get("audit") or {}
    conflicts = set()
    for group in audit.get("conflicts", []):
        values = frozenset((numbers[v["number"]], Decimal(v["value"])) for v in group["values"])
        conflicts.add((group["model"], group["dataset"], group["metric"], group["unit"],
                       tuple(sorted(group["conditions"])), values))
    return profiles, audit, conflicts


def compare(previous, current):
    """An unfinished next run cannot establish a paper's disappearance or close a gap."""
    old, before, prior = _snapshot(previous or {})
    new, after, latest = _snapshot(current or {})
    added = [dict(id=k, title=row["标题"]) for k, row in new.items() if k not in old]
    removed = [dict(id=k, title=row["标题"]) for k, row in old.items() if new and k not in new]
    changed = []
    for key, row in new.items():
        if key in old and row != old[key]:
            fields = [name for name in row if row[name] != old[key][name]]
            changed.append(dict(id=key, title=row["标题"], fields=fields,
                                before_revision=old[key]["版本"], after_revision=row["版本"]))

    comparable = bool(before and after)
    old_label, new_label = before.get("label", ""), after.get("label", "")
    old_gaps = before.get("gaps", []) if comparable else []
    new_gaps = after.get("gaps", []) if comparable else []
    resolved = [g for g in old_gaps if g not in new_gaps]
    opened = [g for g in new_gaps if g not in old_gaps]
    return dict(added=added, removed=removed, changed=changed, resolved=resolved, opened=opened,
                before_label=old_label, after_label=new_label,
                conflicts_added=len(latest - prior) if comparable else 0,
                conflicts_removed=len(prior - latest) if comparable else 0,
                has_changes=bool(added or removed or changed or resolved or opened
                                 or comparable and (old_label != new_label or prior != latest)))


def markdown(diff, escape):
    """Display changes to the selected evidence without asserting scientific progress."""
    def text(value):
        return escape(" ".join(value.splitlines()))

    def version(number):
        return f"v{number}" if number else "版本未知"

    lines = ["## 本版证据变化", ""]
    if not diff["after_label"]:
        return lines + ["本版尚无完整对比。", ""]
    if not diff["has_changes"]:
        return lines + ["选入的论文和证据未发现变化。", ""]
    old_label, new_label = text(diff["before_label"]), text(diff["after_label"])
    if not old_label:
        lines.append(f"- 首版证据支撑度为「{new_label}」。")
    elif old_label == new_label:
        lines.append(f"- 证据支撑度仍为「{new_label}」。")
    else:
        lines.append(f"- 证据支撑度由「{old_label}」变为「{new_label}」。")
    for key, label in (("added", "本版选入"), ("removed", "本版未再选入")):
        lines.extend(f"- {label}《{text(item['title'])}》" for item in diff[key])
    for item in diff["changed"]:
        before, after = item["before_revision"], item["after_revision"]
        revision = f"（{version(before)} → {version(after)}）" if before != after else ""
        lines.append(f"- 《{text(item['title'])}》{revision}的{text('、'.join(item['fields']))}有变化。")
    for key, label in (("resolved", "本版未再标记"), ("opened", "本版新增待核查项")):
        if diff[key]:
            lines.append(f"- {label}「{text('、'.join(diff[key]))}」。")
    for key, label in (("conflicts_added", "新增"), ("conflicts_removed", "未再检出")):
        if diff[key]:
            lines.append(f"- 本版{label} {diff[key]} 组数值分歧。")
    return lines + ["", "变化仅反映两版所选资料和提取的证据，仍需核对原文。", ""]
