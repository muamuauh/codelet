"""Context compaction tests (P4)."""
from __future__ import annotations

from typing import Any

import pytest

from codelet.config import Config
from codelet.context import ConversationContext
from codelet.llm.base import LLMClient, LLMResponse


class StubSummarizer(LLMClient):
    """Records summarization requests and returns canned summaries."""

    def __init__(self, summary: str = "concise summary of past chunk") -> None:
        self.summary = summary
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return LLMResponse(
            text_blocks=[self.summary],
            raw_content=[{"type": "text", "text": self.summary}],
            stop_reason="end_turn",
        )


def _populate(ctx: ConversationContext, n: int) -> None:
    """Add `n` user/assistant pairs."""
    for i in range(n):
        ctx.add_user_message(f"u{i} " + "x" * 200)  # bulk to push token estimate up
        ctx.add_assistant_message([{"type": "text", "text": f"a{i}"}])


@pytest.mark.asyncio
async def test_compaction_skipped_under_threshold():
    cfg = Config(context_window=10_000, compact_threshold_ratio=0.75, compact_keep_recent=4)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate(ctx, 2)  # tiny conversation
    did = await ctx.compact_if_needed(client)
    assert did is False
    assert client.calls == []  # summarizer never called


@pytest.mark.asyncio
async def test_compaction_replaces_middle_with_summary():
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer(summary="MIDDLE_REPLACED")
    # ~20 messages of 200+ chars each pushes well past 500 tokens (threshold).
    _populate(ctx, 10)
    original_count = len(ctx.messages)
    seed_first = ctx.messages[0]
    last_two = ctx.messages[-2:]

    did = await ctx.compact_if_needed(client)
    assert did is True
    # First message preserved verbatim
    assert ctx.messages[0] == seed_first
    # Last `keep_recent` messages preserved verbatim
    assert ctx.messages[-2:] == last_two
    # Middle replaced with exactly one summary message
    middle = ctx.messages[1:-2]
    assert len(middle) == 1
    summary_msg = middle[0]
    assert summary_msg["role"] == "user"
    assert isinstance(summary_msg["content"], str)
    assert "<conversation_summary>" in summary_msg["content"]
    assert "MIDDLE_REPLACED" in summary_msg["content"]
    # Compaction shrunk the message count
    assert len(ctx.messages) < original_count
    # Counter incremented
    assert ctx.compactions == 1


@pytest.mark.asyncio
async def test_compaction_uses_compact_model_not_main_model():
    cfg = Config(
        context_window=500, compact_threshold_ratio=0.5, compact_keep_recent=2,
        model="claude-sonnet-4-5", compact_model="claude-haiku-4-5",
    )
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate(ctx, 8)

    await ctx.compact_if_needed(client)
    # Summarizer was called with the configured compact_model
    assert client.calls
    assert client.calls[0]["model"] == "claude-haiku-4-5"


@pytest.mark.asyncio
async def test_compaction_empty_compact_model_follows_main_model_not_aux_model():
    cfg = Config(
        context_window=500, compact_threshold_ratio=0.5, compact_keep_recent=2,
        model="claude-opus-4-6", compact_model="", aux_model="claude-haiku-4-5",
    )
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate(ctx, 8)

    await ctx.compact_if_needed(client)
    assert client.calls
    assert client.calls[0]["model"] == "claude-opus-4-6"


