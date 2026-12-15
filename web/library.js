const pageSize = 12;
const privacy = "只保存你手动确认的内容。问答默认不使用记忆。启用后，调用模型时会发送置顶及匹配的记忆片段，每次最多 3 条。置顶内容即使与问题无关也可能发送。";

export function createLibrary({api, node, link, toast}) {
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
    const pinned = checkbox("置顶，问答时优先使用", note.pinned || false);
    const heading = node("label", "library-field", "标题 · 最多 120 字");
    const text = node("label", "library-field", "内容 · 最多 3000 字");
    title.value = note.title || "";
    content.value = note.content || "";
    content.rows = 7;
    heading.append(title);
    text.append(content);
    view.body.append(node("p", "library-hint", privacy), heading, text, pinned.label);
    function save() {
      const payload = {title: title.value.trim(), content: content.value.trim(), pinned: pinned.input.checked};
      for (const [field, value, max] of [[title, payload.title, 120], [content, payload.content, 3000]]) {
        field.setCustomValidity(!value ? "请填写内容" : Array.from(value).length > max ? "请精简至 " + max + " 字以内" : "");
        if (!field.reportValidity()) return;
      }
      view.run(async () => {
        await api(note.id ? "memories/" + encodeURIComponent(note.id) : "memories", note.id ? "PUT" : "POST", payload);
        view.dialog.close();
        afterSave();
      }, "正在保存…");
    }
    view.footer.append(button("取消", () => view.dialog.close()), button("确认保存", save, "button primary"));
    title.focus();
  }

  function saveAnswer(question, answer) {
    // Keep the entire draft for review, including answers that need shortening.
    editor({title: question.replace(/\s+/g, " ").trim(), content: answer}, () => toast("已保存到长期记忆"));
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
    view.footer.append(button("新增记忆", () => editor({}, () => {
      query.value = "";
      reload("记忆已保存");
    }), "button primary"));

    function entry(item) {
      const card = node("details", "library-note");
      const summary = node("summary");
      if (item.pinned) summary.append(node("span", "pill", "置顶"));
      summary.append(node("strong", "", item.title));
      const actions = node("div", "library-row");
      actions.append(button("编辑", () => editor(item, () => reload("记忆已更新")), "library-action"),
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
        const data = await api("memories?q=" + encodeURIComponent(query.value.trim()));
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
    panel.append(node("summary", "", "本轮个人上下文 · " + items.length + " 条记忆"),
      node("p", "library-hint", "仅用于理解你的偏好和背景，不作为事实依据。"));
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
      const heading = link(article.title, article.url, "library-title");
      view.body.append(heading);

      function load(offset, parse = !article.paper) {
        view.run(async () => {
          if (parse) {
            article.paper = await api(path, "POST");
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

  return {openMemories, saveAnswer, paperButton, memoryPanel};
}
