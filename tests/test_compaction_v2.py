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
