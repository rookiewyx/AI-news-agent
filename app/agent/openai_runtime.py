"""Async Chat Completions adapter. Only the host can grant a local tool or choose a model."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
import re

import httpx

from app.agent.model_runtime import (
    FAILURES, TURN_TIMEOUT, InvocationMeter, ModelResult, ModelRunError, count_tokens, http_failure, normalize_usage,
)
from app.security.governance import model_sources
from app.security.privacy import contains_sensitive, redact_payload
from app.storage.store import Store
from app.tools.research_tools import MAX_CALLS, ResearchTools, RetrievalScope

ENDPOINT = "https://api.deepseek.com/chat/completions"


def _usage(raw):
    # Chat Completions includes cached tokens in prompt_tokens.
    prompt = count_tokens(raw.get("prompt_tokens"))
    output = count_tokens(raw.get("completion_tokens"))
    details = raw.get("prompt_tokens_details") or {}
    cached = count_tokens(raw.get("prompt_cache_hit_tokens", details.get("cached_tokens")))
    cached = cached if cached <= prompt else 0
    return normalize_usage(raw.get("total_tokens", prompt + output),
                           {"input": prompt - cached, "cache_read": cached, "output": output})


def _fail(meter, reason):
    meter.failure = reason
    raise ModelRunError(FAILURES[reason]) from None


async def _read_stream(response, meter, on_text):
    """Plain conversation only. Never forward reasoning, tool calls or unparsed wire data."""
    parts = []
    finish = None
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            if not finish:
                break
            return {"content": "".join(parts)}, finish
        frame = json.loads(data)
        if "error" in frame:
            _fail(meter, "server")
        if frame.get("usage"):
            meter.latest = (1, _usage(frame["usage"]))
        if not frame.get("choices") and frame.get("usage"):
            continue
        choice, = frame["choices"]
        delta = choice["delta"]
        if finish or delta.get("tool_calls"):
            _fail(meter, "request")
        if text := delta.get("content"):
            if not isinstance(text, str):
                _fail(meter, "request")
            parts.append(text)
            on_text(text)
        finish = choice.get("finish_reason")
    _fail(meter, "transport")


@dataclass(frozen=True)
class OpenAICompatibleRuntime:
    client: httpx.AsyncClient = field(repr=False)
    api_key: str = field(repr=False)
    model: str = "deepseek-flash"
    fast_model: str = ""
    endpoint: str = field(default=ENDPOINT, repr=False)
    name = "deepseek-native"
    label = "DeepSeek 原生 HTTP"

    @classmethod
    def from_env(cls, client):
        # Never forward a key configured for a third-party Messages server to DeepSeek.
        base = os.getenv("DEEPSEEK_BASE_URL", "").strip().rstrip("/")
        key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if base and base != "https://api.deepseek.com/anthropic":
            return cls(client, "", endpoint="")
        return cls(client, key, os.getenv("RADAR_NATIVE_MODEL", "").strip() or "deepseek-flash",
                   os.getenv("RADAR_FAST_MODEL", "").strip())

    @property
    def configuration_error(self):
        if not self.endpoint:
            return "原生模式仅连接 DeepSeek 官方服务，请核对 DEEPSEEK_BASE_URL 与密钥归属"
        if not self.api_key:
            return "缺少 DEEPSEEK_API_KEY"
        if not re.fullmatch(r"[!-~]+", self.api_key):
            return "DEEPSEEK_API_KEY 格式无效"
        return ""

    async def _request(self, body, meter, on_text):
        count, previous = meter.latest
        meter.latest = (count + 1, previous)
        async with self.client.stream("POST", self.endpoint, json=body, follow_redirects=False,
                                      headers={"Authorization": f"Bearer {self.api_key}"}, timeout=None) as response:
            if response.status_code != 200:
                _fail(meter, http_failure(response.status_code))
            if on_text:
                return await _read_stream(response, meter, on_text)
            data = json.loads(await response.aread())
            if "error" in data:
                _fail(meter, "server")
            usage = _usage(data["usage"])
            if not sum(usage.values()):
                # Without usage we cannot authorize another tool round under the token budget.
                _fail(meter, "error")
            meter.latest = (count + 1, {k: previous[k] + n for k, n in usage.items()})
            choice, = data["choices"]
            return choice["message"], choice["finish_reason"]

    async def run(self, system, prompt, *, database=None, demo=False, evidence=None, on_tool=None,
                  max_tokens=4096, timeout=TURN_TIMEOUT, scope: RetrievalScope | None = None,
                  meter=None, tool_limit=None, context_remaining=None, allow_saved=False, saved_target="",
                  operation="draft", token_budget=None, on_text=None, json_output=False,
                  vector_index=None, reranker=None):
        meter = meter or InvocationMeter()
        if self.configuration_error:
            _fail(meter, "request")
        if type(allow_saved) is not bool or (allow_saved and (scope is None or not scope.saved)):
            raise ValueError("Invalid saved access grant")
        if database is not None and (operation != "draft" or scope is None or scope.saved != allow_saved):
            raise ValueError("Invalid tool scope")
        model = self.fast_model if self.fast_model and operation in ("radar_query", "radar_verdict") else self.model
        meter.model = model
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        body = {"model": model, "messages": messages, "thinking": {"type": "disabled"}}
        if json_output:
            body["response_format"] = {"type": "json_object"}
            if "json" not in system.lower():
                messages[0]["content"] += "\n请只输出 JSON。"
        if database is not None or json_output or operation != "draft":
            on_text = None
        if on_text:
            body.update(stream=True, stream_options={"include_usage": True})
        tools = None
        try:
            async with asyncio.timeout(timeout):
                if database is not None:
                    store = await asyncio.to_thread(Store, database, read_only=True,
                                                    vector_index=vector_index, reranker=reranker)
                    tools = ResearchTools(store, demo, model_sources(evidence or [], saved=allow_saved),
                                          scope=scope, allow_saved=allow_saved, saved_target=saved_target,
                                          limit=MAX_CALLS if tool_limit is None else tool_limit,
                                          context_remaining=context_remaining)
                    if tools.limit:
                        body["tools"] = [{"type": "function", "function": spec} for spec in tools.definitions()]
                while True:
                    remaining = token_budget - sum(meter.latest[1].values()) if token_budget is not None else max_tokens
                    if remaining <= 0:
                        _fail(meter, "max_tokens")
                    body["max_tokens"] = min(max_tokens, remaining)
                    message, finish = await self._request(body, meter, on_text)
                    if finish == "stop" and not message.get("tool_calls"):
                        answer = message.get("content")
                        if not isinstance(answer, str) or not answer.strip():
                            _fail(meter, "empty")
                        requests, usage = meter.latest
                        return ModelResult(answer, tools.evidence if tools else evidence or [], meter.tool_trace,
                                           requests, sum(usage.values()), usage, search_batches=tools.batches if tools else [])
                    if finish == "length":
                        _fail(meter, "max_tokens")
                    calls = message.get("tool_calls")
                    if (finish != "tool_calls" or not tools or not isinstance(calls, list)
                            or not 1 <= len(calls) <= tools.limit - tools.calls):
                        _fail(meter, "request")
                    if token_budget is not None and sum(meter.latest[1].values()) >= token_budget:
                        _fail(meter, "max_tokens")
                    await _dispatch(calls, tools, messages, meter, on_tool)
                    if tools.calls >= tools.limit:
                        body.pop("tools", None)
        except (TimeoutError, httpx.TimeoutException):
            _fail(meter, "timeout")
        except httpx.HTTPError:
            _fail(meter, "transport")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            _fail(meter, "error")


async def _dispatch(calls, tools, messages, meter, on_tool):
    # A batch is bounded by the remaining grant. Serial execution keeps citation numbering stable.
    requests = []
    ids = set()
    messages.append({"role": "assistant", "content": None, "tool_calls": requests})
    for call in calls:
        identifier, fn = call["id"], call["function"]
        name, raw = fn["name"], fn["arguments"]
        if (call["type"] != "function" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier)
                or identifier in ids or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name)
                or not isinstance(raw, str) or len(raw) > 4096):
            _fail(meter, "request")
        ids.add(identifier)
        try:
            args = json.loads(raw)
        except ValueError:
            args = None
        if (contains_sensitive(identifier) or contains_sensitive(name) or contains_sensitive(raw)
                or isinstance(args, (str, dict)) and redact_payload(args)[1]):
            _fail(meter, "request")
        if on_tool:
            on_tool()
        meter.tools = tools.calls + 1  # Charge the read even if the waiting coroutine is cancelled.
        result = await asyncio.to_thread(tools.execute, name, args)
        meter.tools, meter.tool_trace = tools.calls, list(tools.trace)
        requests.append({"id": identifier, "type": "function", "function": {
            "name": name, "arguments": raw if isinstance(args, dict) else "null"}})
        messages.append({"role": "tool", "tool_call_id": identifier,
                         "content": result.model_dump_json(exclude_unset=True)})
