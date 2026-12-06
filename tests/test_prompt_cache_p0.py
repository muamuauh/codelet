"""P0 prompt cache stability, OpenAI cache hints, and implicit cache-hot tests."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.context import ConversationContext
from codelet.llm.base import LLMClient, LLMResponse
from codelet.llm.openai_compat import OpenAICompatClient
from codelet.system_prompt import build_system_prompt
from codelet.tools.base import ToolRegistry


class _CaptureClient(LLMClient):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        model: str,
        max_tokens: int = 8192,
        on_text=None,
        prompt_cache_key: str | None = None,
    ) -> LLMResponse:
        self.calls.append({
            "messages": messages,
            "system": system,
            "tools": [t["name"] for t in tools],
            "prompt_cache_key": prompt_cache_key,
        })
        return LLMResponse(
            text_blocks=["ok"],
            raw_content=[{"type": "text", "text": "ok"}],
            stop_reason="end_turn",
            usage={"input_tokens": 100, "output_tokens": 10},
        )


def test_mid_session_mode_switch_preserves_system_prompt_prefix():
    cfg = Config(permission_mode=PermissionMode.PLAN, model="test-model")
    client = _CaptureClient()
    loop = AgentLoop(cfg, client=client)
    loop.set_cache_key("sess-cache-1")

    loop.run("inspect codebase")
    sys_before = client.calls[0]["system"]
    assert "PLAN" in sys_before
    assert client.calls[0]["prompt_cache_key"] == "sess-cache-1"
    # Tool schemas are deterministically sorted by name.
    assert client.calls[0]["tools"] == sorted(client.calls[0]["tools"])

    # Switch PLAN -> AUTO mid-session: static system prompt must NOT change.
    loop.set_permission_mode(PermissionMode.AUTO)
    loop.run("proceed with edits")
    assert client.calls[1]["system"] == sys_before
    # Mode directive is delivered via trailing user message `<mode_change>`.
    last_user = client.calls[1]["messages"][-1]
    assert "<mode_change>" in str(last_user["content"])
    assert "AUTO" in str(last_user["content"])


def test_empty_session_mode_switch_updates_system_prompt():
    cfg = Config(permission_mode=PermissionMode.PLAN, model="test-model")
    client = _CaptureClient()
    loop = AgentLoop(cfg, client=client)
    loop.set_permission_mode(PermissionMode.AUTO)
    assert "AUTO" in loop.context.system_prompt


def test_build_system_prompt_sorts_tools_deterministically():
    reg = ToolRegistry.default()
    p1 = build_system_prompt(reg, permission_mode="ask")
    names = sorted(t.name for t in reg.all_tools())
    positions = [p1.index(f"- **{n}**:") for n in names]
    assert positions == sorted(positions)


def test_implicit_cache_updates_last_llm_call_ts():
    ctx = ConversationContext(Config(compact_cache_ttl_seconds=270))
    ctx.set_system_prompt("sys")
    ctx.add_user_message("hello")
    assert ctx._last_llm_call_ts == 0.0
    # Provider reports no explicit cached_tokens, only input_tokens.
    ctx.note_usage({"input_tokens": 200, "output_tokens": 20})
    assert ctx._last_llm_call_ts > 0.0


def test_openai_compat_prompt_cache_key_and_claude_cache_control_fallback():
    calls: list[dict[str, Any]] = []

    class _FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if "prompt_cache_key" in kwargs:
                raise RuntimeError("400 unknown parameter: prompt_cache_key")
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content="hi", tool_calls=None),
                    finish_reason="stop",
                )],
                usage=SimpleNamespace(prompt_tokens=50, completion_tokens=5),
            )

    client = OpenAICompatClient(api_key="test-key")
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

    res = client.chat(
        messages=[{"role": "user", "content": "hello"}],
        system="you are helpful",
        tools=[],
        model="anthropic/claude-sonnet-4-5",
        prompt_cache_key="sess-42",
    )
    assert res.text_blocks == ["hi"]
    # First attempt sent both prompt_cache_key and cache_control; fallback strips
    # ONLY prompt_cache_key first so Claude's cache_control stays alive!
    assert calls[0]["prompt_cache_key"] == "sess-42"
    assert isinstance(calls[0]["messages"][0]["content"], list)
    assert calls[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "prompt_cache_key" not in calls[1]
    assert isinstance(calls[1]["messages"][0]["content"], list)
    assert calls[1]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert client._prompt_cache_key_unsupported is True
    assert client._cache_control_unsupported is False

    # Second call skips unsupported hints immediately (only 1 API call).
    calls.clear()
    client.chat(
        messages=[{"role": "user", "content": "again"}],
        system="you are helpful",
        tools=[],
        model="anthropic/claude-sonnet-4-5",
        prompt_cache_key="sess-42",
    )
    assert len(calls) == 1
    assert "prompt_cache_key" not in calls[0]
