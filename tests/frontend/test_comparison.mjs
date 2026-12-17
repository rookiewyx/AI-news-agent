import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {comparisonPicker, appendComparison} from "../../web/comparison.js";
import {paperView} from "../../web/papers.js";
import {reportView} from "../../web/reports.js";

const html = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
const event = {preventDefault() {}};
const walk = root => typeof root === "string" ? [] : [root, ...root.children.flatMap(walk)];
const text = root => typeof root === "string" ? root : [root.text, ...root.children.map(text)].join(" ");
function node(tag, className = "", label = "") {
  return {tag, className, text: label, attrs: {}, dataset: {}, children: [], value: "",
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    set textContent(value) { this.text = value; this.children = []; },
    get textContent() { return this.text; },
    setAttribute(name, value) { this.attrs[name] = value; },
    querySelector(selector) { return walk(this).find(item => item.tag === selector || "." + item.className === selector); },
    querySelectorAll(selector) {
      if (selector === ".compare-excerpts") return walk(this).filter(item => item.className === "compare-excerpts");
      assert.equal(selector, "input[data-compare-id]");
      return walk(this).filter(item => item.dataset.compareId);
    },
    classList: {toggle() {}}, focus() { this.focused = true; }, scrollIntoView() {}};
}

function elements() {
  const controls = {};
  for (const [tag, id] of html.matchAll(/<[^>]*id="((?:compare|papers|report|planner)-[^"]+)"[^>]*>/g)) {
    assert.ok(!controls["#" + id]);
    controls["#" + id] = Object.assign(node("control"), {
      checked: tag.includes("checked"), hidden: tag.includes("hidden"), disabled: tag.includes("disabled")
    });
  }
  return selector => controls[selector];
}
const paper = i => ({id: String(i).padStart(24, "0"), title: "Paper " + i});
function select(input, value = true) {
  input.checked = value;
  input.onchange();
}

test("local and network pages share a capped selection, synchronized when the same paper reappears", async () => {
  const $ = elements(), calls = [];
  const picker = comparisonPicker({node, $, submit: body => calls.push(body)});
  const view = paperView({node, $, dateText: String, onChange() {},
    articleCard(row) {
      const card = node("article");
      card.append(picker.checkbox(row));
      return card;
    },
    async api(path, method, body) {
      if (path === "papers/quality") return {total: 0, categories: [], subscriptions: []};
      if (path === "papers/browse") return {items: [paper(body.offset + 1)], has_more: !body.offset};
      assert.equal(path, "papers/search");
      return {items: [1, 3, 4, 5, 6].map(paper), sources: [{state: "ok", name: "arXiv", count: 5}]};
    }});
  await view.refresh();
  const controls = () => $("#papers-list").querySelectorAll("input[data-compare-id]");
  select(controls()[0]);
  assert.equal($("#compare-submit").disabled, true);
  await $("#papers-more").onclick();
  select(controls()[1]);
  assert.equal($("#compare-submit").disabled, false);
  $("#papers-online").onclick();
  $("#papers-web-query").value = "query";
  await $("#papers-online-form").onsubmit(event);
  const inputs = controls();
  assert.ok(inputs[0].checked);
  for (const control of inputs.slice(1, 4)) select(control);
  assert.equal(inputs[4].disabled, true);
  select(inputs[4]); // Revalidate at the handler as well as disabling the input.
  assert.equal(inputs[4].checked, false);
  assert.equal($("#compare-selected").children.length, 5);
  $("#compare-selected").children[0].querySelector("button").onclick();
  assert.equal(inputs[0].checked, false);
  assert.equal(inputs[4].disabled, false);
  select(inputs[4]);
  await $("#compare-submit").onclick();
  assert.deepEqual(calls[0].paper_ids, [2, 3, 4, 5, 6].map(i => paper(i).id));
  assert.deepEqual([calls[0].planner, calls[0].days, calls[0].synthesis], ["local", 0, "local"]);
  assert.ok(!calls[0].topic.includes("query"));
  assert.ok(inputs.every(input => !input.checked && !input.disabled));
  assert.ok($("#compare-picker").hidden);
});

