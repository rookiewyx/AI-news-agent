"""Run the official DeepSeek Harness SDK in an isolated, read-only tool profile."""
from __future__ import annotations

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
VERIFICATION_TIMEOUT = 20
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

    def run(self, system, prompt, database=None, demo=False, evidence=()):
        from deepseek_harness import DeepSeekHarness
        from deepseek_harness.api import final_response, finish_reason
        from deepseek_harness.errors import HarnessError

        with TemporaryDirectory(prefix="frontier-radar-") as directory:
            root = Path(directory)
            ledger = root / "evidence.json"
            patch = root / "radar-profile.yml"
            rows = [{"id": name, "disabled": True} for name in DISABLED_PLUGINS]
            if database is not None:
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
                provider="deepseek-official", model=self.model, max_tokens=4096 if database is not None else 1024,
                profile="sdk-minimal", patches=(str(patch),), dsh_home=str(root / "dsh"),
                cwd=str(root), runtime_cwd=str(root), base_url=self.base_url, api_key=self.api_key,
                initialize_timeout_seconds=12, request_timeout_seconds=6, shutdown_timeout_seconds=2,
                env={"DSH_SYSTEM_PROMPT": system, "DSH_TELEMETRY_DISABLED": "1", "PYTHONUTF8": "1"},
            )
            try:
                timeout = TURN_TIMEOUT if database is not None else VERIFICATION_TIMEOUT
                events, requests = self._collect(sdk, prompt, timeout)
                if finish_reason(events) in {"error", "aborted", "cancelled", "max_tokens"}:
                    raise HarnessRunError("DeepSeek Harness 未完成本轮回答")
                answer = final_response(events)
                if database is None:
                    return HarnessResult(answer, [], [], requests)
                result = json.loads(ledger.read_text(encoding="utf-8"))
                return HarnessResult(answer, result["evidence"], result["trace"], requests)
            except TimeoutError as error:
                raise HarnessRunError("DeepSeek Harness 超时，已切换本地检索") from error
            except (HarnessError, ValueError, OSError) as error:
                raise HarnessRunError("DeepSeek Harness 暂不可用，已切换本地检索") from error
            finally:
                sdk.close()

    @staticmethod
    def _collect(sdk, prompt, timeout):
        deadline = monotonic() + timeout
        session_id = sdk.start_session().id
        events = []
        requests = 0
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
                    return events, requests
                event = payload.get("event")
                if notification.method == "session.event" and isinstance(event, dict):
                    kind = event.get("type")
                    if kind == "step/start":
                        requests += 1
                    if kind in {"assistant/message", "turn/end"}:
                        events.append(event)
