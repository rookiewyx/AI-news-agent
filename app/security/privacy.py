"""Local masking for model-bound text. Never persist detected values or their hashes."""
from __future__ import annotations

import json
import re
import unicodedata

MASK = "【已脱敏】"

# Retain source offsets for mixed full-width ASCII and zero-width format marks.
_ASCII = str.maketrans({ch: ch - 0xFEE0 for ch in range(0xFF01, 0xFF5F)})
_EMAIL = r"(?<![a-z0-9_.+%-])[a-z0-9_+%-][a-z0-9_.+%-]{0,63}@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,63}(?![a-z0-9-])"
_PHONE = r"(?<![0-9])(?:(?:\+|00)?86[ -]?)?1[3-9][0-9][ -]?[0-9]{4}[ -]?[0-9]{4}(?![0-9])"
_KEY = r"(?<![a-z0-9])sk-[a-z0-9_-]{12,}"
# Keep labels so the model can still understand which configuration field is discussed.
_LABEL = (
    r"(?<![a-z0-9])(?:api[ _-]?key|access[ _-]?token|auth[ _-]?token|token|password|passwd|pwd|secret|"
    r"口令|密码|密钥|令牌|访问令牌|API\s*密钥)"
)
_VALUE = r'''"[^"\r\n]+"|'[^'\r\n]+'|“[^”\r\n]+”|‘[^’\r\n]+’|[^\s,;，。；、"'“”‘’<>{}【】&]+'''
_SECRETS = re.compile(
    rf"(?P<label>(?:{_LABEL}['\"]?\s*[=:]\s*(?:Bearer\s+)?|(?<![a-z0-9])Bearer\s+))"
    rf"(?P<value>{_VALUE})|{_EMAIL}|{_PHONE}|{_KEY}", re.I | re.ASCII,
)
_SECRET_KEY = re.compile(rf"{_LABEL}$", re.I | re.ASCII)


def _spans(text: str):
    if not text:
        return
    view = text.translate(_ASCII) if not text.isascii() else text
    offsets = None
    if not view.isascii() and any(unicodedata.category(c) == "Cf" for c in view):
        offsets = [i for i, c in enumerate(view) if unicodedata.category(c) != "Cf"]
        view = "".join(view[i] for i in offsets)
    for match in _SECRETS.finditer(view):
        start, end = match.span("value") if match["label"] else match.span()
        if match["value"] and view[start] in ("'", '"', '“', '‘'):
            start, end = start + 1, end - 1
        if view[start:end] == MASK:
            continue
        yield (offsets[start], offsets[end - 1] + 1) if offsets is not None else (start, end)


def contains_sensitive(text: str) -> bool:
    return next(_spans(text), None) is not None


def redact_text(text: str) -> tuple[str, int]:
    parts, pos, count = [], 0, 0
    for start, end in _spans(text):
        parts.extend((text[pos:start], MASK))
        pos, count = end, count + 1
    if not count:
        return text, 0
    parts.append(text[pos:])
    return "".join(parts), count


class RedactedStream:
    """Release only complete plain-text spans. Quotes and JSON wait for full payload masking."""

    def __init__(self, send):
        self.send = send
        self.pending = ""
        self.sent = 0
        self.hold = False

    def feed(self, delta: str):
        if self.hold:
            return
        self.pending += delta
        if not self.sent:
            self.pending = self.pending.lstrip()
        # These delimiters cannot occur inside unquoted secrets, phone numbers or emails.
        # Quoted values can span delimiters. JSON also requires key-aware redaction.
        if len(self.pending) > 7000 or any(c in delta for c in "\"'“‘＂＇[{"):
            self.hold = True
            return
        boundary = max(self.pending.rfind(c) for c in "。；、，,;") + 1
        if not boundary:
            return
        clean, _ = redact_text(self.pending[:boundary])
        self.pending = self.pending[boundary:]
        piece = clean[:7000 - self.sent]
        if piece:
            self.send(piece)
            self.sent += len(piece)
        if self.sent >= 7000:
            self.hold = True


def redact_payload(payload: dict | str) -> tuple[dict | str, int]:
    """Mask complete values before history extraction. JSON syntax must stay intact."""
    data = payload
    if isinstance(payload, str):
        if not payload.lstrip().startswith(("{", "[")):
            return redact_text(payload)
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            return redact_text(payload)

    count = 0

    def visit(value):
        nonlocal count
        if isinstance(value, dict):
            clean = {}
            for key, item in value.items():
                if (_SECRET_KEY.search(key) and isinstance(item, (str, int))
                        and item not in ("", MASK)):
                    clean[key] = MASK
                    count += 1
                else:
                    clean[key] = visit(item)
            return clean
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, str):
            safe, hits = redact_text(value)
            count += hits
            return safe
        return value

    try:
        safe = visit(data)
    except RecursionError:
        return MASK, 1
    if not count:
        return payload, 0
    return (json.dumps(safe, ensure_ascii=False) if isinstance(payload, str) else safe), count
