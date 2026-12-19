"""Talking to the language model: free OpenAI-compatible providers, tried in order, streamed, with tool calls.

Default chain (only with GROQ_API_KEY set): Groq's free plan, gpt-oss-120b first, then qwen3.8-27b and gpt-oss-20b.
Each Groq model has its own daily and per-minute allowance, so falling back on a 429 multiplies the free quota.
Groq doesn't keep request data by default. Optional extra provider (any OpenAI-compatible API):
AI_BASE_URL + AI_API_KEY + AI_MODEL. AI_PROVIDER=mock gives a deterministic offline model for tests.

Events yielded to the route, in order: {"type": "round"} at the start of each model attempt, {"type": "delta",
"text"} as words arrive, {"type": "tool", "name", "label"} when the model looks something up, {"type": "reset"}
if an attempt died halfway (the client drops that attempt's words), then {"type": "done", "model"} or
{"type": "error", "message"}.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("kosh.llm")

_transport: httpx.AsyncBaseTransport | None = None  # tests swap in a fake provider
MAX_ROUNDS = 4  # model turns per question: up to 3 rounds of tool calls, then an answer
MAX_TOKENS = 1400


@dataclass
class Model:
    provider: str
    model: str
    base_url: str
    key: str
    label: str
    extras: dict = field(default_factory=dict)


GROQ = "https://api.groq.com/openai/v1"
# per Groq's reasoning docs: gpt-oss takes reasoning_effort low|medium|high and include_reasoning; qwen3.8 needs
# reasoning_format parsed|hidden when tools are present (include_reasoning can't be combined with it)
GROQ_MODELS = {
    "openai/gpt-oss-120b": ("GPT-OSS 120B", {"reasoning_effort": "medium", "include_reasoning": False}),
    "qwen/qwen3.8-27b": ("Qwen 3.8 27B", {"reasoning_effort": "low", "reasoning_format": "hidden"}),
    "openai/gpt-oss-20b": ("GPT-OSS 20B", {"reasoning_effort": "medium", "include_reasoning": False}),
}


def models() -> list[Model]:
    if os.getenv("AI_PROVIDER", "").lower() == "mock":
        return [Model("mock", "mock", "", "", "Test model")]
    out: list[Model] = []
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        wanted = [m.strip() for m in os.getenv("GROQ_MODELS", ",".join(GROQ_MODELS)).split(",") if m.strip()]
        for m in wanted:
            label, extras = GROQ_MODELS.get(m, (m.split("/")[-1], {}))
            out.append(Model("groq", m, GROQ, groq_key, f"{label} on Groq", dict(extras)))
    base, key, model = os.getenv("AI_BASE_URL", "").strip(), os.getenv("AI_API_KEY", "").strip(), os.getenv("AI_MODEL", "").strip()
    if base and key and model:
        host = re.sub(r"^https?://(api\.)?", "", base).split("/")[0]
        out.append(Model("custom", model, base.rstrip("/"), key, f"{model.split('/')[-1]} on {host}"))
    return out


def enabled() -> bool:
    return bool(models())


class Unavailable(Exception):
    """This model can't answer right now (rate limit, outage, bad config): try the next one."""


# ---------------- one streamed completion ----------------
async def _stream(client: httpx.AsyncClient, m: Model, messages: list[dict], tools: list[dict] | None, tool_choice: str | None, extras: dict) -> AsyncIterator[dict]:
    """Yields {"delta": str} and finally {"tool_calls": [...], "finish": str}."""
    body: dict = {"model": m.model, "messages": messages, "stream": True, "temperature": 0.3, "max_completion_tokens": MAX_TOKENS, **extras}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice or "auto"
    headers = {"Authorization": f"Bearer {m.key}", "Content-Type": "application/json", "Accept": "text/event-stream"}
    async with client.stream("POST", f"{m.base_url}/chat/completions", json=body, headers=headers) as r:
        if r.status_code != 200:
            text = (await r.aread()).decode(errors="replace")[:400]
            raise Unavailable(f"{r.status_code}: {text}")
        calls: dict[int, dict] = {}
        finish = None
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get("error"):
                raise Unavailable(str(chunk["error"])[:300])
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    yield {"delta": delta["content"]}
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["arguments"] += fn.get("arguments") or ""
                finish = ch.get("finish_reason") or finish
        yield {"tool_calls": [calls[i] for i in sorted(calls)], "finish": finish}


