"""The portfolio assistant: digest, retrieval, tools, and the streaming model loop against a fake provider."""

import json
from pathlib import Path

import httpx
import pytest

from kosh_api import assistant, llm

SUMMARY = json.loads((Path(__file__).parent / "fixtures" / "demo_summary.json").read_text())


@pytest.fixture
def ctx():
    return assistant.build(SUMMARY, "Saturday 19 December 2026")


# ---------------- formatting ----------------
def test_indian_grouping():
    assert assistant.rupees(1234567) == "₹12,34,567"
    assert assistant.rupees(-999) == "-₹999"
    assert assistant.rupees(1500, signed=True) == "+₹1,500"
    assert assistant.short_rupees(16_07_938) == "₹16.08 L"
    assert assistant.short_rupees(2.5e7) == "₹2.50 Cr"


# ---------------- digest ----------------
def test_digest_has_totals_and_every_holding(ctx):
    d = ctx.digest
    assert "₹16,07,938" in d
    assert d.count("\n- ") >= len(ctx.holdings)  # one line per holding (plus insights)
    for h in ctx.holdings:
        assert h.name in d


def test_nothing_personal_reaches_the_model(ctx):
    everything = ctx.digest + " ".join(doc.text for doc in ctx.library.docs)
    for secret in ("DEMO1", "DEMO2", "folio DEMO", "Sample Investor", "@"):
        assert secret not in everything


# ---------------- retrieval ----------------
def test_named_holding_is_retrieved_first(ctx):
    docs = ctx.library.search("how much tax if I sell HDFC Bank")
    titles = [d.title for d in docs]
    assert titles[0] == "HDFC Bank Ltd"
    assert "Tax on Indian shares and equity funds" in titles


def test_symbol_match(ctx):
    assert [h.name for h in ctx.library.named("how is TCS doing")] == ["Tata Consultancy Services Ltd"]


def test_synonyms_find_fee_notes(ctx):
    titles = [d.title for d in ctx.library.search("which funds charge me the most")]
    assert "Fund fees" in titles or "Expense ratio" in titles


def test_retrieval_respects_budget(ctx):
    docs = ctx.library.search("tax fees risk overlap regular direct gold us crypto sip", k=20, budget_chars=1500)
    assert sum(len(d.text) for d in docs) <= 1500


# ---------------- tools ----------------
def test_find_losing(ctx):
    r = ctx.tools.run("find_holdings", {"filter": "losing"})
    names = {h["name"] for h in r["holdings"]}
    assert names == {"ITC Ltd", "Tata Consultancy Services Ltd", "Infosys Ltd"}
    assert r["gain_where_known"].startswith("-₹")


def test_find_by_type_and_query(ctx):
    r = ctx.tools.run("find_holdings", {"type": "us"})
    assert r["matched"] == 3
    r = ctx.tools.run("find_holdings", {"query": "large cap", "filter": "regular_plan"})
    assert r["matched"] == 3 and all("Large Cap" in h["name"] for h in r["holdings"])


def test_group_by_asset_class_adds_up(ctx):
    r = ctx.tools.run("group_portfolio", {"by": "asset_class"})
    total = sum(int(g["value"].replace("₹", "").replace(",", "")) for g in r["groups"])
    assert abs(total - SUMMARY["total"]) <= len(r["groups"])  # rounding only


def test_rebalance_checks_targets(ctx):
    assert "error" in ctx.tools.run("rebalance_plan", {"targets": {"equity_in": 50, "debt": 20}})
    assert "error" in ctx.tools.run("rebalance_plan", {"targets": {"bananas": 100}})
    r = ctx.tools.run("rebalance_plan", {"targets": {"equity_in": 70, "global": 15, "debt": 15}, "new_money": 100000})
    assert r["new_money_alone_reaches_target"] is False
    assert set(r["new_money_split"]) == {"US & global", "Debt & bonds"}


def test_project_growth_matches_closed_form(ctx):
    r = ctx.tools.run("project_growth", {"present": 100000, "annual_return_pct": 12, "years": 10})
    assert r["future_value"] == assistant.rupees(100000 * 1.12**10)
    sip = ctx.tools.run("project_growth", {"present": 0, "monthly": 10000, "annual_return_pct": 12, "years": 10})
    assert 22_00_000 < int(sip["future_value"].replace("₹", "").replace(",", "")) < 23_50_000


def test_calculate_is_safe():
    assert assistant.safe_eval("(466993-360000)/360000*100") == pytest.approx(29.72, abs=0.01)
    assert assistant.safe_eval("₹1,00,000 * 1.12^2") == pytest.approx(125440)
    for bad in ("__import__('os')", "open('x')", "9**9**9", "a+1", "[1]*9"):
        with pytest.raises(ValueError):
            assistant.safe_eval(bad)


