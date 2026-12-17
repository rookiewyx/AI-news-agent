"""Bounded, verbatim local excerpts. Numbers are labels on evidence, never inferred scores."""
from collections.abc import Iterable
from itertools import islice
import re

from app.ingestion.paper_text import CHUNK_SIZE, MAX_CHUNKS, is_table_passage


# Keep whole sentences, including qualifications. A decimal point isn't a boundary.
_SENTENCE = re.compile(r"(?<=[。！？])|(?<=[.!?])(?<!\bvs\.)(?<!\be\.g\.)\s+|[\r\n]+", re.I)
_SKIP = re.compile(r"\b(?:references|bibliography|related work|acknowledg\w*|prior work)\b|参考文献|相关工作|致谢", re.I)
_METHOD_SECTION = re.compile(r"\b(?:methods?|methodology|approach|architecture|proposed model)\b|方法|架构|模型设计", re.I)
_RESULT_SECTION = re.compile(r"\b(?:results?|evaluation|experiments?|performance)\b|实验|评估|结果", re.I)
_LIMIT_SECTION = re.compile(r"\b(?:limitations?|weaknesses|shortcomings)\b|局限|不足之处", re.I)
_MIXED_LIMIT_SECTION = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?related work (?:and|&) limitations?$", re.I)
_LIMIT_SUBJECT = re.compile(
    r"\b(?:we|our|it|this|the (?:model|approach|method|system|framework|study|algorithm)|"
    r"(?:one|a) (?:(?:major|key|important|primary|main) )?(?:limitation|drawback)|limitations? (?:include|of our))\b"
    r"|本研究|本文|本方法|我们|该模型|该方法|主要局限|局限在于", re.I)
_BACKGROUND_LIMIT = re.compile(
    r"\b(?:existing|prior|previous|earlier|conventional)\b.{0,55}\b(?:methods?|studies|works?|systems?|models?)\b"
    r"|\b(?:these|such|those) (?:limitations?|drawbacks?)\b|\b(?:address|overcome|mitigate)\w* (?:the )?limitations?\b"
    r"|已有方法|现有(?:研究|系统|方法|模型)|这些局限|克服.{0,8}局限", re.I)
_TRAINING_CONFIG = re.compile(
    r"\b(?:batch size|learning rate|epochs?|training steps|warmup steps)\b|批大小|学习率|训练轮次|训练步数", re.I)
_METHOD = re.compile(
    r"\b(?:we|this (?:paper|work|study))\s+(?!present\w* (?:the )?results?\b)"
    r"(?:propos|introduc|design|develop|present|use|combin|train|build|adopt|integrat|leverag)\w*"
    r"|\b(?:our|the proposed) (?:model|method|approach|framework|system|algorithm)"
    r"\s+(?:use|combin|relies|employ|leverag|consist|integrat|encode)\w*"
    r"|(?:本文|我们|本研究|该方法|该模型|本方法).{0,12}?(?:提出|设计|引入|构建|采用|利用|结合|使用|融合)", re.I)
_LIMIT = re.compile(
    r"\b(?:limitations?|drawbacks?|shortcomings?|fails? to|struggles? (?:with|to)|cannot|does not generalize|"
    r"(?:is|are|remain\w*) (?:limited to|restricted to|sensitive to|computationally expensive))\b"
    r"|局限|不足之处|受限于|限制在|难以|无法|未能|不适用|仍需|仅适用于|依赖于|开销较大|成本较高", re.I)
_FINDING = re.compile(
    r"\b(?:(?:experiments?|results?|evaluations?) (?:show|demonstrate|indicate)|outperform|achieve|"
    r"attain|obtain|surpass)\w*|实验表明|实验发现|结果表明|结果显示|优于|超过|达到|取得", re.I)
