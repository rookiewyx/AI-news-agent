import {paperTitle} from "./papers.js";

// Keep the selection in the open page only. Each paper can appear in results and in a reference preview.
const maxPapers = 5;

function shorten(text, limit) {
  const chars = Array.from(text);
  return chars.length <= limit ? text : chars.slice(0, limit - 1).join("") + "…";
}

function comparisonRequest(selection, model) {
  const limit = Math.floor(145 / selection.size) - 2;
  const titles = [...selection.values()].map(text => shorten(text.replace(/[\x00-\x1f\x7f-\x9f]/g, " ").trim(), limit));
  return {topic: "论文对比 · " + titles.join(" / "), request_id: crypto.randomUUID(), days: 0,
    planner: "local", paper_ids: [...selection.keys()], synthesis: model ? "model" : "local"};
}

export function comparisonPicker({node, $, submit}) {
  const el = name => $("#compare-" + name);
  const selection = new Map();
  const model = el("model"), start = el("submit"), clear = el("clear"), notice = el("status");
  let sending = false, enabled = false, request;

  function sync(input) {
    input.checked = selection.has(input.dataset.compareId);
    input.disabled = sending || (!input.checked && selection.size >= maxPapers);
  }

  function render() {
    const count = selection.size;
    el("picker").hidden = !count;
    if (!count) el("details").open = false;
    el("count").textContent = "已选 " + count + " / " + maxPapers + " 篇";
    el("option").hidden = !enabled;
    model.disabled = sending || !enabled || count < 2;
    start.disabled = sending || count < 2;
    start.textContent = sending ? "提交中…" : "对比研究";
    clear.disabled = sending;
    const prompt = count === 1 ? "再选 1 篇即可对比。" : count === maxPapers ? "已选满 5 篇。" : "";
    el("hint").textContent = prompt + (enabled
      ? "默认在本地对比。勾选模型综合后，会将所选论文的方法与局限原文摘录发给已配置模型做综合和核验，可能计费。不发送笔记或收藏状态。"
      : "在本地对比，优先使用已解析的全文。");
    const items = [];
    for (const [id, raw] of selection) {
      const title = paperTitle(raw);
      const item = node("li");
      const text = node("span", "", title);
      text.title = title;
      const remove = node("button", "compare-remove", "移除");
      remove.type = "button";
      remove.setAttribute("aria-label", "移除 " + title);
      remove.disabled = sending;
      remove.onclick = () => {
        if (sending) return;
        selection.delete(id);
        changed();
      };
      item.append(text, remove);
      items.push(item);
    }
    el("selected").replaceChildren(...items);
    for (const input of $("#papers-list").querySelectorAll("input[data-compare-id]")) sync(input);
  }

  function changed() {
    request = null;
    model.checked = false;
    notice.textContent = "";
    render();
  }

  function checkbox(row) {
    const label = node("label", "compare-check"), input = node("input");
    input.type = "checkbox";
    input.autocomplete = "off";
    input.dataset.compareId = row.id;
    input.setAttribute("aria-label", "加入对比 " + paperTitle(row.title));
    sync(input);
    input.onchange = () => {
      if (sending || (input.checked && selection.size >= maxPapers)) return sync(input);
      if (input.checked) selection.set(row.id, row.title);
      else selection.delete(row.id);
      changed();
    };
    label.append(input, "加入对比");
    return label;
  }

  clear.onclick = () => {
    if (sending) return;
    selection.clear();
    changed();
  };
  model.checked = false;
  model.onchange = () => { request = null; notice.textContent = ""; };
  start.onclick = async () => {
    if (sending || selection.size < 2) return;
    sending = true;
    notice.textContent = "";
    render();
    try {
      // Reuse the same idempotency key if the server committed but its reply was lost.
      const useModel = enabled && model.checked;
      if (!request || (request.synthesis === "model") !== useModel) request = comparisonRequest(selection, useModel);
      await submit(request);
      selection.clear();
      request = null;
      model.checked = false;
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      sending = false;
      render();
    }
  };
  return {checkbox, setModelEnabled(value) {
    if (enabled === Boolean(value)) return;
    enabled = Boolean(value);
    changed();
  }};
}

function numberText(value, unit) {
  return String(value) + (unit && unit !== "%" ? " " : "") + (unit || "");
}

