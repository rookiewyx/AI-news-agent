import {reportView} from "./reports.js";
import {createLibrary} from "./library.js";

const icons = {
  radar: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><path d="m12 12 7-7m-7 7v.1"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  stack: '<path d="m12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5M3 16l9 5 9-5"/>',
  bookmark: '<path d="M6 21V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v16l-6-4-6 4Z"/>',
  spark: '<path d="m11 3 2.4 6.6L20 12l-6.6 2.4L11 21l-2.4-6.6L2 12l6.6-2.4L11 3Zm8 1v4m-2-2h4"/>',
  activity: '<path d="M3 12h4l3-7 4 14 3-7h4"/>',
  settings: '<circle cx="12" cy="12" r="3"/><path d="M8 4.5 9 3h6l1 1.5 1.9.9 1.8.1 2 3.5-.8 1.6v2.8l.8 1.6-2 3.5-1.8.1-1.9.9-1 1.5H9l-1-1.5-1.9-.9-1.8-.1-2-3.5.8-1.6v-2.8l-.8-1.6 2-3.5 1.8-.1L8 4.5Z"/>',
  disk: '<rect x="3" y="4" width="18" height="15" rx="2"/><path d="M3 14h18m-13 2.5h.1m4 0h.1"/>',
  refresh: '<path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 8a7 7 0 0 1 12-2l2 6M4 12l2 6a7 7 0 0 0 12-2"/>',
  calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4m8-4v4"/>',
  download: '<path d="M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  file: '<path d="M6 3h8l4 4v14H6V3Zm8 0v5h4M9 13h6m-6 4h6"/>',
  cube: '<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Zm0 9v9m-8-13.5 8 4.5 8-4.5"/>',
  send: '<path d="m4 4 16 8-16 8 3-8-3-8Zm3 8h13"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 4 4"/>',
};
const labels = {brief: "每日简报", feed: "资讯库", saved: "我的收藏", assistant: "Agent 助手", reports: "专题研究", sources: "来源与运行记录", settings: "偏好设置"};
const categories = {models: "模型发布", papers: "研究论文", engineering: "Agent 与工程"};
const topics = ["Agent", "RAG", "推理", "多模态", "评测", "开源模型"];
const pageSize = 24;
const $ = (selector) => document.querySelector(selector);
const all = (selector) => [...document.querySelectorAll(selector)];
let workspace;
let current = "";
let query = "";
let category = "";
let collectionPending = false;
let chatPending = false;
let toastTimer;
let history = [];
const lists = {feed: {offset: 0, request: 0}, saved: {offset: 0, request: 0}};
const dateFormat = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", year: "numeric" });
const timeFormat = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

function node(tag, className, content) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (content !== undefined) element.textContent = content;
  return element;
}

function draw(element, name) {
  element.dataset.icon = name;
  element.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + icons[name] + "</svg>";
  return element;
}

function link(text, url, className) {
  const anchor = node("a", className, text);
  try {
    const parsed = new URL(url);
    if (["https:", "http:"].includes(parsed.protocol)) {
      anchor.href = parsed.href;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
    }
  } catch {
    // Keep the text visible when an upstream URL is malformed.
  }
  return anchor;
}

async function api(path, method = "GET", payload) {
  const options = {method, cache: "no-store"};
  if (payload !== undefined) {
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(payload);
  }
  const response = await fetch("/api/" + path, options);
  if (response.ok) return response.json();
  const result = await response.json().catch(() => ({}));
  throw new Error(typeof result.detail === "string" ? result.detail : "请求失败，请稍后重试");
}

function toast(message) {
  const output = $("#toast");
  output.textContent = message;
  output.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { output.hidden = true; }, 4400);
}

function dateText(value) {
  return value ? dateFormat.format(new Date(value)) : "日期未标注";
}

