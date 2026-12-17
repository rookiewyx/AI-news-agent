import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {createBookmarks, createLibrary} from "../../web/library.js";
import {appendPaperMetadata, paperView, articleTitle, paperTitle} from "../../web/papers.js";

test("article cards render supported inline math in paper titles without modifying records", () => {
  const title = String.raw`$\rho$-bench: Evaluating Goal-Directed Initiative in Role-Based Agents`;
  const paper = Object.freeze({category: "papers", title});
  assert.equal(articleTitle(paper), "ρ-bench: Evaluating Goal-Directed Initiative in Role-Based Agents");
  assert.equal(articleTitle({...paper, category: "engineering"}), title);
  assert.equal(paper.title, title);
  assert.equal(paperTitle(String.raw`\(\Delta\) with $\alpha_i$ and $L_{12}$, $10^{-3}$`), "Δ with αᵢ and L₁₂, 10⁻³");
  assert.equal(paperTitle(String.raw`$x_i^2$ $\times$ $\Omega$`), "xᵢ² × Ω");
  assert.equal(paperTitle("$x_{t-1}$ and $k_j^n$"), "xₜ₋₁ and kⱼⁿ");
  assert.equal(paperTitle(String.raw`Cost $5 to $10 for $\beta$`), "Cost $5 to $10 for β");
});

test("unknown or malformed TeX, escaped dollars, currency and untrusted controls stay literal", () => {
  for (const original of [String.raw`$\rho+\frac{1}{2}$`, String.raw`\rho`, String.raw`$\rho`,
    String.raw`\$\rho$`, String.raw`$$\alpha$$`, String.raw`$\constructor$`, "$x_{bad}$", "$x^{2$",
    "$10 and $20", "$USD$", "$100$", String.raw`$\rho<img src=x onerror=alert(1)>$`,
    String.raw`$\href{javascript:alert(1)}{Click}$`]) {
    assert.equal(paperTitle(original), original);
  }
});

const html = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
const submit = {preventDefault() {}};
const quality = {total: 3, dated: 2, missing_dates: 1, backfillable: 1, with_authors: 3, with_doi: 1,
  with_fulltext: 0, overlap: 1, latest_seen_at: "2026-01-02", today_added: 2,
  last_import: {raw: 4, matched: 3, duplicates: 1, skipped: 0, duration_ms: 80},
  parse: {attempts: 2, successes: 1}, sources: [{name: "arXiv API", count: 3, unique: 2}],
  subscriptions: ["cs.AI"], categories: ["cs.AI", "cs.CL", "cs.IR"]};

function node(tag, className = "", text = "") {
  return {tag, className, text, value: "", children: [], attrs: {}, dataset: {}, classList: {toggle() {}},
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    getAttribute(key) { return this.attrs[key]; },
    setAttribute(key, value) { this.attrs[key] = value; }, focus() {}, scrollIntoView() {}};
}
const content = element => typeof element === "string" ? element :
  [element.text, ...element.children.map(content)].join(" ");

function setup(respond) {
  const controls = {};
  for (const [tag, name] of html.matchAll(/<[^>]*id="papers-([^"]+)"[^>]*>/g)) {
    assert.ok(!controls[name], "duplicate id " + name);
    controls[name] = Object.assign(node("control"), {checked: tag.includes("checked"), hidden: tag.includes("hidden")});
  }
  const el = name => controls[name];
  el("sort").value = "relevance";
  const calls = [];
  const view = paperView({$: selector => el(selector.slice("#papers-".length)), node, dateText: String,
    articleCard: row => node("article", "", row.title), onChange() {},
    api: async (...args) => {
      calls.push(args);
      if (args[0] === "papers/quality") return quality;
      if (args[0] === "papers/browse" && !args[2].query) return {items: [], has_more: false};
      return respond(...args);
    }});
  return {calls, view, el};
}

