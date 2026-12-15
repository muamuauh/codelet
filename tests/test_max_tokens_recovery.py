"""Regression tests for reasoning-model max_tokens headroom, 400 cap fallback,
ghost reasoning-only history cleanup, and AgentLoop max_tokens auto-recovery."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse
from codelet.llm.openai_compat import OpenAICompatClient
from tests.test_events import RecordingSink


def _bare_openai_client() -> OpenAICompatClient:
    c = OpenAICompatClient.__new__(OpenAICompatClient)
    c._prompt_cache_key_unsupported = False
    c._cache_control_unsupported = False
    c._unsupported_efforts = set()
    c._stream_options_unsupported = False
    c._max_tokens_cap = {}
    return c


def test_effective_max_tokens_expands_for_reasoning_models_and_preserves_small_caps():
    c = _bare_openai_client()
    # Even if a legacy settings.json passed 8192, reasoning models get generous headroom.
    assert c._effective_max_tokens("google/gemini-4-neon", 8192, "auto") == 24576
    assert c._effective_max_tokens("google/gemini-4-neon", 8192, "medium") == 24576
    assert c._effective_max_tokens("google/gemini-4-neon", 8192, "high") == 32768
    assert c._effective_max_tokens("deepseek/deepseek-v4.1-flash", 8192, "low") == 16384
    # Explicit off/none and small auxiliary caps (title/router/decision) are untouched.
    assert c._effective_max_tokens("google/gemini-4-neon", 8192, "off") == 8192
    assert c._effective_max_tokens("google/gemini-4-neon", 64, "auto") == 64
    assert c._effective_max_tokens("google/gemini-4-neon", 180, "medium") == 180
    # Cached model cap is respected.
    c._max_tokens_cap["legacy/model"] = 8192
    assert c._effective_max_tokens("legacy/model", 8192, "high") == 8192


def test_openai_client_clamps_expanded_max_tokens_on_400_and_remembers():
    c = _bare_openai_client()
    seen_max_tokens: list[int] = []

    class _FakeCompletions:
        def create(self, **kw: Any) -> Any:
            seen_max_tokens.append(kw["max_tokens"])
            if kw["max_tokens"] > 8192:
                err = RuntimeError("Error code: 400 - max_tokens exceeds maximum limit of 8192")
                err.status_code = 400
                raise err
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="ok", tool_calls=None, reasoning_content=None),
                )],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2),
            )

    c._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    res = c.chat(
        messages=[{"role": "user", "content": "hi"}],
        system="sys",
        tools=[],
        model="google/gemini-4-neon",
        max_tokens=8192,
        reasoning_effort="high",
    )
    assert res.text_blocks == ["ok"]
    assert seen_max_tokens == [32768, 8192]
    assert c._max_tokens_cap["google/gemini-4-neon"] == 8192


def test_to_openai_messages_skips_historical_ghost_reasoning_only_assistant():
    msgs = [
        {"role": "user", "content": "fix UI"},
        {"role": "assistant", "content": [{"type": "reasoning", "reasoning": "cut off thinking..."}]},
        {"role": "user", "content": "why did it stop?"},
    ]
    out = OpenAICompatClient._to_openai_messages(msgs)
    assert out == [
        {"role": "user", "content": "fix UI"},
        {"role": "user", "content": "why did it stop?"},
    ]


def test_agent_loop_recovers_automatically_from_reasoning_only_max_tokens_cutoff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls: list[dict[str, Any]] = []

    class _CutoffThenRecoverClient(LLMClient):
        def chat(self, **kwargs: Any) -> LLMResponse:
            calls.append(kwargs)
            if len(calls) == 1:
                return LLMResponse(
                    text_blocks=[],
                    reasoning_blocks=["very long reasoning that hit 8192..."],
                    raw_content=[{"type": "reasoning", "reasoning": "very long reasoning that hit 8192..."}],
                    stop_reason="max_tokens",
                    usage={"input_tokens": 500, "output_tokens": 8192},
                )
            return LLMResponse(
                text_blocks=["Fixed the CSS grid alignment."],
                raw_content=[{"type": "text", "text": "Fixed the CSS grid alignment."}],
                stop_reason="end_turn",
                usage={"input_tokens": 520, "output_tokens": 30},
            )

    sink = RecordingSink()
    cfg = Config(permission_mode=PermissionMode.AUTO, reasoning_effort="medium", plugins={})
    agent = AgentLoop(config=cfg, client=_CutoffThenRecoverClient(), sink=sink)

    out = agent.run("继续修复这个 UI 的显示")
    assert out == "Fixed the CSS grid alignment."
    assert len(calls) == 2
    # Recovery lowered reasoning effort to "low" and injected the directive without saving ghost reasoning.
    assert calls[1].get("reasoning_effort") == "low"
    assert "<max_tokens_recovery>" in str(calls[1]["messages"][-1]["content"])
    assert not any(
        m.get("role") == "assistant"
        and isinstance(m.get("content"), list)
        and all(b.get("type") == "reasoning" for b in m["content"])
        for m in agent.context.messages
    )
    assert any(e[0] == "notice" and "触及输出上限" in e[1] for e in sink.events)


def test_agent_loop_warns_when_partial_text_truncated_by_max_tokens(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class _PartialTruncClient(LLMClient):
        def chat(self, **kwargs: Any) -> LLMResponse:
            return LLMResponse(
                text_blocks=["Halfway through explaining..."],
                raw_content=[{"type": "text", "text": "Halfway through explaining..."}],
                stop_reason="max_tokens",
                usage={"input_tokens": 200, "output_tokens": 16384},
            )

    sink = RecordingSink()
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO, plugins={}), client=_PartialTruncClient(), sink=sink)
    out = agent.run("explain everything")
    assert out == "Halfway through explaining..."
    assert any(e[0] == "notice" and "截断" in e[1] for e in sink.events)
