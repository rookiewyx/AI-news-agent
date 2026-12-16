const policyLabels = {standard: "标准检索", coverage: "多目标覆盖", precision: "中文专名核对", aliases: "术语补查"};

export function policyLabel(id) {
  return id.split("+").map(key => policyLabels[key] || key).join(" + ");
}

// All decisions, scores and release versions come from the workspace.
export function improvementView({api, node, timeFormat, toast}) {
  const panel = document.querySelector("#policy-content");
  const notice = document.querySelector("#policy-notice");
  const refresh = document.querySelector("#refresh-policy");
  const sources = {feedback: "用户反馈", trace: "问答记录", workflow: "专题记录"};
  const decisions = {approve: "启用", reject: "驳回", rollback: "回滚到", reset: "环境变更，恢复为"};
  const statuses = {pending: "待审核", blocked: "未达标", approved: "已批准", rejected: "已驳回", stale: "已过期"};
  let current, timer, writing = false, sequence = 0;

  function button(label, action, primary = false) {
    const item = node("button", "button " + (primary ? "primary" : "outline"), label);
    item.type = "button";
    item.onclick = () => update(action);
    return item;
  }

  function disclosure(name, title) {
    const box = node("details", "run-details");
    box.id = name;
    box.open = panel.querySelector("#" + name)?.open || false;
    box.append(node("summary", "", title));
    return box;
  }

  function experience({turns, jobs, signals, priority}) {
    const box = disclosure("policy-signals", "经验与建议 · 最近 " + turns + " 次研究问答、" + jobs + " 个专题");
    if (!signals.length) {
      box.append(node("p", "report-hint", "暂无可归纳的记录。可以在问答结束后标记回答是否有帮助。"));
      return box;
    }
    box.append(node("p", "report-hint", "自动归纳的信号用于定位问题。拒答可能是合理结果，同一任务也可能产生多种信号。"));
    const priorities = Object.entries(priority).filter(([, score]) => score > 0).sort((a, b) => b[1] - a[1]);
    if (priorities.length) {
      box.append(node("p", "report-hint", "候选优先级得分 · " + priorities.map(([id, score]) => policyLabel(id) + " " + score).join(" · ")));
    }
    for (const signal of signals) {
      const row = node("div", "policy-signal");
      row.append(node("span", signal.source === "feedback" ? "pill papers" : "pill", sources[signal.source]),
        node("strong", "", signal.label + " × " + signal.count), node("span", "", signal.suggestion));
      box.append(row);
    }
    return box;
  }

  function comparison(report) {
    const section = node("div", "policy-result");
    const status = node("div", "policy-line");
    const stamp = timeFormat.format(new Date(report.created_at));
    const label = report.status === "blocked" && !report.candidates.length ? "暂无新候选" : statuses[report.status];
    status.append(node("strong", "", "评测 #" + report.id + " · " + label),
      node("span", "report-hint", [stamp, report.backend, report.cases + " 道合成题"].join(" · ")));
    section.append(status);
    const scroll = node("div", "policy-table");
    scroll.tabIndex = 0;
    const table = node("table");
    table.setAttribute("aria-label", "同一组离线题上的检索效果和开销");
    const head = table.createTHead().insertRow();
    for (const title of ["策略", "完整通过", "Recall@5", "无证据判对", "越界", "额外检索", "P95"]) {
      const cell = node("th", "", title);
      cell.scope = "col";
      head.append(cell);
    }
    const body = table.createTBody();
    for (const score of [report.baseline, ...report.candidates]) {
      const row = body.insertRow();
      const best = score.id === report.winner?.id;
      if (best) row.className = "policy-best";
      const prefix = score === report.baseline ? "基线" : best ? "优选" : "候选";
      const title = node("th", "", prefix + " · " + score.label);
      title.scope = "row";
      row.append(title);
      for (const value of [score.complete + "/" + report.cases,
        score.recall.toLocaleString("zh-CN", {style: "percent", maximumFractionDigits: 2}),
        score.negative_passed + "/" + score.negative_total, score.scope_violations, score.extra_reads,
        score.p95_ms.toLocaleString("zh-CN", {maximumFractionDigits: 2}) + " ms"]) {
        row.append(node("td", "", value));
      }
    }
    scroll.append(table);
    section.append(scroll);
    const votes = report.candidates.filter(score => score.votes > 0);
    if (votes.length) {
      section.append(node("p", "report-hint", "本次评测参考的经验票数 · " +
        votes.map(score => score.label + " " + score.votes).join(" · ") + "。只对达标候选按新增通过题数和经验票数排序。"));
    }
    for (const score of report.candidates) {
      if (score.blockers.length) section.append(node("p", "policy-warning", score.label + " · " + score.blockers.join("，")));
    }
    return section;
  }

  function render(data) {
    const {revision, active, rollback, running, experiment, history} = data;
    const pending = experiment?.status === "pending" && experiment.winner;
    const activeLine = node("div", "policy-line");
    activeLine.append(node("strong", "", "使用中 · " + active.label), node("span", "pill", "变更号 " + revision));
    const parts = [activeLine, node("p", "report-hint",
      "仅影响资讯研究问答。评测使用本地合成资料，不联网。通过评测的策略需人工启用。")];
    const actions = node("div", "policy-line");
    if (data.restart_required) {
      actions.append(node("p", "policy-warning", "检索后端已变更，临时使用标准检索。请重启工作区后重新评测。"));
    } else if (running) {
      const progress = node("progress");
      progress.setAttribute("aria-label", "正在离线评测");
      actions.append(progress, node("span", "", "正在离线评测，可能需要几分钟。可先切换页面。"));
    } else {
      if (experiment) parts.push(comparison(experiment));
      if (pending) {
        actions.append(button("启用「" + experiment.winner.label + "」", "approve", true), button("驳回候选", "reject"));
      } else {
        actions.append(button(data.error ? "重试离线评测" : "运行离线评测", "evaluate", true));
      }
      if (rollback) actions.append(button("回滚到「" + rollback.label + "」", "rollback"));
    }
    parts.push(actions);
    if (!data.restart_required && pending && rollback && !running) parts.push(node("p", "report-hint", "回滚会使当前待审核的候选过期。"));
    parts.push(experience(data.experience));
    if (history.length) {
      const box = disclosure("policy-history", "策略变更记录");
      for (const event of history) {
        box.append(node("p", "", ["变更号 " + event.revision, timeFormat.format(new Date(event.created_at)),
          decisions[event.action] + "「" + event.label + "」"].join(" · ")));
      }
      parts.push(box);
    }
    panel.replaceChildren(...parts);
  }

  async function update(action) {
    if (writing) return;
    clearTimeout(timer);
    const request = ++sequence;
    let message = "";
    try {
      let data;
      if (action) {
        writing = true;
        refresh.disabled = true;
        for (const item of panel.querySelectorAll("button")) item.disabled = true;
        const payload = {revision: current.revision};
        if (action === "approve" || action === "reject") payload.experiment_id = current.experiment.id;
        try {
          data = await api("improvement/" + action, "POST", payload);
          if (action !== "evaluate") toast("已" + decisions[action] + "「" + (action === "reject"
            ? current.experiment.winner.label : data.active.label) + "」");
        } catch (error) {
          // Refresh after a conflict or a lost response. Never resend a write.
          message = error.message;
        }
      }
      data ??= await api("improvement");
      if (request !== sequence) return;
      notice.textContent = message || data.error || "";
      if (!current?.running || !data.running || current.revision !== data.revision) render(data);
      current = data;
      if (data.running && location.hash === "#sources") timer = setTimeout(update, 2500);
    } catch {
      if (request !== sequence) return;
      current = null;
      panel.replaceChildren();
      notice.textContent = (message ? message + " " : "") + "暂时无法读取策略，请点击「刷新策略」重试。";
    } finally {
      if (request === sequence) writing = refresh.disabled = false;
    }
  }

  refresh.onclick = () => update();
  return () => update();
}
