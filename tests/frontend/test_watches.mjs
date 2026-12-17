import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {reportView} from "../../web/reports.js";

const html = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
const walk = root => typeof root === "string" ? [] : [root, ...root.children.flatMap(walk)];
const text = root => typeof root === "string" ? root : [root.text, ...root.children.map(text)].join(" ");
const btn = (root, label) => walk(root).find(e => e.tag === "button" && e.text.startsWith(label));
function node(tag, className = "", value = "") {
  return {tag, className, text: value, attrs: {}, dataset: {}, children: [],
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
    setAttribute(name, value) { this.attrs[name] = value; },
    querySelector(selector) { return walk(this).find(item => item.tag === selector || "." + item.className === selector); },
    querySelectorAll(selector) { return walk(this).filter(item => item.tag === selector); },
    focus() { this.focused = true; }, scrollIntoView() { this.visible = true; }};
}

const date = "2026-12-16T08:00:00+08:00";
const job = {id: "latest", deep: true, topic: "Agent Memory", status: "review", created_at: date, sources: [], steps: []};
const paper = i => ({id: String(i).padStart(24, "0"), title: "Article " + i, revision: i, reason: "缺少局限 " + i});
const version = {number: 1, report_id: "old", created_at: date, level_label: "支撑较弱", diff: null};
const diff = {has_changes: true, before_label: "支撑较弱", after_label: "部分支撑", resolved: ["方法"], opened: ["局限"],
  conflicts_added: 1, conflicts_removed: 2, added: [{id: "a", title: "<script>example</script>"}], removed: [paper(3)],
  changed: [{id: "b", title: "$\\rho$-bench", fields: ["方法摘录"], before_revision: 1, after_revision: 2}]};
const watch = {id: "t", topic: job.topic, enabled: true, matched: 6, message: "上次检查已完成", checked_at: date,
  recommendations: [1, 2, 3, 4, 5, 6].map(paper), updating: false,
  versions: [{...version, number: 2, report_id: "latest", diff, level_label: "部分支撑"}, version]};

function setup(t, handler, reports = () => [job]) {
  const controls = {}, calls = [], messages = [], confirms = [];
  for (const [tag, name] of html.matchAll(/<[^>]*id="((?:watches|report|planner)-[^"]+)"[^>]*>/g)) {
    assert.ok(!controls["#" + name]);
    controls["#" + name] = Object.assign(node("control"), {checked: tag.includes("checked")});
  }
  const $ = selector => controls[selector], form = $("#report-form");
  form.elements = {planner: {value: "local"}, topic: {value: job.topic}, days: {value: "30"}};
  form.append(node("button"));
  globalThis.document = {querySelector: $};
  globalThis.location = {hash: "#reports"};
  globalThis.window = {confirm: message => { confirms.push(message); return true; }};
  t.after(() => { delete globalThis.document; delete globalThis.location; delete globalThis.window; });
  const api = async (path, method, body) => {
    calls.push([path, method, body]);
    if (path === "reports") return reports();
    return handler(path, method, body);
  };
  const view = reportView({api, node, link: node, dateText: String, timeFormat: {format: String},
    toast: msg => messages.push(msg)});
  const area = $("#watches-workspace");
  const inputs = () => area.querySelectorAll("input");
  function toggle(index) {
    const input = inputs()[index];
    input.checked = !input.checked;
    input.onchange();
  }
  return {calls, messages, confirms, reload: view.reload, area, inputs, toggle, panel: $("#watches-panel"),
    status: $("#watches-status"), refresh: $("#watches-refresh"), preview: $("#report-preview")};
}

test("opt-in is separate from downloads, displays version evidence and opens a report outside recent history", async t => {
  const ctx = setup(t, (path, method) => {
    if (path === "watches") return method === "POST" ? watch : {items: []};
    if (path === "reports/old") return {...job, id: "old", status: "approved", answer: "早期报告"};
    assert.fail(path);
  });
  const {calls, panel, area, preview} = ctx;
  await ctx.reload();
  assert.ok(!calls.some(([,method]) => method === "POST"));
  assert.match(text(preview), /跟踪这个主题.*仅在本地.*不下载全文或调用模型/);
  await btn(preview, "跟踪这个主题").onclick();
  assert.deepEqual(calls.filter(([,method]) => method), [["watches", "POST", {report_id: "latest"}]]);
  assert.ok(panel.open && panel.visible);
  assert.match(text(preview), /查看跟踪.*2 个版本/);
  assert.match(text(area), /匹配 6 篇.*优先补读全文.*缺少局限 1.*缺少局限 2/);
  assert.match(text(area), /打开第 2 版.*由支撑较弱变为部分支撑.*本版未再标记 · 方法.*新增缺口 · 局限.*新增 1 组.*移出 2 组/);
  assert.match(text(area), /<script>example<\/script>.*本版未选入.*ρ-bench.*v1 → v2.*方法摘录.*打开第 1 版.*首版记录/);
  assert.equal(area.querySelector("script"), undefined);
  await btn(area, "打开第 1 版").onclick();
  assert.equal(calls.at(-1)[0], "reports/old");
  assert.equal(preview.dataset.job, "old");
  assert.ok(preview.focused && preview.visible);
  assert.match(text(preview), /早期报告.*导出 Markdown/);
});

test("only completed or evidence-starved deep research can opt in", async t => {
  let report;
  const ctx = setup(t, () => ({items: []}), () => [report]);
  for (const change of [{deep: false}, {status: "pending"}, {status: "interrupted"},
    {queue_state: "cancelled", status: "interrupted", stop_reason: "无可用论文"}]) {
    report = {...job, ...change};
    await ctx.reload();
    assert.equal(btn(ctx.preview, "跟踪这个主题"), undefined);
  }
  report = {...job, status: "interrupted", stop_reason: "可用论文不足"};
  await ctx.reload();
  assert.ok(btn(ctx.preview, "跟踪这个主题"));
});

