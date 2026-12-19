import {reportView} from "./reports.js";
import {comparisonPicker} from "./comparison.js";
import {appendExecution, toolLabels} from "./execution.js";
import {createDialogue} from "./dialogue.js";
import {createBookmarks, createLibrary, modelStatus} from "./library.js";
import {paperView, appendPaperMetadata, articleTitle} from "./papers.js";
import {fulltextBatches} from "./fulltext.js";
import {improvementView, policyLabel} from "./improvement.js";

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
  book: '<path d="M12 6C9 4 6 4 2 5v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1Zm0 0v14"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c-5 5-5 13 0 18 5-5 5-13 0-18Z"/>',
  cube: '<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Zm0 9v9m-8-13.5 8 4.5 8-4.5"/>',
  send: '<path d="m4 4 16 8-16 8 3-8-3-8Zm3 8h13"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 4 4"/>',
};
const labels = {brief: "每日简报", feed: "资讯库", papers: "论文库", saved: "我的收藏", assistant: "Agent 助手", reports: "专题研究", sources: "来源与运行记录", settings: "偏好设置"};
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
const chatMode = $("#chat-mode");
const historySize = $("#chat-history");
const dialogue = createDialogue(Number(historySize.value));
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
    if (["https:", "http:"].includes(parsed.protocol) && !parsed.username && !parsed.password) {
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
  const error = new Error(typeof result.detail === "string" ? result.detail : "请求失败，请稍后重试");
  error.status = response.status;
  throw error;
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

function articleCard(row, selectPaper) {
  const card = node("article", "article");
  const meta = node("div", "meta");
  const sources = row.academic?.sources?.join(" · ") || row.source;
  meta.append(node("span", "pill " + row.category, categories[row.category]), node("span", "", sources),
    node("span", "", (row.source?.endsWith("· Hugging Face") ? "· 仓库创建 " : "· ") + dateText(row.published_at)));
  if (row.revision > 0) {
    const revision = row.updated_at ? " · 更新 " + dateText(row.updated_at) : "";
    meta.append(node("span", "", "· v" + row.revision + revision));
  }
  if (row.demo && current === "saved") meta.append(node("span", "", "· 历史样例"));
  const title = node("h3");
  title.append(link(articleTitle(row), row.url));
  const button = draw(node("button", "bookmark"), "bookmark");
  bindBookmark(button, row);
  card.append(meta, title, button);
  if (row.academic) appendPaperMetadata(card, row, node, link);
  if (row.summary) card.append(node("p", "", row.summary));
  if (row.passage) {
    const {section, locator, url, text} = row.passage;
    const match = node("details", "body-match");
    match.append(node("summary", "", "正文命中 · " + section + " · " + locator),
                 node("div", "", text), link("定位原文", url, "more"));
    card.append(match);
  }
  const paper = library.paperButton(row);
  if (selectPaper) {
    const actions = node("div", "paper-actions");
    actions.append(selectPaper(row));
    if (paper) {
      actions.append(paper);
      if (!row.demo) actions.append(batches.button(row, paper));
    }
    card.append(actions);
  } else if (paper) card.append(paper);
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
  const cards = digest.highlights.map(row => articleCard(row));
  $("#highlights").replaceChildren(...(cards.length ? cards : [node("p", "empty", "当前简报范围没有可用资讯。可以查看资讯库，或重新采集。")]));
  const runtime = runtimeName(workspace.agent_runtime);
  $("#quick-model").textContent = workspace.model_enabled ? runtime : "本地检索模式";
  $("#model-info").textContent = workspace.model_enabled
    ? "已配置 " + runtime + "。运行记录会显示调用和证据校验结果。"
    : (workspace.agent_configuration_error || "当前使用本地全文检索。接入模型后可使用工具调用和通用问答。");
}

function runtimeName(id) {
  if (id === "deepseek-native") return "DeepSeek 原生 HTTP";
  return id === "deepseek-harness" ? "DeepSeek Harness" : "Agent";
}

async function syncState(forceFeed = false) {
  const previous = workspace;
  workspace = await api("state");
  comparison.setModelEnabled(workspace.model_enabled);
  const status = $("#data-mode");
  const index = workspace.index;
  const stateNames = {disabled: "未启用", queued: "等待构建", building: "构建中", ready: "就绪", error: "异常，使用全文检索"};
  $("#index-status").textContent = "向量索引 · " + stateNames[index.state] + (index.total ? " · " + index.indexed + "/" + index.total + " 条（含历史样例）" : "");
  $("#report-hint").textContent = (workspace.demo ? "当前使用历史样例，不按日期筛选。" : "") +
    (workspace.model_enabled ? "上方主题任务会把主题和所选资料发送给模型生成和核验。" : "未启用模型，将根据本地资料生成摘录。") +
    "首次检索成功后锁定时间范围，继续任务会复用已完成步骤。";
  status.replaceChildren(node("i"), document.createTextNode(workspace.demo ? "历史样例" : "实时资讯库"));
  status.classList.toggle("dim", workspace.demo);
  const button = $("#refresh");
  button.disabled = collectionPending || workspace.refreshing;
  button.querySelector("span").textContent = button.disabled ? "采集中…" : "采集资讯";
  $("#model-refresh").disabled = button.disabled;
  $("#model-refresh").textContent = button.disabled ? "采集中…" : "补采模型来源";
  $("#model-status").textContent = modelStatus(workspace.sources, dateText);
  const changed = !previous || previous.refresh?.time !== workspace.refresh?.time || previous.digest.date !== workspace.digest.date
    || previous.demo !== workspace.demo || previous.digest.count !== workspace.digest.count
    || previous.sources.map(s => s.key).join() !== workspace.sources.map(s => s.key).join()
    || JSON.stringify(previous.preferences) !== JSON.stringify(workspace.preferences);
  if (changed) renderBrief();
  if (current === "sources" && changed) await renderSources();
  if (current === "feed" && (forceFeed === true || (previous && changed))) await loadList("feed", true);
  if (current === "papers" && previous && previous.refresh?.time !== workspace.refresh?.time) void papers.refresh();
  if (current === "reports" && previous && previous.refresh?.time !== workspace.refresh?.time) void reports.reload();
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
    if (reset) $("#model-coverage").hidden = category !== "models";
  }
  more.disabled = true;
  try {
    const rows = await api("articles?" + params);
    if (request !== state.request) return;
    if (reset) list.replaceChildren();
    const cards = rows.slice(0, pageSize).map(row => articleCard(row));
    list.append(...cards);
    if (reset && !cards.length) {
      const offer = route === "feed" && (category === "models" || (!category && query));
      if (offer) $("#model-coverage").hidden = false;
      const empty = offer ? "本地库暂无匹配结果。可补采模型来源后自动重查，或更换关键词。"
        : "没有找到匹配的资讯。试试其他关键词或类别。";
      list.append(node("p", "empty", route === "saved" ? "暂无收藏。点击资讯旁的收藏图标保存。" : empty));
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

function metricGroup(title, ...lines) {
  const item = node("div", "metric-group");
  item.append(node("strong", "", title), ...lines.map(line => node("span", "", line)));
  return item;
}

function usageText(usage) {
  return "输入 " + usage.input + " · 输出 " + usage.output + " · 缓存读取 " + usage.cache_read +
    " · 缓存写入 " + usage.cache_write + " · 未分类 " + usage.unknown;
}

function renderMetrics(metrics) {
  const title = node("small", "", "最近 " + metrics.runs + " 次问答与专题生成，按运行时、模型和提示词版本统计");
  const rows = metrics.groups.map(group => {
    const stats = [group.runs + " 次运行", group.p95_ms == null ? "暂无耗时" : "P95 " + group.p95_ms + " ms",
      group.tokens + " tokens"];
    if (group.first_content_p95_ms != null) stats.push("首段 P95 " + group.first_content_p95_ms + " ms");
    if (group.model) stats.push("模型回答 " + group.model_answers + "/" + group.runs);
    for (const [label, count] of Object.entries(group.feedback)) stats.push(feedbackLabels[label] + " " + count);
    const name = [group.snapshot ? "专题" : "问答", group.model && runtimeName(group.runtime),
      group.model || (group.prompt_version ? "本地检索" : "历史版本"),
      group.prompt_version].filter(Boolean).join(" · ");
    return metricGroup(name, stats.join(" · "));
  });
  $("#metrics").replaceChildren(title, ...rows);
}

const guardLabels = {accept: "通过", abstain: "拒答", empty: "无候选", browse: "范围浏览", untracked: "未记录"};
const guardReasons = {scope_only: "仅限定检索范围", no_candidates: "未找到候选资料", missing_target: "资料未覆盖全部指定对象或版本",
  low_support: "相关性不足", supported: "资料符合检索要求"};

async function loadWorkflowMetrics() {
  const panel = $("#workflow-metrics");
  try {
    const data = await api("metrics/workflows");
    const {guard, status} = data;
    const turns = Object.values(guard).reduce((sum, count) => sum + count, 0);
    const checks = Object.entries(guardLabels).map(([key, label]) => label + " " + guard[key]);
    const questions = metricGroup("最近 " + turns + " 次普通问答", checks.join(" · "));
    if (!data.jobs) {
      panel.replaceChildren(questions, metricGroup("专题执行", "创建专题后可查看步骤耗时、重试和模型用量。"));
      return;
    }
    const rate = data.replan_rate.toLocaleString("zh-CN", {style: "percent", maximumFractionDigits: 1});
    const states = {pending: "待运行", queued: "排队中", running: "运行中", paused: "已暂停",
      interrupted: "待继续", cancelled: "已取消", review: "待确认", approved: "已确认"};
    const counts = Object.keys(states).filter(key => status[key]).map(key => states[key] + " " + status[key]);
    const reports = metricGroup("最近创建的 " + data.jobs + " 个专题",
      counts.join(" · "),
      "失败 " + data.failed_steps + " 步 · 复用 " + data.reused + " 步 · 重试 " + data.retries +
      " 次 · 重规划 " + data.replans + " 次（" + data.replanned_jobs + " 个专题，占 " + rate + "）");
    const usage = metricGroup("专题模型用量 · " + data.model_requests + " 次请求 · " + data.tokens + " tokens",
      usageText(data.usage), "包含未完成专题已上报的用量，与运行概况中的专题用量有重叠。");
    const steps = node("details", "run-details");
    steps.append(node("summary", "", "各步骤耗时与重试明细"));
    const names = {search: "检索", freeze: "保存证据", draft: "生成草稿", verify: "核验"};
    const list = node("ul");
    for (const step of data.steps) {
      const latency = step.p95_ms == null ? "暂无耗时" : "P95 " + step.p95_ms + " ms";
      list.append(node("li", "", names[step.tool] + " · " + latency + " · 已结束 " + step.count + " 步 · 失败 " +
        step.failed + " 步 · 重试 " + step.retries + " 次 · 复用 " + step.reused + " 步 · 重规划 " + step.replans + " 次"));
    }
    steps.append(list, node("small", "report-hint", "P95 按已完成或失败步骤的累计执行耗时统计，包含重试。"));
    reports.append(steps);
    panel.replaceChildren(questions, reports, usage);
  } catch {
    panel.replaceChildren(node("p", "report-hint", "暂时无法读取问答检索与专题统计。"));
  }
}

async function renderSources() {
  if (!workspace) return;
  void loadImprovement();
  void loadWorkflowMetrics();
  const sources = workspace.sources.map((source) => {
    const row = node("div", "row");
    const copy = node("div");
    copy.append(link(source.name, source.url), node("small", "", source.detail || source.url));
    if (Number.isInteger(source.model_count)) {
      const label = source.registry ? " 个仓库" : " 条模型公告";
      const latest = source.registry ? "最近创建 " : "最近发布 ";
      copy.append(node("small", "", "本地 " + source.model_count + label +
        (source.latest_model_at ? " · " + latest + dateText(source.latest_model_at) : "")));
    }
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
        ? (details.trigger === "schedule" ? "定时采集" : details.trigger === "models" ? "模型补采" : "手动采集") + " · " + collectionCounts(details)
        : runtimeName(details.runtime) + " · "
          + details.mode + " · " + details.citations + " 条引用";
      item.append(node("summary", "", timeFormat.format(new Date(run.time)) + " · " + title + " · " + details.duration_ms + " ms"));
      const info = node("ul");
      if (run.kind === "refresh") {
        for (const source of details.sources) {
          info.append(node("li", "", source.name + " · " + (source.state === "ok" ? source.count + " 条" : source.detail)));
        }
      } else {
        if (Number.isFinite(details.first_content_ms)) {
          info.append(node("li", "", "首段内容 · " + details.first_content_ms + " ms"));
        }
        for (const entry of details.trace || []) {
          const tools = toolLabels(entry.tools);
          let note = tools.length ? " · " + tools.join("、") : "";
          if (entry.remaining_calls !== undefined) {
            const codes = {ok: "成功", no_results: "未命中", scope_conflict: "范围冲突", invalid_arguments: "参数无效",
              unknown_tool: "未知工具", permission_denied: "没有本轮权限", untrusted_content: "已隔离可疑资料",
              budget_exhausted: "次数已用完", evidence_limit: "证据已满",
              context_limit: "剩余上下文不足", store_busy: "检索忙碌", store_error: "检索失败",
              invalid_output: "证据格式异常", ledger_error: "编号保存失败"};
            note += " · " + (Object.hasOwn(codes, entry.status) ? codes[entry.status] : "未记录") + (entry.retryable ? "（可重试）" : "") +
              " · 命中 " + entry.hits + " 条 · 剩余 " + entry.remaining_calls + " 次";
            if (entry.reused) note += " · 复用编号 " + entry.reused + " 条";
          }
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
          if (entry.policy_id) {
            note += " · 策略 " + policyLabel(entry.policy_id);
            if (entry.policy_revision != null) note += "（变更号 " + entry.policy_revision + "）";
            if (entry.policy_fallback) note += " · 检索后端降级，本次使用标准检索";
            if (entry.extra_reads) note += " · 补查 " + entry.extra_reads + " 次";
          }
          if (entry.guard_decision) {
            note += " · 检索判定 " + (guardLabels[entry.guard_decision] || "未记录");
            if (guardReasons[entry.guard_reason]) note += "（" + guardReasons[entry.guard_reason] + "）";
            if (entry.guard_filtered) note += " · 已过滤 " + entry.guard_filtered + " 条";
          }
          if (entry.memory_hits) note += " · 记忆匹配 " + entry.memory_hits + " 条";
          if (entry.total) note += " · 支持 " + entry.accepted + "/" + entry.total + " 条结论";
          info.append(node("li", "", entry.node + " · " + entry.ms + " ms" + note));
        }
        if (details.tokens) info.append(node("li", "", "模型用量 · " + details.tokens + " tokens"));
        if (details.usage && details.tokens) info.append(node("li", "", usageText(details.usage)));
        if (details.feedback) info.append(node("li", "", "反馈 · " + feedbackLabels[details.feedback]));
        if (details.prompt_version) info.append(node("li", "", "提示词版本 · " + details.prompt_version));
        if (details.model_requests) info.append(node("li", "", "模型请求 · " + details.model_requests + " 次"));
        if (details.reason) info.append(node("li", "", details.reason));
      }
      item.append(info);
      appendExecution(item, node, details.execution, details.snapshot);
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

const reports = reportView({api, node, link, dateText, timeFormat, toast});
const comparison = comparisonPicker({node, $, submit: reports.compare});
const loadImprovement = improvementView({api, node, timeFormat, toast});
const bindBookmark = createBookmarks({api, toast, buttons: () => all("button.bookmark"), onChange: (id, saved) => {
  const highlight = workspace?.digest.highlights.find(item => item.id === id);
  if (highlight) highlight.saved = saved;
  if (current === "saved") return loadList("saved", true);
}});
const batches = fulltextBatches({api, node, $, onChange: () => papers.quality()});
const papers = paperView({api, node, $, dateText, batches, articleCard: row => articleCard(row, comparison.checkbox),
  onChange: () => syncState().catch(error => toast(error.message))});
const library = createLibrary({api, node, link, toast, onParseAttempt: () => {
  if (current === "papers") void papers.quality();
}});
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
  if (view === "papers") void papers.refresh();
  if (view === "sources") void renderSources();
  if (view === "reports") void reports.reload();
  if (view === "settings") renderSettings();
  window.scrollTo(0, 0);
}

function showDialogue() {
  const general = chatMode.value === "general";
  $("#messages").hidden = general;
  $("#general-messages").hidden = !general;
  return general ? $("#general-messages") : $("#messages");
}

function message(container, role, content, detail = "", evidence = []) {
  container.querySelector(".chat-placeholder")?.remove();
  const item = node("div", "message " + role);
  if (detail) item.append(node("small", "", detail));
  item.append(node("p", "", content));
  if (evidence.length) {
    const block = node("div", "citations");
    for (const entry of evidence) {
      block.append(link("[" + entry.number + "] " + entry.source + " · " + articleTitle(entry), entry.url));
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

async function ask(question, quick = false) {
  question = question.trim();
  if (!question || chatPending) return false;
  chatPending = true;
  const form = $("#chat-form");
  if (quick) chatMode.value = "research";
  const mode = chatMode.value;
  const messages = showDialogue();
  location.hash = "assistant";
  go();
  form.querySelector("button").disabled = true;
  chatMode.disabled = historySize.disabled = true;
  message(messages, "user", question);
  const pending = message(messages, "assistant", "正在检索与整理…");
  const status = pending.querySelector("p");
  const phases = {retrieving: "正在检索资讯…", tool_calling: "正在查询更多资料…", verifying: "正在核验证据…"};
  let streamed = "";
  try {
    const data = await dialogue.send(mode, question, (event) => {
      if (event.event === "token") {
        streamed += event.text;
        status.textContent = streamed;
      } else if (event.event === "reset") {
        streamed = "";
        status.textContent = "正在整理可用结果…";
      } else if (phases[event.event]) {
        status.textContent = phases[event.event];
      }
    });
    pending.remove();
    const runtime = data.mode === "模型回答" ? runtimeName(data.runtime) : data.mode;
    const meta = [runtime, data.demo && mode === "research" ? "历史样例" : "",
      data.execution?.security?.saved_scope ? "本轮不带入后续对话" : "", data.reason].filter(Boolean);
    const reply = message(messages, "assistant", data.answer, meta.join(" · "), data.evidence);
    appendExecution(reply, node, data.execution);
    if (data.memory_suggestion) {
      const remember = node("button", "save-note", "核对并记住偏好");
      remember.type = "button";
      remember.onclick = () => library.suggest(data.memory_suggestion);
      reply.append(remember);
    }
    if (data.personal_context?.length) reply.append(library.memoryPanel(data.personal_context));
    if (data.mode === "模型回答" || data.evidence.length) {
      const save = node("button", "save-note", "保存为记忆");
      save.type = "button";
      save.onclick = () => library.saveAnswer(question, data.answer);
      reply.append(save);
    }
    if (data.run_id) feedbackControls(reply, data.run_id);
    messages.scrollTop = messages.scrollHeight;
  } catch (error) {
    pending.remove();
    message(messages, "assistant", error.message, "请求未完成");
  } finally {
    chatPending = false;
    form.querySelector("button").disabled = false;
    chatMode.disabled = historySize.disabled = false;
    if (current === "assistant") form.elements.question.focus();
  }
  return true;
}

for (const element of all("[data-icon]")) draw(element, element.dataset.icon);
chatMode.addEventListener("change", showDialogue);
$("#rolling-summary").addEventListener("change", event => dialogue.setRolling(event.target.checked));
historySize.addEventListener("change", () => dialogue.setLimit(Number(historySize.value)));
showDialogue();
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

async function collect(models) {
  if (collectionPending) return;
  collectionPending = true;
  $("#refresh").disabled = true;
  $("#refresh span").textContent = "采集中…";
  $("#model-refresh").disabled = true;
  $("#model-refresh").textContent = "采集中…";
  try {
    const report = await api(models ? "refresh?scope=models" : "refresh", "POST");
    toast(report.successful
      ? "采集完成 · " + collectionCounts(report) + " · " + report.successful + "/" + report.sources.length + " 个来源成功"
      : "采集失败 · 请查看来源与运行记录");
  } catch (error) {
    toast(error.message);
  } finally {
    collectionPending = false;
    try { await syncState(true); } catch (error) { toast(error.message); }
    if (!workspace?.refreshing) {
      $("#refresh").disabled = false;
      $("#refresh span").textContent = "采集资讯";
      $("#model-refresh").disabled = false;
      $("#model-refresh").textContent = "补采模型来源";
    }
  }
}
$("#refresh").addEventListener("click", () => collect(false));
$("#model-refresh").addEventListener("click", () => collect(true));

go();
syncState().catch((error) => toast(error.message));
setInterval(() => syncState().catch(() => {}), 12000);
