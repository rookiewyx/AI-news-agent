"""Local, version-bound paper comparisons. Only cited passages survive the read checkpoint."""
from __future__ import annotations

from collections import defaultdict
import re
from urllib.parse import quote

from app.ingestion.paper_text import MAX_CHUNKS, read_passages
from app.security.content import risky_evidence
from app.tools.research_tools import Evidence, cite
from app.workflow import claim_evidence, evidence_audit
from app.workflow.experiment_tables import experiments
from app.workflow.paper_extract import extract, valid_measurement, whole_sentence


class ComparisonError(ValueError):
    """Fixed messages only. External text must never be part of the task error."""


def selected(db, paper_ids, *, candidates=False):
    minimum = 1 if candidates else 2
    if not minimum <= len(paper_ids) <= 5 or len(set(paper_ids)) != len(paper_ids):
        raise ComparisonError("请选取 2 至 5 篇不同的论文")
    slots = ",".join("?" for _ in paper_ids)
    rows = db.execute(f"""
        SELECT a.id,a.title,a.url,a.source,a.summary,a.category,a.revision,a.published_at,a.updated_at,
               d.sha256,m.openalex_id
        FROM articles a JOIN paper_metadata m ON m.article_id=a.id
        LEFT JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
        WHERE a.id IN ({slots}) AND a.category='papers' AND a.demo=0
    """, paper_ids)
    found = {row["id"]: dict(row, demo=False) for row in rows}
    if len(found) != len(paper_ids):
        raise ComparisonError("所选论文不存在或不在本地论文库，请刷新后重新选择")
    return [found[key] for key in paper_ids]


def collect(store, paper_ids, *, candidates=False):
    """Read one consistent revision set, releasing SQLite before text processing."""
    with store.connection() as db:
        db.execute("BEGIN")
        rows = selected(db, paper_ids, candidates=candidates)
        works = {r["openalex_id"] for r in rows if r["openalex_id"]}
        for row in rows:
            refs = db.execute("SELECT openalex_id FROM paper_references WHERE article_id=? ORDER BY openalex_id",
                              (row["id"],))
            # A later search round may select a work cited by this revision.
            row["cites"] = [wid for wid, in refs if (candidates or wid in works) and wid != row["openalex_id"]]
            row["passages"] = read_passages(db, row["id"], limit=MAX_CHUNKS, layout=True) if row["sha256"] else []

    for row in rows:
        excluded = 0
        for field in ("title", "summary"):
            if risky_evidence({field: row[field]}):
                row[field] = "标题已隔离" if field == "title" else ""
                excluded += 1
        if row["summary"] and risky_evidence(row):
            # Joining two benign-looking fields can itself form a flagged directive.
            row["summary"] = ""
            excluded += 1
        if risky_evidence(row):
            raise ComparisonError("所选论文的来源信息未通过检查，请更换论文")
        passages = row.pop("passages")
        usable = [p for p in passages if not risky_evidence({"passage": p})]
        row["excluded"] = excluded + len(passages) - len(usable)
        findings = extract(row["summary"], usable, title=row["title"])
        retain = {item["ordinal"] for item in _facts(findings)}
        for item in experiments(usable):
            retain.update((item["ordinal"], item["header_ordinal"]))
        row["findings"] = findings
        row["passages"] = [p for p in usable if p["ordinal"] in retain]
    return rows


def _facts(paper):
    return [f for f in (paper["method"], *paper["results"], paper["limitation"]) if f]


def source_url(row):
    url = row["url"]
    if row["revision"] and re.fullmatch(r"https://arxiv\.org/abs/\d{4}\.\d{4,5}", url):
        url += f"v{row['revision']}"
    return url


def _bind(row, source):
    """Recheck verbatim span, paper, version, locator and measurement together."""
    Evidence.model_validate(source)
    origins = {0: dict(text=row["summary"], url=source_url(row), section="摘要", locator="摘要")}
    for passage in row["passages"]:
        if (passage["article_id"] != row["id"] or passage["ordinal"] in origins
                or risky_evidence({"passage": passage})):
            raise ComparisonError("全文摘录与所选论文不一致")
        Evidence.model_validate(source | {"passage": passage})
        origins[passage["ordinal"]] = passage

    def anchor(fact):
        if fact is None:
            return None
        origin = origins.get(fact["ordinal"])
        if not origin or not valid_measurement(fact) or not whole_sentence(origin["text"], fact["quote"]):
            raise ComparisonError("摘录或实验数值未通过原文校验")
        return fact | {k: origin[k] for k in ("url", "section", "locator")}

    findings = row["findings"]
    return dict(number=source["number"], has_fulltext=bool(row["sha256"]),
                method=anchor(findings["method"]), limitation=anchor(findings["limitation"]),
                results=[anchor(f) for f in findings["results"]], experiments=experiments(row["passages"]))


