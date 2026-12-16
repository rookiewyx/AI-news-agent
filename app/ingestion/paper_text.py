"""On-demand arXiv full text. The parser takes bytes via stdin and never opens the app DB."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote


MAX_BYTES = 16 * 1024 * 1024
MAX_PAGES = 150
MAX_CHARS = 600_000
MAX_CHUNKS = 2_000
CHUNK_SIZE = 1_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_documents (
    article_id TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, format TEXT NOT NULL, url TEXT NOT NULL,
    chunks INTEGER NOT NULL, characters INTEGER NOT NULL, sha256 TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_passages (
    id INTEGER PRIMARY KEY, article_id TEXT NOT NULL REFERENCES paper_documents(article_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, section TEXT NOT NULL, locator TEXT NOT NULL, text TEXT NOT NULL, url TEXT NOT NULL,
    UNIQUE(article_id, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS paper_search USING fts5(section, body);
CREATE TRIGGER IF NOT EXISTS paper_passage_deleted AFTER DELETE ON paper_passages BEGIN
    DELETE FROM paper_search WHERE rowid=old.id;
END;
"""


class PaperError(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _LimitExceeded(Exception):
    pass


def _plain(text):
    return " ".join(text.replace("\x00", "").split())


class _Passages:
    """Split long paragraphs at sentence or word boundaries, without changing quotes."""

    def __init__(self):
        self.parts = []
        self.size = 0

    def add(self, section, locator, text, fragment):
        text = _plain(text)
        self.size += len(text)
        if self.size > MAX_CHARS:
            raise _LimitExceeded
        start = 0
        while start < len(text):
            if len(self.parts) >= MAX_CHUNKS:
                raise _LimitExceeded
            end = start + CHUNK_SIZE
            if end < len(text):
                at = max(text.rfind(stop, start + CHUNK_SIZE // 2, end) for stop in ("。", ". ", "! ", "? "))
                if at < 0:
                    at = text.rfind(" ", start + CHUNK_SIZE // 2, end)
                if at >= 0:
                    end = at + 1
            self.parts.append((section, locator, text[start:end].strip(), fragment))
            start = end


class _ArticleHTML(HTMLParser):
    """Read LaTeXML paragraphs and headings, retaining the closest enclosing fragment."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
    IGNORE = {"nav", "script", "style", "footer", "aside", "svg", "noscript", "template", "annotation"}
    HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
    BLOCKS = HEADINGS | {"p", "figcaption", "caption", "pre", "tr", "li"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.section = "正文"
        self.paragraph = 0
        self.content = _Passages()
        self.capture = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        _, anchor, hidden, inside = self.stack[-1] if self.stack else ("", "", False, False)
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag in self.VOID:
            if tag == "br":
                self.handle_data(" ")
            return
        if len(self.stack) > 256:
            raise _LimitExceeded
        if tag == "math" and attrs.get("alttext"):
            self.handle_data(attrs["alttext"])
            hidden = True  # Avoid collecting both the formula and its MathML presentation.
        hidden = (hidden or tag in self.IGNORE or "hidden" in attrs
                  or attrs.get("aria-hidden") == "true" or "ltx_bibliography" in classes)
        anchor = (attrs.get("id") or anchor)[:200]
        inside = inside or tag in {"article", "section", "main"} or "ltx_para" in classes
        self.stack.append((tag, anchor, hidden, inside))
        if inside and not hidden and not self.capture and tag in self.BLOCKS:
            self.capture = len(self.stack)
            self.parts = []
        elif tag in {"th", "td", "p", "li"}:
            # Keep a table row as one passage with distinct column values, including nested paragraphs.
            self.handle_data(" ")

    def handle_data(self, data):
        if self.capture and not self.stack[-1][2]:
            self.parts.append(data)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] != tag:
                continue
            if self.capture and self.capture > i:
                block, anchor, _, _ = self.stack[self.capture - 1]
                self.capture = None
                text = _plain("".join(self.parts))
                if block in self.HEADINGS:
                    self.section = text[:240] or "正文"
                elif text:
                    self.paragraph += 1
                    self.content.add(self.section, f"第 {self.paragraph} 段", text, quote(anchor, safe=""))
            del self.stack[i:]
            break


def _parse(fmt, payload):
    if fmt == "html":
        parser = _ArticleHTML()
        parser.feed(payload.decode("utf-8-sig"))
        parser.close()
        return parser.content.parts
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(payload))
    if len(reader.pages) > MAX_PAGES:
        raise _LimitExceeded
    content = _Passages()
    for number, page in enumerate(reader.pages, 1):
        content.add("PDF 正文", f"第 {number} 页", page.extract_text(), f"page={number}")
    return content.parts


def _isolated_parse(fmt, payload):
    # -I keeps the worker independent of the project import path. Never forward the model API key.
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP") if k in os.environ}
    try:
        result = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), fmt],
                                input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=env, timeout=15, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise PaperError(503, "全文解析超时或解析进程不可用") from exc
    if result.returncode == 2:
        raise PaperError(413, "论文超出本地解析容量")
    return json.loads(result.stdout) if result.returncode == 0 else []


def invalidate(db, article_id):
    db.execute("DELETE FROM paper_documents WHERE article_id=?", (article_id,))


def paper_info(db, article_id):
    row = db.execute("SELECT * FROM paper_documents WHERE article_id=?", (article_id,)).fetchone()
    return dict(row) if row else None


_FIELDS = "p.article_id,p.ordinal,p.section,p.locator,p.text,p.url,d.revision,d.format"


def read_passages(db, article_id, *, offset=0, limit=20):
    return [dict(row) for row in db.execute(
        f"""SELECT {_FIELDS} FROM paper_passages p JOIN paper_documents d ON d.article_id=p.article_id
            WHERE p.article_id=? ORDER BY p.ordinal LIMIT ? OFFSET ?""", (article_id, limit, offset))]


def search_passages(db, lexical_query, *, scope, args, limit):
    """Return the highest-ranked matching paragraph per paper. Scope SQL is owned by Store.find."""
    if not lexical_query or limit <= 0:
        return []
    rows = db.execute(
        f"""SELECT {_FIELDS} FROM paper_search
            JOIN paper_passages p ON p.id=paper_search.rowid
            JOIN paper_documents d ON d.article_id=p.article_id
            JOIN articles a ON a.id=d.article_id AND a.revision=d.revision
            LEFT JOIN bookmarks b ON b.article_id=a.id
            WHERE paper_search MATCH ? AND ({scope})
            ORDER BY bm25(paper_search, 1, 3), a.id, p.ordinal""", (lexical_query, *args))
    best = {}
    for row in rows:
        best.setdefault(row["article_id"], dict(row))
        if len(best) == limit:
            break
    return list(best.values())


def _source(db, article_id):
    row = db.execute("SELECT url,revision,title,summary,updated_at,category FROM articles WHERE id=?",
                     (article_id,)).fetchone()
    if row is None:
        raise PaperError(404, "未找到论文")
    match = re.fullmatch(r"https://arxiv\.org/abs/([0-9]{4}\.[0-9]{4,5})", row["url"])
    if not match or row["category"] != "papers":
        raise PaperError(422, "仅支持已收录的 arXiv 论文")
    return dict(row), match[1]


def _prepare(store, article_id):
    with store.connection() as db:
        db.execute("BEGIN")
        return (*_source(db, article_id), paper_info(db, article_id))


def _save(store, article_id, original, fmt, url, payload, parts):
    from app.retrieval.retrieval import segmented

    # Complete the CPU work before taking SQLite's write lock.
    indexed = [(segmented(section), segmented(text)) for section, _, text, _ in parts]
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if _source(db, article_id)[0] != original:
            raise PaperError(409, "论文在解析期间已更新，请重新解析")
        invalidate(db, article_id)
        db.execute("""INSERT INTO paper_documents VALUES (?,?,?,?,?,?,?,?)""",
                   (article_id, original["revision"], fmt, url, len(parts), sum(len(p[2]) for p in parts),
                    sha256(payload).hexdigest(), datetime.now(timezone.utc).isoformat(timespec="seconds")))
        for ordinal, ((section, locator, text, fragment), tokens) in enumerate(zip(parts, indexed), 1):
            link = url + "#" + fragment if fragment else url
            row = db.execute("""INSERT INTO paper_passages(article_id,ordinal,section,locator,text,url)
                                VALUES (?,?,?,?,?,?)""", (article_id, ordinal, section, locator, text, link))
            db.execute("INSERT INTO paper_search(rowid,section,body) VALUES (?,?,?)", (row.lastrowid, *tokens))
        return paper_info(db, article_id)


async def _download(client, fmt, paper_id, revision):
    # A feed can only supply a numeric ID. A redirect may add a version for that ID on arxiv.org.
    base = f"https://arxiv.org/{fmt}/{paper_id}"
    url = base + (f"v{revision}" if revision else "")
    for _ in range(2):
        # arXiv HTML includes verbose MathML. Allow gzip and cap both wire and decoded sizes.
        encoding = "gzip, identity" if fmt == "html" else "identity"
        async with client.stream("GET", url, follow_redirects=False, timeout=15,
                                 headers={"Accept-Encoding": encoding}) as res:
            if res.is_redirect:
                target = str(res.url.join(res.headers.get("location", "")))
                if revision or not re.fullmatch(re.escape(base) + r"v[1-9][0-9]{0,8}", target):
                    return url, b""
                url = target
                continue
            if res.status_code == 429:
                raise PaperError(503, "arXiv 暂时限流，请稍后再试")
            res.raise_for_status()
            size = res.headers.get("content-length", "")
            if size.isascii() and size.isdigit() and (len(size) > 12 or int(size) > MAX_BYTES):
                raise PaperError(413, "全文文件超过 16 MiB")
            body = bytearray()
            async for chunk in res.aiter_bytes(chunk_size=65536):
                if res.num_bytes_downloaded > MAX_BYTES or len(body) + len(chunk) > MAX_BYTES:
                    raise PaperError(413, "全文文件超过 16 MiB")
                body.extend(chunk)
            if fmt == "pdf" and not body.startswith(b"%PDF-"):
                return url, b""
            return url, bytes(body)
    return url, b""


async def fetch_paper(store, client, article_id):
    """Download only on explicit user request, never in the background collection loop."""
    from app.storage.paper_library import record_parse

    original, paper_id, existing = await asyncio.to_thread(_prepare, store, article_id)
    if existing and existing["revision"] == original["revision"]:
        return existing
    if article_id.startswith("demo-"):
        return await _fetch_uncached(store, client, article_id, original, paper_id)
    try:
        result = await _fetch_uncached(store, client, article_id, original, paper_id)
    except PaperError:
        await asyncio.to_thread(record_parse, store, False)
        raise
    await asyncio.to_thread(record_parse, store, True)
    return result


async def _fetch_uncached(store, client, article_id, original, paper_id):
    import httpx

    for fmt in ("html", "pdf"):
        try:
            async with asyncio.timeout(60):
                url, body = await _download(client, fmt, paper_id, original["revision"])
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            if fmt == "html":
                continue
            raise PaperError(502, "无法获取 arXiv 正文，请稍后重试") from exc
        parts = await asyncio.to_thread(_isolated_parse, fmt, body) if body else []
        if parts:
            return await asyncio.to_thread(_save, store, article_id, original, fmt, url, body, parts)
    raise PaperError(422, "没有可提取的正文。扫描版 PDF 需要 OCR")


if __name__ == "__main__":
    try:
        if sys.platform.startswith("linux"):
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
        chunks = _parse(sys.argv[1], sys.stdin.buffer.read(MAX_BYTES))
        sys.stdout.buffer.write(json.dumps(chunks, ensure_ascii=False).encode())
    except _LimitExceeded:
        sys.exit(2)
    except Exception:
        sys.exit(1)