@pytest.mark.asyncio
async def test_compaction_makes_monotonic_progress():
    """Repeated compaction must never grow the context size -- it either
    shrinks it further (when still over threshold) or no-ops."""
    # ~450 estimated tokens: over the 300 threshold before, well under after.
    cfg = Config(context_window=600, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate(ctx, 8)

    sizes = [len(ctx.messages)]
    for _ in range(5):
        await ctx.compact_if_needed(client)
        sizes.append(len(ctx.messages))
    # Strictly non-increasing: compaction never adds messages.
    assert sizes == sorted(sizes, reverse=True)
    # And it actually fired at least once.
    assert sizes[0] > sizes[-1]


def _orphan_tool_results(messages: list) -> list[str]:
    seen, orphans = set(), []
    for m in messages:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if b.get("type") == "tool_use":
                seen.add(b["id"])
            elif b.get("type") == "tool_result" and b["tool_use_id"] not in seen:
                orphans.append(b["tool_use_id"])
    return orphans


def _populate_tool_rounds(ctx: ConversationContext, n: int) -> None:
    ctx.add_user_message("seed " + "x" * 200)
    for i in range(n):
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "grep", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "y" * 200}])


@pytest.mark.asyncio
async def test_odd_keep_recent_widens_tail_to_keep_tool_pair():
    """keep_recent=3 after a tool round would open the tail on a tool_result;
    the tail must take its tool_use along instead of orphaning it."""
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=3)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate_tool_rounds(ctx, 10)

    assert await ctx.compact_if_needed(client) is True
    assert _orphan_tool_results(ctx.messages) == []
    tail = ctx.messages[2:]                      # after seed + summary
    assert tail[0]["role"] == "assistant"        # opens on the tool_use
    assert len(tail) == 4                        # widened from 3 to keep the pair


@pytest.mark.asyncio
async def test_compaction_fires_on_message_count_below_token_threshold():
    """Many tiny tool rounds: far under the token threshold, but the message
    count has reached the ceiling's ratio -- summarize before the hard
    ceiling drops the middle without a summary."""
    cfg = Config(context_window=1_000_000, compact_threshold_ratio=0.75,
                 compact_keep_recent=4, max_context_messages=40)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer(summary="COUNT_TRIGGERED")
    ctx.add_user_message("seed")
    for i in range(15):                          # 31 messages: 1 + 15 * 2
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "ls", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}])

    assert ctx.estimate_tokens() < 1_000_000 * 0.75
    assert await ctx.compact_if_needed(client) is True
    assert "COUNT_TRIGGERED" in ctx.messages[1]["content"]
    assert _orphan_tool_results(ctx.messages) == []


# ---------- layered compaction (L1 clear / L2 structured rolling summary) ----------

def _big_tool_rounds(ctx: ConversationContext, n: int, size: int, name: str = "grep") -> None:
    ctx.add_user_message("seed task")
    for i in range(n):
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": name, "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}",
                               "content": f"out{i} " + "z" * size}])


def _results(ctx: ConversationContext) -> list[str]:
    return [m["content"][0]["content"] for m in ctx.messages
            if isinstance(m["content"], list) and m["content"][0].get("type") == "tool_result"]


@pytest.mark.asyncio
async def test_l1_clears_old_tool_outputs_without_an_llm_call():
    # 6 outputs of ~2k tokens: over the L1 line (10k), under the L2 line (15k).
    cfg = Config(context_window=20_000, compact_clear_ratio=0.5,
                 compact_threshold_ratio=0.75, compact_keep_recent=4,
                 compact_clear_keep_tokens=0)            # tail-only: pin the clear mechanics
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _big_tool_rounds(ctx, 6, 8_000)

    assert await ctx.compact_if_needed(client) is True
    assert client.calls == []                    # L1 alone was enough
    assert ctx.cleared_results == 4 and ctx.compactions == 0
    results = _results(ctx)
    assert all(r.startswith("[cleared to save context: grep output, ") for r in results[:4])
    assert results[4].startswith("out4 ") and results[5].startswith("out5 ")  # tail intact
    assert _orphan_tool_results(ctx.messages) == []


