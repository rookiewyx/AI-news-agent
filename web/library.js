import {paperTitle} from "./papers.js";

const pageSize = 12;

export function modelStatus(sources, dateText) {
  const models = sources.filter(s => Number.isInteger(s.model_count));
  if (!models.length) return "暂无模型来源信息";
  const covered = models.filter(s => s.model_count > 0).length;
  const latest = models.filter(s => !s.registry && s.latest_model_at).map(s => s.latest_model_at).sort().at(-1);
  const failed = models.filter(s => s.state === "error").length;
  const parts = ["已收录 " + covered + "/" + models.length + " 个模型来源"];
  if (latest) parts.push("最新公告 " + dateText(latest));
  if (failed) parts.push(failed + " 个来源采集失败");
  return parts.join(" · ");
}
const privacy = "默认关闭。启用后每轮最多向模型发送 3 条记忆片段，置顶内容即使与问题无关也可能发送。标为「仅本地」的记忆可在此搜索，置顶也不会自动发送。";

function localReason(note) {
  switch (note.local_only_reason) {
    case "expired": return "已过期";
    case "sensitive": return "可能含有敏感信息";
    case "instruction": return "可能含有指令";
    case "user": return "由你设置";
    default: return "";
  }
}

// One paper can be visible in several retained views, including a network result that
// cannot be refreshed implicitly. Keep every mounted button in sync with a single PUT.
export function createBookmarks({api, buttons, toast, onChange}) {
  const pending = new Set();
  function paint(button, saved) {
    button.setAttribute("aria-pressed", String(saved));
    button.title = saved ? "取消收藏" : "收藏";
    button.setAttribute("aria-label", button.title);
  }
  return (button, row) => {
    const id = row.id;
    const matching = () => buttons().filter(item => item.dataset.article === id);
    button.dataset.article = id;
    button.type = "button";
    button.disabled = pending.has(id);
    paint(button, row.saved);
    button.onclick = async () => {
      if (pending.has(id)) return;
      pending.add(id);
      for (const item of matching()) item.disabled = true;
      try {
        const saved = button.getAttribute("aria-pressed") !== "true";
        const result = await api("bookmarks/" + encodeURIComponent(id), "PUT", {saved});
        row.saved = result.saved;
        for (const item of matching()) paint(item, result.saved);
        toast(result.saved ? "已加入收藏" : "已取消收藏");
        await onChange(id, result.saved);
      } catch (error) {
        toast(error.message);
      } finally {
        pending.delete(id);
        for (const item of matching()) item.disabled = false;
      }
    };
  };
}

