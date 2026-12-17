// Plain-text labels only. Keep source records and verbatim evidence unchanged.
const symbols = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ε", varepsilon: "ϵ", zeta: "ζ",
  eta: "η", theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ", lambda: "λ", mu: "μ", nu: "ν",
  xi: "ξ", omicron: "ο", pi: "π", varpi: "ϖ", rho: "ρ", varrho: "ϱ", sigma: "σ", varsigma: "ς",
  tau: "τ", upsilon: "υ", phi: "φ", varphi: "ϕ", chi: "χ", psi: "ψ", omega: "ω",
  Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π", Sigma: "Σ",
  Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  times: "×", cdot: "·", pm: "±", infty: "∞", to: "→", rightarrow: "→", leq: "≤", geq: "≥",
};
const scripts = {
  "^": "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻ⁱʲᵏˡᵐⁿᵗˣ",
  "_": "₀₁₂₃₄₅₆₇₈₉₊₋ᵢⱼₖₗₘₙₜₓ",
};

// Only short, delimited inline expressions. Avoid escaped dollars, prices and display math.
const inline = /(?<![\\$])\$(?![\s$])([^$\r\n]{1,96})(?<![\\\s])\$(?!\$)|(?<!\\)\\\(([^$\r\n]{1,96}?)\\\)/g;

export function articleTitle({category, title}) {
  return category === "papers" ? paperTitle(title) : title;
}

export function paperTitle(title = "") {
  return title.replace(inline, (original, dollars, parentheses) => {
    const expression = dollars ?? parentheses;
    if (!/^[a-zA-Z0-9\\{}^_., +/()=-]+$/.test(expression)) return original;
    const label = expression.replace(/\\([A-Za-z]+)|([_^])(?:\{([\d+ijklmntx-]+)\}|([\d+ijklmntx-]))/g,
      (token, name, mark, group, single) => {
        if (name) return Object.hasOwn(symbols, name) ? symbols[name] : token;
        return [...(group || single)].map(c => scripts[mark]["0123456789+-ijklmntx".indexOf(c)]).join("");
      });
    // An unknown macro or unsupported script keeps the entire expression intact.
    if (/[\\{}^_]/.test(label) || (label === expression && !/^[a-zA-Z]$/.test(label))) return original;
    return label;
  });
}

// The two search forms intentionally share neither inputs nor saved query text.
const fields = {"cs.AI": "人工智能", "cs.CL": "自然语言处理", "cs.LG": "机器学习",
  "cs.IR": "信息检索", "cs.MA": "多智能体", "cs.SE": "软件工程", "cs.CV": "计算机视觉"};
const reviews = {accepted: "已录用", rejected: "未录用", withdrawn: "已撤稿", desk_rejected: "编辑初审未通过"};
const providers = ["arxiv", "openreview", "openalex"];

function httpsUrl(value) {
  if (!value) return;
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.port && !url.username && !url.password) return url;
  } catch {
    // Ignore malformed provider links without hiding the paper.
  }
}

function projectUrl(value) {
  const url = httpsUrl(value);
  if (url && ["github.com", "gitlab.com"].includes(url.hostname) && /^\/[\w.-]+\/[\w.-]+\/?$/.test(url.pathname)) {
    return url.origin + url.pathname;
  }
}

function paperUrl(value) {
  const url = httpsUrl(value);
  if (!url) return;
  const {hostname, pathname, origin, searchParams} = url;
  if ((hostname === "arxiv.org" && /^\/abs\/\d{4}\.\d{4,5}(v\d+)?$/.test(pathname))
      || (hostname === "huggingface.co" && /^\/papers\/\d{4}\.\d{4,5}(v\d+)?$/.test(pathname))
      || (hostname === "openalex.org" && /^\/W\d+$/.test(pathname))
      || (hostname === "doi.org" && /^\/10\.\d{4,9}\/.+$/.test(pathname))) {
    return origin + pathname;
  }
  const id = searchParams.get("id");
  if (hostname === "openreview.net" && pathname === "/forum" && id && /^[\w-]+$/.test(id)) {
    return origin + pathname + "?id=" + id;
  }
}