@pytest.mark.asyncio
async def test_l1_placeholder_keeps_the_spill_path():
    cfg = Config(context_window=4_000, compact_clear_ratio=0.25, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    ctx.add_user_message("seed")
    spilled = ("head\n\n[... 99 chars omitted; full output saved to C:\\tmp\\t0.txt ...]\n\n"
               + "q" * 5_000)     # ~1.25k tokens: past the 1k L1 line
    ctx.add_assistant_message([{"type": "tool_use", "id": "s0", "name": "bash", "input": {}}])
    ctx.add_tool_results([{"type": "tool_result", "tool_use_id": "s0", "content": spilled}])
    for i in range(2):
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "ls", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}])

    await ctx.compact_if_needed(StubSummarizer())
    cleared = _results(ctx)[0]
    assert cleared.startswith("[cleared to save context: bash output")
    assert "C:\\tmp\\t0.txt" in cleared


@pytest.mark.asyncio
async def test_l1_respects_absolute_max_tokens_cap_on_1m_window():
    # On a 1M-token window, ratio-only L1 (0.5 * 1M = 524K) would never fire at 90K;
    # compact_clear_max_tokens=80_000 forces a single batch clear of stale tool outputs.
    cfg = Config(
        context_window=1_048_576,
        compact_clear_ratio=0.5,
        compact_clear_max_tokens=80_000,
        compact_threshold_ratio=0.75,
        compact_keep_recent=2,
        compact_clear_keep_tokens=0,
    )
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _big_tool_rounds(ctx, 5, 40_000, name="bash")         # ~10k tokens each: a worthwhile batch
    ctx.note_usage({"input_tokens": 95_000})

    assert await ctx.compact_if_needed(client) is True
    assert client.calls == []                    # L1 only, no L2 summary call
    assert ctx.cleared_results == 4 and ctx.compactions == 0
    results = _results(ctx)
    assert all(r.startswith("[cleared to save context: bash output, ") for r in results[:4])
    assert results[4].startswith("out4 ")        # most recent tool result kept intact


@pytest.mark.asyncio
async def test_l2_prompt_is_structured():
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    _populate(ctx, 10)
    await ctx.compact_if_needed(client)
    call = client.calls[0]
    from codelet.context import SUMMARY_SECTIONS
    for section in SUMMARY_SECTIONS:
        assert f"## {section}" in call["system"]   # rules in system: kept out of the summary
    assert "## Goal" not in call["messages"][0]["content"]
    assert "<previous_summary>" not in call["messages"][0]["content"]  # nothing to merge yet


@pytest.mark.asyncio
async def test_l2_is_rolling_and_pinned_state_is_reattached_not_resummarized():
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer(summary="FIRST-SUMMARY")
    _populate(ctx, 10)
    await ctx.compact_if_needed(client, pinned="TODO: step 3")
    assert "<current_state>\nTODO: step 3\n</current_state>" in ctx.messages[1]["content"]

    client.summary = "SECOND-SUMMARY"
    for i in range(10):
        ctx.add_user_message(f"later{i} " + "x" * 200)
        ctx.add_assistant_message([{"type": "text", "text": f"b{i}"}])
    await ctx.compact_if_needed(client, pinned="TODO: step 4")

    second_prompt = client.calls[1]["messages"][0]["content"]
    assert "<previous_summary>\nFIRST-SUMMARY\n</previous_summary>" in second_prompt
    assert "TODO: step 3" not in second_prompt       # stale pinned state is not merged
    summaries = [m for m in ctx.messages if isinstance(m["content"], str)
                 and m["content"].startswith("<conversation_summary>")]
    assert len(summaries) == 1                       # replaced, not stacked
    assert "SECOND-SUMMARY" in summaries[0]["content"]
    assert "TODO: step 4" in summaries[0]["content"]


# ---------- token budget ----------

def test_estimate_is_anchored_on_reported_usage():
    ctx = ConversationContext(config=Config())
    ctx.add_user_message("seed")
    ctx.note_usage({"input_tokens": 50_000})          # provider's count for what was sent
    assert ctx.estimate_tokens() == 50_000
    ctx.add_assistant_message([{"type": "text", "text": "a" * 400}])
    assert 50_090 < ctx.estimate_tokens() < 50_120    # anchor + heuristic for the delta


