"""Run the official DeepSeek Harness SDK in an isolated, read-only tool profile."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

SDK_VERSION = "0.2.2rc2"
MCP_VERSION = "1.30.0"
TURN_TIMEOUT = 45
DISABLED_PLUGINS = (
    "tool-fs", "tool-working-directory", "persistent-bash", "persistent-pwsh", "mcp-resources",
    "session-log-deepseek", "plugin-package-inventory-deepseek", "llm-retry",
)


class HarnessRunError(RuntimeError):
    pass


@dataclass(frozen=True)
class HarnessResult:
    answer: str
    evidence: list[dict]
    trace: list[dict]
    model_requests: int
    tokens: int = 0


@dataclass(frozen=True)
class HarnessRuntime:
    model: str
    api_key: str = field(repr=False)
    base_url: str | None = None

    @classmethod
    def from_env(cls):
        return cls(os.getenv("DSH_MODEL", "").strip() or "deepseek-v4-flash",
                   os.getenv("DEEPSEEK_API_KEY", "").strip(),
                   os.getenv("DEEPSEEK_BASE_URL", "").strip() or None)

    @property
    def configuration_error(self):
        if not self.api_key:
            return "缺少 DEEPSEEK_API_KEY"
        for package, expected in (("deepseek-harness-sdk", SDK_VERSION), ("mcp", MCP_VERSION)):
            try:
                if version(package) == expected:
                    continue
            except PackageNotFoundError:
                pass
            return "请安装 requirements-harness.txt 中的 SDK 版本"
        return ""

    async def complete_text(self, client, system, prompt, *, max_tokens=1024):
        """Tool-free Messages request for query rewriting, verification and repair."""
        base_url = (self.base_url or "https://api.deepseek.com/anthropic").rstrip("/")
        endpoint = base_url + ("/messages" if base_url.endswith("/v1") else "/v1/messages")
        async with asyncio.timeout(18):
            response = await client.post(
                endpoint,
                headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
                json={"model": self.model, "max_tokens": max_tokens, "system": system,
                      "thinking": {"type": "disabled"}, "messages": [{"role": "user", "content": prompt}]},
                timeout=17,
            )
        response.raise_for_status()
        payload = response.json()
        if payload.get("stop_reason") != "end_turn":
            raise ValueError("DeepSeek did not complete the text response")
        blocks = payload["content"]
        if any(block.get("type") in {"tool_use", "server_tool_use"} for block in blocks):
            raise ValueError("DeepSeek returned a tool call for a text-only request")
        text = "".join(block["text"] for block in blocks if block.get("type") == "text")
        return text, token_count(payload.get("usage"))

    def run(self, system, prompt, database, demo, evidence, *, on_tool=None):
        from deepseek_harness import DeepSeekHarness
        from deepseek_harness.api import final_response, finish_reason
        from deepseek_harness.errors import HarnessError

        with TemporaryDirectory(prefix="frontier-radar-") as directory:
            root = Path(directory)
            ledger = root / "evidence.json"
            patch = root / "radar-profile.yml"
            rows = [{"id": name, "disabled": True} for name in DISABLED_PLUGINS]
            ledger.write_text(json.dumps({"database": str(database.resolve()), "demo": demo, "evidence": evidence,
                                          "trace": []}, ensure_ascii=False), encoding="utf-8")
            mcp_server = Path(__file__).resolve().with_name("radar_mcp.py")
            rows.append({"insert": [{
                "id": "mcp-radar",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": "radar", "transport": "stdio", "command": sys.executable,
                    "failOnStartupError": True, "args": [str(mcp_server), str(ledger)],
                },
            }]})
            patch.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            sdk = DeepSeekHarness(
                provider="deepseek-official", model=self.model, max_tokens=4096,
                profile="sdk-minimal", patches=(str(patch),), dsh_home=str(root / "dsh"),
                cwd=str(root), runtime_cwd=str(root), base_url=self.base_url, api_key=self.api_key,
                initialize_timeout_seconds=12, request_timeout_seconds=6, shutdown_timeout_seconds=2,
                env={"DSH_SYSTEM_PROMPT": system, "DSH_TELEMETRY_DISABLED": "1", "PYTHONUTF8": "1"},
            )
            try:
                events, requests, tokens = self._collect(sdk, prompt, on_tool)
                if finish_reason(events) in {"error", "aborted", "cancelled", "max_tokens"}:
                    raise HarnessRunError("DeepSeek Harness 未完成本轮回答")
                answer = final_response(events)
                result = json.loads(ledger.read_text(encoding="utf-8"))
                return HarnessResult(answer, result["evidence"], result["trace"], requests, tokens)
            except TimeoutError as error:
                raise HarnessRunError("DeepSeek Harness 超时，已切换本地检索") from error
            except (HarnessError, ValueError, OSError) as error:
                raise HarnessRunError("DeepSeek Harness 暂不可用，已切换本地检索") from error
            finally:
                sdk.close()

    @staticmethod
    def _collect(sdk, prompt, on_tool=None):
        deadline = monotonic() + TURN_TIMEOUT
        session_id = sdk.start_session().id
        events = []
        requests, tokens = 0, 0
        step_tokens = 0
        with sdk.client.subscribe_session_notifications(session_id) as subscription:
            # The plain prompt endpoint does not interpret user input as a native slash command.
            sdk.client.session_prompt(session_id, [{"type": "text", "text": prompt}])
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                notification = subscription.next(timeout_seconds=remaining)
                payload = notification.payload
                if payload.get("sessionId") != session_id:
                    continue
                if notification.method == "session.status" and payload.get("status") == "idle":
                    return events, requests, tokens + step_tokens
                event = payload.get("event")
                if notification.method == "session.event" and isinstance(event, dict):
                    kind = event.get("type")
                    if kind == "step/start":
                        requests += 1
                        tokens, step_tokens = tokens + step_tokens, 0
                    if kind == "tool/call" and on_tool:
                        on_tool()
                    if kind in {"assistant/message", "step/end", "request/usage", "llm/usage"}:
                        data = event.get("data") or {}
                        message = data.get("message") or {}
                        usage = data.get("usage") or message.get("usage")
                        step_tokens = max(step_tokens, token_count(usage))
                    if kind in {"assistant/message", "turn/end"}:
                        events.append(event)


def token_count(usage):
    if not isinstance(usage, dict):
        return 0
    for key in ("total_tokens", "totalTokens"):
        if type(usage.get(key)) is int:
            return usage[key]
    anthropic = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    native = ("input", "output", "cacheRead", "cacheWrite")
    fields = anthropic if any(field in usage for field in anthropic) else native
    return sum(usage[field] for field in fields if type(usage.get(field)) is int)
