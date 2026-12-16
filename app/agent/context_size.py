"""Shared input accounting for the application and its isolated MCP process."""
import json


def estimate(text: str) -> int:
    """Local units: four ASCII characters or one non-ASCII code point, rounded up."""
    ascii_count = len(text) if text.isascii() else sum(c.isascii() for c in text)
    return len(text) - ascii_count + (ascii_count + 3) // 4


def compact_json(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