@pytest.mark.asyncio
async def test_anchor_is_dropped_when_compaction_rewrites_messages():
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    _populate(ctx, 10)
    ctx.note_usage({"input_tokens": 900})
    assert await ctx.compact_if_needed(StubSummarizer()) is True
    assert ctx.estimate_tokens() < 900                # heuristic over the smaller list


def test_cjk_is_not_undercounted():
    from codelet.context import approx_tokens
    assert approx_tokens("x" * 800) == 200
    assert approx_tokens("上下文压缩" * 40) == 200    # ~1 token per CJK char, not len // 4


@pytest.mark.asyncio
async def test_l1_does_not_fire_every_round_once_over_the_line():
    """Regression: with the non-tool bulk already above the L1 line, L1 used to
    re-trigger after EVERY tool round, clearing the single output that had just
    left the tail ("context compacted: 1 old tool outputs cleared" each call) --
    the model then re-read the same file over and over. With hysteresis it waits
    until the context has grown by a step, then clears a batch."""
    cfg = Config(context_window=1_048_576, compact_clear_ratio=0.5, compact_clear_max_tokens=80_000,
                 compact_threshold_ratio=0.75, compact_keep_recent=4)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    ctx.add_user_message("seed " + "x" * 360_000)          # ~90k tokens of non-tool context
    fired = []
    for i in range(30):                                    # 30 rounds x ~1.25k-token outputs
        ctx.add_assistant_message([{"type": "tool_use", "id": f"r{i}", "name": "read_file", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"r{i}", "content": "y" * 5_000}])
        if await ctx.compact_if_needed(client):
            fired.append(i)

    assert client.calls == []                              # L1 only
    assert 1 <= len(fired) <= 4, fired                     # was 29 (every round after the first)
    gaps = [b - a for a, b in zip(fired, fired[1:])]
    assert all(g >= 5 for g in gaps), fired                # recent outputs survive several rounds
    assert _orphan_tool_results(ctx.messages) == []


@pytest.mark.asyncio
async def test_l1_keeps_newest_tool_outputs_within_budget():
    """A batch clear must not wipe what the model is working with: the newest tool
    outputs up to `compact_clear_keep_tokens` survive, beyond the always-kept tail."""
    cfg = Config(context_window=1_048_576, compact_clear_max_tokens=80_000, compact_keep_recent=2,
                 compact_clear_keep_tokens=6_000)
    ctx = ConversationContext(config=cfg)
    ctx.add_user_message("seed " + "x" * 300_000)          # ~75k of non-tool context
    _rounds = 12
    for i in range(_rounds):                               # ~2.5k-token outputs
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": f"out{i} " + "z" * 10_000}])
    assert await ctx.compact_if_needed(StubSummarizer()) is True
    results = _results(ctx)
    kept = [r for r in results if r.startswith("out")]
    # tail (last round) + the next 2 newest fit the 6k budget; everything older is cleared
    assert [r.split()[0] for r in kept] == ["out9", "out10", "out11"]
    assert all(r.startswith("[cleared to save context") for r in results[:9])


@pytest.mark.asyncio
async def test_l1_skips_a_clear_that_would_free_too_little():
    cfg = Config(context_window=1_048_576, compact_clear_max_tokens=80_000, compact_keep_recent=2,
                 compact_clear_keep_tokens=0)
    ctx = ConversationContext(config=cfg)
    ctx.add_user_message("seed " + "x" * 360_000)          # over the line from non-tool bulk alone
    for i in range(3):                                     # clearable: ~1.25k x 2 << 10k batch
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "y" * 5_000}])
    assert await ctx.compact_if_needed(StubSummarizer()) is False
    assert ctx.cleared_results == 0


