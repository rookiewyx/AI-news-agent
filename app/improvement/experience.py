"""Read-only, bounded experience view over existing local checkpoints and traces."""
from collections import Counter
import json


# Only these fixed descriptions are public. Never turn stored text into policy instructions.
SIGNALS = {
    "helpful": ("feedback", "用户认为有帮助", "保留同类成功场景，改动后检查是否仍能通过。"),
    "irrelevant": ("feedback", "用户反馈内容不相关", "对照同名项目和相邻版本，检查误召回。"),
    "date": ("feedback", "用户反馈日期有误", "检查时区边界及发布与修订时间的区别。"),
    "citation": ("feedback", "用户反馈引用有误", "检查原文片段、引用编号和论断是否一致。"),
    "other": ("feedback", "用户反馈其他问题", "单独复核，暂不据此更改检索策略。"),
    "no_candidates": ("trace", "检索无候选", "先确认资料是否收录，再测试术语别名补查。"),
    "missing_target": ("trace", "证据未覆盖指定对象或版本", "按对象分别查找证据并保留版本约束。"),
    "low_support": ("trace", "候选相关性不足", "检查术语表达差异，同时保留无证据测试。"),
    "comparison_gap": ("trace", "比较问题证据不足", "检查各比较对象是否分别有直接证据。"),
    "alias_hit": ("trace", "问答补查后命中资料", "核对补查结果与原始问题的实体和版本是否一致。"),
    "tool_error": ("trace", "工具调用受阻", "检查参数、权限范围和调用预算。"),
    "tool_context_limit": ("trace", "工具没有空间加入完整资料", "检查生成阶段剩余的上下文空间和已有证据，避免重复检索。"),
    "tool_denied": ("trace", "工具权限不足", "核对本轮开放的工具与用户授权，不要自动扩大检索权限。"),
    "content_isolated": ("trace", "外部内容已隔离", "核对来源是否含有指令式内容，评估是否误拦正常资料。"),
    "budget_blocked": ("trace", "执行达到预算限制", "查看该次执行的时间、模型调用次数、上下文估算和 Token 记录。"),
    "generation_incomplete": ("trace", "模型生成未完成", "检查模型连接、超时和备用回答路径。"),
    "verifier_unavailable": ("trace", "核验未返回有效结果", "检查核验服务和返回结构。"),
    "claim_rejected": ("trace", "草稿含未通过核验的结论", "核对原文支持范围，限制无依据的推断。"),
    "repair_hit": ("trace", "修复后有结论通过核验", "回归测试修复后的引用和原文一致性。"),
    "plan_fallback": ("workflow", "模型规划回退", "检查规划响应格式和比较对象完整性。"),
    "search_interrupted": ("workflow", "专题检索中断", "检查检索服务和资料覆盖，保留已完成步骤。"),
    "subject_gap": ("workflow", "专题存在未命中的检索对象", "检查该对象的版本号、术语及资料范围。"),
    "draft_interrupted": ("workflow", "专题起草中断", "检查模型调用状态，继续时复用证据快照。"),
    "verify_interrupted": ("workflow", "专题核验中断", "检查核验服务及冻结证据，确认后再继续。"),
    "replan_hit": ("workflow", "专题改写后命中资料", "在独立问题上验证同类补查能否稳定改善检索。"),
}


def _records(items):
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _turn_signals(feedback, trace, calls, blocked=None):
    codes, votes = set(), set()
    if blocked:
        codes.add("budget_blocked")
    if feedback in ("helpful", "irrelevant", "date", "citation", "other"):
        codes.add(feedback)
    if feedback == "irrelevant":
        votes.add("precision")
    events = _records(trace)
    # Only the final decision reflects the outcome after any corrective retrieval.
    last = next((e for e in reversed(events)
                 if e.get("guard_decision") in ("accept", "abstain", "empty", "browse")), {})
    if last.get("guard_decision") in ("abstain", "empty"):
        reason = last.get("guard_reason")
        if last["guard_decision"] == "empty":
            codes.add("no_candidates")
            votes.add("aliases")
        elif reason in ("missing_target", "low_support"):
            codes.add(reason)
            votes.add("coverage" if reason == "missing_target" else "aliases")
        if last.get("comparison") is True:
            codes.add("comparison_gap")
            votes.add("coverage")
    elif last.get("guard_decision") == "accept" and last.get("extra_reads") == 1:
        codes.add("alias_hit")
        votes.add("aliases")
    for event in events:
        node, status = event.get("node"), event.get("status")
        if node == "工具调用" and status == "context_limit":
            codes.add("tool_context_limit")
        if node == "工具调用" and status == "permission_denied":
            codes.add("tool_denied")
        if node in ("工具调用", "检索证据") and type(event.get("quarantined")) is int and event["quarantined"] > 0:
            codes.add("content_isolated")
        if node == "工具调用" and status in (
            "scope_conflict", "invalid_arguments", "unknown_tool", "budget_exhausted", "evidence_limit",
            "store_busy", "store_error", "invalid_output", "ledger_error",
        ):
            codes.add("tool_error")
        if node in ("DeepSeek Harness", "DeepSeek 原生 HTTP") and status == "fallback":
            codes.add("generation_incomplete")
        accepted, total = event.get("accepted"), event.get("total")
        if node == "证据校验":
            if status == "fallback":
                codes.add("verifier_unavailable")
            elif type(accepted) is int and type(total) is int and 0 <= accepted < total:
                codes.add("claim_rejected")
        if node == "证据修复" and type(accepted) is int and accepted > 0:
            codes.add("repair_hit")
    if not blocked and any(c.get("operation") == "draft" and c.get("status") == "incomplete" for c in _records(calls)):
        codes.add("generation_incomplete")
    return codes, set() if feedback == "helpful" else votes


