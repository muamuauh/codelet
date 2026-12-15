"""End-to-end tests for Claude Code-aligned `enter_plan_mode` / `exit_plan_mode` tools."""
from __future__ import annotations

from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.tools.base import ToolRegistry
from codelet.tools.file_read import FileReadTool
from codelet.tools.file_write import FileWriteTool


class _ScriptedClient(LLMClient):
    def __init__(self, script: list[LLMResponse]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if self.script:
            return self.script.pop(0)
        return LLMResponse(
            text_blocks=["done"],
            raw_content=[{"type": "text", "text": "done"}],
            stop_reason="end_turn",
        )


def _tool_resp(cid: str, name: str, inp: dict[str, Any]) -> LLMResponse:
    call = ToolCall(id=cid, name=name, input=inp)
    return LLMResponse(
        tool_calls=[call],
        stop_reason="tool_use",
        raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}],
    )


def test_enter_plan_mode_blocks_writes_and_exit_plan_mode_unlocks_same_turn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mode_events: list[tuple[str, str]] = []
    seen_payloads: list[dict[str, Any]] = []

    script = [
        _tool_resp("t1", "enter_plan_mode", {"reason": "Need to design chart scale fix first"}),
        _tool_resp("t2", "write_file", {"path": "blocked_in_plan.py", "content": "nope"}),
        _tool_resp(
            "t3",
            "exit_plan_mode",
            {
                "title": "Fix chart scale",
                "summary": "Pad assets domain by 15% and align gridlines.",
                "plan": "## Steps\n1. Update trends.py\n2. Update sidebar.css",
            },
        ),
        _tool_resp("t4", "write_file", {"path": "implemented.py", "content": "ok = True\n"}),
    ]
    client = _ScriptedClient(script)
    reg = ToolRegistry()
    reg.register(FileReadTool())
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={})

    def _approve(payload: dict[str, Any]) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {"decision": "approve", "target_mode": "auto", "feedback": "also add a unit test"}

    agent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        plan_approval_callback=_approve,
        on_mode_change=lambda m, src: mode_events.append((m, src)),
    )

    agent.run("重构图表刻度并顺便优化样式")

    # Write during PLAN mode was blocked; write right after exit_plan_mode succeeded in the SAME turn.
    assert not (tmp_path / "blocked_in_plan.py").exists()
    assert (tmp_path / "implemented.py").read_text(encoding="utf-8") == "ok = True\n"
    assert agent.config.permission_mode == PermissionMode.AUTO
    assert agent.plan_state is not None and agent.plan_state["status"] == "approved"
    assert mode_events == [("plan", "enter_plan_mode"), ("auto", "exit_plan_mode")]
    assert len(seen_payloads) == 1 and seen_payloads[0]["target_mode"] == "auto"

    # Approval tool_result instructs immediate execution and includes user's feedback.
    exit_res = client.calls[3]["messages"][-1]["content"][0]["content"]
    assert "[Plan approved" in exit_res
    assert "Begin implementing the approved plan immediately" in exit_res
    assert "also add a unit test" in exit_res
    # Prompt KV cache preservation: static system prompt did not mutate mid-turn.
    assert client.calls[0]["system"] == client.calls[3]["system"]


def test_exit_plan_mode_revise_stays_in_plan_then_approves_on_resubmit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    decisions = iter([
        {"decision": "revise", "feedback": "Keep cash baseline fixed at 0..1"},
        {"decision": "approve", "target_mode": "auto", "feedback": ""},
    ])

    script = [
        _tool_resp("t1", "exit_plan_mode", {"title": "Plan v1", "plan": "Step 1: pad all metrics"}),
        _tool_resp("t2", "write_file", {"path": "too_early.py", "content": "nope"}),
        _tool_resp("t3", "exit_plan_mode", {"title": "Plan v2", "plan": "Step 1: pad assets only"}),
        _tool_resp("t4", "write_file", {"path": "final.py", "content": "done"}),
    ]
    client = _ScriptedClient(script)
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.PLAN, plugins={})
    agent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        plan_approval_callback=lambda _p: next(decisions),
    )

    agent.run("给我一个改造方案")

    assert not (tmp_path / "too_early.py").exists()
    assert (tmp_path / "final.py").exists()
    assert agent.config.permission_mode == PermissionMode.AUTO
    assert agent.plan_state is not None and agent.plan_state["version"] == 2
    rev_res = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "Plan revision requested" in rev_res
    assert "Keep cash baseline fixed at 0..1" in rev_res


def test_exit_plan_mode_unlocks_router_plan_turn_in_same_turn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    script = [
        _tool_resp("t1", "exit_plan_mode", {"title": "Refactor plan", "plan": "1. Edit a.py"}),
        _tool_resp("t2", "write_file", {"path": "a.py", "content": "fixed"}),
    ]
    client = _ScriptedClient(script)
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={"enabled": ["router"]})
    agent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        plan_approval_callback=lambda _p: {"decision": "approve", "target_mode": "auto", "feedback": ""},
    )

    # Routed by router as `plan (read_only=True)`, yet approving `exit_plan_mode` unlocks writes in-turn!
    agent.run("先别改代码，给我一个重构方案")
    assert (tmp_path / "a.py").exists()
    assert agent._turn is not None and not agent._turn.read_only


def test_web_exit_plan_mode_websocket_roundtrip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from codelet.web.server import create_app

    class _WebPlanClient(LLMClient):
        def __init__(self) -> None:
            self.step = 0

        def chat(self, *, messages, on_text=None, **kw):
            self.step += 1
            if self.step == 1:
                return _tool_resp("ep1", "enter_plan_mode", {"reason": "Align design"})
            if self.step == 2:
                return _tool_resp(
                    "ep2",
                    "exit_plan_mode",
                    {
                        "title": "Add helper",
                        "summary": "Create helper.py",
                        "plan": "## Plan\n1. Write `helper.py`.",
                    },
                )
            if self.step == 3:
                return _tool_resp("ep3", "write_file", {"path": "helper.py", "content": "x = 1\n"})
            done = "Implemented helper.py."
            if on_text:
                on_text(done)
            return LLMResponse(text_blocks=[done], raw_content=[{"type": "text", "text": done}], stop_reason="end_turn")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _WebPlanClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)
    seen_frames: list[dict[str, Any]] = []
    with client.websocket_connect("/ws") as ws:
        # Drain initial hello frames until profile arrives
        for _ in range(20):
            ev = ws.receive_json()
            if ev.get("type") == "profile":
                break
        ws.send_json({"type": "set_mode", "mode": "auto"})
        ws.send_json({"type": "prompt", "text": "帮我加个 helper.py"})
        for _ in range(120):
            ev = ws.receive_json()
            seen_frames.append(ev)
            if ev.get("type") == "plan_approval_request":
                ws.send_json({
                    "type": "plan_approval_response",
                    "id": ev["id"],
                    "decision": "approve",
                    "target_mode": "auto",
                    "feedback": "",
                })
            elif ev.get("type") == "turn_done":
                break

    types = [f.get("type") for f in seen_frames]
    assert "plan_approval_request" in types
    assert "plan_approval_resolved" in types
    mode_changes = [f.get("mode") for f in seen_frames if f.get("type") == "mode_changed"]
    assert "plan" in mode_changes and mode_changes[-1] == "auto"
    assert (tmp_path / "helper.py").read_text(encoding="utf-8") == "x = 1\n"