function resultText(result) {
  return result.metric && result.value !== "" && result.value != null
    ? [result.dataset, result.metric, numberText(result.value, result.unit)].filter(Boolean).join(" · ")
    : shorten(result.quote, 72);
}

const arxivAbstract = /^https:\/\/arxiv\.org\/abs\/(\d{4}\.\d{4,5})$/;

export function comparisonSourceUrl(source) {
  return arxivAbstract.test(source.url) && source.revision ? source.url + "v" + source.revision : source.url;
}

function evidenceUrl(fact, source) {
  // A frozen arXiv passage must point into this paper's version, even after the library changes.
  if (!fact.ordinal) return comparisonSourceUrl(source);
  const id = arxivAbstract.exec(source.url)?.[1];
  const ref = /^https:\/\/arxiv\.org\/(?:html|pdf)\/(\d{4}\.\d{4,5})(?:v([1-9]\d*))?(?:#[^\s]*)?$/.exec(fact.url);
  if (id && ref?.[1] === id && (!source.revision || Number(ref[2]) === source.revision)) return fact.url;
}

function excerpts(node, link, paper, source) {
  const panel = node("details", "compare-excerpts");
  panel.append(node("summary", "", "[" + paper.number + "] " + source.title));
  function item(label, fact) {
    if (!fact) return;
    const block = node("div", "compare-quote");
    const position = fact.ordinal
      ? [fact.section, fact.locator].filter(Boolean).join(" · ") || "正文第 " + fact.ordinal + " 段"
      : "摘要";
    const url = evidenceUrl(fact, source);
    block.append(node("strong", "", label), url ? link(position, url, "more") : node("small", "", position),
      node("blockquote", "", fact.quote));
    panel.append(block);
  }
  item("方法", paper.method);
  for (const result of paper.results) item("实验结果", result);
  item("局限", paper.limitation);
  if (paper.experiments?.length) {
    panel.append(node("p", "report-hint", "上方实验表包含该论文的 " + paper.experiments.length + " 行数据与原文。"));
  } else if (!paper.method && !paper.results.length && !paper.limitation) {
    panel.append(node("p", "report-hint", "未提取到相关原文，可在下方核对资料。"));
  }
  return panel;
}

function reveal(panel) {
  panel.open = true;
  panel.querySelector("summary").focus();
  panel.scrollIntoView({block: "nearest"});
}

function protocolChecks(panel, alignment, node, rows) {
  if (!alignment?.examples?.length) return;
  const detail = node("details", "compare-protocols");
  const {aligned, blocked, examples} = alignment;
  detail.append(node("summary", "", "核对实验条件 · 已对齐 " + aligned + " 对，未对齐 " + blocked + " 对"),
    node("p", "report-hint", "列出 " + examples.length + " 对示例，仅核对表中列明的条件。点选数值可查看表头和原行。"));
  const status = {match: "条件与数值一致", conflict: "条件一致，数值有分歧", blocked: "未对齐"};
  for (const pair of examples) {
    const line = node("div", "protocol-pair");
    line.append(node("strong", "", [status[pair.status], ...pair.reasons].join(" · ")));
    for (const point of [pair.left, pair.right]) {
      const target = rows.get(point.number + ":" + point.ordinal);
      const label = "[" + point.number + "] " + [point.model, point.dataset, point.metric,
        numberText(point.value, point.unit)].filter(Boolean).join(" · ");
      const jump = node(target ? "button" : "span", "compare-jump", label);
      if (target) {
        jump.type = "button";
        jump.onclick = () => reveal(target);
      }
      line.append(jump, node("small", "", [point.locator, "第 " + point.column + " 列",
        point.conditions.join(" · ") || "条件未注明"].filter(Boolean).join(" · ")));
    }
    detail.append(line);
  }
  panel.append(detail);
}

function claimIndex(section, data, sources, rows, node, link) {
  if (!data.claims?.length) return;
  const panel = node("details", "claim-index");
  const kinds = {method: "方法", result: "实验结果", experiment: "实验表", limitation: "局限"};
  const claims = data.claims.filter(c => sources.get(c.number)?.revision === c.revision);
  const byId = new Map(claims.map(c => [c.id, c]));
  const assertions = (data.assertions || []).filter(a => a.evidence.length && a.evidence.every(id => byId.has(id)));
  panel.append(node("summary", "", "逐条核对 · " + assertions.length + " 条结论 · " + claims.length + " 条证据"),
    node("p", "report-hint", "只检索本版已保存的摘录。可核对引用出处，结论仍需结合原文判断。"));
  const filters = node("div", "claim-filters");
  const query = node("input", "claim-query"), kind = node("select", "claim-kind");
  query.type = "search";
  query.maxLength = 100;
  query.placeholder = "检索摘录、数据集或指标";
  query.setAttribute("aria-label", "检索本版证据");
  kind.setAttribute("aria-label", "证据类型");
  for (const [value, label] of Object.entries({"": "全部证据", ...kinds})) {
    const option = node("option", "", label);
    option.value = value;
    kind.append(option);
  }
  filters.append(query, kind);
  const result = node("div", "claim-matches"), status = node("small", "claim-count");
  status.setAttribute("role", "status");
  function card(claim) {
    const source = sources.get(claim.number);
    const item = node("div", "compare-quote");
    const version = claim.revision ? "v" + claim.revision : "版本未知";
    const where = claim.ordinal ? [claim.section, claim.locator].filter(Boolean).join(" · ") : "摘要";
    const url = evidenceUrl(claim, source);
    item.append(node("strong", "", claim.id + " · [" + claim.number + "] " + version + " · " + kinds[claim.kind]),
      url ? link(where, url, "more") : node("small", "", where),
      node("p", "report-hint", source.title));
    const labels = [claim.model, claim.dataset, claim.metric, claim.value && numberText(claim.value, claim.unit),
      ...(claim.conditions || [])].filter(Boolean);
    if (labels.length) item.append(node("p", "", labels.join(" · ")));
    if (claim.kind === "experiment") {
      const target = rows.get(claim.number + ":" + claim.ordinal);
      const label = "第 " + claim.column + " 列 · " + claim.header_quote;
      const action = node(target ? "button" : "span", "compare-jump", label);
      if (target) {
        action.type = "button";
        action.onclick = () => reveal(target);
      }
      item.append(action);
    }
    item.append(node("blockquote", "", claim.quote));
    return item;
  }
  for (const assertion of assertions) {
    const line = node("details", "claim-statement");
    const from = assertion.origin === "model" ? "模型综合" : "本地摘录";
    line.append(node("summary", "", from + " · " + assertion.text));
    for (const id of assertion.evidence) line.append(card(byId.get(id)));
    panel.append(line);
  }
  function render(limit = 6) {
    const tokens = query.value.toLowerCase().split(/\s+/).filter(Boolean);
    const matches = claims.filter(c => {
      if (kind.value && c.kind !== kind.value) return false;
      const haystack = [c.id, kinds[c.kind], c.dataset, c.metric, c.model, c.value + c.unit,
        c.ordinal ? "全文" : "摘要", c.section, c.quote, ...(c.conditions || [])].join(" ").toLowerCase();
      return tokens.every(token => /^c\d+$/.test(token) ? c.id.toLowerCase() === token : haystack.includes(token));
    });
    result.replaceChildren(...matches.slice(0, limit).map(card));
    status.textContent = matches.length ? "显示 " + Math.min(limit, matches.length) + " / " + matches.length + " 条证据"
      : "本版没有匹配的证据，可更换关键词或类型。";
    if (matches.length > limit) {
      const more = node("button", "compare-jump", "显示更多证据");
      more.type = "button";
      more.onclick = () => render(limit + 6);
      result.append(more);
    }
  }
  query.oninput = kind.onchange = () => render();
  panel.append(filters, status, result);
  render();
  section.append(panel);
}

function evidenceAudit(panel, audit, node, rows) {
  const {counts, gaps, conflicts} = audit;
  const heading = node("div", "plan-header");
  heading.append(node("h3", "", "证据覆盖"), node("strong", "", audit.label));
  panel.dataset.level = audit.level;
  const totals = node("div", "audit-totals");
  for (const [key, label] of [["fulltext", "全文"], ["method", "方法"], ["result", "定量结果"], ["limitation", "局限"]]) {
    totals.append(node("span", "", label + " " + counts[key] + "/" + counts.papers + " 篇"));
  }
  panel.append(heading, totals);
  if (gaps.length) panel.append(node("p", "", "待补查或复核 · " + gaps.join("、")));
  for (const reason of audit.reasons) panel.append(node("p", "report-hint", reason));
  protocolChecks(panel, audit.alignment, node, rows);
  if (!conflicts.length) return;
  panel.append(node("h3", "", "待复核的数值分歧"),
    node("p", "report-hint", "点选数值核对原始表格。"));
  for (const conflict of conflicts) {
    const line = node("div", "audit-conflict");
    line.append(node("strong", "", [conflict.model, conflict.dataset, conflict.metric].join(" · ")),
      node("small", "", conflict.conditions.join(" · ")));
    for (const point of conflict.values) {
      const label = "[" + point.number + "] " + numberText(point.value, conflict.unit);
      const target = rows.get(point.number + ":" + point.ordinal);
      if (!target) {
        line.append(node("span", "", label));
        continue;
      }
      const jump = node("button", "", label);
      jump.type = "button";
      jump.setAttribute("aria-label", "查看实验原行 " + label + " " + conflict.metric);
      jump.onclick = () => reveal(target);
      line.append(jump);
    }
    panel.append(line);
  }
}

function experimentRows(section, papers, node, link, sources) {
  const index = new Map();
  const rows = papers.flatMap(p => (p.experiments || []).map(row => ({number: p.number, row})));
  if (!rows.length) return index;
  section.append(node("h3", "", "实验表数据"),
    node("p", "report-hint", "包含论文列出的基线模型。展开可核对表头、原行和评测条件。"));
  const group = node("div", "experiment-list");
  for (const {number, row} of rows) {
    const item = node("details", "experiment-row"), summary = node("summary");
    index.set(number + ":" + row.ordinal, item);
    const point = m => m.metric + " " + numberText(m.value, m.unit);
    summary.append(node("strong", "", "[" + number + "] " + row.model + " · " + (row.dataset || "数据集未标明")),
      node("span", "", row.metrics.map(point).join("　")));
    item.append(summary);
    if (row.conditions.length) item.append(node("p", "", row.conditions.join(" · ")));
    item.append(node("p", "report-hint", row.metrics.map(m => "第 " + m.column + " 列 " + point(m)).join("　")));
    for (const [label, url, quote] of [["表头", row.header_url, row.header_quote], ["原行", row.url, row.quote]]) {
      const address = evidenceUrl({ordinal: row.ordinal, url}, sources.get(number));
      const name = label + " · " + (label === "表头" ? row.header_locator : row.locator);
      item.append(address ? link(name, address, "more") : node("small", "", name),
        node("blockquote", "", quote));
    }
    group.append(item);
  }
  section.append(group);
  return index;
}

// Only direct edges already present in the frozen snapshot. Arrows run from citing to cited.
function citationMap(section, sources, edges, node) {
  if (!edges.length) return;
  const graph = node("div", "citation-map"), choices = node("div", "citation-choices");
  const connections = node("div", "citation-links");
  connections.setAttribute("aria-live", "polite");
  const buttons = new Map();
  const label = n => "[" + n + "] " + shorten(sources.get(n).title, 38);
  function show(number) {
    for (const [n, button] of buttons) button.setAttribute("aria-pressed", String(n === number));
    function column(title, related) {
      const col = node("div", "citation-column");
      col.append(node("small", "", title));
      for (const n of related) {
        const jump = node("button", "citation-neighbor", label(n));
        jump.type = "button";
        jump.onclick = () => { show(n); buttons.get(n).focus(); };
        col.append(jump);
      }
      if (!related.length) col.append(node("span", "", "暂无记录"));
      return col;
    }
    const from = edges.filter(e => e.to_number === number).map(e => e.from_number);
    const to = edges.filter(e => e.from_number === number).map(e => e.to_number);
    connections.dataset.incoming = String(Boolean(from.length));
    connections.dataset.outgoing = String(Boolean(to.length));
    connections.replaceChildren(column("引用它的论文", from), node("strong", "citation-center", label(number)),
      column("它引用的论文", to));
  }
  for (const [n, source] of sources) {
    const button = node("button", "citation-pivot", "[" + n + "]");
    button.type = "button";
    button.title = source.title;
    button.setAttribute("aria-label", "查看引用关系 " + label(n));
    button.onclick = () => show(n);
    choices.append(button);
    buttons.set(n, button);
  }
  show(edges[0].from_number);
  graph.append(node("p", "report-hint", "选择编号查看直接引用，仅包含本次选中的论文。"), choices, connections);
  section.append(graph);
}

export function appendComparison(preview, job, {node, link, dateText, opened = []}) {
  const {papers, timeline, references, shared_metrics, notes, audit} = job.comparison;
  const sources = new Map(job.sources.map(item => [item.number, {...item, title: paperTitle(item.title)}]));
  const section = node("section", "compare-report");
  const evidence = node("div");
  if (job.comparison.claims?.length) section.append(evidence);
  const auditPanel = node("section", "compare-audit");
  if (audit) section.append(auditPanel);
  const table = node("table", "compare-matrix");
  table.setAttribute("aria-label", "论文方法、实验结果与局限");
  const labels = ["论文", "方法", "实验结果", "局限"];
  const head = node("thead"), headings = node("tr"), body = node("tbody");
  for (const label of labels) {
    const heading = node("th", "", label);
    heading.scope = "col";
    headings.append(heading);
  }
  head.append(headings);
  const quotes = [];
  for (const paper of papers) {
    const source = sources.get(paper.number);
    const panel = excerpts(node, link, paper, source);
    panel.open = Boolean(opened[quotes.length]);
    quotes.push(panel);
    const row = node("tr"), heading = node("th");
    heading.scope = "row";
    const name = node("button", "compare-jump", "[" + paper.number + "] " + shorten(source.title, 48));
    name.title = "查看摘录 · " + source.title;
    name.type = "button";
    name.onclick = () => reveal(panel);
    heading.append(name, node("small", "", paper.has_fulltext ? "已解析全文" : source.summary ? "仅摘要" : "仅元数据"));
    row.append(heading);
    function cell(lines) {
      const field = node("td");
      field.dataset.label = labels[row.children.length];
      if (lines.length) for (const line of lines) field.append(node("div", "", line));
      else field.append(node("small", "", "未提取"));
      row.append(field);
    }
    cell(paper.method ? [shorten(paper.method.quote, 88)] : []);
    const findings = paper.results.map(resultText);
    if (paper.experiments?.length) findings.push("实验表 " + paper.experiments.length + " 行，见下方");
    cell(findings);
    cell(paper.limitation ? [shorten(paper.limitation.quote, 88)] : []);
    body.append(row);
  }
  table.append(head, body);
  section.append(node("h3", "", "论文对比"), node("p", "report-hint", "点选论文标题可查看完整摘录与原文位置。"), table);
  const hasTables = papers.some(p => p.experiments?.length);
  if (shared_metrics.length || !hasTables) section.append(node("h3", "", "共同实验指标"));
  if (shared_metrics.length) {
    section.append(node("p", "report-hint", "同一数据集和指标下的实验设置仍可能不同，请结合原文核对。"));
    for (const group of shared_metrics) {
      const line = node("div", "compare-metrics");
      line.append(node("strong", "", [group.dataset, group.metric].join(" · ")));
      for (const entry of group.values) {
        line.append(node("span", "", "[" + entry.number + "] " + numberText(entry.value, group.unit)));
      }
      section.append(line);
    }
  } else if (!hasTables) {
    section.append(node("p", "report-hint", "未找到数据集、指标及单位均匹配的实验数值。"));
  }
  const rows = experimentRows(section, papers, node, link, sources);
  claimIndex(evidence, job.comparison, sources, rows, node, link);
  if (audit) evidenceAudit(auditPanel, audit, node, rows);
  section.append(node("h3", "", "首发时间与引用关系"));
  const history = node("ol", "compare-timeline");
  for (const event of timeline) {
    const step = node("li");
    step.append(node("time", "", event.published_at ? dateText(event.published_at) : "日期未知"),
      node("span", "", "[" + event.number + "] " + sources.get(event.number).title));
    history.append(step);
  }
  section.append(history);
  citationMap(section, sources, references, node);
  const edges = references.map(ref => "[" + ref.from_number + "] 引用 [" + ref.to_number + "]");
  section.append(node("p", "compare-edges", edges.join("　") || "所选论文之间暂无已知的直接引用记录。"));
  for (const note of notes) section.append(node("p", "report-hint", note));
  section.append(node("h3", "", "逐篇原文摘录"), ...quotes);
  preview.append(section);
}