function articleCard(row) {
  const card = node("article", "article");
  const meta = node("div", "meta");
  meta.append(node("span", "pill " + row.category, categories[row.category]), node("span", "", row.source),
    node("span", "", "· " + dateText(row.published_at)));
  if (row.revision > 0) {
    const revision = row.updated_at ? " · 更新 " + dateText(row.updated_at) : "";
    meta.append(node("span", "", "· v" + row.revision + revision));
  }
  if (row.demo && current === "saved") meta.append(node("span", "", "· 历史样例"));
  const title = node("h3");
  title.append(link(row.title, row.url));
  const button = draw(node("button", "bookmark"), "bookmark");
  const setSaveLabel = () => {
    button.setAttribute("aria-pressed", String(row.saved));
    button.setAttribute("aria-label", row.saved ? "取消收藏" : "收藏");
    button.title = row.saved ? "取消收藏" : "收藏";
  };
  button.type = "button";
  setSaveLabel();
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const result = await api("bookmarks/" + encodeURIComponent(row.id), "PUT", {saved: !row.saved});
      row.saved = result.saved;
      const highlight = workspace?.digest.highlights.find((item) => item.id === row.id);
      if (highlight) highlight.saved = result.saved;
      setSaveLabel();
      toast(result.saved ? "已加入收藏" : "已取消收藏");
      if (current === "saved" && !result.saved) await loadList("saved", true);
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });
  card.append(meta, title, button);
  if (row.summary) card.append(node("p", "", row.summary));
  if (row.passage) {
    const {section, locator, url, text} = row.passage;
    const match = node("details", "body-match");
    match.append(node("summary", "", "正文命中 · " + section + " · " + locator),
                 node("div", "", text), link("定位原文", url, "more"));
    card.append(match);
  }
  const paper = library.paperButton(row);
  if (paper) card.append(paper);
  return card;
}

function renderBrief() {
  const {digest, preferences, refresh, sources} = workspace;
  $("#edition-date").textContent = dateText(digest.date) + " · " + digest.period;
  $("#article-count").textContent = digest.count;
  const successfulToday = sources.filter((source) => source.last_success_at?.startsWith(digest.date)).length;
  $("#source-count").textContent = refresh ? successfulToday + "/" + sources.length : sources.length;
  $("#source-unit").textContent = refresh ? "今日成功来源" : "已配置来源";
  const scheduled = preferences.schedule && workspace.schedule_enabled;
  $("#schedule-time").textContent = scheduled ? preferences.time : "已暂停";
  $("#schedule-unit").textContent = scheduled ? "北京时间" : "";
  $("#coverage").textContent = workspace.demo
    ? "历史样例 · 采集后可浏览实时资讯"
    : digest.period + " · 按关注主题优先排序";
  const cards = digest.highlights.map(articleCard);
  $("#highlights").replaceChildren(...(cards.length ? cards : [node("p", "empty", "当前简报范围没有可用资讯。可以查看资讯库，或重新采集。")]));
  $("#quick-model").textContent = workspace.model_enabled ? "DeepSeek Harness" : "本地检索模式";
  $("#model-info").textContent = workspace.model_enabled
    ? "已配置 DeepSeek Harness。运行记录会显示调用和证据校验结果。"
    : (workspace.agent_configuration_error || "当前使用本地全文检索。接入模型后可使用工具调用和通用问答。");
}

