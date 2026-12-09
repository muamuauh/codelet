"""Phase 3 tests: AgentLoop + BashTool sandbox wiring and escalation flow."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode, SandboxConfig
from codelet.llm.base import LLMClient, LLMResponse, ToolCall


class _OneShotToolClient(LLMClient):
    provider_name = "stub"

    def __init__(self, call: ToolCall) -> None:
        self._call = call
        self._n = 0

    def chat(self, messages, tools, system, **kwargs) -> LLMResponse:  # type: ignore[override]
        self._n += 1
        if self._n == 1:
            return LLMResponse(
                text_blocks=[],
                tool_calls=[self._call],
                raw_content=[{"type": "tool_use", "id": self._call.id, "name": self._call.name, "input": self._call.input}],
                stop_reason="tool_use",
            )
        return LLMResponse(text_blocks=["done"], tool_calls=[], raw_content=[{"type": "text", "text": "done"}], stop_reason="end_turn")


@pytest.mark.skipif(os.name != "nt", reason="Windows native sandbox escalation test requires Windows")
def test_reactive_escalation_retries_on_host_when_approved(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    target = outside / "escalated.txt"

    cmd = f'"{sys.executable}" -c "import pathlib; pathlib.Path({str(target)!r}).write_text(\'ok-host\')"'
    prompts: list[tuple[str, str]] = []

    def _approve(tool_name: str, preview: str) -> bool:
        prompts.append((tool_name, preview))
        return True

    cfg = Config(
        model="dummy",
        permission_mode=PermissionMode.AUTO,
        sandbox=SandboxConfig(mode="workspace-write", backend="native", network="allowlist"),
    )
    agent = AgentLoop(
        config=cfg,
        client=_OneShotToolClient(ToolCall(id="c1", name="bash", input={"command": cmd})),
        workspace=ws,
        confirm_callback=_approve,
    )
    assert "Sandbox: windows_native" in agent.context.system_prompt

    agent.run("write outside")
    # Even in AUTO mode, the sandbox blocked the outside write and prompted for escalation.
    assert any(name == "bash_sandbox_retry" for name, _ in prompts)
    assert len(agent.recent_sandbox_blocks) == 1
    assert target.read_text(encoding="utf-8") == "ok-host"


@pytest.mark.skipif(os.name != "nt", reason="Windows native sandbox escalation test requires Windows")
def test_reactive_escalation_keeps_block_when_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    target = outside / "denied.txt"

    cmd = f'"{sys.executable}" -c "import pathlib; pathlib.Path({str(target)!r}).write_text(\'nope\')"'
    prompts: list[tuple[str, str]] = []

    def _reject(tool_name: str, preview: str) -> bool:
        prompts.append((tool_name, preview))
        return False

    cfg = Config(
        model="dummy",
        permission_mode=PermissionMode.AUTO,
        sandbox=SandboxConfig(mode="workspace-write", backend="native", network="allowlist"),
    )
    agent = AgentLoop(
        config=cfg,
        client=_OneShotToolClient(ToolCall(id="c2", name="bash", input={"command": cmd})),
        workspace=ws,
        confirm_callback=_reject,
    )
    agent.run("write outside rejected")
    assert any(name == "bash_sandbox_retry" for name, _ in prompts)
    assert not target.exists()


def test_proactive_bypass_always_requires_confirmation_even_in_auto(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    prompts: list[tuple[str, str]] = []

    def _reject(tool_name: str, preview: str) -> bool:
        prompts.append((tool_name, preview))
        return False

    cfg = Config(
        model="dummy",
        permission_mode=PermissionMode.AUTO,
        sandbox=SandboxConfig(mode="workspace-write", backend="auto"),
    )
    call = ToolCall(
        id="c3",
        name="bash",
        input={"command": "echo hi", "bypass_sandbox": True, "bypass_reason": "need host"},
    )
    agent = AgentLoop(
        config=cfg,
        client=_OneShotToolClient(call),
        workspace=ws,
        confirm_callback=_reject,
    )
    agent.run("run with bypass")
    assert len(prompts) == 1
    assert prompts[0][0] == "bash_sandbox_bypass"
    assert "need host" in prompts[0][1]
