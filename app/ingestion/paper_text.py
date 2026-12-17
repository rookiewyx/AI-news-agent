"""On-demand arXiv full text. The parser takes bytes via stdin and never opens the app DB."""
import asyncio
from contextlib import nullcontext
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


class PaperRateLimit(PaperError):
    """Stop the rest of an explicit batch instead of requesting another document."""


class _LimitExceeded(Exception):
    pass


def _plain(text):
    return " ".join(text.replace("\x00", "").split())


# Retain the four-field worker/SQLite contract. A locator holds only positive
# column lengths and the header passage number; no second copy of untrusted text.
_MAX_COLUMNS = 16
_UNBOUND_ROW = " · 表格行"
_TABLE_LOCATION = re.compile(
    rf"第 ([1-9][0-9]{{0,3}}) (段|页) · 表头 ([1-9][0-9]{{0,3}}) · 列长 "
    rf"([1-9][0-9]{{0,2}}(?:/[1-9][0-9]{{0,2}}){{1,{_MAX_COLUMNS - 1}}})")
_FIRST_COLUMN = re.compile(
    r"(?:models?|methods?|approach(?:es)?|systems?|data ?sets?|benchmarks?|tasks?|metrics?|agents?|"
    r"algorithms?|architecture|split|settings?|模型|方法|系统|数据集|基准|任务|指标|智能体|算法|划分|设置)"
    r"(?=\s|\||$)", re.I)


def _fits(cells):
    return (2 <= len(cells) <= _MAX_COLUMNS and all(0 < len(c) <= 120 for c in cells)
            and len(" ".join(cells)) <= 420)


def _labels(cells):
    return (len({c.casefold() for c in cells}) == len(cells)
            and all(any(ch.isalpha() for ch in c) for c in cells))


def _table_location(base, header, cells):
    return f"{base} · 表头 {header} · 列长 " + "/".join(str(len(c)) for c in cells)


def is_table_passage(passage):
    locator = passage.get("locator") or ""
    return locator.endswith(_UNBOUND_ROW) or bool(_TABLE_LOCATION.fullmatch(locator))


def _split_row(text, lengths):
    """Use offsets, never guess boundaries from a sequence of words or scores."""
    widths = [int(x) for x in lengths.split("/")]
    cells = []
    if sum(widths) + len(widths) - 1 == len(text):
        start = 0
        for width in widths:
            cells.append(text[start:start + width])
            start += width + 1
    if " ".join(cells) != text:
        # Literal PDF rules are part of the source quote.
        cells = [s.strip() for s in text.removeprefix("|").removesuffix("|").split("|")]
    if _fits(cells) and all(c == c.strip() for c in cells) and list(map(len, cells)) == widths:
        return cells
    return []


def table_rows(passages):
    """Pair surviving rows to their exact header, also after filtering or freezing."""
    headers, rows = {}, []
    for p in passages:
        found = _TABLE_LOCATION.fullmatch(p.get("locator") or "")
        if not found or not 0 < p["ordinal"] <= MAX_CHUNKS or len(p["text"]) > 420:
            continue
        position, kind, number, widths = found.groups()
        head = int(number)
        cells = _split_row(p["text"], widths)
        url, _, fragment = p.get("url", "").partition("#")
        if not cells or (kind == "页" and url and fragment != f"page={position}"):
            continue
        identity = tuple(p.get(key) for key in ("article_id", "revision", "format", "section"))
        key = (identity, url, kind, position if kind == "页" else None, head)
        if head == p["ordinal"] and _labels(cells):
            headers[key] = (p, cells)
        elif head < p["ordinal"] and key in headers:
            header, names = headers[key]
            if len(names) == len(cells):
                rows.append(dict(header=header, row=p, headers=names, cells=cells))
    return rows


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
        self.table_depth = self.header = None
        self.columns = []

    def _row_location(self, text, base):
        if not self.table_depth:
            return base + _UNBOUND_ROW
        starts = [i for i, _ in self.columns] + [len(self.parts)]
        cells = [_plain("".join(self.parts[i:j])) for i, j in zip(starts, starts[1:])]
        if not _fits(cells) or " ".join(cells) != text:
            self.header = None
            return base + _UNBOUND_ROW
        labelled = (all(th for _, th in self.columns) or any(s[0] == "thead" for s in self.stack)
                    or (_FIRST_COLUMN.fullmatch(cells[0]) and _labels(cells)))
        if labelled:
            self.header = (len(self.content.parts) + 1, len(cells)) if _labels(cells) else None
        if self.header and self.header[1] == len(cells):
            return _table_location(base, self.header[0], cells)
        self.header = None
        return base + _UNBOUND_ROW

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
        if tag == "table":
            self.header = None
            self.table_depth = len(self.stack) if not self.table_depth and not self.capture else None
        if inside and not hidden and not self.capture and tag in self.BLOCKS:
            self.capture = len(self.stack)
            self.parts = []
            self.columns = []
        elif tag in {"th", "td", "p", "li"}:
            # Keep a table row as one passage with distinct column values, including nested paragraphs.
            self.handle_data(" ")
            if tag in {"th", "td"} and self.table_depth and self.capture:
                if (hidden or len(self.columns) >= _MAX_COLUMNS or self.stack[-2][0] != "tr"
                        or any(attrs.get(key, "1") != "1" for key in ("colspan", "rowspan"))):
                    # A span or hidden cell could shift all subsequent column assignments.
                    self.table_depth = self.header = None
                else:
                    self.columns.append((len(self.parts), tag == "th" or "ltx_th" in classes))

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
                    locator = f"第 {self.paragraph} 段"
                    if block == "tr":
                        locator = self._row_location(text, locator)
                    self.content.add(self.section, locator, text, quote(anchor, safe=""))
            if self.table_depth and self.table_depth > i:
                self.table_depth = self.header = None
            del self.stack[i:]
            break


