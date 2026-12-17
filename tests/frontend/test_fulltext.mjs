import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {fulltextBatches} from "../../web/fulltext.js";
import {paperView} from "../../web/papers.js";

const html = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
const walk = el => [el, ...el.children.flatMap(walk)];
const content = el => walk(el).map(e => e.text).join(" ");
function node(tag, className = "", text = "") {
  return {tag, className, text, children: [], attrs: {}, value: "", dataset: {}, classList: {toggle() {}},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
    setAttribute(key, value) { this.attrs[key] = value; },
    querySelectorAll(selector) {
      return walk(this).filter(e => selector === e.tag || (selector === ".batch-pick" && e.className.includes("batch-pick")));
    },
    focus() {}};
}

const article = n => ({id: String(n).padStart(24, "0"), revision: 2, title: "Paper " + n});
const item = (n, status, extra) => ({...article(n), status, attempts: 0, ...extra});
const batch = (status, items, extra) => ({id: "first", status, items, ...extra});

function setup(t, respond) {
  globalThis.location = {hash: "#brief"};
  t.after(() => { delete globalThis.location; });
  const controls = {};
  for (const [tag, name] of html.matchAll(/<[^>]*id="((?:batch|papers)-[^"]+)"[^>]*>/g)) {
    assert.ok(!controls["#" + name], "duplicate " + name);
    controls["#" + name] = Object.assign(node("control"), {checked: tag.includes("checked"),
      disabled: tag.includes("disabled"), hidden: tag.includes("hidden")});
  }
  const $ = selector => controls[selector], calls = [], changes = [];
  const api = async (...args) => { calls.push(args); return respond(...args); };
  const batches = fulltextBatches({api, node, $, onChange: () => changes.push("updated")});
  const list = $("#papers-list");
  function add(row) {
    const reader = node("button", "", "解析全文");
    const toggle = batches.button(row, reader);
    list.append(toggle, reader);
    return {toggle, reader, row};
  }
  return {api, batches, calls, changes, $, list, add, el: name => $("#batch-" + name)};
}

test("draft selections stay local across paging, duplicates and searches, up to ten papers", async t => {
  const {api, batches, $, el, calls, list} = setup(t, (path, method, body) => {
    if (path === "papers/quality") return {total: 0, categories: [], subscriptions: []};
    if (path === "papers/batches") return {items: []};
    if (path === "papers/browse") return {items: [article(body.offset + 1)], has_more: !body.offset};
    if (path === "papers/search") return {items: Array.from({length: 11}, (_, i) => article(i + 1)),
      sources: [{name: "arXiv", state: "ok", count: 11}]};
    assert.fail("Unexpected " + path);
  });
  const view = paperView({api, batches, node, $, dateText: String, onChange() {},
    articleCard: row => batches.button(row, node("button"))});
  await view.refresh();
  list.children[0].onclick();
  await $("#papers-more").onclick();
  list.children[1].onclick();
  $("#papers-online").onclick();
  $("#papers-web-query").value = "memory";
  await $("#papers-online-form").onsubmit({preventDefault() {}});
  for (const toggle of list.children.slice(0, 2)) assert.equal(toggle.attrs["aria-pressed"], "true");
  for (const toggle of list.children.slice(2)) toggle.onclick();
  assert.equal(el("picked").children.length, 10);
  assert.ok(list.children[10].disabled);
  el("picked").children[0].children[1].onclick();
  assert.equal(list.children[0].attrs["aria-pressed"], "false");
  assert.ok(!list.children[10].disabled);
  el("clear").onclick();
  assert.ok(el("selection").hidden && el("start").disabled);
  assert.deepEqual(calls.filter(([path]) => path.startsWith("papers/batches")), [["papers/batches"]]);
});

test("one explicit POST sends only IDs, reuses a lost request, and updates the visible reader", async t => {
  let reject;
  const {el, add, calls, batches, changes} = setup(t, (_, method, body) => {
    if (calls.length === 1) return new Promise((resolve, fail) => { reject = fail; });
    if (method === "POST") return batch("running", [item(1, "pending")], body);
    return {items: [batch("completed", [item(1, "done", {format: "html", attempts: 1})])]};
  });
  const first = add(article(1)), duplicate = add(article(1)), old = add({...article(1), revision: 1});
  first.toggle.onclick();
  assert.equal(duplicate.toggle.attrs["aria-pressed"], "true");
  const pending = el("start").onclick();
  await el("start").onclick();
  assert.ok(first.toggle.disabled);
  assert.equal(calls.length, 1);
  reject(new Error("响应丢失"));
  await pending;
  assert.match(el("error").textContent, /响应丢失/);
  await el("start").onclick();
  assert.deepEqual(calls[0], calls[1]);
  const {request_id} = calls[1][2];
  assert.match(request_id, /^[\da-f-]{36}$/);
  assert.deepEqual(calls[1], ["papers/batches", "POST", {paper_ids: [article(1).id], request_id}]);
  assert.ok(el("selection").hidden && first.reader.disabled && duplicate.toggle.disabled);
  await batches.reload();
  for (const card of [first, duplicate]) {
    assert.equal(card.reader.textContent, "阅读全文");
    assert.equal(card.row.paper.format, "html");
    assert.ok(!card.reader.disabled);
  }
  assert.equal(old.reader.textContent, "解析全文");
  assert.equal(changes.length, 1);
  assert.equal(el("progress").value, 1);
  assert.match(el("overview").textContent, /全部完成/);
  assert.match(content(el("items")), /已解析 · HTML/);
});

