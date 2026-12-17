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
  return {view, form, preview, messages, $};
}

test("frozen paper names use text labels across reports, cards and citation links without changing the evidence", async t => {
  const title = String.raw`$\rho$-bench <img src=x>`;
  const summary = String.raw`Verbatim $\alpha$`;
  const first = Object.freeze({...sources[0], title, summary, category: "papers"});
  const job = {id: "math", topic: "论文对比 · " + title + " / Beta", status: "review",
    paper_ids: ["a", "b"], comparison, sources: [first, sources[1]]};
  const {view, preview, $} = reports(t, async () => [job]);
  await view.reload();
  assert.match(text($("#report-list")), /ρ-bench/);
  for (const selector of ["h2", ".compare-jump", ".citation-center", ".compare-excerpts", ".compare-timeline", ".run-details"]) {
    assert.ok(text(preview.querySelector(selector)).includes("ρ-bench <img src=x>"), selector);
  }
  assert.equal(preview.querySelector("img"), undefined);
  assert.ok(text(preview).includes(summary));
  assert.equal(first.title, title);
});

test("local deep research fixes scope and isolates retry keys from brief requests", async t => {
  const calls = [];
  const {form, $} = reports(t, async (path, method, body) => {
    calls.push(body);
    throw new Error("lost response");
  });
  const {topic, days, planner} = form.elements;
  const deep = $("#report-deep"), brief = $("#report-brief");
  assert.ok(brief.checked && !deep.checked);
  planner.value = "model";
  planner.onchange();
  assert.ok(!$("#planner-hint").hidden);
  topic.value = "  agent memory  ";
  select(deep);
  assert.ok(days.disabled && planner.disabled);
  assert.deepEqual([days.value, planner.value], ["0", "local"]);
  assert.ok(!$("#report-deep-hint").hidden && $("#report-hint").hidden && $("#planner-hint").hidden);
  await form.onsubmit(event);
  planner.value = "model"; // Revalidate even if disabled controls changed.
  await form.onsubmit(event);
  assert.deepEqual(calls[0], {topic: "agent memory", deep: true, days: 0, planner: "local", request_id: calls[1].request_id});
  assert.match(calls[0].request_id, /^[\da-f-]{36}$/);
  assert.deepEqual(calls[1], calls[0]);
  deep.checked = false;
  select(brief);
  assert.ok(!days.disabled && !planner.disabled);
  assert.deepEqual([days.value, planner.value], ["30", "model"]);
  assert.ok($("#report-deep-hint").hidden && !$("#report-hint").hidden && !$("#planner-hint").hidden);
  days.value = "0";
  planner.value = "local";
  await form.onsubmit(event);
  assert.notEqual(calls[2].request_id, calls[0].request_id);
  assert.deepEqual(calls[2], {topic: "agent memory", days: 0, planner: "local", request_id: calls[2].request_id});
});

test("stopped discovery explains the final gaps, fresh search on resume and automatic selection", async t => {
  const job = {id: "r", deep: true, topic: "Agent", status: "interrupted", sources: [],
    steps: [{tool: "search", status: "done", hits: 1, label: "检索主题"}],
    rounds: [{number: 1, focus: "检索主题", checked: 1, selected: 1, gaps: ["论文数量", "全文"]}],
    stop_reason: "相关论文不足"};
  const {view, preview} = reports(t, async () => [job]);
  await view.reload();
  assert.match(text(preview), /检查 1 篇.*重新检索.*第 1 轮.*新查 1 篇.*累计选入 1 篇.*论文数量、全文.*停止检索.*相关论文不足.*继续任务/);
  assert.doesNotMatch(text(preview), /复用已完成|自动选入/);
  job.rounds.push({number: 2, focus: "补查方法", checked: 3, selected: 2, gaps: []});
  Object.assign(job, {paper_ids: ["a", "b"], status: "review", stop_reason: "证据充分", comparison, sources});
  await view.reload();
  assert.match(text(preview), /自动选入 2 篇.*第 2 轮 · 补查方法.*新查 3 篇.*累计选入 2 篇.*证据充分.*论文对比/);
  assert.doesNotMatch(text(preview), /重新检索|选定 2 篇/);
});

test("deep topic validation offers a single-keyword example without echoing rejected input", async t => {
  const {form, $, messages} = reports(t, async () => {
    throw Object.assign(new Error("raw validation error"), {status: 422});
  });
  select($("#report-deep"));
  form.elements.topic.value = "A vs B";
  await form.onsubmit(event);
  assert.match(messages[0], /一个具体的技术主题.*agent memory.*专题简报/);
  assert.doesNotMatch(messages[0], /raw validation error|A vs B/);
});