test("only an explicit confirmation dispatches up to five matching revisions, retry keeps its request ID", async t => {
  let attempt = 0, allow = false;
  const ctx = setup(t, (path, method) => {
    if (!method) return {items: [watch]};
    assert.equal(path, "watches/t/fulltext");
    if (!attempt++) throw new Error("响应丢失");
    return {id: "batch"};
  });
  const {area, calls, toggle, inputs, messages} = ctx;
  await ctx.reload();
  assert.ok(btn(area, "确认下载").disabled);
  [2, 0, 4, 1, 3].forEach(toggle);
  assert.ok(inputs()[5].disabled);
  toggle(5);
  assert.equal(inputs()[5].checked, false);
  window.confirm = message => {
    assert.match(message, /arXiv.*5 篇.*\n\nArticle 1 · v1/);
    return allow;
  };
  await btn(area, "确认下载").onclick();
  assert.ok(!calls.some(([,method]) => method));
  allow = true;
  await btn(area, "确认下载").onclick();
  assert.match(ctx.status.text, /响应丢失/);
  await btn(area, "确认下载").onclick();
  const posts = calls.filter(([,method]) => method === "POST");
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[0], posts[1]);
  const {request_id} = posts[0][2];
  assert.match(request_id, /^[\da-f-]{36}$/);
  assert.deepEqual(posts[0][2], {request_id, papers: watch.recommendations.slice(0, 5).map(({id, revision}) => ({id, revision}))});
  assert.ok(inputs().every(item => !item.checked));
  assert.match(messages.at(-1), /论文库.*自动检查/);
});

test("revision changes clear stale choices, pause disables downloads, removal explicitly preserves prior reports", async t => {
  let current = watch;
  const ctx = setup(t, (path, method) => {
    if (!method) return {items: [current]};
    if (method === "DELETE") return {deleted: true};
    return {...current, enabled: path.endsWith("/resume")};
  });
  const {area, inputs, calls, confirms} = ctx;
  await ctx.reload();
  ctx.toggle(0);
  current = {...watch, recommendations: [{...paper(1), revision: 3}]};
  await ctx.refresh.onclick();
  assert.ok(!inputs()[0].checked && btn(area, "确认下载").disabled);
  await btn(area, "暂停跟踪").onclick();
  assert.ok(inputs()[0].disabled && btn(area, "立即检查").disabled);
  await btn(area, "恢复跟踪").onclick();
  assert.ok(!inputs()[0].disabled);
  await btn(area, "取消跟踪").onclick();
  assert.equal(area.children.length, 0);
  assert.match(confirms[0], /历史报告会保留/);
  assert.deepEqual(calls.filter(([,method]) => method).map(([path, method]) => method + " " + path),
    ["POST watches/t/pause", "POST watches/t/resume", "DELETE watches/t"]);
  assert.ok(btn(ctx.preview, "跟踪这个主题"));
});

test("stale list reads cannot overwrite a fresh manual check or trigger a download", async t => {
  let release, initial = true;
  const ctx = setup(t, (_, method) => {
    if (method === "POST") return {...watch, message: "检查完成"};
    if (initial) { initial = false; return {items: [watch]}; }
    return new Promise(resolve => { release = resolve; });
  });
  await ctx.reload();
  const stale = ctx.refresh.onclick();
  const action = btn(ctx.area, "立即检查");
  const current = action.onclick();
  await action.onclick();
  await current;
  release({items: []});
  await stale;
  assert.match(text(ctx.area), /检查完成/);
  assert.deepEqual(ctx.calls.filter(([,method]) => method), [["watches/t/check", "POST", undefined]]);
});

test("reports retain evidence changes when an older service has no watch endpoints", async t => {
  let legacy = true;
  const ctx = setup(t, () => {
    if (legacy) throw Object.assign(new Error("Not Found"), {status: 404});
    return {items: [{...watch, topic: "agent    memory", versions: []}]};
  }, () => [{...job, answer: "报告详情", change: diff}]);
  await ctx.reload();
  assert.match(ctx.status.text, /重启服务后刷新页面/);
  assert.match(text(ctx.preview), /本版证据变化.*本版未再标记 · 方法.*不能判定结论真伪.*报告详情/);
  assert.equal(btn(ctx.preview, "跟踪这个主题"), undefined);
  legacy = false;
  await ctx.refresh.onclick();
  assert.ok(btn(ctx.preview, "查看跟踪"));
  assert.match(text(ctx.area), /可用论文不足两篇/);
});

test("only polls updates while the tracking panel is visible and the reports tab is active", async t => {
  let scheduled;
  t.mock.method(globalThis, "setTimeout", (callback, delay) => {
    assert.equal(delay, 2500);
    return scheduled = callback;
  });
  t.mock.method(globalThis, "clearTimeout", token => {
    if (token === scheduled) scheduled = undefined;
  });
  const ctx = setup(t, () => ({items: [{...watch, updating: true}]}));
  await ctx.reload();
  assert.equal(scheduled, undefined);
  ctx.panel.open = true;
  await ctx.panel.ontoggle();
  assert.ok(ctx.inputs().every(item => item.disabled));
  assert.equal(typeof scheduled, "function");
  ctx.panel.open = false;
  await ctx.panel.ontoggle();
  assert.equal(scheduled, undefined);
  ctx.panel.open = true;
  await ctx.panel.ontoggle();
  location.hash = "#papers";
  const calls = ctx.calls.length;
  scheduled();
  assert.equal(ctx.calls.length, calls);
});