# ---------------- the mock model (tests, local dev without a key) ----------------
async def _mock(messages: list[dict], tools: list[dict] | None) -> AsyncIterator[dict]:
    """Asks for find_holdings once, then answers from the tool result, streaming word by word."""
    last_tool = next((m for m in reversed(messages) if m["role"] == "tool"), None)
    question = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    if tools and not last_tool:
        yield {"tool_calls": [{"id": "call_1", "name": "find_holdings", "arguments": json.dumps({"sort": "value", "limit": 3})}], "finish": "tool_calls"}
        return
    data = json.loads(last_tool["content"]) if last_tool else {}
    top = [h["name"] for h in data.get("holdings", [])][:3]
    asked = question.split("QUESTION:")[-1].strip().splitlines()[0][:80] if "QUESTION:" in question else question[:80]
    text = f"You asked: **{asked}**\n\nYour biggest holdings are:\n\n" + "\n".join(f"- {n}" for n in top) + f"\n\nAll {data.get('matched', 0)} holdings together: {data.get('total_value_of_all_matched', 'unknown')}."
    for word in re.findall(r"\S+\s*", text):
        await asyncio.sleep(0)
        yield {"delta": word}
    yield {"tool_calls": [], "finish": "stop"}


# ---------------- the loop ----------------
async def converse(messages: list[dict], tool_specs: list[dict], run_tool: Callable[[str, dict], dict], labels: dict[str, str]) -> AsyncIterator[dict]:
    chain = models()
    if not chain:
        yield {"type": "error", "message": "The assistant isn't set up yet."}
        return
    start = 0  # once a model fails we don't go back to it for this question
    timeout = httpx.Timeout(connect=10, read=60, write=20, pool=10)
    async with httpx.AsyncClient(timeout=timeout, transport=_transport) as client:
        for rnd in range(MAX_ROUNDS):
            last = rnd == MAX_ROUNDS - 1
            tools = None if last else tool_specs
            result = None
            for i in range(start, len(chain)):
                m = chain[i]
                for extras in ([m.extras, {}] if m.extras else [{}]):  # a 400 about a parameter: retry once without extras
                    yield {"type": "round"}
                    said = False
                    try:
                        stream = _mock(messages, tools) if m.provider == "mock" else _stream(client, m, messages, tools, "none" if last else None, extras)
                        text = ""
                        async for ev in stream:
                            if "delta" in ev:
                                said = True
                                text += ev["delta"]
                                yield {"type": "delta", "text": ev["delta"]}
                            else:
                                result = {**ev, "text": text, "model": m}
                        break
                    except Unavailable as e:
                        msg = str(e)
                        log.warning("model %s unavailable: %s", m.model, msg[:200])
                        if said:
                            yield {"type": "reset"}
                        result = None
                        if msg.startswith("400") and extras and re.search(r"reasoning|include_|param|unsupported|not supported", msg, re.I):
                            continue
                        break
                    except (httpx.HTTPError, ValueError) as e:
                        log.warning("model %s failed: %s", m.model, type(e).__name__)
                        if said:
                            yield {"type": "reset"}
                        result = None
                        break
                if result is not None:
                    start = i
                    break
            if result is None:
                yield {"type": "error", "message": "The AI models are busy or over their free limit right now. Try again in a minute."}
                return
            calls = [c for c in result["tool_calls"] if c.get("name")]
            if not calls:
                if not result["text"].strip():
                    yield {"type": "error", "message": "The model returned an empty answer. Try asking again."}
                    return
                yield {"type": "done", "model": result["model"].label}
                return
            messages.append({"role": "assistant", "content": result["text"] or None, "tool_calls": [
                {"id": c["id"] or f"call_{rnd}_{n}", "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for n, c in enumerate(calls)]})
            for n, c in enumerate(calls):
                yield {"type": "tool", "name": c["name"], "label": labels.get(c["name"], "Looking it up")}
                try:
                    args = json.loads(c["arguments"] or "{}")
                    out = run_tool(c["name"], args if isinstance(args, dict) else {})
                except ValueError:
                    out = {"error": "arguments were not valid JSON"}
                content = json.dumps(out, ensure_ascii=False, default=str)[:6000]
                messages.append({"role": "tool", "tool_call_id": c["id"] or f"call_{rnd}_{n}", "content": content})
        yield {"type": "error", "message": "That took too many steps. Try a narrower question."}