def test_tool_errors_come_back_as_data(ctx):
    assert "error" in ctx.tools.run("project_growth", {"present": 1, "annual_return_pct": 10, "years": 500})
    assert "error" in ctx.tools.run("no_such_tool", {})
    assert "error" in ctx.tools.run("holding_details", {"name": "zzzz"})


def test_prompt_layout(ctx):
    msgs, docs = assistant.messages_for(ctx, "What's my biggest holding?", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello"}])
    assert msgs[0]["role"] == "system" and ctx.digest in msgs[0]["content"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[-1]["content"].endswith("QUESTION: What's my biggest holding?")
    # the system message is the same for every question, so the provider can cache it
    assert assistant.messages_for(ctx, "Something else entirely", [])[0][0] == msgs[0]


# ---------------- the model loop ----------------
def _sse(*chunks: dict) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


def _content(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": None}]}


async def _run(monkeypatch, handler, ctx) -> tuple[list[dict], list[dict]]:
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    monkeypatch.setattr(llm, "_transport", httpx.MockTransport(handler))
    msgs, _ = assistant.messages_for(ctx, "Which holdings are losing?", [])
    events = [ev async for ev in llm.converse(msgs, assistant.TOOL_SPECS, ctx.tools.run, assistant.TOOL_LABEL)]
    return events, msgs


@pytest.mark.asyncio
async def test_falls_back_on_rate_limit_and_runs_tools(monkeypatch, ctx):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        assert req.headers["authorization"] == "Bearer test-key"
        if body["model"] == "openai/gpt-oss-120b":
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        if not any(m["role"] == "tool" for m in body["messages"]):
            # a tool call split across chunks, as real streams do
            return httpx.Response(200, content=_sse(
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "find_", "arguments": '{"filter":'}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "holdings", "arguments": ' "losing"}'}}]}, "finish_reason": "tool_calls"}]},
            ))
        tool_msg = next(m for m in body["messages"] if m["role"] == "tool")
        assert "Infosys Ltd" in tool_msg["content"]
        return httpx.Response(200, content=_sse(_content("Three are "), _content("losing.")))

    events, msgs = await _run(monkeypatch, handler, ctx)
    kinds = [e["type"] for e in events]
    assert "tool" in kinds and kinds[-1] == "done"
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Three are losing."
    assert events[-1]["model"] == "Qwen 3.8 27B on Groq"
    assert [b["model"] for b in seen] == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "qwen/qwen3.8-27b"]  # never back to the limited model
    assert seen[1]["reasoning_format"] == "hidden" and "include_reasoning" not in seen[1]
    assert seen[1]["tools"] and seen[1]["stream"] is True


@pytest.mark.asyncio
async def test_retries_without_unsupported_params(monkeypatch, ctx):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "property 'reasoning_effort' is unsupported"}})
        return httpx.Response(200, content=_sse(_content("Fine.")))

    events, _ = await _run(monkeypatch, handler, ctx)
    assert events[-1]["type"] == "done"
    assert len(calls) == 2 and calls[0]["model"] == calls[1]["model"] == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_all_models_down_is_a_clean_error(monkeypatch, ctx):
    events, _ = await _run(monkeypatch, lambda req: httpx.Response(503, text="down"), ctx)
    assert events[-1]["type"] == "error" and "busy" in events[-1]["message"]


@pytest.mark.asyncio
async def test_half_finished_answer_is_reset(monkeypatch, ctx):
    def handler(req: httpx.Request) -> httpx.Response:
        if json.loads(req.content)["model"] == "openai/gpt-oss-120b":
            return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"Half"}}]}\n\ndata: {"error":{"message":"overloaded"}}\n\n')
        return httpx.Response(200, content=_sse(_content("Whole answer.")))

    events, _ = await _run(monkeypatch, handler, ctx)
    kinds = [e["type"] for e in events]
    assert kinds.index("reset") < len(kinds) - 1 and kinds[-1] == "done"


@pytest.mark.asyncio
async def test_mock_provider(monkeypatch, ctx):
    monkeypatch.setenv("AI_PROVIDER", "mock")
    msgs, _ = assistant.messages_for(ctx, "What do I own?", [])
    events = [ev async for ev in llm.converse(msgs, assistant.TOOL_SPECS, ctx.tools.run, assistant.TOOL_LABEL)]
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "Parag Parikh Flexi Cap" in text and events[-1]["type"] == "done"


def test_no_key_means_disabled(monkeypatch):
    for k in ("GROQ_API_KEY", "AI_PROVIDER", "AI_BASE_URL", "AI_API_KEY", "AI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    assert llm.enabled() is False
