"""Run the official DeepSeek Harness SDK in an isolated, read-only tool profile."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from app.paths import MCP_SERVER
from app.security.governance import model_sources

if TYPE_CHECKING:
    from app.tools.research_tools import RetrievalScope

SDK_VERSION = "0.2.2rc2"
MCP_VERSION = "1.30.0"
TURN_TIMEOUT = 45
OFFICIAL_BASE_URL = "https://api.deepseek.com/anthropic"
USAGE_COMPONENTS = ("input", "output", "cache_read", "cache_write")
DISABLED_PLUGINS = (
    "tool-fs", "tool-working-directory", "persistent-bash", "persistent-pwsh", "mcp-resources",
    "session-log-deepseek", "plugin-package-inventory-deepseek", "llm-retry",
)


class HarnessRunError(RuntimeError):
    pass


# Never save SDK stderr, URLs, response bodies or arbitrary provider messages.
FAILURES = {
    "auth": "模型服务认证失败，请检查密钥和访问权限",
    "quota": "模型账户额度不足，请检查服务商余额",
    "rate_limit": "模型服务限流，请稍后重试",
    "request": "模型服务未接受请求，请检查模型名称、接口地址和参数",
    "server": "模型服务暂不可用，请稍后重试",
    "transport": "模型连接中断，请检查网络和服务地址",
    "timeout": "模型请求超时，请稍后重试",
    "max_tokens": "模型输出达到长度上限，已丢弃截断内容",
    "empty": "模型未返回有效文本",
    "startup": "Harness 会话启动失败，请检查服务地址和运行环境",
    "error": "DeepSeek Harness 未完成本轮回答",
}


def _turn_failure(events, kind):
    if kind in ("max-tokens", "max_tokens"):
        return "max_tokens"
    if kind != "error":
        return "error"
    end = next(e for e in reversed(events) if e.get("type") == "turn/end")
    error = end["data"]["reason"].get("error")
    if not isinstance(error, dict):
        return "error"
    status = error.get("status")
    if type(status) is int:
        if status in (408, 504):
            return "timeout"
        if 400 <= status < 500:
            return {401: "auth", 403: "auth", 402: "quota", 429: "rate_limit"}.get(status, "request")
        if 500 <= status < 600:
            return "server"
    code = error.get("code")
    if not isinstance(code, str):
        return "error"
    return {"AUTH": "auth", "QUOTA": "quota", "RATE_LIMIT": "rate_limit", "SERVER": "server",
            "INVALID_REQUEST": "request", "TRANSPORT": "transport", "STREAM_CLOSED": "transport",
            "TIMEOUT": "timeout"}.get(code, "error")


def _close_harness(sdk):
    """Finish SDK shutdown before releasing the child process's pipe wrappers."""
    # 0.2.2rc2 clears _proc and joins the readers but leaves stdout/stderr open.
    # Keep this compatibility shim local to the pinned adapter. No SDK monkey patch.
    proc = getattr(sdk.client, "_proc", None)
    try:
        sdk.close()
    finally:
        if proc is not None and proc.poll() is not None:
            with ExitStack() as pipes:
                for stream in (proc.stdout, proc.stderr, proc.stdin):
                    if stream is not None and not stream.closed:
                        pipes.callback(stream.close)


@dataclass(frozen=True)
class HarnessResult:
    answer: str
    evidence: list[dict]
    trace: list[dict]
    model_requests: int
    tokens: int = 0
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class InvocationMeter:
    """The worker publishes whole snapshots. The caller also sees them on cancellation."""
    latest: tuple[int, dict[str, int]] = field(default_factory=lambda: (0, normalize_usage(0)))
    tools: int = 0
    tool_trace: list[dict] = field(default_factory=list)
    failure: str = ""


