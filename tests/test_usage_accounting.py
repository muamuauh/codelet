"""Token/spend accounting against real relay payloads, auxiliary-call telemetry,
and compaction keeping the full conversation visible."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from codelet.config import Config
from codelet.context import ConversationContext
from codelet.llm.base import LLMClient, LLMResponse
from codelet.llm.openai_compat import OpenAICompatClient
from codelet.telemetry import Telemetry

# Captured verbatim from ZenMux (anthropic/claude-opus-5.5 via the OpenAI-compatible API).
ZENMUX_CACHE_WRITE = {
    "completion_tokens": 4, "prompt_tokens": 16, "total_tokens": 20,
    "completion_tokens_details": {"accepted_prediction_tokens": None, "audio_tokens": None,
                                  "reasoning_tokens": 0, "rejected_prediction_tokens": None},
    "prompt_tokens_details": {"audio_tokens": None, "cached_tokens": 0, "ephemeral_5m_input_tokens": 4641,
                              "ephemeral_1h_input_tokens": 0, "web_search": 0, "cacheCreationInputTokens": 4641},
    "cost": "0.023349",
    "cost_details": {"prompt": "0.000064", "completion": "0.00008", "web_search": "0", "input_cache_read": "0",
                     "input_cache_write_5_min": "0.023205", "input_cache_write_1_h": "0"},
}
ZENMUX_CACHE_READ = {
    "completion_tokens": 5, "prompt_tokens": 696, "total_tokens": 701,
    "prompt_tokens_details": {"audio_tokens": None, "cached_tokens": 4641, "ephemeral_5m_input_tokens": 0,
                              "ephemeral_1h_input_tokens": 0, "web_search": 0, "cacheCreationInputTokens": 0},
    "cost": "0.0038122",
}
# A big uncached delta on top of a cached prefix: prompt_tokens >= cached, which the old
# heuristic misread as OpenAI-style inclusive accounting.
ZENMUX_BIG_DELTA = {
    "completion_tokens": 10, "prompt_tokens": 9000, "total_tokens": 9010,
    "prompt_tokens_details": {"cached_tokens": 4641, "ephemeral_5m_input_tokens": 0,
                              "ephemeral_1h_input_tokens": 0, "cacheCreationInputTokens": 0},
}
OPENAI_INCLUSIVE = {"completion_tokens": 7, "prompt_tokens": 5000, "total_tokens": 5007, "prompt_tokens_details": {"cached_tokens": 4000}}


def _sdk_usage(raw: dict[str, Any]) -> Any:
    from openai.types import CompletionUsage
    return CompletionUsage.model_validate(raw)


@pytest.mark.parametrize("as_sdk", [True, False])
def test_zenmux_cache_write_is_counted(as_sdk):
    raw = _sdk_usage(ZENMUX_CACHE_WRITE) if as_sdk else ZENMUX_CACHE_WRITE
    u = OpenAICompatClient._extract_usage(raw)
    assert u["cache_write_tokens"] == 4641
    assert u["cache_exclusive"] is True
    assert u["total_input_tokens"] == 16 + 4641
    assert u["provider_cost_usd"] == pytest.approx(0.023349)


def test_zenmux_cache_read_and_big_delta_are_exclusive():
    u = OpenAICompatClient._extract_usage(_sdk_usage(ZENMUX_CACHE_READ))
    assert u["cache_read_tokens"] == 4641 and u["total_input_tokens"] == 696 + 4641
    u = OpenAICompatClient._extract_usage(_sdk_usage(ZENMUX_BIG_DELTA))
    assert u["total_input_tokens"] == 9000 + 4641     # was 9000 before the fix


def test_openai_inclusive_accounting_unchanged():
    u = OpenAICompatClient._extract_usage(_sdk_usage(OPENAI_INCLUSIVE))
    assert u["total_input_tokens"] == 5000 and not u.get("cache_exclusive")
    assert "provider_cost_usd" not in u


def test_telemetry_prefers_provider_cost_and_counts_cache_writes():
    t = Telemetry()
    row = t.record_chat("anthropic/claude-opus-5.5", OpenAICompatClient._extract_usage(_sdk_usage(ZENMUX_CACHE_WRITE)))
    assert row.input_tokens == 4657 and row.cache_write_tokens == 4641
    assert row.cost_usd == pytest.approx(0.023349) and row.cost_source == "provider"


def test_aux_calls_count_in_totals_but_not_in_turns():
    t = Telemetry()
    seen: list[str] = []
    t.on_record.append(lambda r: seen.append(r.kind))
    t.record_chat("m", {"input_tokens": 100, "output_tokens": 10})
    t.record_aux("m", {"input_tokens": 5000, "output_tokens": 500, "provider_cost_usd": 0.5}, "compaction")
    assert t.record_aux("m", None, "title") is None
    assert len(t.turns) == 1 and len(t.aux) == 1
    assert t.cumulative.input_tokens == 5100 and t.cumulative.output_tokens == 510
    assert seen == ["chat", "compaction"]
    assert t.cache_stats()["latest_uncached_in"] == 100      # gauge ignores aux rows
    t2 = Telemetry()
    t2.load_dict(t.to_dict())
    assert len(t2.aux) == 1 and t2.aux[0].kind == "compaction" and t2.cumulative.input_tokens == 5100


# ---------------------------------------------------------------- compaction


class _SummaryClient(LLMClient):
    def chat(self, **kw: Any) -> LLMResponse:
        return LLMResponse(text_blocks=["SUMMARY"], raw_content=[{"type": "text", "text": "SUMMARY"}],
                           stop_reason="end_turn", usage={"input_tokens": 1234, "output_tokens": 56})


def _filled_context(n_pairs: int = 8) -> ConversationContext:
    ctx = ConversationContext(config=Config(compact_keep_recent=2))
    ctx.add_user_message("first prompt")
    for i in range(n_pairs):
        ctx.add_assistant_message(f"answer {i}")
        ctx.add_user_message(f"follow-up {i}")
    return ctx


def test_compaction_archives_turns_and_reports_usage():
    ctx = _filled_context()
    before = list(ctx.messages)
    usage: list[tuple[str, dict]] = []
    ctx.usage_sink = lambda model, u: usage.append((model, u))
    res = asyncio.run(ctx.force_compact(_SummaryClient()))
    assert res["summarized"]
    assert usage and usage[0][1]["input_tokens"] == 1234
    # Model context shrank; nothing the user wrote is lost from the display history.
    assert len(ctx.messages) < len(before)
    hist, ts = ctx.display_history()
    texts = [m["content"] for m in hist if isinstance(m["content"], str)]
    for m in before:
        assert m["content"] in texts
    assert hist[0]["content"] == "first prompt"
    assert len(ts) == len(hist)
    # The summary follows the archived turns, before the preserved tail.
    idx_summary = next(i for i, m in enumerate(hist) if str(m["content"]).startswith("<conversation_summary>"))
    assert idx_summary == 1 + len(ctx.archived_messages)


def test_archive_survives_session_roundtrip(tmp_path, monkeypatch):
    from codelet.agent_loop import AgentLoop
    from codelet.events import NullSink
    from codelet.persistence.session import _serialize, restore_into
    from codelet.tools.base import ToolRegistry

    def _agent() -> AgentLoop:
        return AgentLoop(config=Config(), registry=ToolRegistry(), client=_SummaryClient(), sink=NullSink())

    a = _agent()
    a.context = _filled_context()
    a.context.usage_sink = lambda model, u: a.telemetry.record_aux(model, u, "compaction")
    asyncio.run(a.context.force_compact(a.client))
    assert a.telemetry.aux and a.telemetry.aux[0].kind == "compaction"
    snap = _serialize(a, "sid", "2026-11-29T00:00:00")
    b = _agent()
    restore_into(b, snap)
    assert b.context.archived_messages == a.context.archived_messages
    assert b.context.display_history()[0] == a.context.display_history()[0]


def test_display_history_limit_and_hard_trim():
    ctx = ConversationContext(config=Config(max_context_messages=5))
    ctx.add_user_message("u0")
    for i in range(6):
        ctx.add_assistant_message(f"a{i}")
    assert len(ctx.messages) <= 5 and ctx.archived_messages
    hist, _ = ctx.display_history()
    assert [m["content"] for m in hist] == ["u0"] + [f"a{i}" for i in range(6)]
    limited, _ = ctx.display_history(limit=2)
    assert limited[0]["content"] == "u0" and limited[-1]["content"] == ctx.messages[1]["content"]


def test_transcript_renders_summary_as_marker_and_hides_turn_notes():
    from codelet.web.server import _transcript

    msgs = [
        {"role": "user", "content": "first"},
        {"role": "user", "content": "<conversation_summary>\n## Goal\n- x\n</conversation_summary>\n\n"
                                    "<current_state>\npinned\n</current_state>"},
        {"role": "user", "content": "why?\n\n<turn_note>Routed as a question.</turn_note>"},
    ]
    out = _transcript(msgs)
    assert [e["role"] for e in out] == ["user", "compaction", "user"]
    assert out[1]["text"] == "## Goal\n- x"
    assert out[2]["text"] == "why?"


# ---------------------------------------------------------------- cost source modes

PRICED = {"m": {"input": 4.0, "output": 20.0}}


@pytest.mark.parametrize(
    "mode, provider_cost, priced, want_cost, want_src",
    [
        ("auto", 0.5, True, 0.5, "provider"),
        ("auto", None, True, "est", "estimate"),
        ("auto", None, False, None, "none"),
        ("estimate", 0.5, True, "est", "estimate"),   # relay billing in CNY / credits
        ("estimate", 0.5, False, None, "none"),
        ("provider", 0.5, False, 0.5, "provider"),
        ("provider", None, True, None, "none"),       # don't guess
    ],
)
def test_cost_modes(mode, provider_cost, priced, want_cost, want_src):
    t = Telemetry(pricing=dict(PRICED) if priced else {})
    t.cost_mode = mode
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    if provider_cost is not None:
        usage["provider_cost_usd"] = provider_cost
    row = t.record_chat("m", usage)
    assert row.cost_source == want_src
    if want_cost == "est":
        assert row.cost_usd == pytest.approx(4.0)
    else:
        assert row.cost_usd == want_cost


def test_cost_basis_labels():
    from codelet.telemetry import TurnUsage, cost_basis

    p = TurnUsage(cost_usd=1.0, cost_source="provider")
    e = TurnUsage(cost_usd=1.0, cost_source="estimate")
    n = TurnUsage(cost_usd=None, cost_source="none")
    assert cost_basis([]) == ""
    assert cost_basis([p, p]) == "provider"
    assert cost_basis([e]) == "estimate"
    assert cost_basis([p, e]) == "mixed"
    assert cost_basis([p, n]) == "partial"
    assert cost_basis([n]) == "none"
    t = Telemetry(pricing={})
    t.record_chat("unpriced-model", {"input_tokens": 10, "output_tokens": 1})
    assert t.snapshot()["session"]["cost_basis"] == "none"


def test_profile_cost_source_resolution(monkeypatch):
    from codelet.settings import normalize_cost_source, resolve_profile

    assert normalize_cost_source("ESTIMATE") == "estimate"
    assert normalize_cost_source("bogus") == "auto" and normalize_cost_source(None) == "auto"
    settings = {"profile": "relay", "cost_source": "provider",
                "profiles": {"relay": {"provider": "openai", "cost_source": "estimate"},
                             "plain": {"provider": "openai"}}}
    assert resolve_profile(settings, "relay")["cost_source"] == "estimate"   # profile wins
    assert resolve_profile(settings, "plain")["cost_source"] == "provider"   # global fallback
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    assert resolve_profile({"profiles": {}}, "x")["cost_source"] == "auto"


def test_agent_applies_profile_cost_mode():
    from codelet.agent_loop import AgentLoop
    from codelet.events import NullSink
    from codelet.tools.base import ToolRegistry

    a = AgentLoop(config=Config(cost_source="estimate"), registry=ToolRegistry(),
                  client=_SummaryClient(), sink=NullSink())
    assert a.telemetry.cost_mode == "estimate"


def test_cockpit_buckets_report_cost_basis(tmp_path):
    import json as _json
    import time as _time

    from codelet.plugins.builtin.cockpit import CockpitStore

    path = tmp_path / "u.jsonl"
    now = _time.time()
    rows = [
        {"ts": now, "model": "relay/a", "input_tokens": 10, "output_tokens": 1, "cost_usd": 0.5, "cost_source": "provider"},
        {"ts": now, "model": "relay/a", "input_tokens": 10, "output_tokens": 1, "cost_usd": 0.0, "cost_source": "provider"},
        {"ts": now, "model": "free/b", "input_tokens": 10, "output_tokens": 1, "cost_usd": None},
        {"ts": now - 3 * 86400, "model": "old/c", "input_tokens": 10, "output_tokens": 1, "cost_usd": 0.2},  # legacy row
    ]
    path.write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    s = CockpitStore(path).summary(now=now)
    assert s["today"]["cost_basis"] == "partial" and s["today"]["unpriced_calls"] == 1
    assert s["today"]["cost_provider_usd"] == pytest.approx(0.5)
    assert s["last_7d"]["cost_estimate_usd"] == pytest.approx(0.2)
    by = {m["model"]: m for m in s["models_7d"]}
    assert by["relay/a"]["cost_basis"] == "provider"   # a $0 billed call is still "billed"
    assert by["free/b"]["cost_basis"] == "none"
    assert by["old/c"]["cost_basis"] == "estimate"


def test_summary_marker_hides_orientation_blocks():
    from codelet.web.server import _summary_display_text

    content = ("<conversation_summary>\n## Goal\n- g\n</conversation_summary>\n\n"
               "<latest_user_request>\ncontinue\n</latest_user_request>\n\n<compaction_note>\nx\n</compaction_note>")
    assert _summary_display_text(content) == "## Goal\n- g"
