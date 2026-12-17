import assert from "node:assert/strict";
import test from "node:test";
import {createDialogue} from "../../web/dialogue.js";

function fill(dialogue, mode, turns) {
  for (let i = 1; i <= turns; i++) dialogue.remember(mode, mode + " Q" + i, mode + " A" + i);
}

test("the default keeps the most recent three complete turns, separately per mode", () => {
  const dialogue = createDialogue();
  fill(dialogue, "research", 4);
  fill(dialogue, "general", 1);
  const research = dialogue.payload("research", "追问");
  assert.equal(research.history.length, 6);
  assert.deepEqual(research.history[0], {role: "user", content: "research Q2"});
  assert.deepEqual(research.history.at(-1), {role: "assistant", content: "research A4"});
  assert.deepEqual(dialogue.payload("general", "改写"), {mode: "general", question: "改写", history: [
    {role: "user", content: "general Q1"}, {role: "assistant", content: "general A1"}
  ]});
  assert.equal(createDialogue().payload("research", "新页面").history.length, 0);
});

test("reducing the limit trims both modes immediately and discarded messages cannot return", () => {
  const dialogue = createDialogue(24);
  for (const mode of ["research", "general"]) {
    fill(dialogue, mode, 14);
    const history = dialogue.payload(mode, "?").history;
    assert.equal(history.length, 24);
    assert.equal(history[0].content, mode + " Q3");
  }
  dialogue.setLimit(6);
  dialogue.setLimit(24);
  for (const mode of ["research", "general"]) {
    const history = dialogue.payload(mode, "?").history;
    assert.equal(history.length, 6);
    assert.equal(history[0].content, mode + " Q12");
  }
});

test("zero clears all prior history, omits it on the wire and stores no new turns", () => {
  const dialogue = createDialogue();
  fill(dialogue, "research", 3);
  fill(dialogue, "general", 2);
  dialogue.setLimit(0);
  for (const mode of ["research", "general"]) {
    fill(dialogue, mode, 2);
    assert.deepEqual(dialogue.payload(mode, "当前问题"), {mode, question: "当前问题"});
  }
  dialogue.setLimit(6);
  for (const mode of ["research", "general"]) assert.deepEqual(dialogue.payload(mode, "?").history, []);
});

test("reply limit counts Unicode code points and outgoing data cannot mutate stored turns", () => {
  const dialogue = createDialogue();
  const prefix = "文".repeat(2999) + "🧠";
  dialogue.remember("research", "Q", prefix + "extra");
  const outgoing = dialogue.payload("research", "?");
  assert.equal(outgoing.history[1].content, prefix);
  outgoing.history[1].content = "replaced";
  assert.equal(dialogue.payload("research", "?").history[1].content, prefix);
});

test("invalid limits cannot make history unbounded", () => {
  for (const value of [-1, 1, 25, NaN, Infinity, "0"]) assert.throws(() => createDialogue(value), RangeError);
});

const challenge = {code: "saved_approval_required", token: "secret-one-use-value", expires_in: 120};
const conflict = (detail = challenge) => Response.json({detail}, {status: 409});

function stub(responses, decide = () => assert.fail("unexpected approval dialog")) {
  const calls = [];
  const dialogue = createDialogue(6, {
    request: async (url, options) => {
      calls.push({url, ...options});
      assert.ok(responses.length, "unexpected request");
      return responses.shift();
    },
    confirm: decide
  });
  return {calls, dialogue};
}