test("manual refresh reconciles a lost submission and no stale poll can overwrite a new action", async t => {
  let resolve, accepted;
  const {el, batches, add, calls} = setup(t, (_, method, body) => {
    if (!accepted && !method) return new Promise(done => { resolve = done; });
    if (method === "POST") {
      accepted = batch("running", [item(1, "running")], body);
      throw new Error("连接中断");
    }
    return {items: [accepted]};
  });
  const pending = batches.reload();
  add(article(1)).toggle.onclick();
  await el("start").onclick();
  await el("reload").onclick();
  resolve({items: []});
  await pending;
  assert.ok(el("selection").hidden && !el("history").hidden);
  assert.equal(el("action").textContent, "暂停本批");
  assert.equal(calls.filter(([, method]) => method === "POST").length, 1);
});

test("paused batches survive restart and older selections can resume after an active batch pauses", async t => {
  const old = batch("paused", [item(8, "cached", {format: "pdf"}), item(9, "pending")],
    {id: "old", message: "上次解析中断，请手动继续。"});
  const recent = Array.from({length: 5}, (_, i) => batch("completed", [item(i + 2, "done")], {id: "job" + i}));
  const current = batch("running", [item(1, "running")]);
  let status = "running";
  const {el, batches, calls} = setup(t, (path, method) => {
    if (!method) return {items: [{...current, status}, ...recent, old]};
    if (path === "papers/batches/first/pause") return {...current, status: "pausing", message: "完成当前论文后暂停。"};
    if (path === "papers/batches/old/resume") return {...old, status: "running"};
    assert.fail(path);
  });
  await batches.reload();
  const select = id => { el("select").value = id; el("select").onchange(); };
  select("old");
  assert.ok(el("action").disabled);
  assert.match(content(el("items")), /使用缓存 · PDF.*待解析/);
  assert.match(el("message").textContent, /手动继续/);
  assert.equal(calls.length, 1);
  select("first");
  await el("action").onclick();
  assert.ok(el("action").hidden);
  assert.match(el("message").textContent, /暂停/);
  status = "paused";
  await batches.reload();
  select("old");
  assert.ok(!el("action").disabled);
  await el("action").onclick();
  assert.equal(el("select").value, "old");
  assert.equal(calls.at(-1)[0], "papers/batches/old/resume");
});

test("show progress, escaped failure details and retry only eligible failures", async t => {
  const job = batch("completed", [
    item(1, "failed", {reason: "<script>bad()</script>"}),
    item(2, "failed", {reason: "限流", retryable: true, attempts: 1}),
    item(3, "done", {format: "pdf", attempts: 1})]);
  const {el, batches, calls} = setup(t, (path, method) => {
    if (!method) return {items: [job]};
    return {...job, items: [job.items[0], item(2, "done", {format: "html", attempts: 2}), job.items[2]]};
  });
  await batches.reload();
  assert.match(content(el("items")), /<script>bad.*可重试.*限流/);
  assert.ok(!walk(el("items")).some(item => item.tag === "script"));
  assert.equal(el("action").textContent, "重试 1 篇");
  await el("action").onclick();
  assert.equal(calls.at(-1)[0], "papers/batches/first/retry");
  assert.equal(el("progress").value, 3);
  assert.match(content(el("items")), /第 2 次/);
  assert.match(el("overview").textContent, /失败 1 篇/);
  assert.ok(el("action").hidden);
});

test("poll only active batches on the paper page and never resume an interrupted job automatically", async t => {
  const scheduled = [];
  t.mock.method(globalThis, "setTimeout", (fn, ms) => {
    assert.equal(ms, 2500);
    scheduled.push(fn);
  });
  let status = "running";
  const {el, batches, calls} = setup(t, () => ({items: [batch(status, [item(1, "pending")])]}));
  location.hash = "#papers";
  await batches.reload();
  location.hash = "#reports";
  scheduled.shift()();
  assert.equal(calls.length, 1);
  location.hash = "#papers";
  await batches.reload();
  status = "paused";
  scheduled.shift()();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(scheduled.length, 0);
  assert.equal(el("action").textContent, "继续本批");
  assert.deepEqual(calls, Array(3).fill(["papers/batches"]));
});
