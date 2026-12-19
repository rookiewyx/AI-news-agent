"""Parse public model announcements without treating API features as model launches."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
import json
import re


# Registry timestamps describe repository creation, not a commercial release date.
REGISTRIES = {
    "hf-qwen": ("Qwen", "通义千问 Qwen"),
    "hf-kimi": ("moonshotai", "月之暗面 Kimi"),
    "hf-glm": ("zai-org", "智谱 GLM"),
    "hf-minimax": ("MiniMaxAI", "稀宇科技 MiniMax"),
}
REGISTRY_LIMIT = 30
CLAUDE_URL = "https://platform.claude.com/docs/en/release-notes/overview"


@dataclass(frozen=True)
class Release:
    title: str
    summary: str
    published: str
    url: str
    anchor: str = ""


def announcement(title: str) -> bool:
    """Classify mixed vendor RSS by the title, never by a passing mention in the body."""
    text = re.sub(r"[‑‐–—]", "-", title.casefold()).strip()
    if re.search(r"\b(?:system card|pricing|deprecation|retirement|safety report)\b|调价|下线|降价|定价", text):
        return False
    family = r"(?:gpt|openai o\d|gemini|gemma|imagen|veo|sora|genie|deepseek|claude|qwen|kimi|glm|minimax)"
    model = re.search(rf"(?<![a-z0-9]){family}(?=[\s:-]|\d|$)|\bmodels?\b|模型", text)
    if not model:
        return False
    if re.search(r"^(?:introducing|announcing|meet|launching|releasing|unveiling|new)\b"
                 r"|\b(?:now available|released|launched|rolls out|unveils|releases|launches|updated)\b"
                 r"|发布|推出|上线|升级|更新|开源", text):
        return True
    # Version-led model cards often omit a launch verb.
    name = re.split(r"[:：]", text, maxsplit=1)[0]
    return bool(re.fullmatch(rf"{family}(?:[ -][a-z]+)?[ -]?\d+(?:\.\d+)*(?:-[a-z0-9.]+)*"
                             r"(?: (?:pro|mini|flash|nano|preview|live|max|turbo))?", name))


class _DeepSeekLog(HTMLParser):
    """Read h2 dates and h3 entries. Keep the first paragraph or list item per entry."""

    def __init__(self):
        super().__init__()
        self.day = self.anchor = self.title = self.tag = ""
        self.text = []
        self.entries = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3", "p", "li"):
            if tag == "h2":
                self.day = ""
                self.anchor = dict(attrs).get("id") or ""
            if tag in ("h2", "h3"):
                self.title = ""
            self.tag, self.text = tag, []

    def handle_data(self, data):
        if self.tag:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "article":
            self.day = self.title = ""
        if tag != self.tag:
            return
        value = " ".join("".join(self.text).replace("\u200b", "").split())
        self.tag = ""
        if tag == "h2":
            match = re.fullmatch(r"(?:时间\s*[:：]\s*)?(\d{4}-\d{2}-\d{2})", value)
            if match:
                self.day = date.fromisoformat(match[1]).isoformat()
        elif tag == "h3":
            self.title = value
        elif self.day and self.title and value:
            self.entries.append((self.day, self.anchor, self.title, value))
            self.title = ""


def deepseek(content: bytes, url: str) -> list[Release]:
    log = _DeepSeekLog()
    log.feed(content.decode("utf-8-sig"))
    log.close()
    days = {}
    for day, anchor, title, paragraph in log.entries:
        # Older headings are API aliases such as deepseek-chat. The version is
        # in the first sentence. Do not scan arbitrary API notes for model names.
        if not re.match(r"deepseek[- ]", title, re.I) or re.search(r"降价|调价|停服|下线|定价|API 接口", title):
            continue
        if re.fullmatch(r"deepseek-(?:chat|coder|reasoner)", title, re.I):
            version = re.search(r"DeepSeek[- ](?:Coder-)?[VR]\d+(?:\.\d+)*(?:-[\w.]+)*", paragraph, re.I | re.ASCII)
            if not version:
                continue
            title = version[0] + " 更新"
        elif not re.match(r"deepseek[- ](?:[rv]\d|coder[- ]v\d)", title, re.I) and not announcement(title):
            continue
        # The date anchor remains stable when the site renumbers repeated h3 aliases.
        days.setdefault((day, anchor), []).append((title, paragraph))
    return [Release("、".join(t for t, _ in entries), " ".join(p[:550] for _, p in entries),
                    day, url, anchor or "时间-" + day)
            for (day, anchor), entries in days.items()]


def claude(content: bytes) -> list[Release]:
    days = {}
    day = None
    for line in content.decode("utf-8-sig").splitlines():
        if line.startswith("### "):
            day = None
            match = re.fullmatch(r"### ([A-Za-z]+) (\d{1,2}), (\d{4})", line.strip())
            if match:
                day = datetime.strptime(line.strip()[4:], "%B %d, %Y").date()
            continue
        if not day or not line.startswith(("* ", "- ")):
            continue
        text = re.sub(r"\[([^\]]{1,250})\]\([^)]+\)", r"\1", line[2:3000])
        text = text.replace("**", "").replace("’", "'").replace("\x60", "")
        start = re.match(r"(?:(?:we(?:'ve| have)? |anthropic )?(?:launched|released|introduced|announced) )?"
                         r"(Claude [A-Za-z]+ \d+(?:\.\d+)*)\b", text, re.I)
        if not start or (start.start(1) == 0 and not text[start.end():].startswith(" is now available on the Claude API")):
            continue
        # A later sentence can compare the launch to an older model.
        names = re.findall(r"Claude [A-Za-z]+ \d+(?:\.\d+)*", text.split(",", 1)[0].split(". ", 1)[0], re.I)
        for name in names:
            days.setdefault(day, {})[name] = text[:550]
    return [Release("、".join(entries) + " 发布", " ".join(dict.fromkeys(entries.values())),
                    day.isoformat(), CLAUDE_URL, day.strftime("%B-").lower() + f"{day.day}-{day.year}")
            for day, entries in days.items()]


def registry(content: bytes, key: str) -> list[Release]:
    owner, label = REGISTRIES[key]
    entries = json.loads(content)
    if not isinstance(entries, list):
        raise ValueError("Expected a model registry list")
    rows = []
    for entry in entries[:REGISTRY_LIMIT]:
        if not isinstance(entry, dict) or entry.get("private") is not False:
            continue
        model, stamp = entry.get("id"), entry.get("createdAt")
        if not isinstance(model, str) or not isinstance(stamp, str):
            continue
        author, _, name = model.partition("/")
        if author != owner or not re.fullmatch(r"[\w][\w.-]{0,95}", name, re.ASCII) or ".." in name:
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            continue
        rows.append(Release(name + " · 官方模型仓库",
                            f"{label} 在 Hugging Face 的模型仓库 {model}。日期为仓库创建时间，正式发布日期以厂商公告为准。",
                            stamp, "https://huggingface.co/" + model))
    return rows
