"""Tests for mid-turn incremental checkpointing & interrupted-turn crash recovery."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.persistence import session as session_mod
from codelet.persistence.session import (
    SessionStore,
    clear_session_in_progress,
    load_session,
    restore_into,
)
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.web.server import create_app


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


class _StepTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "step_probe"

    @property
    def description(self) -> str:
        return "probe one step"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"n": {"type": "integer"}}}

    def execute(self, params: dict[str, Any]) -> ToolResult:
        return ToolResult(output=f"step {params.get('n')} ok")


class _ScriptClient(LLMClient):
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)

    def chat(self, **kwargs: Any) -> LLMResponse:
        nxt = self.responses.pop(0) if self.responses else LLMResponse(
            text_blocks=["done"],
            raw_content=[{"type": "text", "text": "done"}],
            stop_reason="end_turn",
        )
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _tool_resp(step_idx: int) -> LLMResponse:
    cid = f"call-{step_idx}"
    return LLMResponse(
        tool_calls=[ToolCall(id=cid, name="step_probe", input={"n": step_idx})],
        raw_content=[{"type": "tool_use", "id": cid, "name": "step_probe", "input": {"n": step_idx}}],
        stop_reason="tool_use",
    )


def test_session_store_in_progress_lifecycle_and_clear(tmp_path):
    reg = ToolRegistry()
    reg.register(_StepTool())
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg, client=_ScriptClient([]))
    agent.context.add_user_message("long task")
    store = SessionStore(session_id="sess-crash-1", base_dir=tmp_path)

    # 1. Mid-turn checkpoint embeds `in_progress`
    store.record(agent, in_progress={"step": 3, "prompt": "long task", "edited_files": ["a.py"]})
    snap1 = load_session("sess-crash-1", base_dir=tmp_path)
    assert snap1["in_progress"]["step"] == 3
    assert snap1["in_progress"]["edited_files"] == ["a.py"]

    # 2. clear_session_in_progress removes only the marker atomically
    assert clear_session_in_progress("sess-crash-1", base_dir=tmp_path) is True
    assert clear_session_in_progress("sess-crash-1", base_dir=tmp_path) is False
    snap2 = load_session("sess-crash-1", base_dir=tmp_path)
    assert "in_progress" not in snap2
    assert len(snap2["messages"]) == 1

    # 3. Normal end-of-turn record() clears any prior `in_progress` marker
    store.record(agent, in_progress={"step": 6, "prompt": "long task"})
    store.record(agent)
    snap3 = load_session("sess-crash-1", base_dir=tmp_path)
    assert "in_progress" not in snap3


@pytest.mark.asyncio
async def test_agent_loop_invokes_mid_turn_checkpoint_and_recovers_after_abrupt_crash(tmp_path):
    reg = ToolRegistry()
    reg.register(_StepTool())
    store = SessionStore(session_id="sess-mid-crash", base_dir=tmp_path)

    # 3 tool rounds succeed, then round 4 simulates a fatal process crash before end-of-turn save
    client = _ScriptClient([
        _tool_resp(1),
        _tool_resp(2),
        _tool_resp(3),
        SystemExit("simulated abrupt kill"),
    ])
    agent = AgentLoop(
        config=Config(permission_mode=PermissionMode.AUTO, max_turns=10),
        registry=reg,
        client=client,
        workspace=tmp_path,
    )

    seen_steps: list[int] = []

    async def _ckpt(step_num: int) -> None:
        seen_steps.append(step_num)
        if step_num % 3 == 0:
            store.record(agent, in_progress={"step": step_num, "prompt": "multi-step job"})

    agent._on_step_checkpoint = _ckpt
    with pytest.raises(SystemExit):
        await agent.run_async("multi-step job")

    assert seen_steps == [1, 2, 3]
    # Reload into a brand-new AgentLoop (simulating restart after crash)
    snap = load_session("sess-mid-crash", base_dir=tmp_path)
    assert snap["in_progress"]["step"] == 3
    fresh = AgentLoop(
        config=Config(permission_mode=PermissionMode.AUTO),
        registry=reg,
        client=_ScriptClient([]),
        workspace=tmp_path,
    )
    restore_into(fresh, snap)
    # All 3 tool_use / tool_result pairs were preserved cleanly on disk!
    tool_results = [
        b for m in fresh.context.messages
        if m.get("role") == "user" and isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    assert len(tool_results) == 3

    # Subagents must NOT invoke `_on_step_checkpoint`
    sub_steps: list[int] = []
    sub = AgentLoop(
        config=Config(permission_mode=PermissionMode.AUTO, max_turns=5),
        registry=reg,
        client=_ScriptClient([_tool_resp(1)]),
        workspace=tmp_path,
        _is_subagent=True,
        _depth=1,
    )
    sub._on_step_checkpoint = lambda n: sub_steps.append(n)
    await sub.run_async("sub work")
    assert sub_steps == []


def test_ws_resume_surfaces_interrupted_turn_and_dismiss_clears_it(tmp_path, monkeypatch):
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(session_mod, "SESSION_DIR", sess_dir)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.chdir(tmp_path)

    # Seed a crashed session snapshot on disk with `in_progress`
    sid = "sess-ws-crash"
    reg = ToolRegistry()
    reg.register(_StepTool())
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg, client=_ScriptClient([]), workspace=tmp_path)
    agent.context.add_user_message("refactor auth")
    store = SessionStore(session_id=sid, base_dir=sess_dir, project_dir=tmp_path / ".codelet")
    store.record(agent, in_progress={"step": 9, "prompt": "refactor auth", "edited_files": ["auth.py"]})

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    def _recv_until(ws, target_type: str, limit: int = 30) -> dict[str, Any]:
        for _ in range(limit):
            frame = ws.receive_json()
            if frame.get("type") == target_type:
                return frame
        raise AssertionError(f"did not receive {target_type}")

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "resume", "id": sid})
        resumed = _recv_until(ws, "resumed")
        _recv_until(ws, "resume_finished")
        assert resumed["id"] == sid
        assert resumed["interrupted_turn"]["step"] == 9
        assert resumed["interrupted_turn"]["edited_files"] == ["auth.py"]

        # Dismiss clears `in_progress` on disk persistently
        ws.send_json({"type": "dismiss_interrupted", "session_id": sid})
        ws.send_json({"type": "resume", "id": sid})
        resumed2 = _recv_until(ws, "resumed")
        _recv_until(ws, "resume_finished")
        assert resumed2["interrupted_turn"] is None

    # Verify disk file no longer has `in_progress`
    raw = json.loads((sess_dir / f"{sid}.json").read_text(encoding="utf-8"))
    assert "in_progress" not in raw

    # Frontend UI contract check
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    assert "function renderInterruptedTurnBanner(" in app_js
    assert "function clearInterruptedTurnBanner(" in app_js
    assert '"dismiss_interrupted"' in app_js
    assert ".note.interrupted-banner" in css
