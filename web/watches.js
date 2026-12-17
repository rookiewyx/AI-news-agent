import {paperTitle} from "./papers.js";

const versionOf = item => item.revision ? "v" + item.revision : "版本未标注";
const keyOf = item => item.id + "/" + item.revision;
const statusOf = watch => !watch.enabled ? "已暂停" : watch.updating ? "更新中" : "跟踪中";
const topicKey = topic => topic.trim().replace(/\s+/g, " ").toLowerCase();
const caveat = "缺口变化仅反映证据覆盖，不能判定结论真伪。";

function changes(node, diff) {
  const list = node("ul", "watch-changes");
  const line = value => list.append(node("li", "", value));
  if (!diff.has_changes) line("与上一版相比，未发现证据变化。");
  if (diff.before_label !== diff.after_label) line("支撑等级由" + diff.before_label + "变为" + diff.after_label);
  if (diff.resolved.length) line("本版未再标记 · " + diff.resolved.join("、"));
  if (diff.opened.length) line("新增缺口 · " + diff.opened.join("、"));
  if (diff.conflicts_added || diff.conflicts_removed) {
    line("待复核数值分歧 · 新增 " + diff.conflicts_added + " 组，移出 " + diff.conflicts_removed + " 组");
  }
  for (const item of diff.added) line("新选入 · " + paperTitle(item.title));
  for (const item of diff.removed) line("本版未选入 · " + paperTitle(item.title));
  for (const item of diff.changed) {
    const fields = [...item.fields];
    if (item.before_revision !== item.after_revision) {
      fields.unshift(versionOf({revision: item.before_revision}) + " → " + versionOf({revision: item.after_revision}));
    }
    line("变更 · " + paperTitle(item.title) + " · " + fields.join("、"));
  }
  return list;
}

