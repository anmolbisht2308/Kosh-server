"""Talking to the language model: free OpenAI-compatible providers, tried in order, streamed, with tool calls.

Chain (each part only when its key is set):
1. Groq free plan, openai/gpt-oss-120b (GROQ_API_KEY). Data isn't kept by default; prompt caching means the
   unchanged system prompt and portfolio are served from cache and don't count against per-minute limits.
2. Cloudflare Workers AI, the same gpt-oss-120b (CF_ACCOUNT_ID + CF_AI_TOKEN with Workers AI permission). Free
   10,000 neurons a day, not used for training. Same model, so answers behave the same.
3. Groq qwen/qwen3.8-27b, then openai/gpt-oss-20b, each with its own free allowance.
4. Any OpenAI-compatible API: AI_BASE_URL + AI_API_KEY + AI_MODEL.
AI_PROVIDER=mock gives a deterministic offline model for tests.

Routing is rate-limit aware. Groq reports the per-minute token budget in x-ratelimit-* headers and sends
retry-after on a 429. A strong model that frees up within a few seconds is worth waiting for (the user sees
"waiting"), so we only drop to a weaker model when the wait would be long or the day's allowance is gone.

Events: {"type": "round"} per model attempt, {"type": "delta", "text"}, {"type": "tool", "name", "label"},
{"type": "wait", "seconds"}, {"type": "reset"} if an attempt died halfway (drop its words), then
{"type": "done", "model"} or {"type": "error", "message"}.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("kosh.llm")

_transport: httpx.AsyncBaseTransport | None = None  # tests swap in a fake provider
MAX_ROUNDS = 4  # model turns per question: up to 3 rounds of tool calls, then an answer
MAX_TOKENS = 1400  # Groq doesn't reserve this against the minute's budget (measured), so leave room to reason
WAIT_ONE = 9.0  # longest single wait for a model to free up
WAIT_TOTAL = 16.0  # most waiting per answer


@dataclass
class Model:
    provider: str
    model: str
    base_url: str
    key: str
    label: str
    extras: dict = field(default_factory=dict)
    max_tokens: int = MAX_TOKENS

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.model}"


GROQ = "https://api.groq.com/openai/v1"
# per Groq's reasoning docs: gpt-oss takes reasoning_effort low|medium|high and include_reasoning; qwen3.8 needs
# reasoning_format parsed|hidden when tools are present (include_reasoning can't be combined with it)
GROQ_MODELS = {  # label, extras, answer cap (Qwen's free plan allows 1,000 output tokens a minute)
    "openai/gpt-oss-120b": ("GPT-OSS 120B", {"reasoning_effort": "medium", "include_reasoning": False}, MAX_TOKENS),
    "qwen/qwen3.8-27b": ("Qwen 3.8 27B", {"reasoning_effort": "low", "reasoning_format": "hidden"}, 900),
    "openai/gpt-oss-20b": ("GPT-OSS 20B", {"reasoning_effort": "medium", "include_reasoning": False}, MAX_TOKENS),
}


def models() -> list[Model]:
    if os.getenv("AI_PROVIDER", "").lower() == "mock":
        return [Model("mock", "mock", "", "", "Test model")]
    groq: list[Model] = []
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        wanted = [m.strip() for m in os.getenv("GROQ_MODELS", ",".join(GROQ_MODELS)).split(",") if m.strip()]
        for m in wanted:
            label, extras, cap = GROQ_MODELS.get(m, (m.split("/")[-1], {}, MAX_TOKENS))
            groq.append(Model("groq", m, GROQ, groq_key, f"{label} on Groq", dict(extras), cap))
    out = groq[:1]
    cf_acct, cf_token = os.getenv("CF_ACCOUNT_ID", "").strip(), os.getenv("CF_AI_TOKEN", "").strip()
    if cf_acct and cf_token:
        out.append(Model("cloudflare", os.getenv("CF_AI_MODEL", "@cf/openai/gpt-oss-120b"), f"https://api.cloudflare.com/client/v4/accounts/{cf_acct}/ai/v1",
                         cf_token, "GPT-OSS 120B on Cloudflare", {"reasoning_effort": "medium"}))
    out += groq[1:]
    base, key, model = os.getenv("AI_BASE_URL", "").strip(), os.getenv("AI_API_KEY", "").strip(), os.getenv("AI_MODEL", "").strip()
    if base and key and model:
        host = re.sub(r"^https?://(api\.)?", "", base).split("/")[0]
        out.append(Model("custom", model, base.rstrip("/"), key, f"{model.split('/')[-1]} on {host}"))
    return out


def enabled() -> bool:
    return bool(models())


# ---------------- rate-limit memory, per model, per server instance ----------------
@dataclass
class Budget:
    blocked_until: float = 0.0  # monotonic time before which the model is known to refuse
    long_block: bool = False  # the day's allowance is gone or the wait is long: skip, don't wait
    tokens_left: int | None = None
    tokens_reset_at: float = 0.0


_budgets: dict[str, Budget] = {}


def _seconds(v: str | None) -> float | None:
    """'922ms', '3.135s', '1m2.5s', '2h0m3s' or plain seconds."""
    if not v:
        return None
    v = v.strip()
    try:
        return float(v)
    except ValueError:
        pass
    total, found = 0.0, False
    for num, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", v):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


def _note_headers(m: Model, headers: httpx.Headers) -> None:
    b = _budgets.setdefault(m.id, Budget())
    left = headers.get("x-ratelimit-remaining-tokens")
    if left and left.lstrip("-").isdigit():
        b.tokens_left = int(left)
        b.tokens_reset_at = time.monotonic() + (_seconds(headers.get("x-ratelimit-reset-tokens")) or 60)


def _note_refusal(m: Model, headers: httpx.Headers, text: str) -> float:
    """Record a 429/503 and return how long until the model may answer again."""
    b = _budgets.setdefault(m.id, Budget())
    if "too large" in text.lower():  # this request can never fit this model's limits; waiting won't help
        return float("inf")
    wait = _seconds(headers.get("retry-after")) or _seconds(headers.get("x-ratelimit-reset-tokens")) or 20.0
    daily = bool(re.search(r"per day|\bRPD\b|\bTPD\b|daily", text, re.I))
    if daily:
        wait = max(wait, _seconds(headers.get("x-ratelimit-reset-requests")) or 0, 600.0)
    b.blocked_until = time.monotonic() + wait
    b.long_block = daily or wait > WAIT_ONE
    return wait


def estimate_tokens(messages: list[dict], tools: list[dict] | None) -> int:
    """Rough count (about 3.3 characters a token for this mix of English, numbers and ₹)."""
    chars = sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "")) for m in messages)
    if tools:
        chars += len(json.dumps(tools))
    return int(chars / 3.3) + 50 * len(messages)


class Unavailable(Exception):
    """This model can't answer right now (rate limit, outage, bad config): try the next one."""

    def __init__(self, msg: str, wait: float | None = None):
        super().__init__(msg)
        self.wait = wait