def _turns(db):
    if not {"kind", "details"} <= {row["name"] for row in db.execute("PRAGMA table_info(runs)")}:
        return
    rows = db.execute("""
        SELECT json_extract(details,'$.run_id','$.feedback','$.trace','$.calls','$.execution.blocked')
        FROM runs WHERE kind='assistant' AND CASE WHEN json_valid(details) THEN
            json_extract(details,'$.request_mode')='research'
            AND NOT coalesce(json_extract(details,'$.snapshot'),0) END
        ORDER BY rowid DESC LIMIT 200
    """)
    seen = set()
    for (data,) in rows:
        run_id, feedback, trace, calls, blocked = json.loads(data)
        if isinstance(run_id, str) and run_id:
            if run_id in seen:
                continue
            seen.add(run_id)
        yield _turn_signals(feedback, trace, calls, blocked)


def _job_signals(steps, plan_failed, blocked=None):
    codes, votes = set(), set()
    if blocked:
        codes.add("budget_blocked")
    multiple = sum(step[0] == "search" for step in steps) > 1
    if plan_failed:
        codes.add("plan_fallback")
    for tool, status, hits, alternate_hits in steps:
        if tool == "search":
            if status == "done" and type(alternate_hits) is int and alternate_hits > 0:
                codes.add("replan_hit")
                votes.add("aliases")
            if status == "failed" and not blocked:
                if hits == 0:
                    codes.add("subject_gap")
                    votes.add("coverage" if multiple else "aliases")
                else:
                    codes.add("search_interrupted")
        elif status == "failed" and not blocked and tool in ("draft", "verify"):
            codes.add(tool + "_interrupted")
    return codes, votes


def _jobs(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(research_jobs)")}
    if not {"workflow", "status"} <= columns:
        return
    queued = "id" in columns and db.execute("PRAGMA table_info(report_queue)").fetchone()
    # Keep drafts, evidence batches and queries inside SQLite. The optional
    # planner is the first operation. A revised search has at most one replan.
    rows = db.execute(f"""
        WITH recent AS (
            SELECT j.status, j.workflow, {'q.state' if queued else 'NULL'} AS queue
            FROM research_jobs j {'LEFT JOIN report_queue q ON j.id=q.job_id' if queued else ''}
            ORDER BY j.rowid DESC LIMIT 100
        )
        SELECT (SELECT json_group_array(json_array(
                    json_extract(s.value,'$.tool'), json_extract(s.value,'$.status'),
                    json_extract(s.value,'$.hits'), json_extract(s.value,'$.replans[0].hits')))
                FROM json_each(workflow,'$.steps') s WHERE s.type='object'),
               json_extract(workflow,'$.calls[0].operation')='report_plan'
                   AND json_extract(workflow,'$.calls[0].status') IN ('invalid','incomplete'),
               json_extract(workflow,'$.execution.blocked')
        FROM recent WHERE status IN ('interrupted','review','approved') AND queue IS NULL
            AND CASE WHEN json_valid(workflow) THEN json_type(workflow,'$.steps')='array' END
    """)
    for steps, plan_failed, blocked in rows:
        yield _job_signals(json.loads(steps), plan_failed, blocked)


def experience_summary(store):
    """One vote per strategy per turn or job. Signals are observations, not correctness labels."""
    counts = Counter()
    priority = Counter(coverage=0, aliases=0, precision=0)
    turns = jobs = 0
    with store.connection() as db:
        db.execute("BEGIN")
        for codes, votes in _turns(db):
            counts.update(codes)
            priority.update(votes)
            turns += 1
        for codes, votes in _jobs(db):
            counts.update(codes)
            priority.update(votes)
            jobs += 1
    signals = []
    for code, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
        source, label, suggestion = SIGNALS[code]
        signals.append(dict(code=code, count=count, source=source, label=label, suggestion=suggestion))
    return dict(turns=turns, jobs=jobs, signals=signals, priority=dict(priority))