export function createLibrary({api, node, link, toast, onParseAttempt}) {
  function button(text, action, style = "button outline") {
    const control = node("button", style, text);
    control.type = "button";
    control.onclick = action;
    return control;
  }

  function checkbox(text, checked) {
    const label = node("label", "check-setting");
    const input = node("input");
    input.type = "checkbox";
    input.checked = checked;
    label.append(input, text);
    return {label, input};
  }

  function popup(title) {
    const dialog = node("dialog", "library-dialog");
    dialog.setAttribute("aria-label", title);
    const header = node("header", "library-row");
    header.append(node("h2", "", title), button("关闭", () => dialog.close(), "library-action"));
    const body = node("div", "library-body");
    const status = node("p", "library-status");
    status.setAttribute("role", "status");
    const footer = node("footer", "library-row");
    dialog.append(header, body, status, footer);
    document.body.append(dialog);
    dialog.onclose = () => dialog.remove();
    dialog.showModal();

    async function run(action, pending, retry) {
      if (!dialog.open || body.inert) return;
      body.inert = footer.inert = true;
      status.classList.remove("library-error");
      status.textContent = pending;
      try {
        status.textContent = await action() || "";
      } catch (error) {
        status.classList.add("library-error");
        status.textContent = error.message;
        if (retry) status.append(" ", button("重试", retry, "library-action"));
      } finally {
        body.inert = footer.inert = false;
      }
    }
    return {dialog, body, footer, run};
  }

  function editor(note, afterSave) {
    const view = popup(note.id ? "编辑记忆" : "保存为长期记忆");
    const title = node("input", "library-input");
    const content = node("textarea", "library-input");
    const pinned = checkbox("置顶，允许召回时优先使用", note.pinned || false);
    const local = checkbox("仅本地，排除自动召回", note.exclude_from_recall || false);
    const heading = node("label", "library-field", "标题 · 最多 120 字");
    const text = node("label", "library-field", "内容 · 最多 3000 字");
    title.value = note.title || "";
    content.value = note.content || "";
    content.rows = 7;
    heading.append(title);
    text.append(content);
    const kind = node("select", "library-input");
    for (const [value, label] of Object.entries({semantic:"事实与兴趣",procedural:"回答偏好",episodic:"研究记录"})) {
      const option = node("option", "", label);
      option.value = value;
      kind.append(option);
    }
    kind.value = note.kind || "semantic";
    const ttl = node("input", "library-input");
    ttl.type = "number"; ttl.min = "0"; ttl.max = "3650"; ttl.value = String(note.ttl_days || 0);
    const lifespan = node("label", "library-field", "保存后有效天数 · 0 表示长期");
    lifespan.append(ttl);
    const semantic = checkbox("允许本地语义匹配（需准备向量模型）", !!note.semantic_recall);
    const category = node("label", "library-field", "记忆类型");
    category.append(kind);
    view.body.append(heading, text, category, lifespan, pinned.label, local.label, semantic.label);
    const reason = localReason(note);
    if (reason) view.body.append(node("p", "library-hint", "当前仅本地 · " + reason));
    view.body.append(node("p", "library-hint",
      "记忆原文保存在本机。启用记忆后，片段可能随问答发送给模型。疑似含敏感信息或指令的记忆会自动设为仅本地。检查可能漏判，私人内容请主动勾选。"));
    function save() {
      const payload = {title: title.value.trim(), content: content.value.trim(), pinned: pinned.input.checked,
        exclude_from_recall: local.input.checked, kind: kind.value, ttl_days: Number(ttl.value),
        semantic_recall: semantic.input.checked, expected_update: note.updated_at || null};
      for (const [field, value, max] of [[title, payload.title, 120], [content, payload.content, 3000]]) {
        field.setCustomValidity(!value ? "请填写内容" : Array.from(value).length > max ? "请精简至 " + max + " 字以内" : "");
        if (!field.reportValidity()) return;
      }
      view.run(async () => {
        const saved = await api(note.id ? "memories/" + encodeURIComponent(note.id) : "memories",
          note.id ? "PUT" : "POST", payload);
        view.dialog.close();
        const reason = localReason(saved);
        const status = note.id ? "记忆已更新" : "记忆已保存";
        afterSave(reason ? status + " · 仅本地（" + reason + "）" : status);
      }, "正在保存…");
    }
    view.footer.append(button("取消", () => view.dialog.close()), button("确认保存", save, "button primary"));
    title.focus();
  }

  function saveAnswer(question, answer) {
    // Keep the entire draft for review, including answers that need shortening.
    editor({kind: "episodic", ttl_days: 90, title: question.replace(/\s+/g, " ").trim(), content: answer}, toast);
  }

  function openMemories() {
    const view = popup("长期记忆");
    const enabled = checkbox("在问答中使用长期记忆", false);
    const settings = node("div", "library-settings");
    settings.append(enabled.label, node("p", "library-hint", privacy + "关闭后保留本地记录。"));
    const search = node("form", "library-row");
    const query = node("input", "library-input");
    query.type = "search";
    query.maxLength = 200;
    query.placeholder = "搜索标题或内容";
    query.setAttribute("aria-label", query.placeholder);
    search.append(query, node("button", "button outline", "搜索"));
    const list = node("div");
    view.body.append(settings, search, list);
    view.footer.append(button("新增记忆", () => editor({}, message => {
      query.value = "";
      reload(message);
    }), "button primary"));

    function entry(item) {
      const card = node("details", "library-note");
      const summary = node("summary");
      if (item.pinned) summary.append(node("span", "pill", "置顶"));
      const kind = {semantic: "事实与兴趣", procedural: "回答偏好", episodic: "研究记录"}[item.kind];
      if (kind) summary.append(node("span", "pill", kind));
      if (item.expires_at) summary.append(node("small", "", "有效至 " + item.expires_at.slice(0, 10)));
      const reason = localReason(item);
      if (reason) summary.append(node("span", "pill library-local", "仅本地 · " + reason));
      summary.append(node("strong", "", item.title));
      const actions = node("div", "library-row");
      actions.append(button("编辑", () => editor(item, reload), "library-action"),
        button("删除", () => {
          if (!window.confirm("确认删除这条记忆？\n" + item.title)) return;
          view.run(async () => {
            await api("memories/" + encodeURIComponent(item.id), "DELETE");
            card.remove();
            if (!list.childElementCount) emptyList();
            return "记忆已删除";
          }, "正在删除…");
        }, "library-action library-danger"));
      card.append(summary, node("p", "library-copy", item.content), actions);
      return card;
    }

    function emptyList() {
      list.append(node("p", "empty", query.value.trim() ? "没有找到匹配的记忆" : "还没有记忆。可在这里新增，也可以从助手回答中保存。"));
    }

    function reload(message = "") {
      view.run(async () => {
        // Keep sensitive search terms out of HTTP access logs.
        const q = query.value.trim();
        const data = await (q ? api("memories/search", "POST", {q}) : api("memories"));
        enabled.input.checked = data.enabled;
        enabled.input.disabled = false;
        list.replaceChildren(...data.items.map(entry));
        if (!data.items.length) emptyList();
        return message;
      }, "正在读取记忆…", () => reload());
    }

    enabled.input.disabled = true;
    enabled.input.onchange = () => view.run(async () => {
      try {
        const result = await api("memories/settings", "PUT", {enabled: enabled.input.checked});
        enabled.input.checked = result.enabled;
        return result.enabled ? "已启用长期记忆" : "已停止在问答中使用记忆";
      } catch (error) {
        enabled.input.checked = !enabled.input.checked;
        throw error;
      }
    }, "正在更新设置…");
    search.onsubmit = event => {
      event.preventDefault();
      reload();
    };
    reload();
  }

  function memoryPanel(items) {
    if (!items?.length) return null;
    const panel = node("details", "library-context");
    panel.append(node("summary", "", "本地匹配 · " + items.length + " 条记忆"),
      node("p", "library-hint", "这里只显示本地匹配的片段。实际发送给模型的内容还取决于执行阶段和上下文预算。记忆仅供理解偏好，不作为事实依据。"));
    for (const item of items) {
      panel.append(node("strong", "", item.title), node("p", "library-copy", item.content));
    }
    return panel;
  }

  function paperButton(article) {
    if (article.category !== "papers" || !/^https:\/\/arxiv\.org\/abs\/\d{4}\.\d{4,5}$/.test(article.url)) return null;
    const path = "articles/" + encodeURIComponent(article.id) + "/fulltext";
    const trigger = button(article.paper ? "阅读全文" : "解析全文", read, "library-action");
    function read() {
      const view = popup("论文全文");
      view.dialog.classList.add("library-reader");
      const heading = link(paperTitle(article.title), article.url, "library-title");
      view.body.append(heading);

      function load(offset, parse = !article.paper) {
        view.run(async () => {
          if (parse) {
            try {
              article.paper = await api(path, "POST");
            } finally {
              onParseAttempt?.();
            }
            trigger.textContent = "阅读全文";
            if (!view.dialog.open) return;
          }
          const {paper, passages} = await api(path + "?offset=" + offset + "&limit=" + pageSize);
          view.body.replaceChildren(heading, link(paper.format.toUpperCase() + " 原文 · " + paper.chunks + " 个片段", paper.url, "more"));
          let section;
          for (const passage of passages) {
            if (section !== passage.section) {
              section = passage.section;
              view.body.append(node("h3", "", section));
            }
            const block = node("div", "library-passage");
            block.append(link("#" + passage.ordinal + " · " + passage.locator, passage.url, "more"), node("p", "", passage.text));
            view.body.append(block);
          }
          view.body.scrollTop = 0;
          const pages = Math.ceil(paper.chunks / pageSize);
          const page = node("select", "library-page");
          page.setAttribute("aria-label", "跳转到阅读页");
          for (let i = 1; i <= pages; i++) page.append(node("option", "", i + " / " + pages));
          page.selectedIndex = offset / pageSize;
          page.onchange = () => {
            const selected = page.selectedIndex * pageSize;
            page.selectedIndex = offset / pageSize;
            load(selected);
          };
          const prev = button("上一页", () => load(offset - pageSize));
          const next = button("下一页", () => load(offset + pageSize));
          prev.disabled = offset === 0;
          next.disabled = offset + pageSize >= paper.chunks;
          view.footer.replaceChildren(prev, page, next);
        }, parse ? "正在从 arXiv 获取并解析全文…" : "正在读取正文…", () => load(offset, parse));
      }
      load(0);
    }
    return trigger;
  }

  async function suggest(draft) {
    try {
      const existing = (await api("memories/search", "POST", {q: draft.title})).items
        .find(n => n.title === draft.title && n.kind === draft.kind);
      const replace = existing && window.confirm("发现同类记忆，确认后可编辑并替换原内容。取消则另存。\n原内容：" +
        existing.content + "\n新内容：" + draft.content);
      editor(replace ? {...existing, ...draft} : {...draft, pinned: draft.kind === "procedural"}, toast);
    } catch (error) { toast(error.message); }
  }
  return {openMemories, saveAnswer, suggest, paperButton, memoryPanel};
}