export function appendPaperMetadata(card, row, node, link) {
  const {authors, venue, year, review_status, citation_count, categories,
    arxiv_id, doi, openalex_id, openreview_id, code_url} = row.academic;
  if (authors?.length) {
    const byline = node("div", "paper-authors", authors.slice(0, 3).join("、") + (authors.length > 3 ? " 等" : ""));
    if (authors.length > 3) byline.title = authors.join("、");
    card.append(byline);
  }
  const info = [venue, year, Object.hasOwn(reviews, review_status) && reviews[review_status],
    Number.isSafeInteger(citation_count) && "被引 " + citation_count + " 次", categories?.join(" · ")].filter(Boolean);
  const metadata = node("div", "paper-metadata");
  if (info.length) metadata.append(node("span", "", info.join(" · ")));
  const destinations = new Map();
  for (const source of row.academic.links || []) {
    const url = paperUrl(source.url);
    if (!url || !source.source) continue;
    const previous = destinations.get(url);
    destinations.set(url, previous ? previous + " / " + source.source : source.source);
  }
  function addIdentifier(label, url) {
    if (!destinations.has(url)) destinations.set(url, label);
  }
  if (arxiv_id && /^\d{4}\.\d{4,5}$/.test(arxiv_id)) {
    addIdentifier("arXiv " + arxiv_id, "https://arxiv.org/abs/" + arxiv_id);
  }
  if (doi && /^10\.\d{4,9}\/\S+$/i.test(doi)) {
    addIdentifier("DOI", "https://doi.org/" + doi.split("/").map(encodeURIComponent).join("/"));
  }
  if (openalex_id && /^W\d+$/.test(openalex_id)) addIdentifier("OpenAlex", "https://openalex.org/" + openalex_id);
  if (openreview_id && /^[\w-]+$/.test(openreview_id)) {
    addIdentifier("OpenReview", "https://openreview.net/forum?id=" + openreview_id);
  }
  for (const [url, label] of destinations) metadata.append(link(label, url, "more"));
  const code = projectUrl(code_url);
  if (code) metadata.append(link("项目代码", code, "more"));
  if (metadata.children.length) card.append(metadata);
  if (row.reasons?.length) card.append(node("div", "paper-reasons", "推荐依据 · " + row.reasons.join(" · ")));
}

function status(element, message = "", error = false) {
  element.textContent = message;
  element.classList.toggle("papers-error", error);
}

function coverage(container, data, node, dateText) {
  const {total, dated, with_authors, with_doi, with_fulltext, sources, latest_seen_at, overlap} = data;
  container.replaceChildren();
  if (!total) {
    container.append(node("p", "papers-hint", "暂无入库论文。可以采集资讯，或按关键词联网检索。"));
    return;
  }
  const lastSeen = latest_seen_at ? " · 最近入库 " + dateText(latest_seen_at) : "";
  container.append(node("p", "papers-hint", "今日新增 " + data.today_added + " 篇" + lastSeen));
  for (const [label, count] of [["已知首发日期", dated], ["作者信息", with_authors], ["DOI", with_doi], ["已解析全文", with_fulltext]]) {
    const row = node("div", "papers-ratio");
    const bar = node("progress");
    bar.max = total;
    bar.value = count;
    bar.setAttribute("aria-label", label);
    row.append(node("span", "", label), node("b", "", count + " / " + total), bar);
    container.append(row);
  }
  const sourceList = node("details", "papers-sources");
  sourceList.append(node("summary", "", "采集明细 · 多源收录 " + overlap + " 篇"));
  const table = node("table");
  function addRow(tag, ...values) {
    const row = node("tr");
    row.append(...values.map(v => node(tag, "", v)));
    table.append(row);
  }
  addRow("th", "来源", "收录", "独有");
  for (const source of sources) addRow("td", source.name, source.count, source.unique);
  sourceList.append(table, node("p", "papers-hint", "同一论文可被多个来源收录。独有指仅在该来源发现的论文。"));
  const last = data.last_import;
  if (last) sourceList.append(node("p", "papers-hint", "最近一批 · 收到 " + last.raw + " 篇，匹配 " +
    last.matched + " 篇，批内重复 " + last.duplicates + " 篇（" + (100 * last.duplicates / last.raw).toFixed(1) +
    "%），跳过 " + last.skipped + " 篇，耗时 " + last.duration_ms + " ms。"));
  if (data.parse?.attempts) sourceList.append(node("p", "papers-hint", "全文解析成功 " +
    data.parse.successes + " / " + data.parse.attempts + " 次，未计入缓存命中。"));
  container.append(sourceList);
}

