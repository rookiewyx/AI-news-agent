import {paperTitle} from "./papers.js";

// Draft selections belong to this page. Submitted batches live in the local workspace.
const endpoint = "papers/batches";
const limit = 10;
const states = {running: "解析中", pausing: "暂停中", paused: "已暂停", completed: "已结束"};
const labels = {pending: "待解析", running: "解析中", cached: "使用缓存", done: "已解析", failed: "失败"};
const active = batch => batch.status === "running" || batch.status === "pausing";
const ready = item => item.status === "cached" || item.status === "done";
const processed = batch => batch.items.filter(item => ready(item) || item.status === "failed").length;

export function fulltextBatches({api, node, $, onChange}) {
  const el = name => $("#batch-" + name);
  const panel = el("panel"), start = el("start"), clear = el("clear"), error = el("error");
  const select = el("select"), action = el("action"), progress = el("progress");
  const picked = new Map(), cards = new WeakMap();
  let batches = [], current, request, poll, busy = false, generation = 0;

  function sync(button, running, fresh) {
    const {row, reader} = cards.get(button);
    const chosen = picked.has(row.id);
    const queued = running?.items.some(item => item.id === row.id && ["pending", "running"].includes(item.status));
    // Only newly observed completions can change a mounted card. Old batches may refer to outdated versions.
    const parsed = fresh?.find(item => item.id === row.id && item.revision === row.revision);
    if (parsed && !row.paper) {
      row.paper = {format: parsed.format};
      reader.textContent = "阅读全文";
    }
    reader.disabled = !!queued && !row.paper;
    button.disabled = busy || (!chosen && (picked.size >= limit || !!queued));
    button.textContent = chosen ? "已加入本批" : queued ? "批量解析中" : "加入批量";
    button.setAttribute("aria-pressed", String(chosen));
    button.setAttribute("aria-label", (chosen ? "移出批量" : button.textContent) + " " + paperTitle(row.title));
  }

  function button(row, reader) {
    const toggle = node("button", "library-action batch-pick");
    toggle.type = "button";
    cards.set(toggle, {row, reader});
    sync(toggle, batches.find(active));
    toggle.onclick = () => {
      if (toggle.disabled) return;
      if (picked.has(row.id)) picked.delete(row.id);
      else if (picked.size < limit) picked.set(row.id, paperTitle(row.title));
      updateSelection();
    };
    return toggle;
  }

  function updateSelection(fresh) {
    request = null;
    const rows = [];
    for (const [id, title] of picked) {
      const li = node("li"), remove = node("button", "library-action", "移除");
      remove.type = "button";
      remove.setAttribute("aria-label", "移出本批 " + title);
      remove.onclick = () => {
        if (busy) return;
        picked.delete(id);
        updateSelection();
      };
      li.append(node("span", "", title), remove);
      rows.push(li);
    }
    el("picked").replaceChildren(...rows);
    el("selection").hidden = !picked.size;
    render(fresh);
  }

  function render(fresh = []) {
    const running = batches.find(active), paused = batches.filter(b => b.status === "paused").length;
    const hints = [];
    if (picked.size) hints.push("待提交 " + picked.size + " / " + limit);
    if (running) hints.push(states[running.status] + " " + processed(running) + "/" + running.items.length);
    if (!running && !picked.size && batches[0]?.status === "completed") {
      const items = batches[0].items, failed = items.filter(item => item.status === "failed").length;
      hints.push("最近一批 " + items.length + " 篇" + (failed ? "，失败 " + failed + " 篇" : "，全部完成"));
    }
    if (paused) hints.push(paused + " 批已暂停");
    if (error.textContent) hints.push("请求失败");
    const overview = hints.join(" · ") || (batches.length ? "查看最近批次" : "最多 10 篇");
    if (el("overview").textContent !== overview) el("overview").textContent = overview;
    panel.dataset.active = String(Boolean(picked.size || running));
    for (const toggle of $("#papers-list").querySelectorAll(".batch-pick")) sync(toggle, running, fresh);
    for (const remove of el("picked").querySelectorAll("button")) remove.disabled = busy;
    clear.disabled = el("reload").disabled = select.disabled = busy;
    start.disabled = busy || !!running || !picked.size;
    start.textContent = running ? "已有批次运行中" : "确认并开始解析";
    el("history").hidden = !batches.length;
    if (!batches.length) return;
    const listing = batches.map(b => b.id + b.status).join("/");
    if (select.dataset.listing !== listing) {
      select.dataset.listing = listing;
      select.replaceChildren(...batches.map((b, index) => {
        const label = (index + 1) + ". " + states[b.status] + " · " + b.items.length + " 篇 · " + paperTitle(b.items[0].title);
        return Object.assign(node("option", "", label), {value: b.id});
      }));
    }
    const batch = batches.find(b => b.id === current) || running || batches.find(b => b.status === "paused") || batches[0];
    current = select.value = batch.id;
    const failures = batch.items.filter(item => item.status === "failed");
    const retryable = failures.filter(item => item.retryable).length;
    progress.max = batch.items.length;
    progress.value = processed(batch);
    el("count").textContent = "已处理 " + progress.value + " / " + progress.max;
    el("state").textContent = states[batch.status] + (failures.length ? " · 失败 " + failures.length + " 篇" : "");
    el("message").textContent = batch.message || "";
    el("items").replaceChildren(...batch.items.map(item => {
      const li = node("li"), version = item.revision ? " · v" + item.revision : "";
      const info = [labels[item.status], item.format?.toUpperCase(), item.attempts > 1 && "第 " + item.attempts + " 次"];
      if (item.retryable) info.push(batch.status === "completed" ? "可重试" : "结束后可重试");
      li.append(node("span", "", paperTitle(item.title) + version),
        node("b", item.status === "failed" ? "papers-error" : "", info.filter(Boolean).join(" · ")));
      if (item.reason) li.append(node("small", "papers-error", item.reason));
      return li;
    }));
    const pause = batch.status === "running", resume = batch.status === "paused";
    action.hidden = !(pause || resume || (batch.status === "completed" && retryable));
    action.textContent = pause ? "暂停本批" : resume ? "继续本批" : "重试 " + retryable + " 篇";
    action.disabled = busy || (!pause && !!running);
    action.onclick = () => {
      if (!action.hidden && !action.disabled) return mutate("/" + encodeURIComponent(batch.id) + "/" +
        (pause ? "pause" : resume ? "resume" : "retry"));
    };
  }

  function accept(items) {
    const submitted = request && items.find(b => b.request_id === request.request_id);
    const running = batches.find(active);
    const changed = submitted || items.find(b => b.id === running?.id);
    const fresh = changed ? changed.items.filter(item => ready(item) &&
      !running?.items.some(prev => prev.id === item.id && ready(prev))) : [];
    batches = items;
    error.textContent = "";
    if (submitted) {
      current = submitted.id;
      picked.clear();
      panel.scrollTop = 0;
      updateSelection(fresh);
    } else render(fresh);
    if (fresh.length || (running && !items.some(active))) void onChange();
  }

  function schedule() {
    if (batches.some(active) && location.hash === "#papers") {
      poll = setTimeout(() => { if (location.hash === "#papers") void reload(); }, 2500);
    }
  }

  async function reload() {
    if (busy) return;
    clearTimeout(poll);
    const ticket = ++generation;
    try {
      const data = await api(endpoint);
      if (ticket === generation) accept(data.items);
    } catch (failure) {
      if (ticket === generation) {
        error.textContent = failure.message + " 请刷新批次查看最新进度。";
        render();
      }
    } finally {
      if (ticket === generation) schedule();
    }
  }

  async function mutate(path, body) {
    if (busy) return;
    busy = true;
    ++generation;
    clearTimeout(poll);
    error.textContent = "";
    render();
    try {
      const batch = await api(endpoint + path, "POST", body);
      current = batch.id;
      accept([batch, ...batches.filter(b => b.id !== batch.id)]);
    } catch (failure) {
      error.textContent = failure.message + " 可刷新批次确认进度。";
    } finally {
      busy = false;
      render();
      schedule();
    }
  }

  clear.onclick = () => {
    if (busy) return;
    picked.clear();
    updateSelection();
  };
  start.onclick = () => {
    if (start.disabled) return;
    // Reuse the request ID if the server committed before the response was lost.
    request ??= {paper_ids: [...picked.keys()], request_id: crypto.randomUUID()};
    return mutate("", request);
  };
  select.onchange = () => { current = select.value; render(); };
  el("reload").onclick = reload;
  return {button, reload};
}