def _pdf_columns(line):
    """Recognize explicit separators or shared gutters in fixed-width text."""
    if "|" in line:
        pieces = line.strip().removeprefix("|").removesuffix("|").split("|")
        gaps = "pipes"
    elif "\t" in line:
        pieces = line.split("\t")
        gaps = "tabs"
    else:
        pieces = re.split(r" {2,}", line.strip())
        gaps = [m.span() for m in re.finditer(r" {2,}", line.rstrip()) if m.start()]
    cells = [_plain(s) for s in pieces]
    return (cells, gaps) if _fits(cells) and len(_plain(line)) <= 420 else ([], None)


def _aligns(left, right):
    if isinstance(left, str) or isinstance(right, str):
        return left == right
    return len(left) == len(right) and all(max(a, c) < min(b, d) for (a, b), (c, d) in zip(left, right))


def _pdf_page(content, number, page):
    base, fragment = f"第 {number} 页", f"page={number}"
    text = page.extract_text()
    if content.size + len(_plain(text)) > MAX_CHARS:
        raise _LimitExceeded
    lines = [s for s in text.splitlines() if s.strip()]
    candidates = [s for s in lines if len(s) <= CHUNK_SIZE and _FIRST_COLUMN.match(s.lstrip(" \t|"))]
    if not candidates:
        content.add("PDF 正文", base, text, fragment)
        return
    if any("|" not in s and len(s.split()) > 1 and not _pdf_columns(s)[0] for s in candidates):
        # Positioned PDF cells often become single spaces in plain extraction.
        # Only recover spacing when layout agrees on the exact text and order.
        try:
            layout = page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
            positioned = [s for s in layout.splitlines() if s.strip()]
            if len(lines) == len(positioned) and all(_plain(a) == _plain(b) for a, b in zip(lines, positioned)):
                lines = positioned
        except Exception:
            pass  # Plain page text remains usable if this PDF cannot be rendered in layout mode.

    header = None
    pending = []
    for line in lines:
        cells, gaps = _pdf_columns(line) if len(line) <= CHUNK_SIZE else ([], None)
        if cells and _FIRST_COLUMN.fullmatch(cells[0]) and _labels(cells):
            content.add("PDF 正文", base, " ".join(pending), fragment)
            pending.clear()
            header = (len(content.parts) + 1, len(cells), gaps)
        elif (not header or len(cells) != header[1] or not _aligns(header[2], gaps)
              or not any(c.isdigit() for c in line)):
            pending.append(line)
            header = None
            continue
        content.add("PDF 正文", _table_location(base, header[0], cells), line, fragment)
    content.add("PDF 正文", base, " ".join(pending), fragment)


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
        _pdf_page(content, number, page)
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


def _passage(row, layout=False):
    passage = dict(row)
    if not layout:
        # The offsets are internal. They are neither experimental values nor part of a citation.
        passage["locator"] = passage["locator"].partition(" · 列长 ")[0]
    return passage


def read_passages(db, article_id, *, offset=0, limit=20, layout=False):
    return [_passage(row, layout) for row in db.execute(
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
        best.setdefault(row["article_id"], _passage(row))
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


async def _download(client, fmt, paper_id, revision, *, gate=None):
    # A feed can only supply a numeric ID. A redirect may add a version for that ID on arxiv.org.
    base = f"https://arxiv.org/{fmt}/{paper_id}"
    url = base + (f"v{revision}" if revision else "")
    for _ in range(2):
        # arXiv HTML includes verbose MathML. Allow gzip and cap both wire and decoded sizes.
        encoding = "gzip, identity" if fmt == "html" else "identity"
        async with (gate or nullcontext()), client.stream(
                "GET", url, follow_redirects=False, timeout=15, headers={"Accept-Encoding": encoding}) as res:
            if res.is_redirect:
                target = str(res.url.join(res.headers.get("location", "")))
                if revision or not re.fullmatch(re.escape(base) + r"v[1-9][0-9]{0,8}", target):
                    return url, b""
                url = target
                continue
            if res.status_code == 429:
                raise PaperRateLimit(503, "arXiv 暂时限流，请稍后再试")
            if fmt == "pdf" and res.status_code in (404, 410):
                raise PaperError(404, "arXiv 未提供该版本的全文")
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


async def fetch_paper(store, client, article_id, *, gate=None):
    """Download only on explicit user request, never in the background collection loop."""
    result, _ = await fetch_selected(store, client, article_id, gate=gate)
    return result


async def fetch_selected(store, client, article_id, *, gate, expected=None):
    """Return document and cache hit. Recheck the queued identity before any HTTP request."""
    from app.storage.paper_library import record_parse

    original, paper_id, existing = await asyncio.to_thread(_prepare, store, article_id)
    if expected is not None and (paper_id, original["revision"]) != expected:
        raise PaperError(409, "论文版本已变化，请重新选择")
    if existing and existing["revision"] == original["revision"]:
        return existing, True
    if article_id.startswith("demo-"):
        return await _fetch_uncached(store, client, article_id, original, paper_id, gate), False
    try:
        result = await _fetch_uncached(store, client, article_id, original, paper_id, gate)
    except PaperError:
        await asyncio.to_thread(record_parse, store, False)
        raise
    await asyncio.to_thread(record_parse, store, True)
    return result, False


async def _fetch_uncached(store, client, article_id, original, paper_id, gate):
    import httpx

    for fmt in ("html", "pdf"):
        try:
            async with asyncio.timeout(60):
                url, body = await _download(client, fmt, paper_id, original["revision"], gate=gate)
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
