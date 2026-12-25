"""Tests for P0 Deferred Tools + `tool_search` on-demand activation and P1 schema slimming."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall


class _CaptureToolsClient(LLMClient):
    def __init__(self, steps: list[LLMResponse]) -> None:
        self._steps = list(steps)
        self.seen_tool_names: list[list[str]] = []

    def chat(self, *, messages, system, tools, model, max_tokens=8192, on_text=None, **kw: Any) -> LLMResponse:
        self.seen_tool_names.append([str(t.get("name") or "") for t in (tools or [])])
        return self._steps.pop(0) if self._steps else LLMResponse(text_blocks=["done"], stop_reason="end_turn")


def test_deferred_tools_omitted_by_default_and_listed_in_system_prompt(tmp_path: Path) -> None:
    cfg = Config(plugins={"enabled": ["evolve", "rag", "sandbox", "cockpit"]})
    loop = AgentLoop(cfg, workspace=tmp_path)

    # All tools are still registered in the registry (backwards compatible)
    reg_names = set(loop.registry.names())
    for name in ("schedule_task", "install_skill", "plugin_info", "create_tool", "evolve_audit", "skill_manage", "create_plugin_pack"):
        assert name in reg_names

    # But unactivated deferred tools are omitted from the LLM API payload
    req_kw, _ = loop._prepare_chat_request()
    api_names = {s["name"] for s in req_kw["tools"]}
    assert "tool_search" in api_names
    assert "experience" in api_names
    for name in ("schedule_task", "install_skill", "plugin_info", "create_tool", "evolve_audit", "skill_manage", "create_plugin_pack", "sandbox", "search_docs", "cockpit_status"):
        assert name not in api_names

    # System prompt lists deferred tool names compactly so the model knows they exist
    assert "Deferred" in loop.context.system_prompt
    assert "evolve_audit" in loop.context.system_prompt
    assert "schedule_task" in loop.context.system_prompt

    # tools_state exposes deferred + activated flags for the UI
    st = {item["name"]: item for item in loop.tools_state()}
    assert st["schedule_task"]["deferred"] is True
    assert st["schedule_task"]["activated"] is False
    assert st["read_file"]["deferred"] is False
    assert st["read_file"]["activated"] is True


def test_tool_search_activates_deferred_tools_on_next_turn(tmp_path: Path) -> None:
    c1 = ToolCall(id="ts1", name="tool_search", input={"names": ["plugin_info", "schedule_task"]})
    client = _CaptureToolsClient([
        LLMResponse(
            text_blocks=[],
            tool_calls=[c1],
            stop_reason="tool_use",
            raw_content=[{"type": "tool_use", "id": c1.id, "name": c1.name, "input": c1.input}],
        ),
        LLMResponse(
            text_blocks=["Loaded schemas."],
            raw_content=[{"type": "text", "text": "Loaded schemas."}],
            stop_reason="end_turn",
        ),
    ])
    loop = AgentLoop(Config(permission_mode=PermissionMode.AUTO), client=client, workspace=tmp_path)
    out = loop.run("check plugins")
    assert "Loaded" in out
    assert len(client.seen_tool_names) == 2
    assert "plugin_info" not in client.seen_tool_names[0]
    assert "schedule_task" not in client.seen_tool_names[0]
    assert "plugin_info" in client.seen_tool_names[1]
    assert "schedule_task" in client.seen_tool_names[1]


def test_direct_call_and_evolve_command_auto_activate_deferred_tools(tmp_path: Path) -> None:
    c1 = ToolCall(id="pi1", name="plugin_info", input={})
    client = _CaptureToolsClient([
        LLMResponse(
            text_blocks=[],
            tool_calls=[c1],
            stop_reason="tool_use",
            raw_content=[{"type": "tool_use", "id": c1.id, "name": c1.name, "input": c1.input}],
        ),
        LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn"),
    ])
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={"enabled": ["evolve"]})
    loop = AgentLoop(cfg, client=client, workspace=tmp_path)
    # Direct invocation of deferred tool works and activates it
    loop.run("inspect plugins")
    assert "plugin_info" in loop._activated_deferred_tools

    # Running `/evolve` auto-activates the 4 evolve meta-tools
    assert "create_tool" not in loop._activated_deferred_tools
    cmd_fn = loop._plugin_commands["evolve"]
    cmd_fn("")
    for name in ("create_tool", "create_plugin_pack", "skill_manage", "evolve_audit"):
        assert name in loop._activated_deferred_tools


def test_default_active_core_schema_budget_stays_lean(tmp_path: Path) -> None:
    loop = AgentLoop(Config(), workspace=tmp_path)
    req_kw, _ = loop._prepare_chat_request()
    total_chars = sum(len(json.dumps(s, ensure_ascii=False)) for s in req_kw["tools"])
    # After P0+P1, active core schemas (incl. tool_search) stay well under 10,000 chars (~2.8k tokens)
    assert total_chars < 10_000, f"Active core tools schema too bloated: {total_chars} chars"
