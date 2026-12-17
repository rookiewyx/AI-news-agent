import {appendExecution} from "./execution.js";
import {appendComparison, comparisonSourceUrl} from "./comparison.js";
import {articleTitle, paperTitle} from "./papers.js";

function topicLabel(job) {
  return job.paper_ids && !job.deep && job.topic.startsWith("论文对比 · ") ? paperTitle(job.topic) : job.topic;
}

// All state that matters survives a reload on the server. Polling only reads status.
export function reportView({api, node, link, dateText, timeFormat, toast}) {
  const form = document.querySelector("#report-form");
  const list = document.querySelector("#report-list");
  const preview = document.querySelector("#report-preview");
  const tracking = document.querySelector("#watches-panel");
  let watches, setup;
  const {planner, days, topic} = form.elements;
  const brief = document.querySelector("#report-brief"), deep = document.querySelector("#report-deep");
  const placeholder = topic.placeholder;
  const plannerHint = document.querySelector("#planner-hint");
  const standardHint = plannerHint.textContent;
  let briefSettings;
  function updateMode() {
    if (deep.checked) {
      briefSettings ??= {days: days.value, planner: planner.value};
      days.value = "0";
      planner.value = "local";
    } else if (briefSettings) {
      days.value = briefSettings.days;
      planner.value = briefSettings.planner;
      briefSettings = undefined;
    }
    planner.disabled = days.disabled = deep.checked;
    topic.placeholder = deep.checked ? "例如 agent memory" : placeholder;
    plannerHint.hidden = deep.checked || planner.value === "local";
    plannerHint.textContent = planner.value === "team"
      ? "最多 3 名研究员并行检索，分别向模型发送子问题和候选摘录，再审查证据、汇总核验。额外调用计入专题预算。联网补采需另行确认。"
      : planner.value === "adaptive" ? "允许模型翻译检索词并分解子问题，仍按原始主题与时间检查资料。补采需另行确认。" : standardHint;
    document.querySelector("#report-hint").hidden = deep.checked;
    document.querySelector("#report-deep-hint").hidden = !deep.checked;
  }
  planner.onchange = brief.onchange = deep.onchange = updateMode;
  updateMode();
  const labels = {pending: "待运行", running: "运行中", interrupted: "待继续", review: "待确认", approved: "已确认"};
  const queueLabels = {queued: "排队中", running: "运行中", paused: "已暂停", cancelled: "已取消"};
  const labelFor = job => job.queue_position ? "排队第 " + job.queue_position + " 位" :
    queueLabels[job.queue_state] || labels[job.status];
  const active = job => ["queued", "running"].includes(job.queue_state) ||
    (!job.queue_state && job.status === "running");
  const reasons = {no_candidates: "未命中资料", missing_target: "缺少指定对象或版本", low_support: "资料相关性不足"};
  const stepLabels = {pending: "待执行", running: "执行中", done: "已完成", failed: "失败"};
  const countLabels = {search: "命中", freeze: "保存", verify: "引用"};
  let jobs = [], selected = "", busy = "", poll, version = 0, submission;
  function scope(job) {
    if (job.deep) return "本地论文库 · 全部时间" + (job.paper_ids?.length ? " · 自动选入 " + job.paper_ids.length + " 篇" : "");
    if (job.paper_ids?.length) {
      const mode = job.synthesis === "model" ? "已选模型综合" : "本地对比";
      return "选定 " + job.paper_ids.length + " 篇论文" + (job.mode ? "" : " · " + mode);
    }
    if (job.plan_demo || job.sources[0]?.demo) return "历史样例";
    if (job.plan_demo == null && !job.sources.length) return "待确定资料范围";
    return job.days ? "近 " + job.days + " 天" : "全部时间";
  }

  function renderRounds(job) {
    if (!job.deep || (!job.rounds?.length && !job.stop_reason)) return;
    const panel = node("section", "report-rounds");
    panel.append(node("h3", "", "检索与补查"));
    const rounds = node("ol");
    for (const round of job.rounds || []) {
      const item = node("li");
      item.append(node("strong", "", "第 " + round.number + " 轮 · " + round.focus),
        node("small", "", "新查 " + round.checked + " 篇 · 累计选入 " + round.selected + " 篇"));
      if (round.gaps.length) item.append(node("span", "", "待补查或复核 · " + round.gaps.join("、")));
      rounds.append(item);
    }
    panel.append(rounds);
    if (job.stop_reason) panel.append(node("p", "", "停止检索 · " + job.stop_reason));
    preview.append(panel);
  }

  function renderPlan(job) {
    const steps = job.steps || [];
    if (job.plan_note) preview.append(node("p", "report-hint", job.plan_note));
    if (!steps.length) {
      if (job.status === "running" || (busy === job.id && job.status === "pending")) {
        preview.append(node("p", "", "正在准备研究计划…"));
      }
      return;
    }
    const completed = steps.filter(step => step.status === "done").length;
    const plan = node("section", "report-plan");
    const header = node("div", "plan-header");
    const metrics = [{model: "模型规划", team: "并行研究", adaptive: "自适应规划"}[job.plan_source] || "本地规划"];
    if (job.planning_ms) metrics.push("规划耗时 " + job.planning_ms + " ms");
    if (job.planning_tokens) metrics.push(job.planning_tokens + " tokens");
    header.append(node("h3", "", "执行计划"), node("small", "", metrics.join(" · ")),
                  node("strong", "", completed + " / " + steps.length + " 步已完成"));
    const progress = node("progress");
    progress.max = steps.length;
    progress.value = completed;
    progress.setAttribute("aria-label", "研究步骤完成进度");
    const timeline = node("ol");
    for (const [index, step] of steps.entries()) {
      const row = node("li", "plan-step " + step.status);
      const body = node("div");
      const meta = [];
      if (step.hits != null && !step.replans?.length) {
        const label = job.deep && step.tool === "search" ? "检查" : countLabels[step.tool] || "共";
        meta.push(label + " " + step.hits + (job.deep ? " 篇" : " 条"));
      }
      if (step.guard_filtered) meta.push("过滤 " + step.guard_filtered + " 条");
      if (step.attempts > 1) meta.push("重试 " + (step.attempts - 1) + " 次");
      if (step.attempts && step.ms != null && ["done", "failed"].includes(step.status)) {
        meta.push((step.attempts > 1 ? "累计 " : "") + step.ms + " ms");
      }
      body.append(node("strong", "", step.label));
      if (step.query) body.append(node("span", "step-query", step.query));
      if (step.role_status) meta.push({selected: "已筛选", empty: "无支持", fallback: "本地筛选"}[step.role_status]);
      if (["team", "adaptive"].includes(job.planner) && job.status === "interrupted" &&
          step.tool === "search" && step.status === "failed" && job.queue_state !== "cancelled" && !active(job)) {
        const supplement = node("button", "button outline", "确认联网补采");
        supplement.type = "button";
        supplement.onclick = async () => {
          supplement.disabled = true;
          try {
            const request = {job: job.id, step: step.id};
            const offer = await api("papers/supplement", "POST", request);
            if (!window.confirm("将「" + offer.query + "」发送到 arXiv 和 OpenAlex，各检索至多 3 篇并入库。继续吗？")) return;
            const report = await api("papers/supplement", "POST", {...request, grant: offer.grant});
            const available = report.items.filter(item => /^https:\/\/arxiv\.org\/abs\//.test(item.url) && !item.paper);
            if (available.length && window.confirm("同时下载并解析以下论文全文？\n" + available.map(item => item.title).join("\n"))) {
              await api("papers/batches", "POST", {request_id: crypto.randomUUID(), paper_ids: available.map(item => item.id)});
              toast("已提交全文解析，请在论文库查看进度，完成后继续任务。");
            } else toast(report.items.length ? "补采已完成，可手动继续专题。" : "未找到论文，请检查检索词和来源。");
          } catch (error) { toast(error.message); }
          finally { supplement.disabled = false; }
        };
        body.append(supplement);
      }
      for (const change of step.replans || []) {
        const result = change.hits == null ? "" : " · 命中 " + change.hits + " 条";
        body.append(node("small", "replan-note", reasons[change.reason] + "，改用「" + change.query + "」" + result));
      }
      if (meta.length) body.append(node("small", "", meta.join(" · ")));
      if (step.error) body.append(node("p", "report-error", step.error));
      const stopped = ["paused", "cancelled"].includes(job.queue_state) && step.status === "failed";
      const state = stopped ? labelFor(job) : step.reused && step.status === "done" ? "已复用" : stepLabels[step.status];
      row.append(node("span", "step-number", index + 1), body, node("span", "step-status", state));
      timeline.append(row);
    }
    plan.append(header, progress, timeline);
    if (job.status === "interrupted" && job.queue_state !== "cancelled" && !active(job)) {
      if (job.deep && job.stop_reason && !job.paper_ids?.length) {
        if (!job.error) plan.append(node("p", "report-hint", "请补充相关论文或解析全文，继续时会从第一轮重新检索。"));
      } else if (completed) {
        const resume = busy === job.id ? "正在继续，" : "继续任务时";
        plan.append(node("p", "report-hint", resume + "会复用已完成的 " + completed + " 步。"));
      }
    }
    preview.append(plan);
  }

  function render() {
    form.querySelector("button").disabled = !!busy;
    const job = jobs.find(j => j.id === selected) || jobs[0];
    selected = job?.id || "";
    list.replaceChildren();
    const same = preview.dataset.job === selected;
    const keepOpen = same && preview.querySelector(".execution")?.open;
    const opened = same && job?.comparison ? Array.from(preview.querySelectorAll(".compare-excerpts"), item => item.open) : [];
    preview.dataset.job = selected;
    preview.replaceChildren();
    if (!job) {
      list.append(node("p", "report-hint", "暂时没有任务"));
      preview.append(node("h2", "", "研究计划与草稿"), node("p", "", "专题简报支持用「A vs B」分别查找两组资料。论文深度研究围绕一个主题补查证据。每完成一步就会保存结果。"));
      return;
    }
    for (const item of jobs) {
      const button = node("button", "report-item");
      button.type = "button";
      button.setAttribute("aria-pressed", String(item.id === selected));
      const label = (item.deep ? "深度研究 · " : "") + labelFor(item);
      button.append(node("strong", "", topicLabel(item)), node("small", "", label + " · " + timeFormat.format(new Date(item.created_at))));
      button.onclick = () => { selected = item.id; render(); };
      list.append(button);
    }
    const header = node("div", "section-header");
    header.append(node("h2", "", topicLabel(job)), node("span", "pill", labelFor(job)));
    const info = [scope(job), job.mode];
    if (!job.paper_ids && job.sources.length) info.push(job.sources.length + " 条资料");
    if (job.snapshot_at) info.push("取自 " + timeFormat.format(new Date(job.snapshot_at)));
    preview.append(header, node("small", "", info.filter(Boolean).join(" · ")));
    if (job.deep && !active(job) && job.queue_state !== "cancelled" &&
        (["review", "approved"].includes(job.status) || (job.status === "interrupted" && job.stop_reason))) {
      watches?.attach(preview, job, !!busy);
    }
    renderPlan(job);
    renderRounds(job);
    appendExecution(preview, node, job.execution, true);
    const panel = preview.querySelector(".execution");
    if (keepOpen && panel) panel.open = true;
    if (job.reason) preview.append(node("p", "report-hint", job.reason));
    if (job.error && !job.steps?.some(step => step.error === job.error)) {
      preview.append(node("p", "report-error", job.error));
    }
    if (job.answer) preview.append(node("div", "report-answer", job.answer));
    if (job.comparison) appendComparison(preview, job, {node, link, dateText, opened});
    if (job.sources.length) {
      preview.append(node("h3", "", "核对资料"));
      for (const entry of job.sources) {
        const source = node("details", "run-details");
        source.append(node("summary", "", "[" + entry.number + "] " + articleTitle(entry)));
        const dates = ["首发 " + dateText(entry.published_at)];
        if (entry.updated_at) dates.push("更新 " + dateText(entry.updated_at));
        if (entry.revision) dates.push("v" + entry.revision);
        const url = job.paper_ids ? comparisonSourceUrl(entry) : entry.url;
        source.append(node("small", "", dates.join(" · ")), node("p", "", entry.summary || "来源仅提供标题。"),
                      link("查看原文 · " + entry.source, url, "more"));
        if (entry.passage) {
          const {section, locator, text, url} = entry.passage;
          source.append(node("p", "", text), link("定位正文 · " + section + " · " + locator, url, "passage-link"));
        }
        preview.append(source);
      }
    }
    const actions = node("div", "report-actions");
    function actionButton(action, label, primary = false) {
      const button = node("button", "button" + (primary ? " primary" : ""), label);
      button.type = "button";
      button.disabled = !!busy;
      button.onclick = () => {
        if (action === "cancel") {
          const fee = job.deep ? "" : "已发出的模型请求仍可能计费。";
          if (!window.confirm("取消后无法继续本次任务。" + fee + "确定取消吗？")) return;
        }
        perform(job, action);
      };
      actions.append(button);
    }
    if (job.status === "approved") {
      const download = node("a", "button primary", "导出 Markdown");
      download.href = "/api/reports/" + job.id + "/export";
      actions.append(download);
    } else if (job.status === "review") {
      actionButton("approve", "确认这份草稿", true);
    } else if (job.queue_state === "cancelled") {
      preview.append(node("p", "report-hint", "如需重新研究，请新建任务。"));
    } else {
      if (active(job)) actionButton("pause", "暂停任务", true);
      else actionButton("enqueue", job.queue_state === "paused" || job.status === "interrupted" ? "继续任务" : "后台运行", true);
      actionButton("cancel", "取消任务");
    }
    preview.append(actions);
  }

  async function reload() {
    if (busy) return;
    const request = ++version;
    clearTimeout(poll);
    try {
      const result = await api("reports");
      if (request !== version) return;
      // The active item may just have finished outside the recent history window.
      if (selected && !result.some(item => item.id === selected)) {
        const id = selected;
        const prior = await api("reports/" + id);
        if (request !== version) return;
        if (selected === id) result.push(prior);
      }
      jobs = result;
      render();
    } catch (error) {
      toast(error.message);
    } finally {
      if (request === version && location.hash === "#reports" &&
          jobs.some(active)) {
        poll = setTimeout(reload, 2500);
      }
    }
  }

  async function perform(job, action) {
    if (busy) return;
    busy = job.id;
    selected = job.id;
    ++version;
    clearTimeout(poll);
    render();
    try {
      const result = await api("reports/" + job.id + "/" + action, "POST");
      // Keep this checkpoint visible even if the next list refresh is offline.
      jobs = jobs.map(item => item.id === result.id ? result : item);
      if (action === "enqueue" && active(result)) toast("任务已提交，可切换页面，稍后查看进度。");
    } catch (error) {
      toast(error.message);
    } finally {
      busy = "";
      render();
      await reload();
    }
  }

  // A failed enqueue leaves the saved task selected and can be retried from the report.
  async function create(request) {
    if (busy) throw new Error("正在处理其他研究任务，请稍后重试。");
    busy = "creating";
    ++version;
    clearTimeout(poll);
    render();
    let job;
    try {
      job = await api("reports", "POST", request);
      if (submission === request) submission = undefined;
    } catch (error) {
      busy = "";
      render();
      if (location.hash === "#reports" && jobs.some(active)) poll = setTimeout(reload, 2500);
      throw error;
    }
    busy = "";
    jobs = [job, ...jobs.filter(item => item.id !== job.id)];
    selected = job.id;
    if (request.paper_ids && location.hash === "#papers") location.hash = "#reports";
    if (job.status === "pending" && !job.queue_state) await perform(job, "enqueue");
    else { render(); await reload(); }
  }

  form.onsubmit = async (event) => {
    event.preventDefault();
    const subject = topic.value.trim();
    if (!subject || busy) return;
    const settings = deep.checked ? {deep: true, days: 0, planner: "local"} : {days: Number(days.value), planner: planner.value};
    if (submission?.topic !== subject || submission.deep !== settings.deep ||
        submission.days !== settings.days || submission.planner !== settings.planner) {
      submission = {topic: subject, ...settings, request_id: crypto.randomUUID()};
    }
    try {
      await create(submission);
    } catch (error) {
      toast(settings.deep && error.status === 422
        ? "请填写一个具体的技术主题，如 agent memory。多个主题可切换到专题简报。"
        : error.message);
    }
  };
  async function openReport(id) {
    if (busy) return toast("请等当前操作结束后再查看报告。");
    const previous = selected;
    selected = id;
    await reload(); // Fetch the selected report by ID if it has left the recent list.
    if (selected !== id) return;
    if (preview.dataset.job !== id) selected = previous;
    else if (location.hash === "#reports") {
      preview.focus();
      preview.scrollIntoView({block: "start"});
    }
  }

  async function showReports() {
    if (tracking) {
      // Old servers may still serve new .js files as text/plain on Windows.
      setup ??= import("./watches.js").then(({watchPanel}) => {
        watches = watchPanel({panel: tracking, api, node, timeFormat, toast, openReport, reloadReports: reload});
      }).catch(() => {
        document.querySelector("#watches-count").textContent = "暂不可用";
        document.querySelector("#watches-status").textContent = "持续跟踪暂不可用，请重启服务后刷新页面。";
        document.querySelector("#watches-refresh").disabled = true;
      });
      await setup;
    }
    await Promise.all([reload(), watches?.reload()]);
  }
  return {reload: showReports, compare: create};
}