export function watchPanel({panel, api, node, timeFormat, toast, openReport, reloadReports}) {
  const el = name => document.querySelector("#watches-" + name);
  const count = el("count"), status = el("status"), workspace = el("workspace"), refresh = el("refresh");
  const stamp = date => date ? timeFormat.format(new Date(date)) : "尚未检查";
  const picked = new Set();
  let items = [], current, busy = false, available = false, ticket = 0, poll, request, updateAction;

  function button(label, run, disabled = false) {
    const btn = node("button", "watch-button", label);
    btn.type = "button";
    btn.disabled = disabled || busy;
    btn.onclick = () => { if (!btn.disabled && !busy) return run(); };
    return btn;
  }

  function select(id) {
    if (id !== current) {
      current = id;
      picked.clear();
      request = undefined;
    }
  }

  function reveal() {
    panel.open = true;
    panel.scrollIntoView({block: "start"});
  }

  // Keep the report's opt-in action in sync with changes in the panel.
  function attach(preview, job, locked) {
    const row = node("div", "watch-line watch-opt-in");
    updateAction = () => {
      if (!available) return row.replaceChildren();
      const match = items.find(w => topicKey(w.topic) === topicKey(job.topic) ||
        w.versions.some(v => v.report_id === job.id));
      if (match) {
        row.replaceChildren(button("查看跟踪", () => {
          select(match.id);
          render();
          reveal();
        }, locked), node("small", "", statusOf(match) + " · " + match.versions.length + " 个版本"));
      } else {
        row.replaceChildren(button("跟踪这个主题", () => mutate("watches", {report_id: job.id}), locked),
          node("small", "", "新论文入库、修订或解析全文后自动检查，仅在本地生成待确认草稿，不下载全文或调用模型。"));
      }
    };
    updateAction();
    preview.append(row);
    if (job.change) {
      const details = node("details", "run-details");
      details.append(node("summary", "", "本版证据变化"), changes(node, job.change), node("small", "", caveat));
      preview.append(details);
    }
  }

  function recommendations(watch) {
    const area = node("section", "watch-recommendations");
    area.append(node("h3", "", "优先补读全文"));
    if (!watch.recommendations.length) {
      area.append(node("p", "report-hint", "当前没有推荐补读的 arXiv 全文。"));
      return area;
    }
    area.append(node("p", "report-hint", "从最多 40 篇本地相关论文中推荐，按优先级排列。勾选 1–5 篇，确认后才访问 arXiv。"));
    const list = node("ol"), choices = [];
    const disabled = !watch.enabled || watch.updating;
    const submit = button("确认下载并解析", () => {
      const rows = watch.recommendations.filter(p => picked.has(keyOf(p)));
      if (!rows.length || rows.length > 5 || current !== watch.id) return;
      const selection = rows.map(p => paperTitle(p.title) + " · " + versionOf(p)).join("\n");
      if (!window.confirm("从 arXiv 下载并解析这 " + rows.length + " 篇论文？完成后会自动检查主题。\n\n" + selection)) return;
      // Retry a lost response with exactly the same set of paper revisions.
      request ??= {request_id: crypto.randomUUID(), papers: rows.map(({id, revision}) => ({id, revision}))};
      return mutate("watches/" + watch.id + "/fulltext", request);
    });
    function sync() {
      submit.textContent = "确认下载并解析（" + picked.size + "/5）";
      submit.disabled = busy || disabled || !picked.size;
      for (const {input, key} of choices) {
        input.checked = picked.has(key);
        input.disabled = busy || disabled || (!input.checked && picked.size >= 5);
      }
    }
    for (const paper of watch.recommendations) {
      const item = node("li"), label = node("label"), input = node("input"), description = node("span");
      const key = keyOf(paper);
      input.type = "checkbox";
      input.onchange = () => {
        if (!input.disabled && !busy && current === watch.id) {
          if (input.checked) picked.add(key);
          else picked.delete(key);
          request = undefined;
        }
        sync();
      };
      choices.push({input, key});
      description.append(paperTitle(paper.title), node("small", "", versionOf(paper) + " · " + paper.reason));
      label.append(input, description);
      item.append(label);
      list.append(item);
    }
    sync();
    const outside = node("a", "compare-start", "在论文库查看批量解析进度");
    outside.href = "#papers";
    const actions = node("div", "watch-line");
    actions.append(submit, outside);
    area.append(list, actions);
    return area;
  }

  function history(watch) {
    const area = node("section", "watch-history");
    area.append(node("h3", "", "报告版本"));
    if (!watch.versions.length) {
      area.append(node("p", "report-hint", "可用论文不足两篇时保留跟踪，等待资料补充。"));
      return area;
    }
    area.append(node("p", "report-hint", "与上一版对照。" + caveat));
    const list = node("ol");
    for (const version of watch.versions) {
      const item = node("li"), header = node("div", "watch-line");
      header.append(button("打开第 " + version.number + " 版", () => openReport(version.report_id)),
        node("small", "", stamp(version.created_at) + " · " + version.level_label));
      item.append(header);
      if (version.diff) item.append(changes(node, version.diff));
      else item.append(node("small", "", "首版记录"));
      list.append(item);
    }
    area.append(list);
    return area;
  }

  function render() {
    refresh.disabled = busy;
    updateAction?.();
    count.textContent = items.length ? "共 " + items.length + " 个主题 · " +
      items.filter(w => w.enabled).length + " 个跟踪中" : "从论文深度研究开始";
    workspace.replaceChildren();
    const watch = items.find(item => item.id === current);
    if (!watch) return;
    const line = node("div", "watch-line watch-tools"), topics = node("select");
    topics.setAttribute("aria-label", "选择跟踪主题");
    for (const item of items) {
      const option = node("option", "", item.topic + " · " + statusOf(item));
      option.value = item.id;
      topics.append(option);
    }
    topics.value = current;
    topics.disabled = busy;
    topics.onchange = () => {
      if (busy) return;
      select(topics.value);
      render();
    };
    const path = "watches/" + watch.id;
    line.append(topics, button("立即检查", () => mutate(path + "/check"), !watch.enabled || watch.updating),
      button(watch.enabled ? "暂停跟踪" : "恢复跟踪", () => mutate(path + (watch.enabled ? "/pause" : "/resume"))),
      button("取消跟踪", () => {
        if (window.confirm("取消跟踪「" + watch.topic + "」？历史报告会保留。")) return mutate(path, undefined, "DELETE");
      }));
    const info = node("p", "report-hint", "上次检查 · " + stamp(watch.checked_at) + "　匹配 " + watch.matched + " 篇");
    const sections = node("div", "watch-sections");
    sections.append(recommendations(watch), history(watch));
    workspace.append(line, info);
    if (watch.message) workspace.append(node("p", "watch-message", watch.message));
    workspace.append(sections);
  }

  function accept(next) {
    const changed = next.some(w => {
      const old = items.find(item => item.id === w.id);
      return old && old.versions[0]?.report_id !== w.versions[0]?.report_id;
    });
    items = next;
    if (!items.some(w => w.id === current)) select(items[0]?.id);
    const allowed = new Set(items.find(w => w.id === current)?.recommendations.map(keyOf));
    for (const key of picked) {
      if (!allowed.has(key)) {
        picked.delete(key);
        request = undefined;
      }
    }
    if (changed && location.hash === "#reports") void reloadReports();
  }

  function schedule() {
    clearTimeout(poll);
    if (available && panel.open && items.some(w => w.updating) && location.hash === "#reports") {
      poll = setTimeout(() => { if (panel.open && location.hash === "#reports") void reload(); }, 2500);
    }
  }

  async function reload() {
    if (busy) return;
    clearTimeout(poll);
    const token = ++ticket;
    try {
      const {items: next} = await api("watches");
      if (token !== ticket) return;
      status.textContent = "";
      available = true;
      accept(next);
      render();
    } catch (error) {
      if (token !== ticket) return;
      if (error.status === 404) {
        available = false;
        updateAction?.();
        workspace.replaceChildren();
        count.textContent = "暂不可用";
        status.textContent = "持续跟踪暂不可用，请重启服务后刷新页面。";
      } else {
        status.textContent = error.message;
      }
    } finally {
      if (token === ticket) schedule();
    }
  }

  async function mutate(path, body, method = "POST") {
    if (busy) return;
    busy = true;
    ++ticket;
    clearTimeout(poll);
    status.textContent = "正在处理…";
    render();
    try {
      const result = await api(path, method, body);
      if (method === "DELETE") {
        accept(items.filter(w => w.id !== current));
      } else if (path.endsWith("/fulltext")) {
        request = undefined;
        picked.clear();
        toast("已提交全文批次。可在论文库查看进度，解析完成后会自动检查主题。");
        await reloadAfterBatch();
      } else {
        select(result.id);
        accept([result, ...items.filter(w => w.id !== result.id)]);
        if (path === "watches" && location.hash === "#reports") reveal();
      }
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
      toast(error.message);
    } finally {
      busy = false;
      render();
      schedule();
    }
  }

  async function reloadAfterBatch() {
    try {
      accept((await api("watches")).items);
    } catch {
      toast("批次已提交，请刷新列表查看更新。");
    }
  }

  panel.ontoggle = () => {
    if (!panel.open) clearTimeout(poll);
    else if (!busy) return reload();
  };
  refresh.onclick = reload;
  return {reload, attach};
}