test("model consent resets on selection changes and successful submission, and failed creation reuses the request ID", async () => {
  const $ = elements(), calls = [];
  let fail;
  const picker = comparisonPicker({node, $, submit: body => {
    calls.push(body);
    if (calls.length === 1) return new Promise((resolve, reject) => { fail = reject; });
  }});
  const check = [1, 2, 3].map(i => picker.checkbox({...paper(i), title: "A\n" + "🧩".repeat(240)}));
  $("#papers-list").append(...check);
  const model = $("#compare-model"), start = $("#compare-submit");
  select(check[0].children[0]);
  assert.ok(model.disabled && $("#compare-option").hidden);
  picker.setModelEnabled(true);
  assert.match(text($("#compare-hint")), /方法与局限.*可能计费/);
  assert.ok(!model.checked && model.disabled);
  select(check[1].children[0]);
  assert.ok(!model.disabled);
  select(model);
  select(check[2].children[0]);
  assert.equal(model.checked, false);
  select(model);
  const pending = start.onclick();
  await start.onclick();
  assert.ok(start.disabled && model.disabled);
  assert.equal(calls.length, 1);
  fail(new Error("请稍后重试"));
  await pending;
  assert.ok(!start.disabled && !model.disabled && model.checked);
  assert.match(text($("#compare-status")), /稍后重试/);
  await start.onclick();
  assert.deepEqual(calls[0], calls[1]);
  assert.match(calls[0].request_id, /^[\da-f-]{36}$/);
  assert.equal(calls[0].synthesis, "model");
  assert.doesNotMatch(calls[0].topic, /[\n\uFFFD]/);
  assert.ok(Array.from(calls[0].topic).length <= 160);
  assert.equal(model.checked, false);
  select(check[0].children[0]);
  select(check[1].children[0]);
  select(model);
  picker.setModelEnabled(false);
  assert.ok(model.disabled && !model.checked);
  $("#compare-clear").onclick();
  assert.equal($("#compare-selected").children.length, 0);
  assert.equal(check[0].children[0].checked, false);
});

const fact = {quote: "We achieve 70% accuracy.", metric: "Accuracy", unit: "%", value: "70", dataset: "MMLU",
  section: "Methods", locator: "第 2 段", ordinal: 2, url: "https://arxiv.org/html/2512.01001v2#p1"};
const sources = [{number: 1, title: "Alpha", revision: 2, url: "https://arxiv.org/abs/2512.01001"},
  {number: 2, title: "Beta", revision: 0, url: "https://openalex.org/W1122"}];
const comparison = {papers: [
  {number: 1, has_fulltext: true, method: {...fact, quote: "<script>test</script>"}, results: [fact],
    limitation: {...fact, quote: "Slow.", url: "https://arxiv.org/html/2512.01001v1"}},
  {number: 2, has_fulltext: false, method: null, results: [{...fact, value: "80", quote: "80%", ordinal: 0}],
    limitation: null}],
  references: [{from_number: 1, to_number: 2}], timeline: [{number: 2, published_at: "2025-01-01"}, {number: 1}],
  shared_metrics: [{dataset: "MMLU", metric: "Accuracy", unit: "%", values: [{number: 1, value: "70"}, {number: 2, value: "80"}]}],
  notes: ["复核实验设置"]};
const link = (label, url) => Object.assign(node("a", "", label), {url});

test("matrix and timeline preserve source numbers, full-text version links and untrusted text", () => {
  const pane = node("article");
  appendComparison(pane, {comparison, sources}, {node, link, dateText: String});
  const items = walk(pane);
  assert.match(text(pane), /MMLU · Accuracy.*\[1\] 70%.*\[2\] 80%/);
  assert.match(text(pane), /2025-01-01.*\[2\] Beta.*日期未知.*\[1\] Alpha.*\[1\] 引用 \[2\].*复核实验设置/);
  assert.match(text(pane), /<script>test<\/script>.*Slow\./);
  assert.ok(!items.some(item => item.tag === "script"));
  assert.deepEqual(items.filter(item => item.tag === "a").map(item => item.url), [fact.url, fact.url, sources[1].url]);
  const versioned = node("article");
  appendComparison(versioned, {comparison, sources: [sources[0], {...sources[0], number: 2}]},
    {node, link, dateText: String});
  assert.ok(walk(versioned).some(item => item.tag === "a" && item.url === sources[0].url + "v2"));
  items.find(item => item.className === "compare-jump").onclick();
  assert.ok(pane.querySelector("details").open && pane.querySelector("summary").focused);
  const fallback = node("div");
  appendComparison(fallback, {comparison: {...comparison, references: [], shared_metrics: []}, sources},
    {node, link, dateText: String});
  assert.match(text(fallback), /未找到.*暂无已知的直接引用/);
});

