"""Provider contract and shared usage accounting. No SDK imports on the native path."""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import os
from typing import ClassVar, Protocol

TURN_TIMEOUT = 45
USAGE_COMPONENTS = ("input", "output", "cache_read", "cache_write")


class ModelRunError(RuntimeError):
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
    "error": "模型服务未完成本轮回答",
}


def http_failure(status):
    if status in (408, 504):
        return "timeout"
    if 400 <= status < 500:
        return {401: "auth", 403: "auth", 402: "quota", 429: "rate_limit"}.get(status, "request")
    if 500 <= status < 600:
        return "server"
    return "error"


@dataclass(frozen=True)
class ModelResult:
    answer: str
    evidence: list[dict]
    trace: list[dict]
    model_requests: int
    tokens: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    # Host-generated tool provenance is transient, never part of an assistant response.
    search_batches: list[dict] = field(default_factory=list, repr=False)


@dataclass
class InvocationMeter:
    """The worker publishes whole snapshots. The caller also sees them on cancellation."""
    latest: tuple[int, dict[str, int]] = field(default_factory=lambda: (0, normalize_usage(0)))
    tools: int = 0
    tool_trace: list[dict] = field(default_factory=list)
    failure: str = ""
    model: str = ""


def count_tokens(value):
    return value if type(value) is int and value >= 0 else 0


def normalize_usage(total: int, breakdown: dict | None = None) -> dict[str, int]:
    """Preserve the reported total without assigning ambiguous tokens to a billing category."""
    breakdown = breakdown or {}
    total = count_tokens(total)
    counts = {key: count_tokens(breakdown.get(key)) for key in USAGE_COMPONENTS}
    if sum(counts.values()) > total:
        counts = dict.fromkeys(counts, 0)
    return {**counts, "unknown": total - sum(counts.values())}


class ModelRuntime(Protocol):
    name: ClassVar[str]
    label: ClassVar[str]

    @property
    def model(self) -> str: ...

    @property
    def configuration_error(self) -> str: ...

    async def run(self, system, prompt, *, database=None, demo=False, evidence=None, on_tool=None,
                  max_tokens=4096, timeout=TURN_TIMEOUT, scope=None, meter=None, tool_limit=None,
                  context_remaining=None, allow_saved=False, saved_target="", operation="draft",
                  token_budget=None, on_text=None, json_output=False) -> ModelResult: ...


@asynccontextmanager
async def configured_runtime():
    """One pool per application, independent of the feed client and its redirect policy."""
    mode = os.getenv("RADAR_RUNTIME", "harness").strip().lower() or "harness"
    if mode == "harness":
        from app.agent.harness_runtime import HarnessRuntime
        yield HarnessRuntime.from_env()
    elif mode == "native":
        import httpx
        from app.agent.openai_runtime import OpenAICompatibleRuntime
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            yield OpenAICompatibleRuntime.from_env(client)
    else:
        raise ValueError("RADAR_RUNTIME 仅支持 harness 或 native")