@dataclass(frozen=True)
class HarnessRuntime:
    model: str
    api_key: str = field(repr=False)
    base_url: str | None = field(default=None, repr=False)

    @property
    def endpoint(self):
        # Passing None leaves the child process's inherited DEEPSEEK_BASE_URL
        # untouched. dotenv and Compose can both set it to an invalid empty URL.
        return (self.base_url or "").strip() or OFFICIAL_BASE_URL

    @classmethod
    def from_env(cls):
        return cls(os.getenv("DSH_MODEL", "").strip() or "deepseek-v4-flash",
                   os.getenv("DEEPSEEK_API_KEY", "").strip(),
                   os.getenv("DEEPSEEK_BASE_URL", "").strip() or None)

    @property
    def configuration_error(self):
        if not self.api_key:
            return "缺少 DEEPSEEK_API_KEY"
        try:
            url = urlsplit(self.endpoint)
            if (url.scheme not in ("http", "https") or not url.hostname or url.port == 0
                    or url.username is not None or url.query or url.fragment or any(c.isspace() for c in self.endpoint)):
                raise ValueError
        except ValueError:
            return "DEEPSEEK_BASE_URL 无效，请填写兼容 Messages 的服务地址或留空使用官方服务"
        for package, expected in (("deepseek-harness-sdk", SDK_VERSION), ("mcp", MCP_VERSION)):
            try:
                if version(package) == expected:
                    continue
            except PackageNotFoundError:
                pass
            return "请安装 requirements.txt 中的 DeepSeek Harness SDK 和 MCP 版本"
        return ""

    async def run(self, system, prompt, *, database=None, demo=False, evidence=None, on_tool=None,
                  max_tokens=4096, timeout=TURN_TIMEOUT, scope: RetrievalScope | None = None,
                  meter: InvocationMeter | None = None, tool_limit=None, context_remaining=None,
                  allow_saved=False, saved_target=""):
        """Run an isolated turn with only the read capability authorized by the host."""
        if type(allow_saved) is not bool or (allow_saved and (scope is None or not scope.saved)):
            raise ValueError("Invalid saved access grant")
        cancelled = Event()
        meter = meter or InvocationMeter()
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.to_thread(
                    self._run, system, prompt, database, demo, evidence, on_tool, max_tokens, timeout, cancelled, scope,
                    meter, tool_limit, context_remaining, allow_saved, saved_target,
                )
        except TimeoutError as error:
            meter.failure = "timeout"
            raise HarnessRunError("DeepSeek Harness 超时，已切换本地检索") from error
        finally:
            cancelled.set()

    def _run(self, system, prompt, database, demo, evidence, on_tool, max_tokens, timeout, cancelled, scope,
             meter, tool_limit, context_remaining, allow_saved, saved_target):
        from deepseek_harness import DeepSeekHarness
        from deepseek_harness.api import final_response, finish_reason
        from deepseek_harness.errors import HarnessError

        with TemporaryDirectory(prefix="frontier-radar-") as directory:
            root = Path(directory)
            patch = root / "radar-profile.yml"
            rows = [{"id": name, "disabled": True} for name in DISABLED_PLUGINS]
            result = {"evidence": evidence or [], "trace": []}
            if database is not None:
                ledger = root / "evidence.json"
                # Pass constraints directly to the local tool process, outside model-controlled arguments.
                inputs = {"database": str(database.resolve()), "demo": demo, "trace": [],
                          "evidence": model_sources(result["evidence"], saved=allow_saved), "allow_saved": allow_saved,
                          "scope": scope.store_filters() if scope is not None else None}
                if allow_saved:
                    inputs["saved_target"] = saved_target
                if tool_limit is not None:
                    inputs["tool_limit"] = tool_limit
                if context_remaining is not None:
                    inputs["context_remaining"] = context_remaining
                ledger.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
                rows.append({"insert": [{
                    "id": "mcp-radar",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": "radar", "transport": "stdio", "command": sys.executable,
                        "failOnStartupError": True,
                        "args": ["-I", "-B", "-X", "utf8", str(MCP_SERVER), str(ledger)],
                    },
                }]})
            patch.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            sdk = DeepSeekHarness(
                provider="deepseek-official", model=self.model, max_tokens=max_tokens,
                reasoning_effort="off" if database is None else None,
                profile="sdk-minimal", patches=(str(patch),), dsh_home=str(root / "dsh"),
                cwd=str(root), runtime_cwd=str(root), base_url=self.endpoint, api_key=self.api_key,
                initialize_timeout_seconds=min(12, timeout), request_timeout_seconds=6, shutdown_timeout_seconds=2,
                env={"DSH_SYSTEM_PROMPT": system, "DSH_TELEMETRY_DISABLED": "1", "PYTHONUTF8": "1",
                     "OPENALEX_API_KEY": ""},
            )
            try:
                try:
                    events, requests, usage = self._collect(sdk, prompt, on_tool, timeout, cancelled, meter)
                    meter.latest = (requests, usage)
                finally:
                    # Tool results are committed separately from the final model response.
                    if database is not None:
                        result = json.loads(ledger.read_text(encoding="utf-8"))
                        meter.tools = result.get("calls", 0)
                        meter.tool_trace = result["trace"]
                kind = finish_reason(events)
                if kind != "completed":
                    meter.failure = _turn_failure(events, kind)
                    raise HarnessRunError(FAILURES[meter.failure])
                answer = final_response(events)
                if not answer.strip():
                    meter.failure = "empty"
                    raise HarnessRunError(FAILURES[meter.failure])
                return HarnessResult(answer, result["evidence"], result["trace"], requests, sum(usage.values()), usage)
            except TimeoutError:
                raise
            except (HarnessError, ValueError, OSError) as error:
                meter.failure = "startup" if not meter.latest[0] else "error"
                raise HarnessRunError(FAILURES[meter.failure]) from error
            finally:
                _close_harness(sdk)

    @staticmethod
    def _collect(sdk, prompt, on_tool, timeout, cancelled, meter=None):
        deadline = monotonic() + timeout
        if cancelled.is_set():
            raise TimeoutError()
        session_id = sdk.start_session().id
        if cancelled.is_set():
            raise TimeoutError()
        events = []
        requests = 0
        totals = Counter()
        step_usage = normalize_usage(0)
        with sdk.client.subscribe_session_notifications(session_id) as subscription:
            # The plain prompt endpoint does not interpret user input as a native slash command.
            sdk.client.session_prompt(session_id, [{"type": "text", "text": prompt}])
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or cancelled.is_set():
                    raise TimeoutError()
                try:
                    notification = subscription.next(timeout_seconds=min(remaining, 0.5))
                except TimeoutError:
                    continue
                payload = notification.payload
                if payload.get("sessionId") != session_id:
                    continue
                if notification.method == "session.status" and payload.get("status") == "idle":
                    totals.update(step_usage)
                    return events, requests, dict(totals)
                event = payload.get("event")
                if notification.method == "session.event" and isinstance(event, dict):
                    kind = event.get("type")
                    if kind == "step/start":
                        requests += 1
                        totals.update(step_usage)
                        step_usage = normalize_usage(0)
                    if kind == "tool/call" and on_tool:
                        on_tool()
                    if kind in {"assistant/message", "step/end", "request/usage", "llm/usage"}:
                        data = event.get("data") or {}
                        message = data.get("message") or {}
                        usage = read_usage(data.get("usage") or message.get("usage"))
                        # Events repeat the same step's usage. Prefer the fullest single snapshot.
                        if (sum(usage.values()), -usage["unknown"]) > (sum(step_usage.values()), -step_usage["unknown"]):
                            step_usage = usage
                    if meter is not None and kind in {"step/start", "assistant/message", "step/end",
                                                       "request/usage", "llm/usage"}:
                        meter.latest = (requests, {k: totals[k] + v for k, v in step_usage.items()})
                    if kind in {"assistant/message", "turn/end"}:
                        events.append(event)


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def normalize_usage(total: int, breakdown: dict | None = None) -> dict[str, int]:
    """Preserve the reported total without assigning ambiguous tokens to a billing category."""
    breakdown = breakdown or {}
    total = _count(total)
    counts = {key: _count(breakdown.get(key)) for key in USAGE_COMPONENTS}
    if sum(counts.values()) > total:
        counts = dict.fromkeys(counts, 0)
    return {**counts, "unknown": total - sum(counts.values())}


def read_usage(usage) -> dict[str, int]:
    """Accept either Anthropic Messages counters or native Harness usage events."""
    if not isinstance(usage, dict):
        return normalize_usage(0)
    anthropic = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    native = ("input", "output", "cacheRead", "cacheWrite")
    fields = anthropic if any(field in usage for field in anthropic) else native
    counts = {name: _count(usage.get(key)) for name, key in zip(USAGE_COMPONENTS, fields, strict=True)}
    for key in ("total_tokens", "totalTokens"):
        if type(usage.get(key)) is int and usage[key] >= 0:
            return normalize_usage(usage[key], counts)
    return normalize_usage(sum(counts.values()), counts)


def token_count(usage):
    return sum(read_usage(usage).values())
