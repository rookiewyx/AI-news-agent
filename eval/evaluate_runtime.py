"""Paired loopback benchmark. No personal corpus or remote provider. Run as a module."""
import argparse
import asyncio
import json
from pathlib import Path
import platform
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx

from app.agent.agent_runtime import Execution, ExecutionLimits
from app.agent.harness_runtime import HarnessRuntime
from app.agent.openai_runtime import OpenAICompatibleRuntime
from app.storage.store import Store
from app.tools.research_tools import RetrievalScope
from tests.fixtures.models import local_model, model_stream, text_reply

ANSWER = '{"supported":[true]}'
ARGS = {"query": "DeepSeek", "days": 0}


def completion(content=ANSWER, *, calls=None, finish="stop"):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 16, "total_tokens": 66}}


def reply(path, body):
    native = path == "/chat/completions"
    if body.get("tools") and body["messages"][-1]["role"] == "user":
        if native:
            return completion(None, finish="tool_calls", calls=[
                {"type": "function", "id": "call_1", "function": {"name": "search_news",
                                                                  "arguments": json.dumps(ARGS)}}])
        # Messages also uses a user message for a tool result.
        if not any(item["role"] == "assistant" for item in body["messages"]):
            return model_stream({"type": "tool_use", "id": "toolu_1", "name": "mcp__radar__search_news",
                                 "input": ARGS}, "tool_use")
    return completion() if native else text_reply(ANSWER)


async def paired(samples):
    result = {"platform": platform.system(), "python": platform.python_version(), "samples": samples}
    with TemporaryDirectory() as tmp, local_model(reply) as endpoint:
        db = Path(tmp) / "benchmark.db"
        Store(db)
        async with httpx.AsyncClient(trust_env=False) as client:
            runtimes = [HarnessRuntime("deepseek-v4-flash", "fixture", endpoint),
                        OpenAICompatibleRuntime(client, "fixture", model="deepseek-v4-flash",
                                                endpoint=endpoint + "/chat/completions")]
            for use_tools in (False, True):
                stats = {r.name: [] for r in runtimes}
                options = dict(database=db, demo=True, scope=RetrievalScope(demo=True)) if use_tools else {}
                prompt = {"profile": {"mode": "research"}, "request": {"question": "DeepSeek", "local_evidence": []}}
                for i in range(samples + 1):
                    for runtime in runtimes[::(-1 if i % 2 else 1)]:
                        run = Execution(ExecutionLimits())
                        start = perf_counter()
                        answer = await run.invoke(runtime, "draft", "Return JSON.", prompt, **options)
                        ms = round((perf_counter() - start) * 1000, 1)
                        if (answer.answer != ANSWER or run.requests != 1 + use_tools or run.tools != int(use_tools)
                                or run.tokens != 66 * run.requests or (use_tools and (
                                    not answer.evidence or answer.evidence[0]["url"] != "https://arxiv.org/abs/2501.12948"))):
                            raise RuntimeError(f"Unexpected benchmark outcome for {runtime.name}")
                        stats[runtime.name].append(ms)
                result["search_once" if use_tools else "no_tools"] = {
                    k: {"first_ms": v[0], "samples_ms": v[1:], "median_ms": median(v[1:])}
                    for k, v in stats.items()}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("at least one measured sample is required")
    print(json.dumps(asyncio.run(paired(args.samples)), indent=2))