def _shared(papers):
    groups = defaultdict(lambda: defaultdict(set))
    for paper in papers:
        for result in paper["results"]:
            if not all(result[key] for key in ("dataset", "metric", "value")):
                continue
            # Keep cutoffs, dataset versions, latencies and percentages distinct.
            key = result["dataset"], result["metric"], result["unit"]
            groups[key][paper["number"]].add(result["value"])

    for (dataset, metric, unit), by_number in groups.items():
        # Ambiguous variants of one experiment must not be silently cherry-picked.
        values = [dict(number=n, value=next(iter(scores))) for n, scores in by_number.items() if len(scores) == 1]
        if len(values) < 2:
            continue
        if not unit and len({float(v["value"]) > 1 for v in values}) > 1:
            continue
        yield dict(dataset=dataset, metric=metric, unit=unit, values=values)


def compare(rows, paper_ids):
    if [row["id"] for row in rows] != list(paper_ids) or any(risky_evidence(row) for row in rows):
        raise ComparisonError("快照与论文选择不匹配，请新建任务")
    sources = cite(rows)
    papers = [_bind(row, src) for row, src in zip(rows, sources, strict=True)]
    timeline = [dict(number=n, published_at=r["published_at"]) for n, r in enumerate(rows, 1)]
    timeline.sort(key=lambda item: (item["published_at"] is None, item["published_at"]))
    numbers = {r["openalex_id"]: n for n, r in enumerate(rows, 1) if r["openalex_id"]}
    edges = [dict(from_number=n, to_number=numbers[wid]) for n, r in enumerate(rows, 1)
             for wid in r["cites"] if wid in numbers]
    notes = ["时间线只使用已知首发时间。引用来自本地 OpenAlex 记录，时间先后和引用关系均不能证明技术继承。"]
    if any(not r["value"] for p in papers for r in p["results"]):
        notes.append("未标出指标的实验摘录可能描述相对变化、目标或假设，未用于数值对照。")
    if skipped := sum(row["excluded"] for row in rows):
        notes.append(f"已隔离 {skipped} 项可能含指令或敏感信息的内容。")
    if any(not p["has_fulltext"] for p in papers):
        notes.append("部分论文缺少当前版本的全文。解析后可新建对比，已保存的快照保持不变。")
    if any(p["experiments"] for p in papers):
        notes.append("实验表按原文顺序每篇最多列出 8 行，含基线与对照模型。表内数据不作为论文主结果参与排名。")
    data = dict(papers=papers, timeline=timeline, references=edges, shared_metrics=list(_shared(papers)), notes=notes)
    data["audit"] = evidence_audit.audit(data)
    data["claims"] = claim_evidence.build(papers, sources)
    return data


def analyze(store, paper_ids):
    """Run the same selection and binding checks offline, without creating a report."""
    rows = collect(store, paper_ids)
    return rows, compare(rows, paper_ids)


# These are mention detectors, never claims of adoption or absence.
_METHODS = {
    "检索增强": r"\b(?:rag|retrieval[- ]augmented)\b|检索增强",
    "检索": r"\bretriev(?:al|er|ers|e|es|ing)\b|检索",
    "验证器": r"\bverifiers?\b|验证器",
    "编码器": r"\bencoders?\b|编码器",
    "知识图谱": r"\bknowledge graphs?\b|知识图谱",
    "重排": r"\bre-?rank(?:ing|er|s)?\b|重排",
    "强化学习": r"\b(?:reinforcement learning|rlhf|grpo|ppo)\b|强化学习",
    "微调": r"\b(?:fine[- ]?tun\w+|sft|lora)\b|微调",
    "蒸馏": r"\bdistill\w*\b|蒸馏",
    "多智能体": r"\bmulti[- ]?agent[s]?\b|多智能体",
    "工具调用": r"\b(?:tool (?:use|calling)|function calling)\b|工具调用",
    "记忆": r"\bmemor(?:y|ies)\b|记忆",
    "规划": r"\bplann(?:er|ing)\b|规划",
    "注意力": r"\battention\b|注意力",
    "对比学习": r"\bcontrastive learning\b|对比学习",
}


def _numbers(indices):
    return " ".join(f"[{n}]" for n in indices)