test("local browsing never dispatches a network search or carries over a private query", async () => {
  let release;
  const {calls, view, el} = setup((path, _, body) => {
    assert.equal(path, "papers/browse");
    if (body.query === "old") return new Promise(resolve => { release = resolve; });
    return {items: [{title: "active"}], has_more: !body.offset};
  });
  await view.refresh();
  assert.match(content(el("coverage")), /今日新增 2 篇.*多源收录 1 篇.*重复 1 篇.*全文解析成功 1 \/ 2 次/);
  el("query").value = "old";
  const pending = el("local-form").onsubmit(submit);
  el("query").value = "private";
  el("sort").value = "recent";
  await el("sort").onchange();
  release({items: [{title: "stale"}]});
  await pending;
  assert.match(content(el("list")), /active/);
  assert.doesNotMatch(content(el("list")), /stale/);
  el("query").value = "not yet submitted";
  await Promise.all([el("more").onclick(), el("more").onclick()]);
  assert.equal(calls.filter(([path, , body]) => path === "papers/browse" && body.offset).length, 1);
  assert.deepEqual(calls.at(-1), ["papers/browse", "POST", {query: "private", sort: "recent", offset: 1, limit: 12}]);
  el("online").onclick();
  assert.equal(el("web-query").value, "");
  assert.equal(el("more").hidden, true);
  assert.ok(calls.every(([path]) => path !== "papers/search"));
});

test("each external page requires a click and reports successes alongside failed providers", async () => {
  const {calls, view, el} = setup((path, _, payload) => {
    assert.equal(path, "papers/search");
    return {added: 1, updated: 0, matched: 2, has_more: payload.page === 1, items: [{title: "Article " + payload.page}],
      sources: [{name: "arXiv API", count: 2, state: "ok"}, {name: "OpenAlex", state: "error", detail: "额度不足"}]};
  });
  await view.refresh();
  el("online").onclick();
  el("web-query").value = "  Agent  ";
  el("openalex").checked = true;
  el("fields-list").children[1].children[0].checked = true;
  el("online-form").oninput();
  await el("online-form").onsubmit(submit);
  const search = () => calls.filter(([path]) => path === "papers/search");
  assert.deepEqual(search(), [["papers/search", "POST",
    {query: "Agent", providers: ["arxiv", "openalex"], categories: ["cs.CL"], page: 1, limit: 10}]]);
  assert.match(content(el("status")), /第 1 页.*新增 1 篇.*arXiv API · 2 篇.*OpenAlex · 额度不足/);
  await view.refresh();
  assert.equal(search().length, 1);
  assert.equal(el("more").hidden, false);
  await el("more").onclick();
  assert.equal(search()[1][2].page, 2);
  assert.equal(el("more").hidden, true);
  assert.doesNotMatch(content(el("list")), /Article 1/);
  assert.match(content(el("list")), /Article 2/);
  el("arxiv").checked = false;
  el("online-form").oninput();
  await el("online-form").onsubmit(submit);
  assert.deepEqual(search()[2][2].categories, []);
  el("openalex").checked = false;
  el("online-form").oninput();
  await el("online-form").onsubmit(submit);
  assert.equal(search().length, 3);
  assert.match(content(el("status")), /至少选择一个/);
});

test("concurrent submissions are ignored and a failed next page can be retried without losing results", async () => {
  let release;
  const pages = [];
  const {el, view} = setup((path, _, body) => {
    assert.equal(path, "papers/search");
    pages.push(body.page);
    if (pages.length === 1) return new Promise(resolve => { release = resolve; });
    if (pages.length === 2) throw new Error("正在采集或检索，请稍后再试");
    return {added: 0, updated: 0, matched: 0, items: [], sources: [{name: "arXiv API", state: "error", detail: "超时"}]};
  });
  await view.refresh();
  el("online").onclick();
  el("web-query").value = "agent";
  const pending = el("online-form").onsubmit(submit);
  await el("online-form").onsubmit(submit);
  await el("backfill").onclick();
  assert.deepEqual(pages, [1]);
  assert.equal(el("online-options").disabled, true);
  assert.equal(el("local").disabled, true);
  release({added: 1, updated: 0, matched: 1, items: [{title: "first"}],
    has_more: true, sources: [{name: "arXiv API", count: 1, state: "ok"}]});
  await pending;
  for (const error of [/正在采集.*仍显示上一页/, /超时.*仍显示上一页/]) {
    await el("more").onclick();
    assert.match(content(el("status")), error);
    assert.match(content(el("list")), /first/);
    assert.equal(el("more").hidden, false);
    assert.equal(el("more").disabled, false);
  }
  assert.deepEqual(pages, [1, 2, 2]);
  el("online-form").oninput();
  assert.equal(el("more").hidden, true);
  await el("local").onclick();
  assert.equal(el("local-form").hidden, false);
  assert.doesNotMatch(content(el("list")), /first/);
  assert.deepEqual(pages, [1, 2, 2]);
});

