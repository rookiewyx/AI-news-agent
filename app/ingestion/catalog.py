"""External source adapters and normalized news records."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
import json
import re
from urllib.parse import quote, urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from app.ingestion import model_releases

SHANGHAI = ZoneInfo("Asia/Shanghai")
PAPER_PATH = re.compile(r"/(?:abs|pdf|papers)/(\d{4}\.\d{4,5})(?:v(\d{1,9}))?(?:\.pdf)?/?")
FEED_ITEM_LIMIT = 36
MODEL_HISTORY_LIMIT = 200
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
ARXIV_FEEDS = {
    "cs.AI": ARXIV_SOURCE,
    **{code: Source(f"arxiv-{code}", f"arXiv {code}", f"https://rss.arxiv.org/rss/{code}", "papers")
       for code in ("cs.CL", "cs.LG", "cs.IR", "cs.MA", "cs.SE", "cs.CV")},
}
DEFAULT_SUBSCRIPTIONS = ("cs.AI",)
MODEL_SOURCES = (
    Source("openai", "OpenAI News", "https://openai.com/news/rss.xml", "models"),
    Source("deepmind", "Google DeepMind", "https://deepmind.google/blog/rss.xml", "models"),
    Source("deepseek", "DeepSeek 更新日志", "https://api-docs.deepseek.com/zh-cn/updates/", "models", "deepseek"),
    Source("anthropic", "Anthropic Claude 更新日志", model_releases.CLAUDE_URL + ".md", "models", "claude"),
    *(Source(key, f"{label} · Hugging Face",
             f"https://huggingface.co/api/models?author={owner}&sort=createdAt&direction=-1&limit={model_releases.REGISTRY_LIMIT}",
             "models", "registry") for key, (owner, label) in model_releases.REGISTRIES.items()),
)
SOURCES = (
    *MODEL_SOURCES,
    Source("hf-blog", "Hugging Face Blog", "https://huggingface.co/blog/feed.xml", "engineering"),
    Source("hf-papers", "Hugging Face Papers", "https://huggingface.co/api/daily_papers", "papers", "papers"),
    ARXIV_SOURCE,
    Source("langgraph", "LangGraph Releases", "https://github.com/langchain-ai/langgraph/releases.atom", "engineering"),
)


def subscribed_sources(categories) -> tuple[Source, ...]:
    """Resolve only known feeds. Keep the old cs.AI key, validators and retry state."""
    feeds = tuple(feed for code, feed in ARXIV_FEEDS.items() if code in categories)
    return tuple(source for source in SOURCES if source != ARXIV_SOURCE) + (feeds or (ARXIV_SOURCE,))


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str):
        self.parts.append(data)


def clean(value: str, limit: int) -> str:
    parser = TextParser()
    try:
        parser.feed(value[:50000])
    except AssertionError as error:
        raise ValueError("Malformed feed markup") from error
    return " ".join(" ".join(parser.parts).split())[:limit]


def plain(value: str, limit: int) -> str:
    """Preserve mathematical comparisons in plain-text academic fields."""
    return " ".join(value[:50000].split())[:limit]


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
    try:
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, ValueError):
        return None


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
                 updated: str = "", version_link: str = "", plain_text: bool = False, anchor: str = "") -> dict | None:
    normalize = plain if plain_text else clean
    title = normalize(title, 350)
    canonical_url = normalize_url(url)
    if not title or not canonical_url:
        return None
    # A dated section of a vendor log is an article. Other feeds still strip fragments.
    if anchor:
        if source.parser not in ("deepseek", "claude") or not re.fullmatch(r"[\w-]{1,100}", anchor):
            raise ValueError("Invalid release section")
        canonical_url += ("/" if url.endswith("/") else "") + "#" + quote(anchor)
    revision = 0
    if canonical_url.startswith("https://arxiv.org/abs/"):
        for link in (url, version_link):
            if normalize_url(link) == canonical_url:
                match = PAPER_PATH.fullmatch(urlsplit(link.strip()).path)
                if match and match[2]:
                    revision = max(revision, int(match[2]))
    summary = normalize(summary, 1800)
    category = source.category
    if source.key in {"openai", "deepmind"} and not model_releases.announcement(title):
        category = "engineering"
    return {
        "id": sha256(canonical_url.encode()).hexdigest()[:24],
        "title_key": re.sub(r"[\W_]+", "", title.lower()) + ("#" + published if anchor else ""),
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
    is_arxiv = source in ARXIV_FEEDS.values()
    # A 304 can cover a whole day. Never discard new announcements in the tail.
    mixed = source.key in {"openai", "deepmind"}
    selected = items if is_arxiv else items[:MODEL_HISTORY_LIMIT if mixed else FEED_ITEM_LIMIT]
    articles = []
    for position, item in enumerate(selected):
        if mixed and position >= FEED_ITEM_LIMIT and not model_releases.announcement(clean(item.findtext("title", ""), 350)):
            continue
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
                               updated=updated, version_link=version_link, plain_text=is_arxiv)
        if article and is_arxiv:
            if not article["url"].startswith("https://arxiv.org/abs/"):
                continue
            subjects = [el.get("term") or el.text or "" for el in item.findall("category")]
            categories = [s for s in subjects if re.fullmatch(r"[A-Za-z-]+(?:\.[A-Z]{2})?", s)]
            creators = [name.strip() for creator in item.findall("creator")
                        for name in (creator.text or "").split(",") if name.strip()]
            article["paper"] = {"categories": list(dict.fromkeys([source.name.split()[-1], *categories])),
                                "authors": creators, "doi": item.findtext("doi", "")}
        if article:
            articles.append(article)
    return articles


def parse_papers(content: bytes, source: Source) -> list[dict]:
    def text(value):
        if isinstance(value, str) and not re.search(r"[\x00\ud800-\udfff]", value):
            return value
        return ""

    entries = json.loads(content)
    if not isinstance(entries, list):
        raise ValueError("Unexpected papers response")
    articles = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("paper"), dict):
            continue
        paper = entry["paper"]
        paper_id = paper.get("id", "")
        if not isinstance(paper_id, str) or not re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}(?:v[1-9][0-9]{0,8})?", paper_id):
            continue
        article = make_article(
            source, text(entry.get("title")) or text(paper.get("title")),
            text(entry.get("summary")) or text(paper.get("summary")),
            f"https://arxiv.org/abs/{paper_id}", text(paper.get("publishedAt")) or text(entry.get("publishedAt")),
            plain_text=True,
        )
        if article:
            authors = paper["authors"] if isinstance(paper.get("authors"), list) else []
            code = text(paper.get("githubRepo")) or text(entry.get("githubRepo"))
            article["paper"] = {
                "authors": [text(a.get("name")) for a in authors[:100] if isinstance(a, dict)],
                "code_url": code if re.fullmatch(r"https://github\.com/[\w-]+/[\w.-]+/?", code, re.ASCII) else "",
                "source_url": f"https://huggingface.co/papers/{paper_id}",
            }
            articles.append(article)
    return articles


def parse_releases(content: bytes, source: Source) -> list[dict]:
    if source.parser == "deepseek":
        entries = model_releases.deepseek(content, source.url)
    elif source.parser == "claude":
        entries = model_releases.claude(content)
    elif source.parser == "registry":
        entries = model_releases.registry(content, source.key)
    else:
        raise ValueError("Unknown release source")
    articles = []
    for item in sorted(entries, key=lambda row: row.published, reverse=True)[:FEED_ITEM_LIMIT]:
        article = make_article(source, item.title, item.summary, item.url, item.published,
                               plain_text=True, anchor=item.anchor)
        if article and article["published_at"]:
            articles.append(article)
    # All these sources are populated archives. A consent page or a schema change
    # must not advance the source's last-success time or cache a bogus ETag.
    if not articles:
        raise ValueError("Missing release entries")
    return articles


RETRY_CODES = {429, 502, 503, 504}


async def fetch_source(client: httpx.AsyncClient, source: Source, validators=None, *, gate=None) -> tuple[dict, list[dict]]:
    status = asdict(source)
    validators = validators or {}
    headers = {name: validators[key] for name, key in (("If-None-Match", "etag"), ("If-Modified-Since", "last_modified"))
               if validators.get(key)}
    for attempt in range(2):
        try:
            async with gate or nullcontext(), asyncio.timeout(9):
                options = {} if source.parser in ("feed", "papers") else {"follow_redirects": False}
                async with client.stream("GET", source.url, headers=headers, **options) as response:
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
            parser = {"feed": parse_feed, "papers": parse_papers}.get(source.parser, parse_releases)
            items = await asyncio.to_thread(parser, bytes(payload), source)
            return dict(status, state="ok", count=len(items), detail="", **current), items
        except httpx.HTTPStatusError as error:
            retry = error.response.status_code in RETRY_CODES
            detail = f"HTTP {error.response.status_code}"
        except (httpx.RequestError, TimeoutError):
            retry = True
            detail = "连接失败或超时"
        except (ValueError, ET.ParseError, TypeError, AttributeError):
            retry = False
            detail = "来源格式异常"
        if not retry or attempt == 1:
            return dict(status, state="error", count=0, detail=detail), []
        await asyncio.sleep(0.35)
    raise AssertionError("Unreachable")