test("citation neighborhood changes direction and table cells keep both original links", () => {
  const pane = node("article");
  const row = {model: "GPT-4", dataset: "MMLU", conditions: ["Split = dev"], ordinal: 3,
    header_url: fact.url, header_locator: "第 2 段", header_quote: "Model Accuracy (%)",
    url: fact.url + "a", locator: "第 3 段", quote: "GPT 4 81", metrics: [{metric: "Accuracy", value: "81", unit: "%", column: 2}]};
  const papers = [{...comparison.papers[0], results: [], experiments: [row]}, comparison.papers[1]];
  appendComparison(pane, {comparison: {...comparison, papers, shared_metrics: []}, sources}, {node, link, dateText: String});
  assert.match(text(pane), /实验表 1 行/);
  assert.doesNotMatch(text(pane), /未找到数据集/);
  const data = pane.querySelector(".experiment-row");
  assert.match(text(data), /GPT-4 · MMLU.*Accuracy 81%.*Split = dev.*第 2 列.*第 2 段.*第 3 段.*GPT 4 81/);
  assert.deepEqual(walk(data).filter(item => item.tag === "a").map(item => item.url), [fact.url, fact.url + "a"]);
  const graph = pane.querySelector(".citation-links");
  assert.match(text(graph), /引用它的论文.*暂无记录.*Alpha.*它引用的论文.*Beta/);
  graph.querySelector(".citation-neighbor").onclick();
  assert.match(text(graph), /引用它的论文.*Alpha.*Beta.*它引用的论文.*暂无记录/);
});

function reports(t, api) {
  const $ = elements(), messages = [], form = $("#report-form"), preview = $("#report-preview");
  form.elements = {planner: {value: "local"}, topic: {value: "test"}, days: {value: "30"}};
  form.append(node("button"));
  globalThis.document = {querySelector: $};
  globalThis.location = {hash: "#papers"};
  t.after(() => { delete globalThis.document; delete globalThis.location; });
  const view = reportView({api, node, link, dateText: String, timeFormat: {format: String}, toast: msg => messages.push(msg)});
  return {view, form, preview, messages};
}

test("comparison uses the existing queue, remains selected after reload, and ordinary submissions stay separate", async t => {
  const calls = [];
  const first = {id: "1", topic: "Selected pair", status: "pending", sources: [], paper_ids: ["a","b"]};
  const other = {id: "2", topic: "Ordinary", status: "review", sources: []};
  const result = {...first, status: "review", comparison, sources, answer: "本地结论"};
  const {view, form, preview} = reports(t, async (path, method, body) => {
    calls.push([path, method, body]);
    if (path === "reports" && method === "POST") return body.paper_ids ? first : other;
    if (path === "reports/1/enqueue") return result;
    return [other, result];
  });
  await view.compare({paper_ids: ["a", "b"]});
  assert.equal(location.hash, "#reports");
  assert.deepEqual(calls.map(([path]) => path), ["reports", "reports/1/enqueue", "reports"]);
  assert.match(text(preview), /选定 2 篇论文.*本地结论.*论文对比.*核对资料.*确认这份草稿/);
  assert.ok(walk(preview).some(item => item.tag === "a" && item.url === sources[0].url + "v2"));
  preview.querySelector("details").open = true;
  await view.reload();
  assert.ok(preview.querySelector("details").open);
  await form.onsubmit(event);
  assert.equal(calls[4][2].paper_ids, undefined);
  assert.equal(calls[4][2].synthesis, undefined);
  assert.match(text(preview), /Ordinary/);
  assert.doesNotMatch(text(preview), /选定 2 篇论文|论文对比/);
});

test("a lost queue reply keeps the pending report available to run again, without a second creation", async t => {
  const calls = [];
  const pending = {id: "1", topic: "Selected", status: "pending", sources: [], paper_ids: ["a", "b"]};
  const {view, preview, messages} = reports(t, async (path, method) => {
    calls.push(path);
    if (path.endsWith("enqueue")) throw new Error("排队失败");
    return method === "POST" ? pending : [pending];
  });
  await view.compare({paper_ids: ["a", "b"]});
  assert.match(text(preview), /Selected.*后台运行/);
  assert.deepEqual(messages, ["排队失败"]);
  assert.equal(calls.length, 3);
});