test("research controls keep unsaved RSS selections independent of live searches and date backfill", async () => {
  const {calls, view, el} = setup((path, _, body) => {
    if (path === "papers/subscriptions") return body;
    if (path === "papers/backfill") return {filled: 1, sources: [{state: "ok"}]};
    assert.fail("unexpected " + path);
  });
  await view.refresh();
  el("rss-list").children[0].children[0].checked = false;
  el("rss-list").onchange();
  await el("subscriptions").onsubmit(submit);
  assert.match(content(el("rss-status")), /至少保留/);
  el("rss-list").children[2].children[0].checked = true;
  await el("backfill").onclick();
  assert.ok(calls.some(([path, method]) => path === "papers/backfill" && method === "POST"));
  assert.match(content(el("backfill-status")), /补齐 1 篇/);
  await el("subscriptions").onsubmit(submit);
  assert.deepEqual(calls.at(-1), ["papers/subscriptions", "PUT", {categories: ["cs.IR"]}]);
  assert.ok(!el("fields-list").children[2].children[0].checked);
});

test("only known external destinations are linked, and absent citation counts are not inferred", () => {
  const links = [];
  const link = (label, url) => { links.push(url); return node("a", "", label); };
  const card = node("article");
  appendPaperMetadata(card, {academic: {authors: ["甲", "乙"], venue: "ICLR", review_status: "accepted",
    citation_count: 0, arxiv_id: "2412.01234", doi: "10.1234/ab", openreview_id: "A-b_8", openalex_id: "W111",
    code_url: "https://github.com/owner/repo?tracking=1"}, reasons: ["关注主题 Agent"]}, node, link);
  assert.match(content(card), /甲、乙.*已录用.*被引 0 次.*关注主题 Agent/);
  assert.deepEqual(links, ["https://arxiv.org/abs/2412.01234", "https://doi.org/10.1234/ab", "https://openalex.org/W111",
    "https://openreview.net/forum?id=A-b_8", "https://github.com/owner/repo"]);
  const other = node("article");
  for (const url of ["javascript:void(0)", "https://user:pass@github.com/a/b", "https://github.com.example.org/a/b"]) {
    appendPaperMetadata(other, {academic: {review_status: "constructor", openalex_id: url, arxiv_id: url,
      code_url: url, doi: url, openreview_id: url}}, node, link);
  }
  assert.equal(links.length, 5);
  assert.doesNotMatch(content(other), /constructor|被引|https/);
});

test("paper sources are linked once per approved publication URL, with tracking and credentials excluded", () => {
  const card = node("article"), urls = [];
  const link = (label, url) => { urls.push(url); return node("a", "", label); };
  appendPaperMetadata(card, {academic: {arxiv_id: "2412.01234", openreview_id: "x-y", links: [
    {source: "arXiv API", url: "https://arxiv.org/abs/2412.01234"},
    {source: "arXiv RSS", url: "https://arxiv.org/abs/2412.01234?campaign=ad"},
    {source: "OpenReview", url: "https://openreview.net/forum?id=x-y&test=1#foo"},
    {source: "OpenAlex", url: "https://openalex.org/W123"},
    {source: "HF", url: "https://huggingface.co/papers/2412.01234"},
    {source: "bad", url: "https://arxiv.org.evil.example/abs/2412.01234"},
    {source: "bad", url: "https://user:password@openalex.org/W2"},
    {source: "bad", url: "javascript:alert()"},
    {source: "bad", url: "https://openreview.net/redirect?id=x-y"},
  ]}}, node, link);
  assert.deepEqual(urls, ["https://arxiv.org/abs/2412.01234", "https://openreview.net/forum?id=x-y",
    "https://openalex.org/W123", "https://huggingface.co/papers/2412.01234"]);
  assert.match(content(card), /arXiv API.*arXiv RSS.*OpenReview.*OpenAlex/);
  assert.doesNotMatch(content(card), /bad/);
});

