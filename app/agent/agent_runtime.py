"""One metered execution per question or report attempt. No prompt content in events."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from inspect import iscoroutine
import logging
import os
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.agent.context_engine import ContextUsage, pack
from app.agent.model_runtime import FAILURES, InvocationMeter, ModelRunError, ModelRuntime, TURN_TIMEOUT, normalize_usage
from app.security.governance import SecurityUsage, audit_tools, turn_tools
from app.security.privacy import redact_payload
from app.security.tool_policy import tool_risk
from app.tools.research_tools import MAX_CALLS, RetrievalScope

logger = logging.getLogger(__name__)
EVENT_LIMIT = 64


class ExecutionLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    model_calls: int = Field(default=10, ge=1)
    tokens: int = Field(default=32_000, ge=1)
    context_tokens: int = Field(default=8192, ge=1)
    tools: int = Field(default=MAX_CALLS, ge=0, le=MAX_CALLS)
    turn_seconds: int = Field(default=90, ge=1, le=90)
    report_seconds: int = Field(default=180, ge=1)

    @classmethod
    def from_env(cls):
        values = {}
        for name in cls.model_fields:
            key = "RADAR_BUDGET_" + name.upper()
            raw = os.getenv(key, "").strip()
            if raw:
                if not raw.isascii() or not raw.isdecimal():
                    raise ValueError(f"{key} must be an integer")
                values[name] = int(raw)
        return cls(**values)


Stage = Literal["run", "retrieve", "search", "replan", "freeze", "verify", "tool", "excerpt", "sources",
                "report_plan", "radar_query", "draft", "radar_verdict", "research_worker", "research_critic", "radar_repair"]
Outcome = Literal["running", "completed", "fallback", "interrupted", "cancelled", "failed"]
StopReason = Literal["", "model_calls", "tokens", "time", "context"]
STOP_MESSAGES = {"model_calls": "已用完模型调用次数预算", "tokens": "已达到模型 Token 预算",
                 "time": "本次执行已达到时间上限", "context": "必要上下文超过单次输入预算，本次调用未发送"}


class RunEvent(BaseModel):
    """Fixed vocabulary only. User-controlled tool arguments, errors and drafts stay private."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    seq: int
    at_ms: int
    stage: Stage
    status: Literal["started", "completed", "failed", "cancelled", "interrupted", "fallback",
                    "blocked", "retry", "reused", "empty"]


class RunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    status: Outcome
    limits: ExecutionLimits
    model_calls: int
    requests: int
    tokens: int
    tools: int
    elapsed_ms: int
    blocked: StopReason
    hook_errors: int
    events: list[RunEvent] = Field(max_length=EVENT_LIMIT)
    context: list[ContextUsage] = Field(default_factory=list, max_length=EVENT_LIMIT)
    security: SecurityUsage | None = None


Hook = Callable[[str, RunEvent], None]


class EventBus:
    """Synchronous, per-attempt observers. Authorization always runs outside this bus."""

    def __init__(self, hooks: tuple[Hook, ...]):
        self._observers = list(hooks)
        self.errors = 0

    def subscribe(self, hook: Hook):
        self._observers.append(hook)

    def publish(self, run_id: str, event: RunEvent):
        for hook in tuple(self._observers):
            try:
                result = hook(run_id, event)
                if iscoroutine(result):
                    result.close()
                    raise TypeError("Execution observers must be synchronous")
            except (Exception, asyncio.CancelledError) as exc:
                self._observers.remove(hook)
                self.errors += 1
                logger.warning("Disabled execution observer (%s)", type(exc).__name__)