# ---------------- one streamed completion ----------------
async def _stream(client: httpx.AsyncClient, m: Model, messages: list[dict], tools: list[dict] | None, tool_choice: str | None, extras: dict) -> AsyncIterator[dict]:
    """Yields {"delta": str} and finally {"tool_calls": [...], "finish": str, "usage": {...}}."""
    body: dict = {"model": m.model, "messages": messages, "stream": True, "temperature": 0.2, "max_completion_tokens": m.max_tokens, **extras}
    if m.provider == "groq":
        body["stream_options"] = {"include_usage": True}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice or "auto"
    headers = {"Authorization": f"Bearer {m.key}", "Content-Type": "application/json", "Accept": "text/event-stream"}
    async with client.stream("POST", f"{m.base_url}/chat/completions", json=body, headers=headers) as r:
        if r.status_code != 200:
            text = (await r.aread()).decode(errors="replace")[:400]
            wait = _note_refusal(m, r.headers, text) if r.status_code in (429, 503) else None
            raise Unavailable(f"{r.status_code}: {text}", wait)
        _note_headers(m, r.headers)
        calls: dict[int, dict] = {}
        finish, usage = None, {}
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
            usage = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage") or usage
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
        yield {"tool_calls": [calls[i] for i in sorted(calls)], "finish": finish, "usage": usage}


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
    asked = re.split(r"QUESTION(?: \(scope: [^)]*\))?:", question)[-1].strip().splitlines()[0][:80] if "QUESTION" in question else question[:80]
    text = f"You asked: **{asked}**\n\nYour biggest holdings are:\n\n- **By value**\n" + "\n".join(f"  - {n}" for n in top) + f"\n\nAll {data.get('matched', 0)} holdings together: {data.get('total_value_of_all_matched', 'unknown')}."
    for word in re.findall(r"\S+\s*", text):
        await asyncio.sleep(0)
        yield {"delta": word}
    yield {"tool_calls": [], "finish": "stop"}