_QUANTIFIED = re.compile(r"\d\s*\$?\\?(?:[%％×]|x\b|points?\b|pp\b|个百分点|倍)", re.I)
_OUTCOME = re.compile(
    r"\b(?:reach|rais|improv|increas|reduc|compar|decreas|complet|solv|boost|observ|match|drop|"
    r"answer|score|gain|lower|recover|evaluat|benchmark)\w*|提升|提高|降低|减少|改善|实验|评测", re.I)
_BASELINE = re.compile(r"\b(?:baselines?|previous|prior|existing|earlier) (?:work|studies|methods?|models?)\b"
                       r"|\bbaselines?\b|基线|已有研究|先前工作", re.I)
# Directional changes and ranges need context. Keep the sentence, but don't turn it into a point value.
_AMBIGUOUS = re.compile(
    r"\b(?:improv\w*|gain\w*|increas\w*|decreas\w*|reduc\w*|drop\w*|vs|versus|compared|relative|"
    r"higher|lower|more|less|faster|above|below|up to|at least|at most|between|not|never|target\w*|"
    r"threshold|hypothetical|expect\w*|goals?|aim\w*|would|could|desired|require\w*|projected|"
    r"outperform\w*|respectively|against|percentage points?)\b|[±+<>~≈≤≥]\s*[-+]?\d"
    r"|[0-9%％]\s*(?:[-–—/]|to|至|到|and|or)\s*\d|提升|提高|增加|增长|降低|减少|下降|相对|对比|超过|优于|"
    r"高于|低于|未达|不超过|目标|阈值|百分点|分别|对照组|同比|预期|期望|预计|假设|力争|没有|未曾|"
    r"(?:未|不|难以)(?:能|曾|足以)?(?:达到|取得|超过|获得|实现)|有望|计划", re.I)

# Metric variants stay distinct, especially rank cutoffs, aggregation and latency percentiles.
_LABELS = {
    "Accuracy": r"accuracy|acc|准确率|准确度|正确率",
    "Macro-F1": r"macro[- ]?f1|宏平均\s*f1",
    "Micro-F1": r"micro[- ]?f1|微平均\s*f1",
    "F1": r"f1|f-1",
    "Recall": r"recall|召回率|r(?=\s*@\d)",
    "Precision": r"precision|精确率|查准率",
    "NDCG": r"ndcg",
    "MRR": r"mrr",
    "Hits": r"hits(?=\s*@\d)",
    "Pass": r"pass(?=\s*@\s*\d)",
    "BLEU": r"bleu",
    "Exact Match": r"exact match|em|精确匹配率",
    "Success Rate": r"success rate|成功率",
    "Latency": r"latency|延迟|时延",
}
_METRIC = re.compile(
    r"(?<![a-z0-9])(?:(?P<stat>p50|p95|p99|mean|average|median|top[- ]?[0-9]+|平均|中位)\s*)?"
    r"(?P<name>" + "|".join(_LABELS.values()) + r")(?![a-z])"
    r"(?:\s*@\s*(?P<k>[0-9]{1,4})(?!\d)(?:\s+accuracy\b)?)?(?:[- ]?score|得分|分数)?", re.I)
_VALUE = (r"(?<![+@\-±−.\da-z])(?P<value>[0-9]{1,6}(?:\.[0-9]{1,6})?)"
          r"(?:\s*(?:\$?\\)?(?P<unit>[%％]|percent|ms|milliseconds?|seconds?|s|毫秒|秒))?(?![a-z\d]|[.,]\d)")
_AFTER = re.compile(r"\s*(?:[:：=]|of|is|was|at|equals|reaches|reached|为|达到|达|是)?\s*" + _VALUE, re.I)
_BEFORE = re.compile(_VALUE + r"\s*的?\s*$", re.I)

# Only a dataset in this very sentence can qualify a result. Never attach a dataset
# from a heading or another passage, even if the paper has a single main benchmark.
_VERSION = r"(?: (?:(?i:v(?:ersion\s+)?)[0-9]{1,4}(?:\.[0-9]{1,2})?|[0-9]\.[0-9]{1,2})(?![0-9%％]))?"
_NAME = (r"(?:MS MARCO|Natural Questions|Game of 24|(?:Dataset|Task|Benchmark) [A-Z0-9]\b|"
         r"[A-Z][A-Za-z0-9_-]{1,47}(?:\.[0-9]{1,2})?)" + _VERSION)