class Execution:
    """Calls is the original accounting ledger, shared across manual report resumes."""

    def __init__(self, limits: ExecutionLimits, *, calls: list[dict] | None = None,
                 hooks: tuple[Hook, ...] = (), report=False, saved_approved=False):
        self.run_id = uuid4().hex
        self.limits = limits.model_copy(update={"tools": 0}) if report else limits
        self.calls = [] if calls is None else calls
        self.bus = EventBus(hooks)
        self.reserve: Callable[[], Awaitable[None]] | None = None
        self.started = monotonic()
        self.deadline = self.started + (limits.report_seconds if report else limits.turn_seconds)
        self.events: list[RunEvent] = []
        self.context: list[ContextUsage] = []
        self.security = SecurityUsage()
        self.tool_trace: list[dict] = []
        self.saved_approved = saved_approved is True and not report
        self.blocked: StopReason = ""
        self.closed = False
        self.reserved_tokens = 0
        self.emit("run", "started")

    def elapsed(self):
        return round((monotonic() - self.started) * 1000)

    def remaining(self):
        return max(0.0, self.deadline - monotonic())

    def emit(self, stage: Stage, status: str):
        if self.closed:
            return
        seq = self.events[-1].seq + 1 if self.events else 1
        event = RunEvent(seq=seq, at_ms=self.elapsed(), stage=stage, status=status)
        self.events.append(event)
        del self.events[:-EVENT_LIMIT]
        self.bus.publish(self.run_id, event)

    def finish(self, outcome: Outcome):
        # Publish the terminal notification only after the underlying transaction commits.
        if not self.closed:
            self.emit("run", outcome)
            self.closed = True

    @property
    def requests(self):
        return sum(c.get("requests", 0) for c in self.calls)

    @property
    def usage(self):
        return {key: sum(c.get("usage", {}).get(key, 0) for c in self.calls) for key in normalize_usage(0)}

    @property
    def tokens(self):
        return sum(self.usage.values())

    @property
    def tools(self):
        return sum(c.get("tools", 0) for c in self.calls)

    @property
    def tools_remaining(self):
        return max(0, self.limits.tools - self.tools)

    @property
    def message(self):
        return STOP_MESSAGES.get(self.blocked, "")

    def record(self, status: Outcome = "running") -> RunRecord:
        # Terminal state is stored once in status. Events are the preceding transitions.
        return RunRecord(run_id=self.run_id, status=status, limits=self.limits, elapsed_ms=self.elapsed(),
                         model_calls=len(self.calls), requests=self.requests,
                         tokens=self.tokens, tools=self.tools, blocked=self.blocked,
                         events=list(self.events), hook_errors=self.bus.errors, context=self.context,
                         security=self.security.model_copy(deep=True))

    def _check(self, operation):
        if not self.remaining():
            self.blocked = "time"
        elif len(self.calls) >= self.limits.model_calls:
            self.blocked = "model_calls"
        elif self.tokens >= self.limits.tokens:
            self.blocked = "tokens"
        if self.blocked:
            self.emit(operation, "blocked")
            raise ModelRunError(self.message)

    async def invoke(self, provider: ModelRuntime, operation, system, prompt, *, max_tokens=4096, timeout=TURN_TIMEOUT, **options):
        if self.closed:
            raise RuntimeError("Execution already finished")
        self._check(operation)
        # Mask before excerpt selection so cropping cannot leave half a credential.
        prompt, masked = redact_payload(prompt)
        self.security.masked_input += masked
        prepared = pack(operation, system, prompt, self.limits.context_tokens)
        self.context.append(prepared.usage)
        del self.context[:-EVENT_LIMIT]
        if prepared.usage.blocked:
            self.blocked = "context"
            self.emit(operation, "blocked")
            raise ModelRunError(self.message)
        meter = InvocationMeter()
        if "database" in options:
            if operation != "draft" or not self.tools_remaining:
                raise ValueError("Tool access is unavailable for this operation")
            scope = options.get("scope")
            profile = prompt.get("profile") if isinstance(prompt, dict) else None
            if not isinstance(scope, RetrievalScope) or not isinstance(profile, dict):
                raise ModelRunError("缺少本轮工具范围或任务模式")
            approved = self.saved_approved and scope.saved
            mode = profile.get("mode")
            granted = turn_tools(mode, scope, approved)
            if not granted:
                raise ModelRunError("本轮不允许使用该工具")
            options["allow_saved"] = approved
            self.security.tools = list(granted)
            self.security.tool_risk = tool_risk(granted[0])
            options["tool_limit"] = min(self.tools_remaining, options.get("tool_limit", self.tools_remaining))
            options["context_remaining"] = self.limits.context_tokens - prepared.usage.after
        reserve_tokens = prepared.usage.after + max_tokens if operation == "research_worker" else 0
        if reserve_tokens and self.tokens + self.reserved_tokens + reserve_tokens > self.limits.tokens:
            self.emit(operation, "blocked")
            raise ModelRunError("并行任务剩余预算不足")
        self.reserved_tokens += reserve_tokens
        call = dict(operation=operation, status="incomplete", requests=0, usage=normalize_usage(0))
        self.calls.append(call)
        self.emit(operation, "started")
        started = monotonic()
        outcome = "failed"
        try:
            if self.reserve:
                # Reserve before dispatch, even if this process dies during the remote request.
                await self.reserve()
            remaining = min(timeout, self.remaining())
            if remaining <= 0:
                self.blocked = "time"
                raise ModelRunError(self.message)
            async with asyncio.timeout(remaining):
                budget = self.limits.tokens - self.tokens - self.reserved_tokens + reserve_tokens
                if budget <= 0:
                    self.blocked = "tokens"
                    raise ModelRunError(self.message)
                general = (operation == "draft" and isinstance(prompt, dict)
                           and prompt.get("profile", {}).get("mode") == "general" and "database" not in options)
                if not general:
                    options.pop("on_text", None)
                result = await provider.run(system, prepared.text, operation=operation, json_output=not general,
                                            max_tokens=min(max_tokens, budget), token_budget=budget,
                                            timeout=remaining, meter=meter, **options)
            meter.latest = (result.model_requests, normalize_usage(result.tokens, getattr(result, "usage", None)))
            if "database" in options:
                meter.tool_trace = result.trace
            # Sanitize before the answer can become a checkpoint or a verifier input.
            answer, masked = redact_payload(result.answer)
            if masked:
                self.security.masked_output += masked
                result = replace(result, answer=answer)
            call["status"] = "ok"
            outcome = "completed"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except TimeoutError as exc:
            meter.failure = "timeout"
            if not self.remaining():
                self.blocked = "time"
            raise ModelRunError(self.message or "模型调用超时") from exc
        finally:
            self.reserved_tokens -= reserve_tokens
            call["requests"], call["usage"] = meter.latest
            if meter.model:
                call["model"] = meter.model
            if meter.failure in FAILURES:
                call["failure"] = meter.failure
            call.update(ms=round((monotonic() - started) * 1000), tools=meter.tools)
            if "database" in options:
                self.tool_trace = audit_tools(meter.tool_trace)
                for tool in self.tool_trace:
                    status = tool["status"]
                    if status in ("permission_denied", "unknown_tool"):
                        self.security.denied += 1
                    self.security.quarantined.evidence += tool.get("quarantined", 0)
                    self.emit("tool", "completed" if status in ("ok", "no_results") else "failed")
            self.emit(operation, outcome)
