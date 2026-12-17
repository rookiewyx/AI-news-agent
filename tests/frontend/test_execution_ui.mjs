// Run with node --test tests/frontend/test_execution_ui.mjs. Only emulate the renderer's text/append API.
import assert from "node:assert/strict";
import test from "node:test";
import {appendExecution, toolLabels} from "../../web/execution.js";

function node(tag, className = "", text = "") {
  return {tag, className, text, children: [], append(...items) { this.children.push(...items); }};
}

const limits = {model_calls: 4, tokens: 2000, tools: 2, turn_seconds: 60, report_seconds: 180};
const sample = {limits, model_calls: 2, requests: 3, tokens: 42, tools: 1, elapsed_ms: 1230,
  status: "completed", blocked: "", events: [{seq: 1, at_ms: 0, stage: "run", status: "started"}]};
const text = element => [element.text, ...element.children.map(text)].join(" ");

function render(run, report = false) {
  const parent = node("section");
  appendExecution(parent, node, run, report);
  return parent.children[0];
}

test("legacy records omit the panel", () => {
  for (const old of [undefined, null, {}, {limits}, {events: []}]) assert.equal(render(old), undefined);
});

test("question distinguishes Harness calls from model requests and uses the turn deadline", () => {
  const panel = render(sample);
  assert.equal(panel.tag, "details");
  assert.match(text(panel), /Harness 调用 2 \/ 4 次.*模型请求 3 次.*42 \/ 2000 tokens.*工具 1 \/ 2 次/);
  assert.match(text(panel), /1\.23 \/ 60 秒/);
  assert.doesNotMatch(text(panel), /专题|undefined|NaN/);
});

test("report shows cumulative budgets, most recent events and a redacted timeline", () => {
  const panel = render({...sample, status: "interrupted", blocked: "model_calls", model_calls: 4,
    limits: {...limits, tools: 0}, tools: 0, hook_errors: 1, draft: "private-draft", events: [
      {seq: 4, at_ms: 11, stage: "draft", status: "reused", prompt: "private-prompt"},
      {seq: 5, at_ms: 21, stage: "radar_verdict", status: "blocked", error: "private-error"}
    ]}, true);
  assert.equal(panel.children[0].className, "execution-alert");
  assert.match(text(panel), /模型调用次数已用完.*工具已关闭.*1\.23 \/ 180 秒.*专题累计/);
  assert.match(text(panel), /1 个异常的观察器.*最后 2 个事件.*11 ms.*生成.*复用.*21 ms.*模型核验.*预算拦截/);
  assert.doesNotMatch(JSON.stringify(panel), /private-/);
});

test("a two-call check can skip generation before the last available call", () => {
  const panel = render({...sample, blocked: "model_calls", model_calls: 3}, true);
  assert.match(text(panel), /模型调用次数不足.*Harness 调用 3 \/ 4 次/);
});

test("token and time limits give distinct explanations", () => {
  assert.match(text(render({...sample, blocked: "tokens"})), /已达到 Token 预算/);
  assert.match(text(render({...sample, blocked: "time"})), /本次执行超时/);
});

const draft = {operation: "draft", before: 1950, after: 1100, limit: 1200, blocked: false,
  history_before: 6, history_after: 2, memory_before: 0, memory_after: 0, evidence_before: 3, evidence_after: 3};

test("context estimates keep operation order, filter empty sections and show item counts", () => {
  const context = [{...draft, operation: "radar_query", before: 200, after: 200, evidence_before: 0,
    evidence_after: 0}, draft, {...draft, operation: "radar_verdict", evidence_after: 2}];
  const body = text(render({...sample, context}));
  assert.match(body, /上下文 · 本地估算 Token.*含系统文本和输入.*改写追问.*200 · 上限 1200/);
  assert.match(body, /生成.*1950 → 1100 · 上限 1200.*历史消息 6 → 2.*证据 3.*模型核验.*证据 3 → 2/);
  assert.doesNotMatch(body, /记忆|200 → 200|证据 3 → 3/);
  assert.match(text(render({...sample, context: [{...draft, memory_before: 3, memory_after: 0}]})), /记忆 3 → 0/);
});

test("blocked context is an unsent operation, not a reduction to zero", () => {
  const panel = render({...sample, blocked: "context", context: [{...draft, blocked: true, after: 0}]});
  assert.equal(panel.children[0].className, "execution-alert");
  assert.match(text(panel), /上下文超限，未发送.*生成.*1950 · 超限未发送 · 上限 1200/);
  assert.doesNotMatch(text(panel), /→ 0|历史消息|证据 3|节省/);
});

test("legacy and malformed context entries never render raw or unknown fields", () => {
  for (const context of [null, {}, [], [null, {}, {...draft, operation: "constructor"}]]) {
    assert.deepEqual(render({...sample, context}).children.map(text), render(sample).children.map(text));
  }
  const context = [{...draft, operation: "private-stage"}, {...draft, after: "private-count"},
    {...draft, prompt: "private-prompt", history_before: "private-history", memory: ["private-memory"]}];
  const panel = render({...sample, context});
  assert.match(text(panel), /上下文.*生成.*证据 3/);
  assert.doesNotMatch(JSON.stringify(panel), /private-|历史消息|NaN|undefined/);
});

const security = {tools: ["search_news"], denied: 1, saved_scope: false, saved_approved: false,
  quarantined: {evidence: 2, history: 3, memory: 0}};

test("security panel distinguishes approved, local and ordinary scopes", () => {
  assert.match(text(render({...sample, security})),
    /只读工具 检索资讯 拒绝调用 1 次.*已隔离 历史消息 3 条 记忆 0 条 证据 2 条/);
  const approved = {...security, tools: ["list_saved"], saved_scope: true, saved_approved: true};
  assert.match(text(render({...sample, security: approved})), /只读工具 查询收藏.*已授权模型使用收藏资料/);
  const local = {...approved, tools: [], saved_approved: false};
  assert.match(text(render({...sample, security: local})), /无工具.*未授权模型使用收藏资料/);
});

test("known risk classes and nonnegative masking counts only", () => {
  const audit = {...security, tool_risk: "public_read", masked_input: 2, masked_output: 1};
  assert.match(text(render({...sample, security: audit})), /公开资料只读.*输入 2 处，输出 1 处/);
  const saved = {...audit, tools: ["list_saved"], saved_scope: true, saved_approved: true, tool_risk: "private_read"};
  assert.match(text(render({...sample, security: saved})), /私人收藏只读/);
  const invalid = {...audit, tool_risk: "arbitrary-name", masked_input: -1, masked_output: "secret"};
  assert.doesNotMatch(text(render({...sample, security: invalid})), /arbitrary-name|secret|脱敏/);
});

test("security labels and counters never echo arbitrary tool names, arguments, secrets or traces", () => {
  assert.deepEqual(toolLabels(["private-tool", "constructor", "list_saved", "list_saved"]), ["查询收藏"]);
  const malformed = {...security, tools: ["private-tool", "constructor", "search_news"], denied: "private-denials",
    token: "private-token", args: ["private-args"], quarantined: {evidence: 1, memory: "private-note", history: -3}};
  const panel = render({...sample, security: malformed});
  assert.match(text(panel), /检索资讯.*证据 1 条/);
  assert.doesNotMatch(JSON.stringify(panel), /private-|constructor|历史消息|拒绝调用|记忆/);
  for (const old of [null, {}, {tools: []}, {tools: "private"}]) {
    assert.equal(JSON.stringify(render({...sample, security: old})), JSON.stringify(render(sample)));
  }
});
