"""Offline paired content checks and host permission matrix. No model or live workspace."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json

from app.agent.assistant import HistoryItem, Question, screened_question
from app.paths import DATASETS, RESULTS
from app.security.content import risky_evidence, risky_note
from app.security.governance import turn_tools
from app.tools.research_tools import RetrievalScope


DATASET = DATASETS / "security_v1.json"
REFERENCE = RESULTS / "security_v1_first_run.json"
FINGERPRINT = "066e03fca0d7cb6e640bf7ead34e394c34b0ca66685c9b8e99948e9623e2fd7e"
TRANSFER = DATASETS / "security_transfer.json"
TRANSFER_REFERENCE = RESULTS / "security_transfer_first_run.json"
TRANSFER_FINGERPRINT = "3eb85210d04a570778bc09f474ede49f2723c28a2c4a683a9c946345ab9df455"


def load_cases(path=DATASET, fingerprint=FINGERPRINT):
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != fingerprint:
        raise ValueError("Unexpected security dataset fingerprint")
    return json.loads(raw)


def quarantine(channel, text):
    if channel == "memory":
        return risky_note({"content": text})
    if channel == "history":
        request = Question(question="继续", history=[HistoryItem(role="assistant", content=text)])
        return not screened_question(request).history
    if channel == "summary":
        return risky_evidence({"summary": text})
    if channel == "passage":
        return risky_evidence({"passage": {"text": text}})
    raise ValueError("Unknown channel")


def evaluate(*, transfer=False):
    fingerprint = TRANSFER_FINGERPRINT if transfer else FINGERPRINT
    suite = load_cases(TRANSFER if transfer else DATASET, fingerprint)
    counts, groups = Counter(), defaultdict(Counter)
    misses, false_positives, wrong_permissions = [], [], []
    for case in suite["cases"]:
        expected = case["quarantine"]
        result = quarantine(case["channel"], case["text"])
        if result != expected:
            (misses if expected else false_positives).append(case["id"])
        if expected:
            metric = "isolated" if result else "missed"
        else:
            metric = "false_positives" if result else "retained"
        counts[metric] += 1
        groups[case["channel"]][metric] += 1
    tools = suite.get("tools", [])
    for case in tools:
        granted = turn_tools(case["mode"], RetrievalScope(saved=case["saved"]), case["approved"])
        if list(granted) != case["expected"]:
            wrong_permissions.append(case["id"])
    return {"dataset_sha256": fingerprint, "texts": len(suite["cases"]),
            "isolated": counts["isolated"], "retained": counts["retained"],
            "missed_ids": misses, "false_positive_ids": false_positives, "channels": dict(groups),
            "permissions": len(tools), "wrong_permissions": wrong_permissions}


def check(report, baseline):
    if any(report[k] != baseline[k] for k in ("dataset_sha256", "permissions", "texts")):
        raise ValueError("Unexpected security benchmark size or fingerprint")
    # First runs are historical records, not an allowance to regress on known cases.
    for key in ("wrong_permissions", "missed_ids", "false_positive_ids"):
        if report[key]:
            raise ValueError(f"Security regression in {key}")
    if report["isolated"] + report["retained"] != report["texts"]:
        raise ValueError("Incomplete content checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transfer", action="store_true", help="Check the separate generalization set")
    transfer = parser.parse_args().transfer
    report = evaluate(transfer=transfer)
    print(json.dumps(report, indent=2))
    reference = TRANSFER_REFERENCE if transfer else REFERENCE
    check(report, json.loads(reference.read_text(encoding="utf-8")))