def summary_with_evidence(comparison):
    """Surface overlap, differences and evidence gaps without inferring a performance ranking."""
    papers = comparison["papers"]
    methods = {p["number"]: p["method"]["quote"] for p in papers if p["method"]}
    lines, assertions = [], []
    claims = comparison["claims"]

    def statement(text, records):
        if not records:
            raise ComparisonError("本地结论缺少匹配的原文")
        lines.append(text)
        assertions.append(dict(text=text, origin="local", evidence=[c["id"] for c in records]))

    mentions = defaultdict(list)
    for label, pattern in _METHODS.items():
        ids = tuple(n for n, text in methods.items() if re.search(pattern, text, re.I))
        if ids:
            mentions[ids].append(label)
    for indices, labels in sorted(mentions.items(), key=lambda kv: -len(kv[0]))[:4]:
        statement(f"{_numbers(indices)} 的方法摘录提到{'、'.join(labels)}。",
                  [c for c in claims if c["kind"] == "method" and c["number"] in indices])
    if not mentions and methods:
        statement(f"{_numbers(methods)} 有方法摘录，可逐项核对技术路线。",
                  [c for c in claims if c["kind"] == "method"])
    if missing := [p["number"] for p in papers if not p["method"]]:
        lines.append(f"{_numbers(missing)} 缺少可确认的方法摘录。")
    table_ids = [p["number"] for p in papers if p.get("experiments")]
    if table_ids:
        count = sum(len(p.get("experiments", [])) for p in papers)
        lines.append(f"{_numbers(table_ids)} 共提取 {count} 行实验表数据，按表中模型分别列出，可能包含基线。")
    if comparison["shared_metrics"]:
        for group in comparison["shared_metrics"]:
            values = "、".join(f"[{v['number']}] {v['value']}{group['unit']}" for v in group["values"])
            records = []
            for point in group["values"]:
                matches = [c for c in claims if c["kind"] == "result" and c["number"] == point["number"]
                           and c["value"] == point["value"] and
                           all(c[k] == group[k] for k in ("dataset", "metric", "unit"))]
                if not matches:
                    raise ComparisonError("对比数值与原文证据不一致")
                records.append(matches[0])
            statement(f"在 {group['dataset']} 上报告的 {group['metric']} 分别为 {values}。", records)
        lines.append("数据划分、训练条件和评测协议尚未对齐，不能据此判定优劣。")
    elif table_ids:
        lines.append("正文和摘要中缺少可直接并列的实测值。请按实验表核对模型和条件。")
    else:
        lines.append("没有提取到可按同一数据集、指标和单位并列的数值。")
    if gaps := [p["number"] for p in papers if not p["limitation"]]:
        lines.append(f"{_numbers(gaps)} 未提取到局限说明，仍需核查原文。")
    return "\n".join(lines), assertions


def summarize(comparison):
    return summary_with_evidence(comparison)[0]


def markdown(job, escape, local_time):
    """Export only the approved copy, without consulting the live paper index."""
    data = job["comparison"]
    lines = ["## 论文对比", "", "| 论文 | 方法 | 实验结果 | 局限 |", "| --- | --- | --- | --- |"]
    for paper, source in zip(data["papers"], job["sources"], strict=True):
        def cell(facts):
            return " / ".join(escape(f["quote"]) for f in facts if f) or "未提取"
        results = [escape(f["quote"]) for f in paper["results"]]
        if paper.get("experiments"):
            results.append(f"另见实验表 {len(paper['experiments'])} 行")
        lines.append(f"| [{paper['number']}] {escape(source['title'])} | {cell([paper['method']])} | "
                     f"{' / '.join(results) or '未提取'} | {cell([paper['limitation']])} |")
    if data.get("audit"):
        lines.extend(evidence_audit.markdown(data["audit"], escape))
    lines.extend(claim_evidence.markdown(data, escape))
    if any(p.get("experiments") for p in data["papers"]):
        lines.extend(["", "## 实验表与原文", ""])
        for paper in data["papers"]:
            for row in paper.get("experiments", []):
                labels = [row["model"], row["dataset"] or "数据集未标明", *row["conditions"]]
                metrics = [f"{m['metric']} {m['value']}{m['unit']}（第 {m['column']} 列）" for m in row["metrics"]]
                lines.extend([f"- [{paper['number']}] " + escape(" · ".join(labels + metrics)) + "  ",
                              "  表头 " + escape(row["header_quote"]) + "  ",
                              "  " + escape(row["header_locator"]) + " <" + quote(row["header_url"], safe=":/?&=%#+,;~@") + ">  ",
                              "  原行 " + escape(row["quote"]) + "  ",
                              "  " + escape(row["locator"]) + " <" + quote(row["url"], safe=":/?&=%#+,;~@") + ">",
                              ""])
    lines.extend(["", "## 首发时间与引用关系", ""])
    for entry in data["timeline"]:
        title = job["sources"][entry["number"] - 1]["title"]
        lines.append(f"- {local_time(entry['published_at'])} · [{entry['number']}] {escape(title)}")
    lines.append("")
    for edge in data["references"]:
        lines.append(f"- [{edge['from_number']}] 引用 [{edge['to_number']}]")
    if not data["references"]:
        lines.append("所选论文之间暂无已知的直接引用记录。")
    lines.extend(["", *data["notes"], "", "## 逐篇原文摘录", ""])
    for paper in data["papers"]:
        for key, label in (("method", "方法"), ("results", "实验结果"), ("limitation", "局限")):
            for fact in (paper[key] if key == "results" else [paper[key]]):
                if not fact:
                    continue
                url = quote(fact["url"], safe=":/?&=%#+,;~@")
                location = f"{fact['section']} · {fact['locator']}" if fact["ordinal"] else "摘要"
                lines.extend([f"- [{paper['number']}] {label} · {escape(location)}  ",
                              f"  {escape(fact['quote'])}  ", f"  <{url}>", ""])
    return lines