_DATA = re.compile(
    rf"(?:(?i:\bon\s+(?:the\s+)?|\bdataset\s*[:=]\s*)|在\s*)({_NAME}|[\u3400-\u9fff]{{2,16}}?(?=数据集|基准))"
    rf"|(?<![a-zA-Z0-9])({_NAME})(?=\s*(?:dataset\b|benchmark\b|数据集|基准|测试集))"
    r"|(?<![a-zA-Z0-9])((?:GSM8K|MMLU|SQuAD|HotpotQA|HumanEval|CIFAR|ImageNet|MNIST|BEIR|Game of 24)"
    r"(?:[-_.][a-zA-Z0-9]+)*" + _VERSION + r")(?![a-zA-Z0-9])")
_NON_DATA = re.compile(r"[AHV]-?\d{2,3}\w*|NVIDIA|Tesla|GPU\w*|CPU\w*|TPU\w*|The|Our|This|Training|Test|"
                       r"Dataset|Task|Benchmark|Figure|Table|Model", re.I)


def _dataset(sentence):
    names = set()
    for match in _DATA.finditer(sentence):
        name = match[match.lastindex]
        if _NON_DATA.fullmatch(name) or _METRIC.fullmatch(name):
            continue
        if re.match(r"\s*(?:and |or |、|与|和|及)[A-Z]", sentence[match.end():]):
            return ""
        names.add(name)
    return names.pop() if len(names) == 1 else ""


def metric_name(metric):
    name = next(label for label, pattern in _LABELS.items()
                if re.match(pattern, metric.string[metric.start("name"):], re.I))
    if metric["stat"]:
        name = metric["stat"] + " " + name
    if metric["k"]:
        name += "@" + metric["k"]
    return name


def _numbers(sentence, metrics):
    if _AMBIGUOUS.search(sentence) or _BASELINE.search(sentence) or _LIMIT.search(sentence):
        return
    dataset = _dataset(sentence)
    used = set()
    pairs = []
    boundary = 0
    for metric in metrics:
        number = _AFTER.match(sentence, metric.end()) or _BEFORE.search(sentence, boundary, metric.start())
        boundary = metric.end()
        if not number or re.search(r"@\s*$", sentence[:number.start()]):
            continue
        # "Accuracy 82% F1" cannot bind the same numeric token to both labels.
        if number.span("value") in used:
            return
        used.add(number.span("value"))
        pairs.append((metric, number))
    for metric, number in pairs:
        name = metric_name(metric)
        unit = number["unit"] or ""
        if name.endswith("Latency"):
            if not unit or unit.lower() in ("%", "％", "percent"):
                continue
        elif unit.lower() not in ("", "%", "％", "percent") or float(number["value"]) > 100:
            continue
        yield dict(metric=name, value=number["value"], unit=unit, dataset=dataset)


def whole_sentence(text, quote):
    """Keep qualifiers such as negation on the same terms used for extraction."""
    return any(sentence.strip() == quote for sentence in _SENTENCE.split(text))


def valid_measurement(fact: dict) -> bool:
    """Rebind all four labels as a tuple. The caller separately checks the source and excerpt."""
    quote = fact.get("quote")
    if not isinstance(quote, str) or not 6 <= len(quote) <= 420 or _SENTENCE.search(quote[:-1]):
        return False
    fields = {key: fact.get(key) for key in ("metric", "dataset", "value", "unit")}
    return all(v == "" for v in fields.values()) or fields in _numbers(quote, _METRIC.finditer(quote))