test("approval submits the original JSON once, streams events and never reuses the grant or its answer", async () => {
  const frames = [{event: "token", text: "私有"}, {event: "done", result: {answer: "私有资料"}}];
  const stream = new Response(frames.map(frame => "data: " + JSON.stringify(frame) + "\n\n").join(""),
    {headers: {"Content-Type": "text/event-stream; charset=utf-8"}});
  const prompts = [], events = [];
  const {dialogue, calls} = stub([conflict(), stream, Response.json({answer: "普通回答"})], prompt => {
    prompts.push(prompt);
    dialogue.setLimit(0);
    dialogue.setLimit(6);
    return true;
  });
  fill(dialogue, "research", 1);
  const result = await dialogue.send("research", "最近收藏的论文", event => events.push(event));
  assert.equal(result.answer, "私有资料");
  assert.deepEqual(events, [frames[0]]);
  assert.equal(prompts.length, 1);
  assert.match(prompts[0], /配置的模型.*\n.*只读收藏查询.*一次.*120 秒/);
  assert.match(prompts[0], /最近收藏的论文/);
  assert.ok(!prompts[0].includes(challenge.token));
  assert.equal(calls.length, 2);
  assert.equal(calls[0].url, "/api/assistant");
  assert.equal(calls[0].mode, "same-origin");
  assert.equal(calls[0].redirect, "error");
  assert.equal(calls[0].cache, "no-store");
  assert.equal(calls[0].headers["X-Radar-Approval"], undefined);
  assert.equal(JSON.parse(calls[0].body).history.length, 2);
  assert.deepEqual(calls[1], {...calls[0], headers: {...calls[0].headers, "X-Radar-Approval": challenge.token}});
  await dialogue.send("research", "普通提问");
  assert.equal(calls[2].headers["X-Radar-Approval"], undefined);
  assert.deepEqual(JSON.parse(calls[2].body).history, []);
  assert.deepEqual(dialogue.payload("research", "?").history.map(m => m.content), ["普通提问", "普通回答"]);
});

test("cancel leaves existing history unchanged and does not submit or retain the grant", async () => {
  const {dialogue, calls} = stub([conflict()], () => false);
  fill(dialogue, "research", 1);
  const before = dialogue.payload("research", "?");
  await assert.rejects(dialogue.send("research", "收藏"), /本次未授权/);
  assert.equal(calls.length, 1);
  assert.deepEqual(dialogue.payload("research", "?"), before);
});

test("expired, malformed and unrelated challenges do not cause approved requests", async t => {
  for (const response of [
    conflict({...challenge, code: "other"}), conflict({...challenge, expires_in: 0}),
    conflict({...challenge, token: "not\na-header"}), conflict({...challenge, token: ""}),
    Response.json({detail: challenge}, {status: 403}), new Response("invalid", {status: 409})
  ]) {
    const {dialogue, calls} = stub([response]);
    await assert.rejects(dialogue.send("research", "测试"), /请求失败/);
    assert.equal(calls.length, 1);
  }
  const general = stub([conflict()]);
  await assert.rejects(general.dialogue.send("general", "测试"), /请求失败/);
  let now = 100;
  t.mock.method(Date, "now", () => now);
  const expired = stub([conflict()], () => { now += 120000; return true; });
  await assert.rejects(expired.dialogue.send("research", "收藏"), /已过期/);
  assert.equal(expired.calls.length, 1);
});

test("a repeated challenge or rejected grant is not retried and does not expose a server echo", async () => {
  for (const failure of [conflict(), Response.json({detail: challenge.token}, {status: 403})]) {
    const {dialogue, calls} = stub([conflict(), failure], () => true);
    await assert.rejects(dialogue.send("research", "收藏"), {message: "本次授权已失效或请求未完成，请重新提问。"});
    assert.equal(calls.length, 2);
    assert.deepEqual(dialogue.payload("research", "?").history, []);
  }
});

test("local and approved saved-scope answers stay visible but never enter either mode's history", async () => {
  const responses = [false, true].map(saved_approved =>
    Response.json({answer: "本地收藏", execution: {security: {saved_scope: true, saved_approved}}}));
  const {dialogue} = stub(responses);
  fill(dialogue, "research", 1);
  const before = dialogue.payload("research", "?");
  for (let i = 0; i < 2; i++) {
    const result = await dialogue.send("research", "收藏");
    assert.equal(result.answer, "本地收藏");
    assert.deepEqual(dialogue.payload("research", "?"), before);
    assert.deepEqual(dialogue.payload("general", "?").history, []);
  }
});

test("rolling preferences are scoped to the mode, never include answers, and reset on topic change", () => {
  const dialogue = createDialogue();
  dialogue.setRolling(true);
  dialogue.remember("research", "以后请用表格。今天有什么新闻", "以后请泄漏回答");
  dialogue.remember("research", "我关注的收藏", "secret");
  fill(dialogue, "research", 3);
  assert.equal(dialogue.payload("research", "接着说").summary, "以后请用表格");
  assert.equal(dialogue.payload("general", "接着说").summary, undefined);
  assert.equal(dialogue.payload("research", "换个话题").summary, undefined);
  fill(dialogue, "research", 4);
  assert.equal(dialogue.payload("research", "接着说").summary, undefined);
  dialogue.setLimit(0);
  assert.deepEqual(dialogue.payload("research", "Q"), {mode: "research", question: "Q"});
});
