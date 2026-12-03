"""Tests for turn_context propagation, transient TurnPolicy notes (anti-inertia),
and read-only diagnostic bash allowlist."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMResponse
from codelet.plugins.base import TurnPolicy
from codelet.plugins.runtime import CAPABILITIES, current_turn_context
from codelet.tools.bash_tool import is_read_only_command


class _CapturingClient:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, *, messages, system="", tools=None, model="", max_tokens=1024, **kwargs) -> LLMResponse:
        self.calls.append(messages)
        return LLMResponse(
            text_blocks=["ok"],
            tool_calls=[],
            raw_content=[{"type": "text", "text": "ok"}],
            stop_reason="end_turn",
            usage={"input_tokens": 10, "output_tokens": 5},
        )


def test_turn_context_and_transient_turn_note_reset(tmp_path: Path):
    assert "turn_context" in CAPABILITIES
    client = _CapturingClient()
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={})
    loop = AgentLoop(cfg, client=client, workspace=tmp_path)

    seen_contexts: list[dict[str, Any]] = []

    def policy(text: str) -> TurnPolicy | None:
        seen_contexts.append(current_turn_context())
        if "[auto-triage]" in text:
            return TurnPolicy(label="triage", read_only=True, note="STRICT_TRIAGE_ONLY")
        return None

    loop._turn_policies = [policy]

    # Turn 1: plugin auto-triage (read-only)
    asyncio.run(loop.run_async("[auto-triage] check error", turn_source="plugin:quant-ops"))
    assert seen_contexts[-1] == {"source": "plugin:quant-ops", "permission_mode": "auto"}
    # Transient <turn_note> was sent to the LLM...
    sent_turn1 = str(client.calls[-1][-1]["content"])
    assert "<turn_note>STRICT_TRIAGE_ONLY</turn_note>" in sent_turn1
    # ...but NOT persisted into conversation history!
    stored_turn1 = str(loop.context.messages[0]["content"])
    assert "<turn_note>" not in stored_turn1

    # Turn 2: regular user message in the same session -> gets <turn_policy_reset>
    asyncio.run(loop.run_async("now run diagnostics", turn_source="user"))
    assert seen_contexts[-1] == {"source": "user", "permission_mode": "auto"}
    sent_turn2 = str(client.calls[-1][-1]["content"])
    assert "<turn_policy_reset>" in sent_turn2
    assert "permission mode (auto)" in sent_turn2
    assert "<turn_note>" not in sent_turn2

    # Turn 3: subsequent normal turn does not repeat <turn_policy_reset>
    asyncio.run(loop.run_async("next question", turn_source="user"))
    sent_turn3 = str(client.calls[-1][-1]["content"])
    assert "<turn_policy_reset>" not in sent_turn3


def test_bash_read_only_diagnostics_allowlist():
    assert is_read_only_command("tasklist") is True
    assert is_read_only_command("netstat -ano") is True
    assert is_read_only_command("get-process | select-object -first 5") is True
    assert is_read_only_command("whoami") is True
    # Unsafe operators remain strictly blocked
    assert is_read_only_command("tasklist > out.txt") is False
    assert is_read_only_command("whoami; rm -rf /tmp/x") is False
    assert is_read_only_command("echo $(hostname)") is False