def _tool_name(raw: str, known: set[str]) -> str:
    """gpt-oss sometimes writes 'functions.find_holdings' or trails channel markup; map it back to a real tool."""
    name = re.split(r"[<|\s]", raw.strip())[0].split(".")[-1]
    if name in known or not known:
        return name
    return next((k for k in sorted(known, key=len, reverse=True) if k in raw), name)


# ---------------- the loop ----------------
async def converse(messages: list[dict], tool_specs: list[dict], run_tool: Callable[[str, dict], dict], labels: dict[str, str]) -> AsyncIterator[dict]:
    chain = models()
    if not chain:
        yield {"type": "error", "message": "The assistant isn't set up yet."}
        return
    known = {t["function"]["name"] for t in tool_specs}
    start = 0  # once a model fails we don't go back to it for this question
    waited = 0.0
    timeout = httpx.Timeout(connect=10, read=60, write=20, pool=10)
    async with httpx.AsyncClient(timeout=timeout, transport=_transport) as client:
        for rnd in range(MAX_ROUNDS):
            last = rnd == MAX_ROUNDS - 1
            tools = None if last else tool_specs
            result = None
            i = start
            while i < len(chain):
                m = chain[i]
                b = _budgets.setdefault(m.id, Budget())
                now = time.monotonic()
                gap = b.blocked_until - now
                if gap > 0 and (b.long_block or gap > WAIT_ONE or waited + gap > WAIT_TOTAL):
                    i += 1
                    continue
                if gap <= 0 and b.tokens_left is not None and b.tokens_reset_at > now and estimate_tokens(messages, tools) > b.tokens_left:
                    # probably short of this minute's tokens: wait if it refills soon, otherwise just try (cached
                    # prompt tokens don't count, so it may well fit) and let a 429 say how long
                    refill = b.tokens_reset_at - now
                    gap = refill if refill <= 4 and waited + refill <= WAIT_TOTAL else 0
                if gap > 0:
                    yield {"type": "wait", "seconds": round(gap, 1)}
                    await asyncio.sleep(gap)
                    waited += gap
                    b.tokens_left = None
                retry_same = False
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
                        log.warning("model %s unavailable: %s", m.model, msg[:160])
                        if said:
                            yield {"type": "reset"}
                        result = None
                        if msg.startswith("400") and extras and re.search(r"reasoning|include_|param|unsupported|not supported|stream_options", msg, re.I):
                            continue
                        retry_same = e.wait is not None and e.wait <= WAIT_ONE and not _budgets[m.id].long_block and waited + e.wait <= WAIT_TOTAL
                        break
                    except (httpx.HTTPError, ValueError) as e:
                        log.warning("model %s failed: %s", m.model, type(e).__name__)
                        if said:
                            yield {"type": "reset"}
                        result = None
                        break
                if result is not None:
                    start = i
                    u = result.get("usage") or {}
                    if u:
                        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
                        log.info("model=%s round=%d prompt=%s cached=%s completion=%s", m.model, rnd, u.get("prompt_tokens"), cached, u.get("completion_tokens"))
                    break
                if not retry_same:
                    i += 1
            if result is None:
                yield {"type": "error", "message": "The free AI models are busy or over today's limit. Try again in a minute."}
                return
            calls = [c for c in result["tool_calls"] if c.get("name")]
            if not calls:
                if not result["text"].strip():
                    yield {"type": "error", "message": "The model returned an empty answer. Try asking again."}
                    return
                yield {"type": "done", "model": result["model"].label}
                return
            for n, c in enumerate(calls):
                c["name"] = _tool_name(c["name"], known)
                c["id"] = c["id"] or f"call_{rnd}_{n}"
            messages.append({"role": "assistant", "content": result["text"] or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for c in calls]})
            for c in calls:
                yield {"type": "tool", "name": c["name"], "label": labels.get(c["name"], "Looking it up")}
                if c["name"] not in known:
                    out = {"error": f"There is no tool called {c['name']}. Available: {', '.join(sorted(known))}."}
                else:
                    try:
                        args = json.loads(c["arguments"] or "{}")
                        out = run_tool(c["name"], args if isinstance(args, dict) else {})
                    except ValueError:
                        out = {"error": "The arguments were not valid JSON. Send a JSON object."}
                content = json.dumps(out, ensure_ascii=False, default=str)[:5000]
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": content})
        yield {"type": "error", "message": "That took too many steps. Try a narrower question."}