test("audit counts supporting papers and points to the correct frozen table even for shared ordinals", () => {
  const pane = node("article");
  const row = {model: "GPT-4", dataset: "MMLU", ordinal: 3, conditions: ["Split = dev"],
    header_url: fact.url, header_locator: "第 2 段", header_quote: "Model Accuracy (%)", url: fact.url, locator: "第 3 段"};
  const values = [{number: 1, value: "75", ordinal: 3}, {number: 2, value: "82", ordinal: 3}];
  const papers = comparison.papers.map((paper, i) => ({...paper, has_fulltext: true, experiments: [{
    ...row, quote: "GPT 4 " + values[i].value, metrics: [{metric: "Accuracy", unit: "%", column: 2, value: values[i].value}]
  }]}));
  const audit = {level: "partial", label: "部分支撑", reasons: ["请核查实验条件"], gaps: ["局限", "数值分歧"],
    counts: {papers: 2, fulltext: 2, method: 1, result: 2, limitation: 1},
    conflicts: [{model: "<script>GPT-4</script>", dataset: row.dataset, metric: "Accuracy", unit: "%", conditions: row.conditions, values}]};
  appendComparison(pane, {comparison: {...comparison, papers, audit}, sources}, {node, link, dateText: String});
  const panel = pane.querySelector(".compare-audit");
  assert.match(text(panel), /部分支撑.*全文 2\/2 篇.*方法 1\/2 篇.*定量结果 2\/2 篇.*局限 1\/2 篇.*数值分歧.*请核查实验条件/);
  assert.match(text(panel), /待复核.*<script>GPT-4<\/script> · MMLU · Accuracy.*Split = dev.*\[1\] 75%.*\[2\] 82%/);
  assert.ok(!panel.querySelector("script"));
  const tables = walk(pane).filter(item => item.className === "experiment-row");
  walk(panel).filter(item => item.tag === "button")[1].onclick();
  assert.ok(!tables[0].open && tables[1].open && tables[1].querySelector("summary").focused);
});

function experiment(number, ordinal, split, score) {
  const base = "https://arxiv.org/html/2512.0100" + number + "v2#";
  return {model: "Atlas", dataset: "MMLU", conditions: ["Split = " + split], ordinal, section: "Results",
    header_ordinal: 2, header_url: base + "header", header_locator: "第 2 段", unknown_columns: false,
    header_quote: "Model Dataset Split Accuracy (%) F1 (%)", locator: "第 " + ordinal + " 段", url: base + ordinal,
    quote: "Atlas MMLU " + split + " " + score + " 71",
    metrics: [{metric: "Accuracy", unit: "%", value: score, column: 4}, {metric: "F1", unit: "%", value: "71", column: 5}]};
}

function renderComparison(papers, data) {
  const pane = node("article");
  const frozen = [sources[0], {...sources[1], url: "https://arxiv.org/abs/2512.01002", revision: 2}];
  appendComparison(pane, {comparison: {...comparison, shared_metrics: [], papers, ...data}, sources: frozen},
    {node, link, dateText: String});
  return pane;
}

test("protocol examples distinguish agreement, conflicting values and incompatible rows and jump by source and ordinal", () => {
  const papers = comparison.papers.map((p, i) => ({...p, has_fulltext: true, experiments: [
    experiment(p.number, 3, "test", i ? "83" : "75"), experiment(p.number, 4, i ? "public" : "dev", "70")]}));
  function point(index, row, cell) {
    const record = papers[index].experiments[row];
    return {number: index + 1, ...record, ...record.metrics[cell]};
  }
  const examples = [
    {status: "match", reasons: [], left: point(0, 0, 1), right: point(1, 0, 1)},
    {status: "conflict", reasons: [], left: point(0, 0, 0), right: point(1, 0, 0)},
    {status: "blocked", reasons: ["评测条件取值不同"], left: point(0, 1, 0), right: point(1, 1, 0)}];
  const audit = {label: "部分支撑", level: "partial", reasons: [], gaps: [], conflicts: [],
    counts: {papers: 2, fulltext: 2, method: 1, result: 2, limitation: 1}, alignment: {aligned: 2, blocked: 1, examples}};
  const pane = renderComparison(papers, {audit});
  const panel = pane.querySelector(".compare-protocols");
  assert.match(text(panel), /已对齐 2 对，未对齐 1 对/);
  const [matched, conflict, blocked] = walk(panel).filter(n => n.className === "protocol-pair");
  assert.match(text(matched), /条件与数值一致.*F1 · 71%.*第 5 列.*Split = test/);
  assert.match(text(conflict), /数值有分歧.*Accuracy · 75%.*\[2\].*83%/);
  assert.match(text(blocked), /未对齐.*评测条件取值不同.*第 4 段.*第 4 列.*Split = dev.*Split = public/);
  const tables = walk(pane).filter(n => n.className === "experiment-row");
  walk(matched).filter(n => n.tag === "button")[1].onclick();
  assert.ok(tables[2].open && tables[2].querySelector("summary").focused);
  blocked.querySelector("button").onclick();
  assert.ok(tables[1].open && tables[1].querySelector("summary").focused);
  assert.ok(!tables[0].open && !tables[3].open);
  assert.equal(walk(tables[1]).filter(n => n.tag === "a")[1].url, papers[0].experiments[1].url);
  const missing = renderComparison([papers[0], {...papers[1], experiments: []}], {audit});
  const pair = missing.querySelector(".protocol-pair");
  assert.equal(walk(pair).filter(n => n.tag === "button").length, 1);
  assert.match(text(pair.querySelector("span")), /\[2\].*F1/);
});

