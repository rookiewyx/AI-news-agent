// All state that matters survives a reload on the server. Polling only reads status.
export function reportView({api, node, link, dateText, timeFormat, toast}) {
  const form = document.querySelector("#report-form");
  const list = document.querySelector("#report-list");
  const preview = document.querySelector("#report-preview");
  const labels = {pending: "待运行", running: "运行中", interrupted: "待继续", review: "待确认", approved: "已确认"};
  let jobs = [], selected = "", busy = "", poll, version = 0, submission;
  const scope = (job) => job.sources[0]?.demo ? "历史样例" : job.days ? "近 " + job.days + " 天" : "全部时间";

  function render() {
    form.querySelector("button").disabled = !!busy;
    const job = jobs.find(j => j.id === selected) || jobs[0];
    selected = job?.id || "";
    list.replaceChildren();
    preview.replaceChildren();
    if (!job) {
      list.append(node("p", "report-hint", "暂时没有任务"));
      preview.append(node("h2", "", "研究草稿"), node("p", "", "输入主题即可开始。系统会保存最多 5 条资料，中断后可继续使用同一批资料。"));
      return;
    }
    for (const item of jobs) {
      const button = node("button", "report-item");
      button.type = "button";
      button.setAttribute("aria-pressed", String(item.id === selected));
      button.append(node("strong", "", item.topic), node("small", "", labels[item.status] + " · " + timeFormat.format(new Date(item.created_at))));
      button.onclick = () => { selected = item.id; render(); };
      list.append(button);
    }
    const header = node("div", "section-header");
    header.append(node("h2", "", job.topic), node("span", "pill", labels[job.status]));
    const info = [scope(job), job.mode, job.sources.length + " 条资料"];
    if (job.snapshot_at) info.push("取自 " + timeFormat.format(new Date(job.snapshot_at)));
    preview.append(header, node("small", "", info.filter(Boolean).join(" · ")));
    if (job.reason) preview.append(node("p", "report-hint", job.reason));
    if (job.status === "running") preview.append(node("p", "", job.stage === "draft" ? "资料已保存，正在整理并核验草稿…" : "正在查询本地资讯…"));
    if (job.error) preview.append(node("p", "report-error", job.error));
    if (job.answer) preview.append(node("div", "report-answer", job.answer));
    if (job.sources.length) {
      preview.append(node("h3", "", "核对资料"));
      for (const entry of job.sources) {
        const source = node("details", "run-details");
        source.append(node("summary", "", "[" + entry.number + "] " + entry.title));
        const dates = ["首发 " + dateText(entry.published_at)];
        if (entry.updated_at) dates.push("更新 " + dateText(entry.updated_at));
        if (entry.revision) dates.push("v" + entry.revision);
        source.append(node("small", "", dates.join(" · ")), node("p", "", entry.summary || "来源仅提供标题。"),
                      link("查看原文 · " + entry.source, entry.url, "more"));
        if (entry.passage) {
          const {section, locator, text, url} = entry.passage;
          source.append(node("p", "", text), link("定位正文 · " + section + " · " + locator, url, "passage-link"));
        }
        preview.append(source);
      }
    }
    if (job.status === "approved") {
      const download = node("a", "button primary", "导出 Markdown");
      download.href = "/api/reports/" + job.id + "/export";
      preview.append(download);
    } else if (job.status !== "running") {
      const approve = job.status === "review";
      const button = node("button", "button primary", approve ? "确认这份草稿" : (job.status === "pending" ? "开始运行" : "继续任务"));
      button.disabled = !!busy;
      button.onclick = () => perform(job, approve ? "approve" : "run");
      preview.append(button);
    }
  }

  async function reload() {
    const request = ++version;
    clearTimeout(poll);
    try {
      const result = await api("reports");
      if (request !== version) return;
      jobs = result;
      render();
    } catch (error) {
      toast(error.message);
    } finally {
      if (request === version && location.hash === "#reports" && jobs.some(item => item.status === "running")) {
        poll = setTimeout(reload, 2500);
      }
    }
  }

  async function perform(job, action) {
    busy = job.id;
    selected = job.id;
    ++version;
    if (action === "run") {
      job.status = "running";
      job.error = "";
      clearTimeout(poll);
      poll = setTimeout(reload, 2000);
    }
    render();
    try {
      const result = await api("reports/" + job.id + "/" + action, "POST");
      if (result.status === "interrupted") toast(result.error);
    } catch (error) {
      toast(error.message);
    } finally {
      busy = "";
      await reload();
    }
  }

  form.onsubmit = async (event) => {
    event.preventDefault();
    const topic = form.elements.topic.value.trim(), days = Number(form.elements.days.value);
    if (!topic || busy) return;
    if (submission?.topic !== topic || submission.days !== days) {
      submission = {topic, days, request_id: crypto.randomUUID()};
    }
    busy = "creating";
    form.querySelector("button").disabled = true;
    try {
      const job = await api("reports", "POST", submission);
      submission = undefined;
      jobs = [job, ...jobs.filter(item => item.id !== job.id)].slice(0, 20);
      if (job.status === "pending") await perform(job, "run");
      else { selected = job.id; await reload(); }
    } catch (error) {
      toast(error.message);
    } finally {
      busy = "";
      form.querySelector("button").disabled = false;
    }
  };
  return reload;
}