export function paperView({api, node, articleCard, $, dateText, onChange, batches}) {
  const el = name => $("#papers-" + name);
  const list = el("list"), feedback = el("status"), more = el("more");
  let online = false, busy = false, saving = false, backfillable = 0;
  let localRequest = 0, qualityRequest = 0, offset = 0, next = null;
  let appliedQuery = "", loadingLocal = false;
  let filters = [], subscriptions = [], changed = false;
  const selected = choices => choices.filter(input => input.checked).map(input => input.value);
  if (globalThis.matchMedia?.("(max-width: 1000px)").matches) el("quality").open = false;

  function options(container, available, checked) {
    container.replaceChildren();
    return available.map(key => {
      const label = node("label");
      const input = node("input");
      Object.assign(input, {type: "checkbox", value: key, checked: checked.includes(key)});
      label.append(input, key + (Object.hasOwn(fields, key) ? " " + fields[key] : ""));
      container.append(label);
      return input;
    });
  }

  function updateDisabled() {
    el("backfill").disabled = busy || !backfillable;
    el("online-options").disabled = busy;
    el("rss-options").disabled = saving || !subscriptions.length;
    el("local").disabled = el("online").disabled = busy;
    more.disabled = busy;
  }

  async function quality() {
    const request = ++qualityRequest;
    status(el("quality-status"), "正在读取论文统计…");
    el("retry").hidden = true;
    try {
      const data = await api("papers/quality");
      if (request !== qualityRequest) return;
      status(el("quality-status"));
      el("total").textContent = data.total + " 篇";
      coverage(el("coverage"), data, node, dateText);
      backfillable = data.backfillable;
      el("backfill-area").hidden = !data.missing_dates;
      el("missing").textContent = data.missing_dates + " 篇缺少首发日期。" + (backfillable
        ? "可补查 " + backfillable + " 篇，本次会向 arXiv 发送最多 " + Math.min(backfillable, 20) + " 个论文编号。"
        : "暂无可用的 arXiv 编号。");
      el("backfill").hidden = !backfillable;
      if (!filters.length) filters = options(el("fields-list"), data.categories, []);
      if (!changed && !saving) {
        subscriptions = options(el("rss-list"), data.categories, data.subscriptions);
        el("rss-count").textContent = data.subscriptions.length + " 门学科";
      }
    } catch (error) {
      if (request !== qualityRequest) return;
      status(el("quality-status"), error.message, true);
      el("retry").hidden = false;
    } finally {
      if (request === qualityRequest) updateDisabled();
    }
  }

  function referencePreview(reference) {
    const entry = node("details", "paper-reference");
    const preview = node("div");
    const notice = node("div", "papers-hint");
    notice.setAttribute("role", "status");
    entry.append(node("summary", "", paperTitle(reference.title)), notice, preview);
    let loading = false;
    entry.ontoggle = async () => {
      if (!entry.open || loading || preview.children.length) return;
      loading = true;
      status(notice, "正在读取本地论文…");
      try {
        const data = await api("papers/browse", "POST", {query: reference.id, sort: "relevance", offset: 0, limit: 1});
        const paper = data.items.find(item => item.id === reference.id);
        if (!paper) throw new Error("本库未找到对应论文。");
        // Keep the preview one level deep, including in circular citation chains.
        preview.append(articleCard({...paper, url: paperUrl(paper.url) || paperUrl(reference.url) || ""}));
        status(notice);
      } catch (error) {
        status(notice, error.message + " 收起后可重新展开重试。", true);
      } finally {
        loading = false;
      }
    };
    return entry;
  }

  function show(items, append, empty) {
    if (!append) list.replaceChildren();
    for (const item of items) {
      const card = articleCard(item);
      const references = item.academic?.related?.slice(0, 5);
      if (references?.length) {
        const block = node("details", "paper-references");
        block.append(node("summary", "", "本库收录的参考文献 · " + references.length + " 篇"),
          ...references.map(referencePreview));
        card.append(block);
      }
      list.append(card);
    }
    if (!list.children.length) list.append(node("p", "empty", empty));
  }

  async function browse(reset = true) {
    if (online || (!reset && (loadingLocal || more.hidden))) return;
    loadingLocal = true;
    const request = ++localRequest;
    const query = reset ? el("query").value.trim() : appliedQuery;
    const payload = {query, sort: el("sort").value, offset: reset ? 0 : offset, limit: 12};
    more.hidden = true;
    status(feedback, "正在检索本地论文…");
    try {
      const data = await api("papers/browse", "POST", payload);
      if (request !== localRequest) return;
      show(data.items, !reset, query ? "未找到匹配的本地论文。可切换到联网检索，手动输入关键词补充资料。"
        : "论文库暂无记录。试试联网检索，或选择 arXiv 订阅学科后采集资讯。");
      offset = payload.offset + data.items.length;
      appliedQuery = query;
      status(feedback, (query ? "「" + query + "」 · " : "") + "已显示 " + offset + " 篇");
      more.hidden = !data.has_more;
    } catch (error) {
      if (request !== localRequest) return;
      status(feedback, error.message, true);
      if (reset) list.replaceChildren();
      else more.hidden = false;
    } finally {
      if (request === localRequest) loadingLocal = false;
    }
  }

  function providerResults(data, page) {
    status(feedback, "第 " + page + " 页 · 匹配 " + data.matched + " 篇 · 新增 " + data.added + " 篇 · 更新 " + data.updated + " 篇");
    if (data.skipped) feedback.append(node("div", "papers-error",
      "有 " + data.skipped + " 条记录的论文编号存在冲突，已跳过以保护原有资料。"));
    for (const source of data.sources) {
      const ok = source.state === "ok";
      const outcome = ok ? source.count + " 篇" : (source.detail || "请求失败");
      feedback.append(node("div", ok ? "papers-source" : "papers-error", source.name + " · " + outcome));
    }
  }

  async function search(payload) {
    if (!online || busy) return;
    if (!payload.providers.length) return status(feedback, "请至少选择一个检索平台。", true);
    if (Array.from(payload.query).length < 2) return status(feedback, "请至少输入两个字符。", true);
    busy = true;
    if (payload.page === 1) {
      next = null;
      more.hidden = true;
      list.replaceChildren();
    }
    updateDisabled();
    status(feedback, "正在检索并写入本地论文库…");
    try {
      const data = await api("papers/search", "POST", payload);
      providerResults(data, payload.page);
      const ok = data.sources.some(s => s.state === "ok");
      if (!ok && payload.page > 1) {
        feedback.append(node("div", "papers-error", "本页查询失败，仍显示上一页，可重试。"));
        feedback.scrollIntoView({block: "nearest"});
        return;
      }
      show(data.items, false, ok
        ? "本页没有匹配的论文。可调整关键词或更换平台。" : "所选平台均未返回可用结果，请根据上方提示重试。");
      const page = payload.page + 1;
      next = data.has_more && page <= 10 ? {...payload, page} : null;
      more.hidden = !next;
      more.textContent = "检索第 " + page + " 页并入库";
      if (payload.page > 1) feedback.scrollIntoView({block: "nearest"});
      await quality();
      await onChange();
    } catch (error) {
      status(feedback, error.message + (payload.page > 1 ? " 仍显示上一页，可重试。" : ""), true);
      if (payload.page > 1) feedback.scrollIntoView({block: "nearest"});
    } finally {
      busy = false;
      updateDisabled();
    }
  }

  function resetOnline() {
    next = null;
    more.hidden = true;
    list.replaceChildren();
    status(feedback);
    el("fields").hidden = !el("arxiv").checked;
    el("alex-hint").hidden = !el("openalex").checked;
    const count = selected(filters).length;
    el("field-count").textContent = count ? "已选 " + count + " 门" : "不限";
  }

  function switchMode(useNetwork) {
    if (online === useNetwork || busy) return;
    online = useNetwork;
    ++localRequest;
    el("local").setAttribute("aria-pressed", String(!online));
    el("online").setAttribute("aria-pressed", String(online));
    el("local-form").hidden = el("sort-label").hidden = online;
    el("online-form").hidden = !online;
    el("results-title").textContent = online ? "联网检索结果" : "本地论文";
    if (online) {
      resetOnline();
      el("web-query").focus();
    } else {
      list.replaceChildren();
      more.textContent = "显示更多";
      return browse();
    }
  }

  el("local").onclick = () => switchMode(false);
  el("online").onclick = () => switchMode(true);
  el("local-form").onsubmit = event => { event.preventDefault(); return browse(); };
  el("sort").onchange = () => browse();
  el("online-form").oninput = resetOnline;
  el("online-form").onsubmit = event => {
    event.preventDefault();
    return search({query: el("web-query").value.trim(), providers: providers.filter(p => el(p).checked),
      categories: el("arxiv").checked ? selected(filters) : [], page: 1, limit: 10});
  };
  more.onclick = () => online ? next && search(next) : browse(false);
  el("retry").onclick = quality;
  el("backfill").onclick = async () => {
    if (busy || !backfillable) return;
    busy = true;
    updateDisabled();
    const notice = el("backfill-status");
    status(notice, "正在按论文编号查询首发日期…");
    try {
      const data = await api("papers/backfill", "POST", {});
      const failed = data.sources.find(s => s.state === "error");
      status(notice, failed ? failed.detail || "暂时无法补查" : "本批补齐 " + data.filled + " 篇首发日期。", !!failed);
      await quality();
      if (!online) await browse();
      await onChange();
    } catch (error) {
      status(notice, error.message, true);
    } finally {
      busy = false;
      updateDisabled();
    }
  };
  el("rss-list").onchange = () => {
    changed = true;
    status(el("rss-status"), "更改尚未保存。");
  };
  el("subscriptions").onsubmit = async event => {
    event.preventDefault();
    if (saving) return;
    const categories = selected(subscriptions);
    const notice = el("rss-status");
    if (!categories.length) return status(notice, "至少保留一门学科。", true);
    saving = true;
    updateDisabled();
    status(notice, "正在保存…");
    try {
      const saved = await api("papers/subscriptions", "PUT", {categories});
      changed = false;
      el("rss-count").textContent = saved.categories.length + " 门学科";
      status(notice, "订阅已保存，下次采集生效。");
      await onChange();
    } catch (error) {
      status(notice, error.message, true);
    } finally {
      saving = false;
      updateDisabled();
    }
  };

  return {quality, refresh: () => Promise.all([quality(), !online && browse(), batches?.reload()])};
}