def extract(summary: str, passages: Iterable[dict], *, title="") -> dict:
    """Prefer full text for each field. Ordinal zero denotes the supplied abstract."""
    best = {"method": None, "limitation": None}
    results = []
    observed = {}
    # In a mixed related-work section, require attribution to this study.
    # Only trust an explicit, short name from the title.
    named = re.match(r"^([A-Za-z][A-Za-z0-9_-]{2,39})\s*[:：]", title)

    def key_for(row):
        return row["dataset"], row["metric"], row["unit"]

    def consider(text, section, ordinal):
        mixed = bool(_MIXED_LIMIT_SECTION.fullmatch(section.strip()))
        if _SKIP.search(section) and not mixed:
            return
        method = bool(_METHOD_SECTION.search(section))
        limitation = bool(_LIMIT_SECTION.search(section))
        experiment = bool(_RESULT_SECTION.search(section))
        for candidate in _SENTENCE.split(text):
            quote = candidate.strip()
            if not 6 <= len(quote) <= 420:
                continue
            fact = dict(quote=quote, ordinal=ordinal, dataset="", metric="", value="", unit="")
            base = 20 if ordinal else 0
            finding = bool(_FINDING.search(quote))
            prior = bool(_BASELINE.search(quote))
            if prior and not re.search(r"\b(?:our|we|proposed)\b|本文|我们|本方法", quote, re.I):
                continue
            metrics = list(_METRIC.finditer(quote))
            for key, heading, signal in (("method", method, _METHOD), ("limitation", limitation, _LIMIT)):
                explicit = bool(signal.search(quote))
                if mixed:
                    own = re.match(r"^(?:we|our|this (?:work|paper|study))\b", quote, re.I)
                    if key != "limitation" or not explicit or not (own or named and quote.startswith(named[1] + " ")):
                        continue
                if key == "limitation":
                    # Background criticism, motivation and optimizer constraints are often false positives.
                    if _BACKGROUND_LIMIT.search(quote) or (not heading and not _LIMIT_SUBJECT.search(quote)):
                        continue
                if key == "method" and _TRAINING_CONFIG.search(quote) and not re.search(
                        r"\b(?:propose|introduce|design|develop)\b|提出|设计|引入", quote, re.I):
                    continue
                if prior or not (explicit or (heading and not finding and not metrics and len(quote) >= 16)):
                    continue
                rank = base + 24 * explicit + 2 * heading
                if key == "limitation" and heading:
                    rank += 26
                if not best[key] or best[key][0] < rank:
                    best[key] = (rank, fact)
            if mixed:
                continue
            measured = bool(_QUANTIFIED.search(quote) and (finding or _OUTCOME.search(quote) or metrics))
            if not (metrics or finding or measured) or (prior and not finding):
                continue
            numbers = list(_numbers(quote, metrics))
            if not numbers and not measured and not (finding and (experiment or metrics or
                                                  re.search(r"实验|结果|results?|experiments?", quote, re.I))):
                continue
            for labels in numbers or [{}]:
                result = fact | labels
                rank = base + 6 * bool(labels) + 2 * experiment + bool(result["dataset"])
                if result["dataset"]:
                    # A conflicting variant outside the display budget still rules out a point estimate.
                    key = key_for(result)
                    if observed.setdefault(key, result["value"]) != result["value"]:
                        observed[key] = None
                if any(old["quote"] == quote and key_for(old) == key_for(result) for _, old in results):
                    continue
                results.append((rank, result))
                results.sort(key=lambda item: -item[0])
                del results[3:]

    for passage in islice(passages, MAX_CHUNKS):
        if is_table_passage(passage):
            continue
        consider(passage["text"][:CHUNK_SIZE], passage["section"][:240], passage["ordinal"])
    consider(summary[:1800], "", 0)
    for _, result in results:
        if result["dataset"] and observed[key_for(result)] is None:
            result.update(dataset="", metric="", value="", unit="")
    return {key: value[1] if value else None for key, value in best.items()} | {
        "results": [fact for _, fact in results]}
