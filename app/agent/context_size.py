"""Shared input accounting for the application and its isolated MCP process."""
import json
import os
from functools import lru_cache


@lru_cache(maxsize=1)
def _tokenizer(path):
    from tokenizers import Tokenizer
    encoder = Tokenizer.from_file(path)
    encoder.no_truncation()
    encoder.no_padding()
    return encoder


def estimate(text: str) -> int:
    """Count with the configured local tokenizer, otherwise use a conservative character estimate."""
    if path := os.getenv("RADAR_TOKENIZER_PATH", "").strip():
        # Explicit local tokenizer.json only. Never silently undercount a broken configuration.
        return len(_tokenizer(path).encode(text, add_special_tokens=False).ids)
    ascii_count = len(text) if text.isascii() else sum(c.isascii() for c in text)
    return len(text) - ascii_count + (ascii_count + 3) // 4


def compact_json(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
