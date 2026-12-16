"""External source adapters and normalized news records."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

SHANGHAI = ZoneInfo("Asia/Shanghai")
PAPER_PATH = re.compile(r"/(?:abs|pdf|papers)/(\d{4}\.\d{4,5})(?:v(\d{1,9}))?(?:\.pdf)?/?")
FEED_ITEM_LIMIT = 36
CATEGORIES = {"models": "模型发布", "papers": "研究论文", "engineering": "Agent 与工程"}
TOPICS = {
    "Agent": ("agent", "agents", "agentic", "智能体", "工具调用", "workflow", "mcp"),
    "RAG": ("rag", "retrieval", "检索", "embedding", "rerank", "向量"),
    "推理": ("inference", "reasoning", "推理", "latency", "vllm", "sglang"),
    "多模态": ("multimodal", "vision", "audio", "video", "多模态", "视觉", "视频"),
    "评测": ("eval", "evals", "benchmark", "evaluation", "评测", "基准"),
    "开源模型": ("open-weight", "open-source", "开源模型", "weights", "qwen", "deepseek", "llama"),
}


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    url: str
    category: str
    parser: str = "feed"


ARXIV_SOURCE = Source("arxiv", "arXiv cs.AI", "https://rss.arxiv.org/rss/cs.AI", "papers")
SOURCES = (
    Source("openai", "OpenAI News", "https://openai.com/news/rss.xml", "models"),
    Source("deepmind", "Google DeepMind", "https://deepmind.google/blog/rss.xml", "models"),
    Source("hf-blog", "Hugging Face Blog", "https://huggingface.co/blog/feed.xml", "engineering"),
    Source("hf-papers", "Hugging Face Papers", "https://huggingface.co/api/daily_papers", "papers", "papers"),
    ARXIV_SOURCE,
    Source("langgraph", "LangGraph Releases", "https://github.com/langchain-ai/langgraph/releases.atom", "engineering"),
)


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str):
        self.parts.append(data)


def clean(value: str, limit: int) -> str:
    parser = TextParser()
    parser.feed(value[:50000])
    return " ".join(" ".join(parser.parts).split())[:limit]


def normalize_url(raw: str) -> str:
    try:
        url = urlsplit(raw.strip())
        host = url.hostname
        if url.scheme not in ("https", "http") or not host or url.username or url.password:
            return ""
    except ValueError:
        return ""
    if host in ("arxiv.org", "www.arxiv.org", "huggingface.co"):
        match = PAPER_PATH.fullmatch(url.path)
        if match:
            return f"https://arxiv.org/abs/{match[1]}"
    return urlunsplit((url.scheme, url.netloc.lower(), url.path.rstrip("/") or "/", url.query, ""))


def parse_date(value: str) -> str | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(timespec="seconds")


def topics_in(text: str) -> list[str]:
    lowered = text.lower()
    words = set(re.findall(r"[a-z0-9-]+", lowered))
    return [
        name for name, aliases in TOPICS.items()
        if name.lower() in words or any(
            alias in words if alias.isascii() else alias in lowered for alias in aliases
        )
    ]


def make_article(source: Source, title: str, summary: str, url: str, published: str, *,
                 updated: str = "", version_link: str = "") -> dict | None:
    title = clean(title, 350)
    canonical_url = normalize_url(url)
    if not title or not canonical_url:
        return None
    revision = 0
    if canonical_url.startswith("https://arxiv.org/abs/"):
        for link in (url, version_link):
            if normalize_url(link) == canonical_url:
                match = PAPER_PATH.fullmatch(urlsplit(link.strip()).path)
                if match and match[2]:
                    revision = max(revision, int(match[2]))
    summary = clean(summary, 1800)
    category = source.category
    if source.key in {"openai", "deepmind"} and not re.search(
        r"\b(?:introducing|releasing|release[sd]?|launch(?:ing|ed)?|unveils|new|update[sd]?)\b",
        title, re.I,
    ):
        category = "engineering"
    return {
        "id": sha256(canonical_url.encode()).hexdigest()[:24],
        "title_key": re.sub(r"[\W_]+", "", title.lower()),
        "title": title,
        "summary": summary,
        "url": canonical_url,
        "published_at": parse_date(published),
        "updated_at": parse_date(updated),
        "revision": revision,
        "source": source.name,
        "category": category,
        "topics": topics_in(f"{title} {summary[:900]}"),
    }


def _arxiv_replacement(item: ET.Element) -> bool:
    return item.findtext("announce_type", "").strip() in {"replace", "replace-cross"}


def parse_feed(content: bytes, source: Source) -> list[dict]:
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", content, flags=re.I):
        raise ValueError("Feed must not contain a DTD")
    root = ET.fromstring(content)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag not in ("rss", "feed", "RDF"):
        raise ValueError("Unexpected feed root")
    items = root.findall(".//item") or root.findall(".//entry")
    selected = items[:FEED_ITEM_LIMIT]
    is_arxiv = source.key == ARXIV_SOURCE.key
    if is_arxiv:
        # arXiv lists replacements alongside new announcements in the same feed.
        selected.extend(item for item in items[FEED_ITEM_LIMIT:] if _arxiv_replacement(item))
    articles = []
    for item in selected:
        links = [link.get("href") or link.text or "" for link in item.findall("link")
                 if link.get("rel", "alternate") == "alternate"]
        summary = next((item.findtext(field) for field in ("description", "summary", "content")
                        if item.findtext(field)), "")
        published = next((item.findtext(field) for field in ("pubDate", "published", "updated", "date")
                          if item.findtext(field)), "")
        updated = item.findtext("updated", "")
        version_link = item.findtext("guid", "").strip()
        if is_arxiv:
            if version_link.lower().startswith("oai:arxiv.org:"):
                version_link = "https://arxiv.org/abs/" + version_link.split(":", 2)[2]
            summary = re.sub(r"^\s*arxiv:\S+\s+Announce Type:\s*[-\w]+\s+Abstract:\s*",
                             "", summary, count=1, flags=re.IGNORECASE)
            if _arxiv_replacement(item):
                # The RSS pubDate here dates the replacement announcement, not the first publication.
                updated, published = updated or published, ""
        article = make_article(source, item.findtext("title", ""), summary, next(iter(links), ""), published,
                               updated=updated, version_link=version_link)
        if article:
            articles.append(article)
    return articles


def parse_papers(content: bytes, source: Source) -> list[dict]:
    entries = json.loads(content)
    if not isinstance(entries, list):
        raise ValueError("Unexpected papers response")
    articles = []
    for entry in entries[:FEED_ITEM_LIMIT]:
        paper = entry.get("paper", {})
        paper_id = paper.get("id", "")
        if not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", paper_id):
            continue
        article = make_article(
            source, entry.get("title") or paper.get("title", ""),
            entry.get("summary") or paper.get("summary", ""),
            f"https://arxiv.org/abs/{paper_id}", paper.get("publishedAt") or entry.get("publishedAt", ""),
        )
        if article:
            articles.append(article)
    return articles


RETRY_CODES = {429, 502, 503, 504}


async def fetch_source(client: httpx.AsyncClient, source: Source, validators=None) -> tuple[dict, list[dict]]:
    status = asdict(source)
    validators = validators or {}
    headers = {name: validators[key] for name, key in (("If-None-Match", "etag"), ("If-Modified-Since", "last_modified"))
               if validators.get(key)}
    for attempt in range(2):
        try:
            async with asyncio.timeout(9):
                async with client.stream("GET", source.url, headers=headers) as response:
                    current = {"etag": response.headers.get("etag"), "last_modified": response.headers.get("last-modified")}
                    if response.status_code == 304 and headers:
                        known = validators | {key: value for key, value in current.items() if value}
                        return dict(status, state="ok", count=0, detail="内容未变化", not_modified=True, **known), []
                    response.raise_for_status()
                    payload = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        payload.extend(chunk)
                        if len(payload) > 4_000_000:
                            raise ValueError("Feed exceeds byte limit")
            parser = parse_papers if source.parser == "papers" else parse_feed
            items = await asyncio.to_thread(parser, bytes(payload), source)
            return dict(status, state="ok", count=len(items), detail="", **current), items
        except httpx.HTTPStatusError as error:
            retry = error.response.status_code in RETRY_CODES
            detail = f"HTTP {error.response.status_code}"
        except (httpx.TransportError, TimeoutError):
            retry = True
            detail = "连接失败或超时"
        except (ValueError, ET.ParseError, TypeError, AttributeError):
            retry = False
            detail = "来源格式异常"
        if not retry or attempt == 1:
            return dict(status, state="error", count=0, detail=detail), []
        await asyncio.sleep(0.35)
    raise AssertionError("Unreachable")
