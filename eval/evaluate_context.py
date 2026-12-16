"""Offline paired measurements of prompt fidelity. No store, network or model."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import re

from app.agent.assistant import DRAFT_INSTRUCTIONS, HistoryItem, SYSTEM, clean_history
from app.agent.context_engine import PACKING_VERSION, pack
from app.agent.context_size import estimate
from app.paths import DATASETS, RESULTS
from app.retrieval.evidence_check import bind_claims

DATASET = DATASETS / "context_v1.json"
REFERENCE = RESULTS / "context_v1_first_run.json"
FINGERPRINT = "c462438727997a5adf1dfd76c2c96e4fa089cb40c34ac3b8be28ccc757531f91"
INSTRUCTIONS = SYSTEM + "\n" + DRAFT_INSTRUCTIONS
LIMIT = 8192
VARIANTS = (("plain_6", 6, False), ("packed_6", 6, True),
            ("plain_24", 24, False), ("packed_24", 24, True))


def expand(value):
    if isinstance(value, str):
        return re.sub(r"\{\{(\d+)\|([^{}]+)\}\}", lambda m: m[2] * int(m[1]), value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


def load_cases(path=DATASET):
    data = path.read_bytes().replace(b"\r\n", b"\n")
    if sha256(data).hexdigest() != FINGERPRINT:
        raise ValueError("Context v1 fixture has changed")
    return expand(json.loads(data)["cases"])


def texts(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, (dict, list)):
        for item in obj.values() if isinstance(obj, dict) else obj:
            yield from texts(item)


def measure(case, width, packed):
    history = [HistoryItem.model_validate(v) for v in case["history"][-width:]]
    payload = {
        "recent_dialogue": clean_history(history),
        **({"personal_context": case["memory"]} if case["memory"] else {}),
        "request": {"question": case["question"], "local_evidence": case["evidence"]},
        "profile": {"mode": "research", "demo": True, "topics": [], "date": "2026-12-16"},
    }
    if packed:
        output = pack("draft", INSTRUCTIONS, payload, LIMIT)
        if output.usage.blocked:
            raise ValueError(f"{case['id']} blocked with {width} messages")
        raw = output.text
    else:
        raw = json.dumps(payload, ensure_ascii=False)
    data = json.loads(raw)
    if data["request"] != {"question": case["question"], "local_evidence": case["evidence"]}:
        raise ValueError(f"{case['id']} changed question or original sources")
    sources = data["request"]["local_evidence"]
    fields = list(texts([data["recent_dialogue"], data.get("personal_context", []), sources]))
    kept = sum(any(tag in field for field in fields) for tag in case["keep"])
    dropped = sum(not any(tag in field for field in fields) for tag in case["drop"])
    facts = case.get("facts", [])
    quotes = bindings = 0
    for fact in facts:
        number, quote = fact["number"], fact["quote"]
        row = next(s for s in sources if s["number"] == number)
        field = {"summary": row["summary"], "passage.text": row.get("passage", {}).get("text", "")}[fact["field"]]
        quotes += int(quote in field and fact["answer"] in quote)
        claim = {"text": fact["answer"], "references": [{"number": number, "quote": quote}]}
        valid, _ = bind_claims(json.dumps({"claims": [claim]}), sources)
        bindings += len(valid)
    complete = kept == len(case["keep"]) and dropped == len(case["drop"]) and quotes == len(facts)
    return Counter(cases=1, complete=int(complete), kept=kept, keep_total=len(case["keep"]),
                   dropped=dropped, drop_total=len(case["drop"]), quotes=quotes, bindings=bindings,
                   facts=len(facts), units=estimate(INSTRUCTIONS) + estimate(raw))


def evaluate():
    cases = load_cases()
    results = {}
    for name, width, packed in VARIANTS:
        groups = defaultdict(Counter)
        total, misses = Counter(), []
        for case in cases:
            score = measure(case, width, packed)
            groups[case["group"]].update(score)
            total.update(score)
            if not score["complete"]:
                misses.append(case["id"])
        results[name] = {"total": total, "groups": dict(groups), "incomplete": misses}
    return {"dataset_sha256": FINGERPRINT, "packing": PACKING_VERSION, "limit": LIMIT,
            "system_sha256": sha256(INSTRUCTIONS.encode()).hexdigest(), "variants": results}


def regressions(report, reference):
    for name in ("packed_6", "packed_24"):
        actual = report["variants"][name]["total"]
        baseline = report["variants"][name.replace("packed", "plain")]["total"]
        first = reference["variants"][name]["total"]
        for metric in ("kept", "dropped", "complete", "quotes", "bindings"):
            if actual[metric] < first[metric]:
                yield f"{name} {metric} regressed"
        if actual["quotes"] != actual["facts"] or actual["units"] > baseline["units"]:
            yield f"{name} failed source fidelity or input size check"


if __name__ == "__main__":
    report = evaluate()
    for name, result in report["variants"].items():
        print(name, dict(result["total"]), "incomplete", result["incomplete"])
    problems = list(regressions(report, json.loads(REFERENCE.read_text(encoding="utf-8"))))
    if problems:
        raise SystemExit("\n".join(problems))