async function syncState() {
  const previous = workspace;
  workspace = await api("state");
  const status = $("#data-mode");
  const index = workspace.index;
  const stateNames = {disabled: "未启用", queued: "等待构建", building: "构建中", ready: "就绪", error: "异常，使用全文检索"};
  $("#index-status").textContent = "向量索引 · " + stateNames[index.state] + (index.total ? " · " + index.indexed + "/" + index.total + " 条（含历史样例）" : "");
  $("#report-hint").textContent = (workspace.demo ? "当前使用历史样例，不按日期筛选。" : "") +
    (workspace.model_enabled ? "生成或继续任务时，将主题和所选资料发送给模型核验。" : "未启用模型，将根据本地资料生成摘录。");
  status.replaceChildren(node("i"), document.createTextNode(workspace.demo ? "历史样例" : "实时资讯库"));
  status.classList.toggle("dim", workspace.demo);
  const button = $("#refresh");
  button.disabled = collectionPending || workspace.refreshing;
  button.querySelector("span").textContent = button.disabled ? "采集中…" : "采集资讯";
  const changed = !previous || previous.refresh?.time !== workspace.refresh?.time || previous.digest.date !== workspace.digest.date
    || JSON.stringify(previous.preferences) !== JSON.stringify(workspace.preferences);
  if (changed) renderBrief();
  if (current === "sources" && changed) await renderSources();
  if (current === "feed" && previous && changed) await loadList("feed", true);
  if (current === "settings" && !previous) renderSettings();
}

async function loadList(route, reset) {
  const list = $("#" + route + "-list");
  const more = $(route === "feed" ? "#load-more" : "#saved-more");
  const state = lists[route];
  const request = ++state.request;
  const offset = reset ? 0 : state.offset;
  const params = new URLSearchParams({saved: String(route === "saved"), limit: String(pageSize + 1), offset: String(offset)});
  if (route === "feed") {
    params.set("q", query);
    params.set("category", category);
  }
  more.disabled = true;
  try {
    const rows = await api("articles?" + params);
    if (request !== state.request) return;
    if (reset) list.replaceChildren();
    const cards = rows.slice(0, pageSize).map(articleCard);
    list.append(...cards);
    if (reset && !cards.length) {
      list.append(node("p", "empty", route === "saved" ? "暂无收藏。点击资讯旁的收藏图标保存。" : "没有找到匹配的资讯。试试其他关键词或类别。"));
    }
    state.offset = offset + cards.length;
    more.hidden = rows.length <= pageSize;
  } catch (error) {
    if (request === state.request) toast(error.message);
  } finally {
    if (request === state.request) more.disabled = false;
  }
}

const feedbackLabels = {helpful: "有帮助", irrelevant: "不相关", date: "日期错误", citation: "引文不符", other: "其他问题"};

function feedbackControls(container, runId) {
  const bar = node("div", "feedback");
  for (const [label, text] of Object.entries(feedbackLabels)) {
    const button = node("button", "", text);
    button.setAttribute("aria-pressed", "false");
    button.onclick = async () => {
      for (const item of bar.children) item.disabled = true;
      try {
        await api("runs/" + runId + "/feedback", "PUT", {label});
        for (const item of bar.children) item.setAttribute("aria-pressed", String(button === item));
        toast("已记录反馈 · " + text);
      } catch (error) {
        toast(error.message);
      } finally {
        for (const item of bar.children) item.disabled = false;
      }
    };
    bar.append(button);
  }
  container.append(bar);
}

function renderMetrics(metrics) {
  const title = node("small", "", "最近 " + metrics.runs + " 次问答与专题生成，按模型和提示词版本统计");
  const rows = metrics.groups.map(group => {
    const item = node("div", "metric-group");
    const stats = [group.runs + " 次运行", "P95 " + group.p95_ms + " ms", group.tokens + " tokens"];
    if (group.model) stats.push("模型回答 " + group.model_answers + "/" + group.runs);
    for (const [label, count] of Object.entries(group.feedback)) stats.push(feedbackLabels[label] + " " + count);
    item.append(node("strong", "", [group.snapshot ? "专题" : "问答", group.model || (group.prompt_version ? "本地检索" : "历史版本"), group.prompt_version].filter(Boolean).join(" · ")),
      node("span", "", stats.join(" · ")));
    return item;
  });
  $("#metrics").replaceChildren(title, ...rows);
}