test("references expand by exact local ID on demand and never recursively fetch citations", async () => {
  const id = "544ad20b348a758b0ac2834c";
  const related = [{id, title: "Cited paper"}];
  let tries = 0;
  const {calls, view, el} = setup((path, _, body) => {
    assert.equal(path, "papers/browse");
    if (body.query === "topic") return {items: [{id: "other", title: "Article", academic: {related}}]};
    assert.deepEqual(body, {query: id, offset: 0, limit: 1, sort: "relevance"});
    if (++tries === 1) return {items: [{id: "wrong", title: "irrelevant"}]};
    return {items: [{id, title: "Local details", academic: {related}}]};
  });
  await view.refresh();
  el("query").value = "topic";
  await el("local-form").onsubmit(submit);
  const references = el("list").children[0].children[0];
  assert.match(content(references), /本库收录的参考文献 · 1 篇.*Cited paper/);
  assert.equal(tries, 0);
  const detail = references.children[1];
  detail.open = true;
  await detail.ontoggle();
  assert.match(content(detail), /未找到对应论文/);
  assert.doesNotMatch(content(detail), /irrelevant/);
  await Promise.all([detail.ontoggle(), detail.ontoggle()]);
  await detail.ontoggle();
  assert.match(content(detail), /Local details/);
  assert.doesNotMatch(content(detail), /未找到|本库收录的参考文献/);
  assert.equal(tries, 2);
  assert.ok(calls.every(([path]) => path !== "papers/search"));
});

test("bookmarks share one pending request and saved state across local and online results", async () => {
  const buttons = [], calls = [], messages = [];
  let resolve;
  const bind = createBookmarks({buttons: () => buttons, toast: message => messages.push(message), onChange() {},
    api: async (...args) => {
      calls.push(args);
      if (calls.length === 1) return new Promise(done => { resolve = done; });
      if (calls.length === 3) throw new Error("保存失败");
      return args[2];
    }});
  const create = id => {
    const button = node("button");
    bind(button, {id, saved: false});
    buttons.push(button);
    return button;
  };
  const online = create("abc"), feed = create("abc"), other = create("def");
  const pending = online.onclick();
  const newlyMounted = create("abc");
  await feed.onclick();
  assert.equal(other.disabled, false);
  assert.ok(feed.disabled && newlyMounted.disabled);
  assert.deepEqual(calls, [["bookmarks/abc", "PUT", {saved: true}]]);
  resolve({saved: true});
  await pending;
  for (const item of [feed, online, newlyMounted]) {
    assert.equal(item.disabled, false);
    assert.equal(item.getAttribute("aria-pressed"), "true");
  }
  await feed.onclick();
  assert.deepEqual(calls[1][2], {saved: false});
  assert.equal(online.getAttribute("aria-pressed"), "false");
  await online.onclick();
  assert.equal(messages.at(-1), "保存失败");
  assert.equal(online.disabled, false);
  assert.equal(online.getAttribute("aria-pressed"), "false");
});

test("full-text controls appear only on supported arXiv article URLs", () => {
  const {paperButton} = createLibrary({node});
  const row = {id: "a", category: "papers", url: "https://arxiv.org/abs/2412.00000"};
  assert.equal(paperButton(row).textContent, "解析全文");
  assert.equal(paperButton({...row, paper: {chunks: 8}}).textContent, "阅读全文");
  for (const url of ["https://openreview.net/forum?id=one", "https://doi.org/10.1234/example",
    "https://arxiv.org@bad.example/abs/2412.00000", "http://arxiv.org/abs/2412.00000", row.url + "/bad"]) {
    assert.equal(paperButton({...row, url}), null);
  }
});
