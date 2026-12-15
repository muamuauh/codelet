"""Tests for gentle sliding-tail compaction defaults & token-budget preservation."""
from __future__ import annotations

import pytest

from codelet.config import Config
from codelet.context import ConversationContext
from codelet.llm.base import LLMClient, LLMResponse


class _StubSummarizer(LLMClient):
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, **kwargs) -> LLMResponse:
        self.calls += 1
        body = "summary " + ("s" * 2_000)
        return LLMResponse(
            text_blocks=[body],
            raw_content=[{"type": "text", "text": body}],
            stop_reason="end_turn",
        )


@pytest.mark.asyncio
async def test_1m_window_reaches_past_20pct_without_premature_l1_or_l2():
    """With the upgraded defaults, a 1M-window coding session with 160 tool steps
    (~180K tokens = ~17-22% of 1M) must NOT be prematurely compacted."""
    cfg = Config(context_window=1_048_576)
    ctx = ConversationContext(config=cfg)
    client = _StubSummarizer()
    ctx.add_user_message("Investigate and refactor the pipeline")

    for i in range(160):
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {"path": f"f{i}.py"}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": f"line_{i} " + ("x" * 4_500)}])
        await ctx.compact_if_needed(client)

    pct = (ctx.estimate_tokens() / cfg.context_window) * 100.0
    assert pct > 15.0
    assert ctx.compactions == 0
    assert client.calls == 0


@pytest.mark.asyncio
async def test_l2_sliding_token_budget_avoids_cliff_drop():
    """When L2 finally fires on a 200K window, gentle sliding-tail preservation
    retains ~15-20% of context (instead of cliff-dropping to ~1-2%)."""
    cfg = Config(context_window=200_000)  # uses new defaults: keep_recent=16, keep_recent_tokens=60_000
    ctx = ConversationContext(config=cfg)
    client = _StubSummarizer()
    ctx.add_user_message("seed task")

    # Fill past 75% of 200K (~160K tokens) with non-clearable assistant/user turns so L2 triggers.
    for i in range(60):
        ctx.add_user_message(f"turn {i}: " + ("u" * 6_000))
        ctx.add_assistant_message([{"type": "text", "text": f"reply {i}: " + ("a" * 6_000)}])

    assert ctx.estimate_tokens() > 150_000
    did = await ctx.compact_if_needed(client)
    assert did is True
    assert ctx.compactions == 1
    after_pct = (ctx.estimate_tokens() / cfg.context_window) * 100.0
    # Kept a substantial sliding tail (~12%-25%), not a 1%-2% cliff drop.
    assert after_pct >= 12.0, f"cliff drop detected: {after_pct:.1f}%"
    assert len(ctx.messages) >= 18  # seed + summary + >=16 preserved recent messages


@pytest.mark.asyncio
async def test_l2_summarize_retries_with_higher_budget_on_empty_reasoning_response():
    """If a reasoning model exhausts max_tokens on thinking and returns empty text,
    _summarize retries once at 16384 max_tokens with an explicit anti-reasoning nudge."""
    from codelet.context import _summarize

    class _ThinkingOnceClient(LLMClient):
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def chat(self, **kwargs) -> LLMResponse:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return LLMResponse(
                    text_blocks=[],
                    reasoning_blocks=["long internal chain of thought..."],
                    stop_reason="max_tokens",
                    usage={"input_tokens": 1000, "output_tokens": 8192},
                )
            return LLMResponse(
                text_blocks=["## Goal\n- Fixed chart domain"],
                stop_reason="end_turn",
                usage={"input_tokens": 1020, "output_tokens": 45},
            )

    client = _ThinkingOnceClient()
    usages: list[tuple[str, dict]] = []
    cfg = Config(model="deepseek/deepseek-v4.1-flash", compact_summary_target_tokens=1200)
    middle = [{"role": "user", "content": "Fix the snapshot chart domain"}]

    out = await _summarize(client, middle, cfg, on_usage=lambda m, u: usages.append((m, u)))
    assert out == "## Goal\n- Fixed chart domain"
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == 8192
    assert client.calls[1]["max_tokens"] == 16384
    assert "minimal or no thinking" in client.calls[1]["messages"][0]["content"]
    assert len(usages) == 2


@pytest.mark.asyncio
async def test_l2_summarize_falls_back_deterministically_instead_of_empty_placeholder():
    """Even if both attempts return empty text, compaction never wipes history with
    '(empty summary returned)' — it preserves prior valid summary and extracts key events."""
    from codelet.context import _summarize

    class _AlwaysEmptyClient(LLMClient):
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, **kwargs) -> LLMResponse:
            self.calls += 1
            return LLMResponse(text_blocks=[], reasoning_blocks=["thinking..."], stop_reason="max_tokens")

    client = _AlwaysEmptyClient()
    cfg = Config(model="deepseek/deepseek-v4.1-flash")
    middle = [
        {"role": "user", "content": "Pad assets domain by 15% and keep cash fixed"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "edit_file", "input": {"path": "trends.py"}},
            {"type": "text", "text": "Updated trends.py and sidebar.css"},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "AssertionError in test_chart", "is_error": True},
        ]},
    ]
    prev = "## Goal\n- Maintain quant-ops sidebar"
    out = await _summarize(client, middle, cfg, previous=prev)
    assert client.calls == 2
    assert out != "(empty summary returned)"
    assert "Maintain quant-ops sidebar" in out
    assert "Pad assets domain by 15%" in out
    assert "`trends.py`" in out
    assert "AssertionError in test_chart" in out
    assert "Fallback summary" in out


@pytest.mark.asyncio
async def test_l2_summarize_drops_legacy_empty_summary_marker_from_previous():
    """A previous '(empty summary returned)' marker is stripped instead of rolled forward."""
    from codelet.context import _summarize

    seen_prompts: list[str] = []

    class _CaptureClient(LLMClient):
        def chat(self, **kwargs) -> LLMResponse:
            seen_prompts.append(kwargs["messages"][0]["content"])
            return LLMResponse(text_blocks=["## Goal\n- Clean fresh summary"])

    out = await _summarize(
        _CaptureClient(),
        [{"role": "user", "content": "Continue work"}],
        Config(model="m1"),
        previous="(empty summary returned)",
    )
    assert out == "## Goal\n- Clean fresh summary"
    assert "(empty summary returned)" not in seen_prompts[0]