async function renderSources() {
  if (!workspace) return;
  const sources = workspace.sources.map((source) => {
    const row = node("div", "row");
    const copy = node("div");
    copy.append(link(source.name, source.url), node("small", "", source.detail || source.url));
    if (source.last_success_at) copy.append(node("small", "", "上次成功 " + timeFormat.format(new Date(source.last_success_at))));
    if (workspace.schedule_enabled && workspace.preferences.schedule && source.retry_at?.startsWith(workspace.digest.date)) {
      copy.append(node("small", "", "预计补采 " + timeFormat.format(new Date(source.retry_at))));
    }
    const message = source.not_modified ? "内容未变化"
      : (source.state === "ok" ? "成功 · " + source.count + " 条" : (source.state === "error" ? "失败" : "待采集"));
    row.append(copy, node("span", "state " + source.state, message));
    return row;
  });
  $("#sources-list").replaceChildren(...sources);
  try {
    const [runs, metrics] = await Promise.all([api("runs"), api("metrics")]);
    renderMetrics(metrics);
    const items = runs.map((run) => {
      const item = node("details", "run-details");
      const details = run.details;
      const title = run.kind === "refresh"
        ? (details.trigger === "schedule" ? "定时采集" : "手动采集") + " · " + collectionCounts(details)
        : (details.runtime === "deepseek-harness" ? "DeepSeek Harness" : "Agent") + " · "
          + details.mode + " · " + details.citations + " 条引用";
      item.append(node("summary", "", timeFormat.format(new Date(run.time)) + " · " + title + " · " + details.duration_ms + " ms"));
      const info = node("ul");
      if (run.kind === "refresh") {
        for (const source of details.sources) {
          info.append(node("li", "", source.name + " · " + (source.state === "ok" ? source.count + " 条" : source.detail)));
        }
      } else {
        for (const entry of details.trace) {
          let note = Array.isArray(entry.tools) && entry.tools.length ? " · " + entry.tools.join(", ") : "";
          if (entry.lexical_hits !== undefined) {
            note += " · 关键词候选 " + entry.lexical_hits + " · 向量候选 " + entry.dense_hits;
            if (entry.passage_hits) note += " · 正文命中 " + entry.passage_hits + " 篇";
            if (entry.rerank_count) {
              const method = entry.reranker === "cross" ? "BGE 重排 " + entry.cross_count : "轻量重排 " + entry.rerank_count;
              note += " · " + method + " 条 " + entry.rerank_ms + " ms";
              if (entry.rerank_fallback) note += entry.rerank_fallback === "model_busy" ? "（模型忙）" : "（模型不可用）";
            }
            if (entry.dense_rejected) note += " · 语义相关性不足";
            if (entry.fallback) note += " · " + ({dense_disabled: "纯全文", index_warming: "构建中", dense_unavailable: "向量不可用"}[entry.fallback] || entry.fallback);
          }
          if (entry.memory_hits) note += " · 记忆匹配 " + entry.memory_hits + " 条";
          if (entry.total) note += " · 支持 " + entry.accepted + "/" + entry.total + " 条结论";
          info.append(node("li", "", entry.node + " · " + entry.ms + " ms" + note));
        }
        if (details.tokens) info.append(node("li", "", "模型用量 · " + details.tokens + " tokens"));
        if (details.usage && details.tokens) {
          const usage = details.usage;
          info.append(node("li", "", "输入 " + usage.input + " · 输出 " + usage.output + " · 缓存读取 " + usage.cache_read +
            " · 缓存写入 " + usage.cache_write + " · 未分类 " + usage.unknown));
        }
        if (details.feedback) info.append(node("li", "", "反馈 · " + feedbackLabels[details.feedback]));
        if (details.prompt_version) info.append(node("li", "", "提示词版本 · " + details.prompt_version));
        if (details.model_requests) info.append(node("li", "", "模型请求 · " + details.model_requests + " 次"));
        if (details.reason) info.append(node("li", "", details.reason));
      }
      item.append(info);
      return item;
    });
    $("#run-list").replaceChildren(...(items.length ? items : [node("p", "empty", "完成一次采集或提问后，记录会出现在这里。")]));
  } catch (error) {
    toast(error.message);
  }
}

