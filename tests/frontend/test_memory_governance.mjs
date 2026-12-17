import assert from "node:assert/strict";
import test from "node:test";
import {setImmediate as flush} from "node:timers/promises";
import {createLibrary} from "../../web/library.js";

// Minimal DOM used only by the note list and editor.
function node(tag, className = "", textContent = "") {
  return {tag, className, textContent, value: "", children: [], classList: {add() {}, remove() {}},
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    showModal() { this.open = true; }, close() { this.open = false; },
    setAttribute() {}, focus() {}, setCustomValidity() {}, reportValidity() { return true; }};
}
const elements = item => typeof item === "string" ? [] : [item, ...item.children.flatMap(elements)];

function setup(t, api, toast) {
  const body = node("body");
  const previous = globalThis.document;
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  globalThis.document = {body};
  return {getElements: () => elements(body), library: createLibrary({node, api, toast})};
}

test("manual searches use request bodies and local-only badges expose only known reasons", async t => {
  const calls = [];
  const {library, getElements} = setup(t, async (...args) => {
    calls.push(args);
    return {enabled: true, items: ["sensitive", "instruction", "user", "private-unknown"].map(
      local_only_reason => ({title: "笔记", content: "本地记录", pinned: true, local_only_reason})
    )};
  });
  library.openMemories();
  await flush();
  const search = getElements().find(item => item.type === "search");
  search.value = " alice@example.invalid ";
  getElements().find(item => item.tag === "form").onsubmit({preventDefault() {}});
  await flush();
  assert.deepEqual(calls, [["memories"], ["memories/search", "POST", {q: "alice@example.invalid"}]]);
  const labels = getElements().map(item => item.textContent).join(" ");
  assert.match(labels, /仅本地 · 可能含有敏感信息/);
  assert.match(labels, /仅本地 · 可能含有指令/);
  assert.match(labels, /仅本地 · 由你设置/);
  assert.doesNotMatch(labels, /private-unknown/);
});

test("saving an answer includes the exclusion choice and reports the effective server decision", async t => {
  const notices = [];
  const {library, getElements} = setup(t, async (path, method, note) => {
    assert.equal(path, "memories");
    assert.equal(method, "POST");
    assert.equal(note.exclude_from_recall, true);
    assert.equal(note.kind, "episodic");
    assert.equal(note.ttl_days, 90);
    assert.equal(note.semantic_recall, false);
    return {...note, local_only_reason: "sensitive"};
  }, message => notices.push(message));
  library.saveAnswer("标题", "alice@example.invalid");
  const control = getElements().find(item => item.children.includes("仅本地，排除自动召回"));
  control.children[0].checked = true;
  getElements().find(item => item.textContent === "确认保存").onclick();
  await flush();
  assert.deepEqual(notices, ["记忆已保存 · 仅本地（可能含有敏感信息）"]);
});

test("suggested preferences require a save and preserve the local-only flag on replacement", async t => {
  const previous = globalThis.window;
  t.after(() => {
    if (previous === undefined) delete globalThis.window;
    else globalThis.window = previous;
  });
  globalThis.window = {confirm: () => true};
  const writes = [];
  const draft = {title: "回答偏好", content: "以后请用表格回答", kind: "procedural"};
  const {library, getElements} = setup(t, async (path, method, body) => {
    if (path === "memories/search") return {items: [{...draft, id: "abc", content: "以后请先写摘要",
      exclude_from_recall: true, updated_at: "2026-01-01", ttl_days: 30}]};
    writes.push({path, method, body});
    return body;
  }, () => {});
  await library.suggest(draft);
  assert.deepEqual(writes, []);
  getElements().find(item => item.textContent === "确认保存").onclick();
  await flush();
  assert.deepEqual(writes, [{path: "memories/abc", method: "PUT", body: {
    ...draft, pinned: false, exclude_from_recall: true, semantic_recall: false,
    ttl_days: 30, expected_update: "2026-01-01"
  }}]);
});
