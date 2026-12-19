import assert from "node:assert/strict";
import test from "node:test";
import {modelStatus} from "../../web/library.js";

test("coverage counts archives with retained records, freshness excludes registry timestamps", () => {
  const sources = [
    {state: "ok", model_count: 4, latest_model_at: "2026-12-14", not_modified: true, count: 0},
    {state: "ok", model_count: 8, latest_model_at: "2026-12-18", registry: true},
    {state: "error", model_count: 3, latest_model_at: "2026-09-10"},
    {state: "pending", model_count: 0},
    {state: "error", name: "paper feed"}
  ];
  assert.equal(modelStatus(sources, s => s), "已收录 3/4 个模型来源 · 最新公告 2026-12-14 · 1 个来源采集失败");
  assert.equal(modelStatus([], String), "暂无模型来源信息");
});
