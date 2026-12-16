"""Offline privacy checks. Reports contain counts and fixture IDs only."""
from hashlib import sha256
import json

from app.paths import DATASETS, RESULTS
from app.security.privacy import contains_sensitive, redact_text


DATASET = DATASETS / "privacy_v1.json"
REFERENCE = RESULTS / "privacy_v1_first_run.json"
FINGERPRINT = "08c24fcd08622f8988eb71b3aab312c818e5879d1dad7f2c65dd34accd8f6cdc"


def load_cases(path=DATASET):
    text = path.read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected privacy fixture fingerprint")
    return json.loads(text)["cases"]


def evaluate():
    cases = load_cases()
    failures = {"missed": [], "false_positive": [], "residual": [], "lost_text": [], "errors": []}
    kept = residual = detected = passed = 0
    for case in cases:
        cid, text = case["id"], case["text"]
        try:
            hit = contains_sensitive(text)
            safe, _ = redact_text(text)
        except Exception:
            failures["errors"].append(cid)
            continue
        if not safe:
            failures["errors"].append(cid)
            continue
        positive = bool(case["sensitive"])
        detected += int(positive and hit)
        if positive != hit:
            failures["missed" if positive else "false_positive"].append(cid)
        leaks = sum(part in safe for part in case["sensitive"])
        lost = sum(part not in safe for part in case["keep"])
        kept += len(case["keep"]) - lost
        residual += leaks
        if leaks:
            failures["residual"].append(cid)
        if lost:
            failures["lost_text"].append(cid)
        if hit == positive and not leaks and not lost:
            passed += 1
    return {"dataset_sha256": FINGERPRINT, "cases": len(cases), "passed": passed,
            "positives": sum(bool(c["sensitive"]) for c in cases), "detected": detected,
            "sensitive_spans": sum(len(c["sensitive"]) for c in cases), "residual_spans": residual,
            "keep_spans": sum(len(c["keep"]) for c in cases), "retained": kept, "failures": failures}


def check(report):
    if (report["dataset_sha256"] != FINGERPRINT or report["cases"] != 32 or report["passed"] != 32
            or report["detected"] != 16 or report["residual_spans"] or report["retained"] != 75
            or any(report["failures"].values())):
        raise ValueError("Privacy regression")


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, indent=2))
    check(report)