function indexedEvidence() {
  const papers = comparison.papers.map(p => ({...p, has_fulltext: true, experiments: [
    experiment(p.number, 3, "dev", p.number === 1 ? "81" : "75")]}));
  const first = {number: 1, revision: 2}, second = {number: 2, revision: 2};
  function cell(index, column) {
    const row = papers[index].experiments[0];
    return {number: index + 1, revision: 2, kind: "experiment", ...row, ...row.metrics[column]};
  }
  const claims = [
    {...first, kind: "method", ...papers[0].method},
    {...first, kind: "result", ...fact},
    {...first, kind: "limitation", ...papers[0].limitation}, // v1 URL, v2 snapshot.
    cell(0, 0), cell(0, 1),
    {...second, kind: "result", ...papers[1].results[0]}, // Abstract uses the frozen source URL.
    cell(1, 0), cell(1, 1),
    {...first, revision: 1, kind: "method", ...fact, quote: "Stale revision"},
    {...first, number: 99, kind: "method", ...fact, quote: "Missing source"},
  ].map((c, i) => ({...c, id: "C" + (i + 1)}));
  const assertions = [
    {origin: "model", text: "综合结论", evidence: ["C1", "C3"]},
    {origin: "local", text: "核对表格", evidence: ["C7"]},
    {origin: "model", text: "过期证据", evidence: ["C1", "C9"]},
    {origin: "model", text: "不存在的证据", evidence: ["C10"]},
    {origin: "model", text: "空证据", evidence: []}];
  return renderComparison(papers, {claims, assertions});
}

test("claim search combines case-insensitive tokens and type, paging resets after a filter change", () => {
  const pane = indexedEvidence(), panel = pane.querySelector(".claim-index");
  const list = panel.querySelector(".claim-matches"), status = panel.querySelector(".claim-count");
  const query = panel.querySelector(".claim-query"), kind = panel.querySelector(".claim-kind");
  assert.equal(query.attrs["aria-label"], "检索本版证据");
  assert.equal(kind.attrs["aria-label"], "证据类型");
  assert.match(text(status), /6 \/ 8/);
  assert.doesNotMatch(text(list), /C7|C8/);
  walk(list).find(n => n.text === "显示更多证据").onclick();
  assert.match(text(status), /8 \/ 8/);
  assert.match(text(list), /C8.*\[2\].*F1/);
  assert.doesNotMatch(text(list), /显示更多证据/);
  query.value = "  mmlu   dEv 75% ";
  query.oninput();
  assert.match(text(status), /1 \/ 1/);
  assert.match(text(list), /C7.*\[2\] v2.*实验表.*Beta.*Atlas.*Accuracy.*75%.*Split = dev/);
  kind.value = "method";
  kind.onchange();
  assert.match(text(status), /没有匹配/);
  assert.equal(list.children.length, 0);
  kind.value = "experiment";
  kind.onchange();
  list.querySelector("button").onclick();
  const [first, second] = walk(pane).filter(n => n.className === "experiment-row");
  assert.ok(!first.open && second.open && second.querySelector("summary").focused);
  query.value = "";
  query.oninput();
  assert.match(text(status), /4 \/ 4/);
  kind.value = "";
  kind.onchange();
  assert.match(text(status), /6 \/ 8/);
});

test("assertions keep complete citations only, reject stale versions and never link a mismatched full-text URL", () => {
  const panel = indexedEvidence().querySelector(".claim-index");
  assert.match(text(panel.querySelector("summary")), /2 条结论.*8 条证据/);
  assert.doesNotMatch(text(panel), /Stale revision|Missing source|过期证据|不存在的证据|空证据/);
  const [model, local] = walk(panel).filter(n => n.className === "claim-statement");
  assert.match(text(model), /模型综合 · 综合结论.*C1.*<script>test<\/script>.*C3.*Slow/);
  assert.equal(model.querySelector("script"), undefined);
  assert.deepEqual(walk(model).filter(n => n.tag === "a").map(n => n.url), [fact.url]);
  assert.match(text(local), /本地摘录 · 核对表格.*C7.*第 4 列.*Model Dataset/);
  const query = panel.querySelector(".claim-query");
  query.value = "摘要 c6";
  query.oninput();
  const list = panel.querySelector(".claim-matches");
  assert.equal(list.children.length, 1);
  assert.equal(list.querySelector("a").url, "https://arxiv.org/abs/2512.01002v2");
  query.value = "C3";
  query.oninput();
  assert.match(text(list), /局限.*Slow/);
  assert.equal(list.querySelector("a"), undefined);
});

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