function renderSettings() {
  if (!workspace) return;
  const form = $("#prefs-form");
  form.elements.schedule.checked = workspace.preferences.schedule;
  $("#schedule-note").textContent = workspace.schedule_enabled
    ? "服务运行期间按设定时间采集。失败来源会自动补采，补采时间可在来源页查看。"
    : "当前进程已禁用自动采集。偏好仍可保存，重启时启用调度后生效。";
  form.elements.time.value = workspace.preferences.time;
  const options = topics.map((topic) => {
    const label = node("label", "topic-option");
    const check = node("input");
    Object.assign(check, {type: "checkbox", name: "topic", value: topic, checked: workspace.preferences.topics.includes(topic)});
    label.append(check, document.createTextNode(topic));
    return label;
  });
  $("#topic-options").replaceChildren(...options);
}

const renderReports = reportView({api, node, link, dateText, timeFormat, toast});
const library = createLibrary({api, node, link, toast});
$("#manage-memory").onclick = () => library.openMemories();

function go() {
  const target = location.hash.slice(1);
  const view = Object.hasOwn(labels, target) ? target : "brief";
  if (current === view) return;
  current = view;
  for (const page of all("[data-view]")) page.hidden = page.dataset.view !== view;
  for (const item of all("[data-route]")) {
    if (item.dataset.route === view) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  $("#page-name").textContent = labels[view];
  document.title = labels[view] + " · 前沿雷达";
  if (view === "brief" && workspace) renderBrief();
  if (view === "feed" || view === "saved") void loadList(view, true);
  if (view === "sources") void renderSources();
  if (view === "reports") void renderReports();
  if (view === "settings") renderSettings();
  window.scrollTo(0, 0);
}

function message(role, content, detail = "", evidence = []) {
  const container = $("#messages");
  container.querySelector(".chat-placeholder")?.remove();
  const item = node("div", "message " + role);
  if (detail) item.append(node("small", "", detail));
  item.append(node("p", "", content));
  if (evidence.length) {
    const block = node("div", "citations");
    for (const entry of evidence) {
      block.append(link("[" + entry.number + "] " + entry.source + " · " + entry.title, entry.url));
      if (entry.passage) {
        const {section, locator, url} = entry.passage;
        block.append(link("定位正文 · " + section + " · " + locator, url));
      }
    }
    item.append(block);
  }
  container.append(item);
  container.scrollTop = container.scrollHeight;
  return item;
}

async function streamAnswer(payload, onEvent) {
  const response = await fetch("/api/assistant", {
    method: "POST",
    headers: {"Accept": "text/event-stream", "Content-Type": "application/json"},
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "请求失败，请稍后重试");
  }
  if (!response.headers.get("content-type")?.includes("text/event-stream")) return response.json();
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "", answer;
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += value;
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const data = frame.split("\n").find((line) => line.startsWith("data: "));
        if (!data) continue;
        const event = JSON.parse(data.slice(6));
        if (event.event === "done") answer = event.result;
        else onEvent(event);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (!answer) throw new Error("问答连接中断，请稍后重试");
  return answer;
}

async function ask(question, quick = false) {
  question = question.trim();
  if (!question || chatPending) return false;
  chatPending = true;
  const form = $("#chat-form");
  const mode = $("#chat-mode");
  if (quick) mode.value = "research";
  location.hash = "assistant";
  go();
  form.querySelector("button").disabled = true;
  mode.disabled = true;
  message("user", question);
  const pending = message("assistant", "正在检索与整理…");
  const status = pending.querySelector("p");
  const phases = {retrieving: "正在检索资讯…", tool_calling: "正在查询更多资料…", verifying: "正在核验证据…"};
  let streamed = "";
  try {
    const data = await streamAnswer({question, mode: mode.value, history}, (event) => {
      if (event.event === "token") {
        streamed += event.text;
        status.textContent = streamed;
      } else if (phases[event.event]) {
        status.textContent = phases[event.event];
      }
    });
    pending.remove();
    const runtime = data.runtime === "deepseek-harness" && data.mode === "模型回答" ? "DeepSeek Harness" : data.mode;
    const meta = [runtime, data.demo && mode.value === "research" ? "历史样例" : "", data.reason].filter(Boolean);
    const reply = message("assistant", data.answer, meta.join(" · "), data.evidence);
    if (data.personal_context?.length) reply.append(library.memoryPanel(data.personal_context));
    if (data.mode === "模型回答" || data.evidence.length) {
      const save = node("button", "save-note", "保存为记忆");
      save.type = "button";
      save.onclick = () => library.saveAnswer(question, data.answer);
      reply.append(save);
    }
    if (data.run_id) feedbackControls(reply, data.run_id);
    $("#messages").scrollTop = $("#messages").scrollHeight;
    history = [...history, {role: "user", content: question}, {role: "assistant", content: data.answer.slice(0, 3000)}].slice(-6);
  } catch (error) {
    pending.remove();
    message("assistant", error.message, "请求未完成");
  } finally {
    chatPending = false;
    form.querySelector("button").disabled = false;
    mode.disabled = false;
    if (current === "assistant") form.elements.question.focus();
  }
  return true;
}

for (const element of all("[data-icon]")) draw(element, element.dataset.icon);
window.addEventListener("hashchange", go);
$("#search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  query = event.currentTarget.elements.query.value.trim();
  void loadList("feed", true);
});
for (const button of all("button[data-category]")) {
  button.addEventListener("click", () => {
    category = button.dataset.category;
    for (const other of all("button[data-category]")) other.setAttribute("aria-pressed", String(other === button));
    void loadList("feed", true);
  });
}
$("#load-more").addEventListener("click", () => void loadList("feed", false));
$("#saved-more").addEventListener("click", () => void loadList("saved", false));
for (const button of all("[data-ask]")) button.addEventListener("click", () => void ask(button.dataset.ask, true));
for (const form of [$("#chat-form"), $("#quick-form")]) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const input = form.elements.question;
    if (!chatPending && input.value.trim()) {
      void ask(input.value, form.id === "quick-form");
      input.value = "";
    }
  });
}
$("#prefs-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = {topics: new FormData(form).getAll("topic"), schedule: form.elements.schedule.checked, time: form.elements.time.value};
  const submit = form.querySelector("button[type=submit]");
  submit.disabled = true;
  try {
    await api("preferences", "PUT", data);
    await syncState();
    renderSettings();
    toast("偏好已保存");
  } catch (error) {
    toast(error.message);
  } finally {
    submit.disabled = false;
  }
});
function collectionCounts(report) {
  return "新增 " + report.added + " 条" + (report.updated ? " · 更新 " + report.updated + " 条" : "");
}

$("#refresh").addEventListener("click", async () => {
  collectionPending = true;
  $("#refresh").disabled = true;
  $("#refresh span").textContent = "采集中…";
  try {
    const report = await api("refresh", "POST");
    toast(report.successful
      ? "采集完成 · " + collectionCounts(report) + " · " + report.successful + " 个来源成功"
      : "采集失败 · 请查看来源与运行记录");
  } catch (error) {
    toast(error.message);
  } finally {
    collectionPending = false;
    try { await syncState(); } catch (error) { toast(error.message); }
    if (!workspace?.refreshing) {
      $("#refresh").disabled = false;
      $("#refresh span").textContent = "采集资讯";
    }
  }
});

go();
syncState().catch((error) => toast(error.message));
setInterval(() => syncState().catch(() => {}), 12000);
