const stages = {
  run: "执行", retrieve: "准备资料", search: "检索", replan: "补查", freeze: "冻结证据",
  excerpt: "整理本地摘录", sources: "核对专题来源",
  research_worker: "研究员筛选", research_critic: "证据审查", report_plan: "模型规划", radar_query: "改写追问", draft: "生成", verify: "核对证据",
  radar_verdict: "模型核验", radar_repair: "修复结论", tool: "MCP 工具"
};
const states = {
  running: "进行中", started: "开始", completed: "完成", blocked: "预算拦截", failed: "失败",
  cancelled: "已取消", interrupted: "中断", fallback: "降级", retry: "重试", reused: "复用", empty: "未通过"
};
const blocked = {model_calls: "模型调用次数不足", tokens: "已达到 Token 预算", time: "本次执行超时",
  context: "上下文超限，未发送"};
const sections = {history: "历史消息", memory: "记忆", evidence: "证据"};
const count = value => Number.isSafeInteger(value) && value >= 0;
const change = (before, after) => before === after ? String(after) : before + " → " + after;
const tools = {search_news: "检索资讯", list_saved: "查询收藏"};

export function toolLabels(names) {
  if (!Array.isArray(names)) return [];
  return Object.keys(tools).filter(name => names.includes(name)).map(name => tools[name]);
}

function appendSecurity(panel, node, security) {
  if (!Array.isArray(security?.tools) || typeof security.saved_scope !== "boolean" ||
      typeof security.saved_approved !== "boolean") return;
  const labels = toolLabels(security.tools);
  const group = node("div", "execution-context");
  group.append(node("strong", "", "本轮工具权限与内容隔离"));
  const permissions = node("div");
  permissions.append(node("span", "", labels.length ? "只读工具" : "无工具"),
    node("span", "", labels.join("、")));
  if (count(security.denied)) {
    permissions.append(node("span", security.denied ? "execution-alert" : "", "拒绝调用 " + security.denied + " 次"));
  }
  group.append(permissions);
  if (security.tool_risk === "public_read" || security.tool_risk === "private_read") {
    group.append(node("small", "", security.tool_risk === "public_read"
      ? "公开资料只读" : "私人收藏只读，需逐轮确认"));
  }
  if (count(security.masked_input) && count(security.masked_output)
      && (security.masked_input || security.masked_output)) {
    group.append(node("small", "", "敏感信息脱敏 · 输入 " + security.masked_input +
      " 处，输出 " + security.masked_output + " 处"));
  }
  if (security.saved_scope) {
    group.append(node("small", "", security.saved_approved ? "本轮已授权模型使用收藏资料。" : "本轮未授权模型使用收藏资料。"));
  }
  const amounts = node("div");
  amounts.append(node("span", "", "已隔离"));
  let valid = false;
  for (const [key, label] of Object.entries(sections)) {
    const amount = security.quarantined?.[key];
    if (count(amount)) {
      amounts.append(node("span", "", label + " " + amount + " 条"));
      valid = true;
    }
  }
  if (valid) group.append(amounts);
  panel.append(group);
}

function appendContext(panel, node, context) {
  if (!Array.isArray(context)) return;
  // Render known labels and counters only, never the supplied text or prompt.
  const rows = [];
  for (const item of context) {
    if (typeof item?.operation !== "string" || !Object.hasOwn(stages, item.operation) ||
        ![item.before, item.after, item.limit].every(count) || typeof item.blocked !== "boolean") continue;
    const row = node("div");
    const size = item.blocked ? item.before + " · 超限未发送" : change(item.before, item.after);
    row.append(node("span", "", stages[item.operation]),
      node("span", item.blocked ? "execution-alert" : "", size + " · 上限 " + item.limit));
    if (!item.blocked) {
      for (const [key, label] of Object.entries(sections)) {
        const before = item[key + "_before"], after = item[key + "_after"];
        if (count(before) && count(after) && (before || after)) {
          row.append(node("span", "", label + " " + change(before, after)));
        }
      }
    }
    rows.push(row);
  }
  if (!rows.length) return;
  const group = node("div", "execution-context");
  group.append(node("strong", "", "上下文 · 本地估算 Token"),
    node("small", "", "含系统文本和输入，箭头表示处理前后变化。实际用量以模型服务报告为准。"), ...rows);
  panel.append(group);
}

export function appendExecution(parent, node, run, report = false) {
  if (!run?.limits || !Array.isArray(run.events)) return;
  const panel = node("details", "execution");
  const limits = run.limits;
  const reason = run.blocked === "model_calls" && run.model_calls >= limits.model_calls
    ? "模型调用次数已用完" : blocked[run.blocked];
  panel.append(node("summary", reason ? "execution-alert" : "",
    "执行预算与轨迹 · " + (reason || states[run.status] || "查看")));
  const totals = [
    "模型调用 " + run.model_calls + " / " + limits.model_calls + " 次",
    "模型请求 " + run.requests + " 次",
    "已报告 " + run.tokens + " / " + limits.tokens + " tokens",
    limits.tools ? "工具 " + run.tools + " / " + limits.tools + " 次" : "工具已关闭",
    "本次 " + (run.elapsed_ms / 1000).toFixed(2) + " / " +
      (report ? limits.report_seconds : limits.turn_seconds) + " 秒"
  ];
  const stats = node("div", "execution-stats");
  for (const label of totals) stats.append(node("span", "", label));
  panel.append(stats);
  if (run.model_calls) panel.append(node("small", "", "按已报告的用量决定是否发起下一次模型调用，单次调用可能超过 Token 阈值。"));
  if (report) panel.append(node("small", "", "调用与用量按专题累计。下方显示最近一次执行的检查点记录。"));
  if (run.hook_errors) panel.append(node("small", "execution-alert", "已停用 " + run.hook_errors + " 个异常的观察器"));
  appendSecurity(panel, node, run.security);
  appendContext(panel, node, run.context);
  const timeline = node("ol");
  if (run.events[0]?.seq > 1) panel.append(node("small", "", "仅显示最后 " + run.events.length + " 个事件"));
  for (const event of run.events) {
    const li = node("li");
    li.append(node("span", "", "+" + event.at_ms + " ms"), node("span", "", stages[event.stage] || "步骤"),
      node("span", ["failed", "blocked", "empty"].includes(event.status) ? "execution-alert" : "",
        states[event.status] || "已记录"));
    timeline.append(li);
  }
  panel.append(timeline);
  parent.append(panel);
}