@pytest.mark.asyncio
async def test_summary_orients_the_model_after_compaction():
    """Regression: after L2 the only verbatim user text left was messages[0] (the
    original, long-finished request). The model resumed on it and replaced an
    8-step todo list with a fresh 'read the project docs' one. The summary message
    must say the first message is historical, carry the latest request the summary
    swallowed, and pin the todo list as plain text."""
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    ctx.add_user_message("look at this project and read its docs")          # stale original request
    ctx.add_assistant_message([{"type": "text", "text": "done reading " + "x" * 400}])
    ctx.add_user_message("approved -- implement the 8-step plan")
    ctx.add_assistant_message([{"type": "text", "text": "step 1 " + "y" * 400}])
    ctx.add_user_message("continue\n\n<turn_note>Routed as a question.</turn_note>")
    for i in range(3):                                                       # tail = tool traffic only
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok " + "z" * 300}])

    pinned = "Todo list (from todo_write):\n1. [completed] baseline\n2. [in_progress] runner"
    assert await ctx.compact_if_needed(StubSummarizer(summary="SUM"), pinned=pinned)
    content = ctx.messages[1]["content"]
    assert ctx.messages[0]["content"] == "look at this project and read its docs"
    assert "<latest_user_request>\ncontinue\n</latest_user_request>" in content   # turn_note stripped
    assert f"<current_state>\n{pinned}\n</current_state>" in content
    assert "ORIGINAL request" in content and "do not restart it" in content
    assert content.index("<latest_user_request>") < content.index("<current_state>") < content.index("<compaction_note>")


@pytest.mark.asyncio
async def test_latest_request_not_duplicated_when_it_is_still_in_the_tail():
    cfg = Config(context_window=1_000, compact_threshold_ratio=0.5, compact_keep_recent=2)
    ctx = ConversationContext(config=cfg)
    _populate(ctx, 10)
    ctx.add_user_message("the newest instruction")
    ctx.add_assistant_message([{"type": "text", "text": "ack"}])
    await ctx.compact_if_needed(StubSummarizer())
    assert "<latest_user_request>" not in ctx.messages[1]["content"]
    assert "<compaction_note>" in ctx.messages[1]["content"]


def test_rolling_summary_merge_ignores_note_and_pinned_blocks():
    from codelet.context import _compose_summary_message, _summary_body

    msg = {"role": "user", "content": _compose_summary_message("BODY", "1. [pending] x", [], [])}
    assert _summary_body(msg) == "BODY"



@pytest.mark.asyncio
async def test_l1_hysteresis_holds_with_provider_anchored_totals():
    """Regression (v0.1.11): after a clear the estimate fell back to the heuristic
    (no tool schemas, code undercounted), the next provider-anchored total was ~2x
    that, and the "estimate + step" line was crossed again on every call. Mirror the
    real loop order: anchor on the reported usage, append the round, then compact."""
    from codelet.context import _render_message, approx_tokens

    cfg = Config(context_window=1_048_576, compact_clear_ratio=0.5, compact_clear_max_tokens=80_000,
                 compact_threshold_ratio=0.75, compact_keep_recent=4)
    ctx = ConversationContext(config=cfg)
    client = StubSummarizer()
    ctx.add_user_message("seed " + "x" * 160_000)                      # ~40k heuristic tokens
    fired = []
    for i in range(30):
        heuristic = sum(approx_tokens(_render_message(m)) for m in ctx.messages)
        ctx.note_usage({"input_tokens": 2 * heuristic + 15_000})         # provider: ~2x + tool schemas
        ctx.add_assistant_message([{"type": "tool_use", "id": f"r{i}", "name": "bash", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"r{i}", "content": "y" * 5_000}])
        if await ctx.compact_if_needed(client):
            fired.append(i)

    assert client.calls == []
    assert 1 <= len(fired) <= 4, fired                                 # was every round after the 1st
    assert all(b - a >= 5 for a, b in zip(fired, fired[1:])), fired
