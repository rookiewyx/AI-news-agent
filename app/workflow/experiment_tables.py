"""Local experimental rows. Keep the table's own model labels, including baselines."""
from collections import Counter
from itertools import islice
import re

from app.ingestion.paper_text import table_rows
from app.workflow.paper_extract import _METRIC, metric_name


ROW_LIMIT = 8
_MODEL = re.compile(r"models?|methods?|systems?|agents?|algorithms?|approach(?:es)?|procedures?|decision rules?"
                    r"|模型|方法|系统|智能体|算法|决策规则", re.I)
_DATASET = re.compile(r"data\s?sets?|benchmarks?|tasks?|数据集|基准|任务", re.I)
_CONDITION = re.compile(r"split|subset|settings?|protocol|shots?|k-shot|prompt|test generation|self-reflection|"
                        r"划分|子集|设置|实验条件|样本数", re.I)
_UNITS = {"%": "%", "％": "%", "percent": "%", "s": "s", "seconds": "s", "ms": "ms",
          "milliseconds": "ms", "秒": "s", "毫秒": "ms"}
_SUFFIX = r"(?:%|％|percent|s|seconds|ms|milliseconds|秒|毫秒)"
_CELL = re.compile(r"([0-9]{1,6}(?:\.[0-9]{1,6})?)\s*(" + _SUFFIX + r")?", re.I)
_HEADER = re.compile(r"(.+?)(?:\s*(?:\((" + _SUFFIX + r")\)|(%|％)))?", re.I)
# Exact aliases only. Do not strip model sizes, revisions, task variants or cutoffs.
_DATASETS = {"gsm-8k": "GSM8K", "gsm8k": "GSM8K", "mmlu": "MMLU", "human-eval": "HumanEval",
             "humaneval": "HumanEval", "msmarco": "MS MARCO", "ms marco": "MS MARCO", "imagenet": "ImageNet"}
_MODELS = {"gpt 4": "GPT-4", "gpt4": "GPT-4", "gpt-4": "GPT-4", "gpt 4o": "GPT-4o",
           "gpt-4o": "GPT-4o", "gpt4o": "GPT-4o", "gpt-4 turbo": "GPT-4 Turbo", "gpt-4-turbo": "GPT-4 Turbo"}


def _column(headers, pattern):
    matches = [index for index, label in enumerate(headers) if pattern.fullmatch(label)]
    return matches[0] if len(matches) == 1 else None


def _metric_header(label):
    # Preserve the unmodified label in header_quote. arXiv may use TeX for direction arrows.
    label = re.sub(r"\s*\\(?:up|down)arrow$", "", label.strip(" ↑↓"))
    head = _HEADER.fullmatch(label.replace(r"\%", "%"))
    if not head:
        return None
    text = head[1].rstrip(".").strip()
    unit = _UNITS.get((head[2] or head[3] or "").lower())
    if text.casefold() == "success":
        return "Success Rate", unit, True
    # Table-specific rates keep their qualifiers and cannot silently become generic accuracy.
    if text.casefold() in {"retrieval hit rate", "complete retrieval rate", "average coverage", "test score"}:
        return text, unit, False
    if text.casefold() in {"false-support runs", "final true acc", "crr"}:
        return text, unit, True
    # A parenthetical accuracy abbreviation qualifies Pass@k. Do not discard other
    # qualifiers such as standard deviation or a trial count and report them as scores.
    text = re.sub(r"^(pass\s*@\s*\d+)\s*\(acc\.?\)$", r"\1", text, flags=re.I)
    metric = _METRIC.fullmatch(text)
    if not metric:
        return None
    return metric_name(metric), unit, False


def _point(spec, cell, column):
    name, header_unit, needs_percent = spec
    score = _CELL.fullmatch(cell)
    if not score:
        return None
    cell_unit = _UNITS.get((score[2] or "").lower())
    if header_unit and cell_unit and header_unit != cell_unit:
        return None
    unit = header_unit or cell_unit or ""
    if needs_percent and unit != "%":
        return None  # This could be a count of successful runs.
    if name.endswith("Latency"):
        if unit not in {"ms", "s"}:
            return None
    elif unit not in {"", "%"} or float(score[1]) > 100:
        return None
    return dict(column=column, metric=name, value=score[1], unit=unit)


def _read(passages):
    for pair in table_rows(passages):
        header, row = pair["header"], pair["row"]
        labels, cells = pair["headers"], pair["cells"]
        model = _column(labels, _MODEL)
        dataset = _column(labels, _DATASET)
        if model is None or cells[model] in {"-", "—", "?"}:
            continue
        # A table can describe other systems. Never promote a row to a paper-level score.
        specs = [_metric_header(label) for label in labels]
        counts = Counter(spec[0].casefold() for spec in specs if spec)
        points = [v for i, (spec, value) in enumerate(zip(specs, cells, strict=True), 1)
                  if spec and counts[spec[0].casefold()] == 1 and (v := _point(spec, value, i))]
        if not points:
            continue
        data = cells[dataset] if dataset is not None else ""
        conditions = [f"{l} = {v}" for l, v in zip(labels, cells, strict=True) if _CONDITION.fullmatch(l)]
        # An unfamiliar column (e.g. training temperature) may distinguish protocols.
        # Retain the measurements for reading, but don't use them to flag discrepancies.
        unknown = any(i not in (model, dataset) and not specs[i] and not _CONDITION.fullmatch(label)
                      for i, label in enumerate(labels))
        yield dict(model=_MODELS.get(cells[model].casefold(), cells[model]),
                   dataset=_DATASETS.get(data.casefold(), data), conditions=conditions,
                   unknown_columns=unknown,
                   metrics=points, ordinal=row["ordinal"], header_ordinal=header["ordinal"],
                   quote=row["text"], header_quote=header["text"], section=row["section"],
                   locator=row["locator"].partition(" · 表头 ")[0], url=row["url"],
                   header_locator=header["locator"].partition(" · 表头 ")[0], header_url=header["url"])


def experiments(passages):
    """Bound the report size even for a paper with thousands of benchmark cells."""
    return list(islice(_read(passages), ROW_LIMIT))
