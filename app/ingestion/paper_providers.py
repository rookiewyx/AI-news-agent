"""One bounded page of public paper metadata. No links in a response are fetched."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
import re
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx

from app.ingestion.catalog import ARXIV_FEEDS, Source, make_article, plain
from app.security.privacy import contains_sensitive


PROVIDERS = {
    "arxiv": Source("search-arxiv", "arXiv API", "https://export.arxiv.org/api/query", "papers"),
    "openalex": Source("search-openalex", "OpenAlex", "https://api.openalex.org/works", "papers"),
    "openreview": Source("search-openreview", "OpenReview", "https://api2.openreview.net/notes/search", "papers"),
}
MAX_BYTES = 4_000_000
_ARXIV = re.compile(r"(?:https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/|arxiv:|10\.48550/arxiv\.)?"
                    r"([0-9]{4}\.[0-9]{4,5})(?:v[1-9][0-9]{0,8})?(?:\.pdf)?/?", re.I)
_REPOSITORY = re.compile(r"https://(?:github\.com|gitlab\.com)/[\w-]+/[\w.-]+/?", re.ASCII)
_OPENALEX_FIELDS = ("id,title,display_name,doi,ids,publication_date,publication_year,authorships,"
                    "primary_location,locations,cited_by_count,abstract_inverted_index,is_retracted,referenced_works")


@asynccontextmanager
async def protect_query_logs():
    """HTTPX logs outbound GET URLs at INFO. Keep basic status, omit paper queries and ID lists."""
    endpoints = {s.url for s in PROVIDERS.values()}
    logger = logging.getLogger("httpx")

    def redact(record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                value.copy_with(query=None)
                if isinstance(value, httpx.URL) and value.query and str(value.copy_with(query=None)) in endpoints
                else value for value in record.args)
        return True

    logger.addFilter(redact)
    try:
        yield
    finally:
        logger.removeFilter(redact)


def _text(value):
    # JSON permits escaped, unpaired surrogates that SQLite cannot encode.
    if not isinstance(value, str) or "\x00" in value or re.search(r"[\ud800-\udfff]", value):
        return ""
    return value.strip()


def _object(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else []


def _doi(value):
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", _text(value).lower())
    value = unquote(value)
    return value if re.fullmatch(r"10\.[0-9]{4,9}/[^\s?#]{1,480}", value) else ""


def _arxiv_id(*values):
    for value in values:
        if match := _ARXIV.fullmatch(_text(value)):
            return match[1]
    return ""


def _article(provider, title, summary, published, source_url, *, authors, updated="", **paper):
    arxiv_id = paper.get("arxiv_id")
    url = f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else source_url
    row = make_article(PROVIDERS[provider], _text(title), _text(summary), url, _text(published),
                       updated=_text(updated), version_link=source_url, plain_text=True)
    if not row:
        return None
    paper["authors"] = [plain(name, 180) for name in authors[:100] if _text(name)]
    if type(paper.get("year")) is not int or not 1000 <= paper["year"] <= 9999:
        paper["year"] = int(row["published_at"][:4]) if row["published_at"] else None
    paper["source_url"] = source_url
    row["paper"] = {k: v for k, v in paper.items() if v is not None and v != "" and v != []}
    return row


def _arxiv_entry(entry):
    link = _text(entry.findtext("id"))
    if "/api/errors" in link:
        raise ValueError("arXiv query error")
    arxiv_id = _arxiv_id(link)
    if not arxiv_id or not link.startswith(("https://arxiv.org/abs/", "http://arxiv.org/abs/")):
        return None
    published, updated = entry.findtext("published"), entry.findtext("updated")
    return _article(
        "arxiv", entry.findtext("title"), entry.findtext("summary"), published, link.replace("http:", "https:", 1),
        arxiv_id=arxiv_id, updated=updated if updated != published else "", doi=_doi(entry.findtext("doi")),
        authors=[node.findtext("name") for node in entry.findall("author")],
        categories=[node.get("term") for node in entry.findall("category") if node.get("term")],
    )


def _abstract(index):
    # Position values come from an untrusted inverted index. Never allocate up to max(position).
    tokens = {}
    for token, positions in _object(index).items():
        for pos in _items(positions):
            if type(pos) is int and 0 <= pos < 1800:
                tokens[pos] = token[:1800]
    return " ".join(tokens[p] for p in sorted(tokens))


def _openalex_id(value):
    match = re.fullmatch(r"(?:https://openalex\.org/)?(W[0-9]{1,24})", _text(value), re.I | re.ASCII)
    return match[1].upper() if match else ""


def _openalex_work(work):
    uid = _openalex_id(work.get("id"))
    if not uid or work.get("is_retracted") is True:
        return None
    ids = _object(work.get("ids"))
    doi = _doi(work.get("doi")) or _doi(ids.get("doi"))
    primary = _object(work.get("primary_location"))
    locations = [primary, *_items(work.get("locations"))[:100]]
    arxiv_id = _arxiv_id(ids.get("arxiv"), doi, *(_object(loc).get("landing_page_url") for loc in locations))
    authors = [_object(_object(item).get("author")).get("display_name") for item in _items(work.get("authorships"))]
    venue = _text(_object(primary.get("source")).get("display_name"))
    citations = work.get("cited_by_count")
    row = _article(
        "openalex", work.get("title") or work.get("display_name"), _abstract(work.get("abstract_inverted_index")),
        work.get("publication_date"), f"https://openalex.org/{uid}", authors=authors, venue=plain(venue, 180),
        openalex_id=uid, arxiv_id=arxiv_id, doi=doi, year=work.get("publication_year"),
        citation_count=citations if type(citations) is int and 0 <= citations < 2**63 else None,
    )
    # Distinguish an explicitly empty bibliography from unavailable metadata.
    if row and isinstance(work.get("referenced_works"), list):
        references = {}
        for value in work["referenced_works"]:
            if (ref := _openalex_id(value)) and ref != uid:
                references[ref] = None
                if len(references) == 100:
                    break
        if references or not work["referenced_works"]:
            row["paper"]["referenced_works"] = list(references)
    return row


def _date_ms(value):
    if type(value) is int and value > 0:
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, ValueError, OSError):
            pass
    return ""


def _openreview_note(note):
    # Ignore replies, deleted notes and entries marked for non-public readers.
    uid = _text(note.get("id"))
    if (not re.fullmatch(r"[\w-]{1,128}", uid, re.ASCII) or note.get("forum", uid) != uid
            or note.get("replyto") or note.get("ddate") or "everyone" not in _items(note.get("readers", ["everyone"]))):
        return None
    content = _object(note.get("content"))

    def field(name):
        raw = content.get(name)
        if not isinstance(raw, dict):
            return raw
        if "readers" in raw and "everyone" not in _items(raw["readers"]):
            return None
        return raw.get("value")

    doi = _doi(field("doi"))
    arxiv_id = _arxiv_id(field("arxiv_id"), field("arxiv"), doi)
    code = _text(field("code")) or _text(field("code_url"))
    # odate is the first public appearance. pdate records acceptance, not first publication.
    decision = _text(field("decision")).casefold()
    status = {"reject": "rejected", "rejected": "rejected", "withdrawn": "withdrawn",
              "desk reject": "desk_rejected", "desk rejected": "desk_rejected",
              "accept": "accepted", "accepted": "accepted"}.get(decision)
    if not status and _date_ms(note.get("pdate")):
        status = "accepted"
    return _article(
        "openreview", field("title"), field("abstract"), _date_ms(note.get("odate")),
        f"https://openreview.net/forum?id={uid}", authors=_items(field("authors")), doi=doi,
        venue=plain(_text(field("venue")) or _text(field("venueid")), 180),
        review_status=status, openreview_id=uid, arxiv_id=arxiv_id,
        code_url=code if _REPOSITORY.fullmatch(code) else "",
    )


def _parse(provider, body, limit, page, arxiv_ids):
    if provider == "arxiv":
        text = body.decode("utf-8")
        if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
            raise ValueError("Invalid XML")
        root = ET.fromstring(text)
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        if root.tag != "feed":
            raise ValueError("Expected Atom")
        raw, convert = root.findall("entry"), _arxiv_entry
        total = root.findtext("totalResults")
        total = int(total) if total else None
    else:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("error") or data.get("searchUnavailable"):
            raise ValueError("Invalid search response")
        if provider == "openalex":
            raw, convert = data.get("results"), _openalex_work
            total = _object(data.get("meta")).get("count")
        else:
            raw, convert = data.get("notes"), _openreview_note
            total = data.get("count")
        if not isinstance(raw, list):
            raise ValueError("Expected records")
        raw = [_object(item) for item in raw]
    rows = []
    for item in raw[:limit]:
        row = convert(item)
        # ID backfill must not silently import unrelated search results.
        if row and (not arxiv_ids or row["paper"]["arxiv_id"] in arxiv_ids):
            rows.append(row)
    more = page * limit < total if type(total) is int else len(raw) >= limit
    return rows, bool(raw and more and page < 100 and not arxiv_ids)


def _params(provider, query, limit, page, categories, arxiv_ids):
    if (type(limit) is not int or not 1 <= limit <= 100 or type(page) is not int or not 1 <= page <= 100
            or not isinstance(query, str) or query.strip() != _text(query)
            or len(query) > 300 or contains_sensitive(query)):
        raise ValueError("Invalid page or query")
    query = query.strip()
    offset = (page - 1) * limit
    if arxiv_ids is not None:
        if (provider != "arxiv" or not 1 <= len(arxiv_ids) <= limit or page != 1
                or not all(re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}", item) for item in arxiv_ids)):
            raise ValueError("Invalid ID batch")
        return {"id_list": ",".join(arxiv_ids), "max_results": limit, "start": 0}
    if provider == "arxiv":
        if not all(code in ARXIV_FEEDS for code in categories):
            raise ValueError("Unknown arXiv category")
        terms = query.replace('"', " ").replace("\\", " ").split()
        pieces = [f'all:"{word}"' for word in terms]
        if categories:
            pieces.append("(" + " OR ".join("cat:" + code for code in categories) + ")")
        if not pieces:
            raise ValueError("Empty query")
        return {"search_query": " AND ".join(pieces), "start": offset, "max_results": limit,
                "sortBy": "relevance" if terms else "submittedDate", "sortOrder": "descending"}
    if not query:
        raise ValueError("Empty query")
    if provider == "openalex":
        return {"search": query, "page": page, "per_page": limit, "select": _OPENALEX_FIELDS}
    # OpenReview web's "Papers Only" selector uses source=forum. Do not query replies.
    return {"term": query, "type": "terms", "content": "all", "group": "all", "source": "forum",
            "offset": offset, "limit": limit}


async def search_provider(client: httpx.AsyncClient, provider: str, query: str, *, limit: int, page: int,
                          categories: list[str], arxiv_ids: list[str] | None = None) -> tuple[dict, list[dict]]:
    """Use public endpoints only. The workspace schedules and rate-limits calls."""
    if not isinstance(provider, str) or provider not in PROVIDERS:
        return {"key": "search-unknown", "name": "未知来源", "state": "error", "count": 0,
                "has_more": False, "detail": "不支持此论文来源"}, []
    source = PROVIDERS[provider]
    status = {"key": source.key, "name": source.name, "state": "error", "count": 0, "has_more": False}
    try:
        params = _params(provider, query, limit, page, categories, arxiv_ids)
    except (TypeError, ValueError):
        return dict(status, detail="请检查检索词、分页与学科，避免输入敏感信息"), []
    headers = {"Accept": "application/atom+xml" if provider == "arxiv" else "application/json"}
    if provider == "openalex" and (key := os.getenv("OPENALEX_API_KEY", "").strip()):
        if not key.isascii() or not key.isprintable():
            return dict(status, detail="请检查 OpenAlex 密钥格式"), []
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with asyncio.timeout(15):
            async with client.stream("GET", source.url, params=params, headers=headers,
                                     follow_redirects=False, timeout=12, auth=None) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if response.num_bytes_downloaded > MAX_BYTES or len(body) + len(chunk) > MAX_BYTES:
                        return dict(status, detail="来源响应过大，请减少单页条数"), []
                    body.extend(chunk)
        rows, more = await asyncio.to_thread(_parse, provider, body, limit, page, arxiv_ids)
        return dict(status, state="ok", count=len(rows), has_more=more, detail=""), rows
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        detail = f"HTTP {code}"
        if code == 429:
            detail += " 请求受限，请稍后重试"
        elif provider == "openalex" and code in (401, 403):
            detail += " 请检查 OpenAlex 密钥或配额"
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
        detail = "连接失败或超时"
    except (ValueError, TypeError, ET.ParseError, OverflowError, RecursionError):
        detail = "来源格式异常"
    return dict(status, detail=detail), []
