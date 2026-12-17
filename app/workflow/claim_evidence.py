"""Report-local evidence addresses. A number, revision and verbatim span must agree on one record."""
from urllib.parse import quote


def build(papers, sources):
    """Index only material already validated by the paper binder. C-numbers are local to this snapshot."""
    claims = []
    for paper, source in zip(papers, sources, strict=True):
        identity = dict(number=paper["number"], revision=source["revision"])
        for kind, facts in (("method", [paper["method"]]), ("result", paper["results"]),
                            ("limitation", [paper["limitation"]])):
            for fact in facts:
                if fact:
                    claims.append(dict(identity, kind=kind, **{field: fact[field] for field in (
                        "quote", "url", "ordinal", "section", "locator", "metric", "value", "unit", "dataset")}))
        for row in paper["experiments"]:
            # Keep each cell separate. An adjacent baseline or a different metric in this row is not support.
            fields = ("ordinal", "section", "locator", "quote", "url", "model", "dataset", "conditions",
                      "header_ordinal", "header_url", "header_locator", "header_quote", "unknown_columns")
            context = {key: row[key] for key in fields}
            for point in row["metrics"]:
                claims.append(dict(identity, kind="experiment", **context, **point))
    for i, claim in enumerate(claims, 1):
        claim["id"] = f"C{i}"
    return claims


def supports(comparison, candidate):
    """Exact evidence membership, not semantic entailment. Reject unknown fields and bool-as-int matches."""
    if not isinstance(candidate, dict) or not {"number", "revision", "quote"} <= candidate.keys():
        return False
    if not isinstance(candidate["quote"], str) or not candidate["quote"].strip():
        return False
    fields = {k: v.strip() if isinstance(v, str) else v for k, v in candidate.items()}
    return any(all(key in claim and type(claim[key]) is type(value) and claim[key] == value
                   for key, value in fields.items()) for claim in comparison.get("claims", []))


def model_links(comparison, claim):
    """Resolve an approved model span to its entire sentence. Ambiguous locations cannot support a claim."""
    links = []
    for ref in claim.references:
        matches = [item for item in comparison["claims"] if item["number"] == ref.number
                   and item["kind"] in ("method", "limitation") and ref.quote in item["quote"]]
        if len({(item["ordinal"], item["quote"]) for item in matches}) != 1:
            return []
        links.append(matches[0]["id"])
    return links


def markdown(data, escape):
    assertions = data.get("assertions", [])
    if not assertions:
        return []
    lines = ["", "## 逐条证据核对", "",
             "编号只在本报告内有效。原文定位用于核查出处，无法单独证明结论正确。", ""]
    claims = {c["id"]: c for c in data["claims"]}
    for item in assertions:
        origin = "模型综合" if item["origin"] == "model" else "本地摘录"
        lines.append(f"- {origin} · {escape(item['text'])}")
        for key in item["evidence"]:
            claim = claims[key]
            version = f"v{claim['revision']}" if claim["revision"] else "版本未知"
            location = claim["locator"] or f"第 {claim['ordinal']} 段"
            url = quote(claim["url"], safe=":/?&=%#+,;~@")
            lines.append(f"  - {key} · [{claim['number']}] {version} · {escape(location)} "
                         f"{escape(claim['quote'])} <{url}>")
    return lines
