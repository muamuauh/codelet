"""Tests for persistent Plan files/tab and per-task cost optimizations."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config, LLMProvider, PermissionMode
from codelet.context import ConversationContext
from codelet.llm.anthropic_client import AnthropicClient
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.persistence.plans import (
    export_plan_to_workspace,
    set_plan_status,
    update_plan_state,
)
from codelet.persistence.session import SessionStore, load_session, restore_into
from codelet.subagent.runner import SubAgentSession, SubAgentSpec
from codelet.tools.base import ToolRegistry
from codelet.web.server import create_app


class _RecordingClient(LLMClient):
    """Test LLM client that records every call's kwargs and replays scripted responses."""

    provider_name = "abstract"

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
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
        on_reasoning=None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        self.calls.append({
            "messages": messages,
            "system": system,
            "tools": tools,
            "model": model,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
        })
        resp = self._responses.pop(0) if self._responses else LLMResponse(text_blocks=["ok"])
        if on_text and resp.text_blocks:
            on_text("\n".join(resp.text_blocks))
        return resp


# ---------- 1. Persistent Plan files & session round-trip ----------


def test_plan_file_versioning_status_and_workspace_export(tmp_path: Path):
    plans_dir = tmp_path / "plans"
    ws = tmp_path / "workspace"
    ws.mkdir()

    st1 = update_plan_state(
        None,
        session_id="sess-01",
        content="# Migration Plan\n\n1. Step A\n2. Step B\n",
        status="draft",
        base_dir=plans_dir,
    )
    assert st1["version"] == 1
    assert st1["status"] == "draft"
    assert st1["title"] == "Migration Plan"
    assert Path(st1["path"]).read_text(encoding="utf-8") == st1["content"]
    assert st1["history"] == []

    # Same content does not bump version or add duplicate history
    st1_same = update_plan_state(
        st1,
        session_id="sess-01",
        content=st1["content"],
        status="approved",
        base_dir=plans_dir,
    )
    assert st1_same["version"] == 1
    assert st1_same["status"] == "approved"
    assert st1_same["history"] == []

    # Updated content bumps version and archives previous version
    st2 = update_plan_state(
        st1_same,
        session_id="sess-01",
        content="# Migration Plan v2\n\n1. Step A\n2. Step B\n3. Step C\n",
        status="draft",
        base_dir=plans_dir,
    )
    assert st2["version"] == 2
    assert len(st2["history"]) == 1
    assert st2["history"][0]["version"] == 1
    assert Path(st2["path"]).read_text(encoding="utf-8") == st2["content"]

    st2_approved = set_plan_status(st2, "approved")
    assert st2_approved is not None
    assert st2_approved["status"] == "approved"

    # Workspace export succeeds inside workspace and rejects path traversal
    exported = export_plan_to_workspace(st2["content"], ws, "PLAN.md")
    assert exported == (ws / "PLAN.md").resolve()
    assert exported.read_text(encoding="utf-8") == st2["content"]
    with pytest.raises(ValueError):
        export_plan_to_workspace(st2["content"], ws, "../escape.md")


def test_plan_persists_in_session_and_pinned_state(tmp_path: Path):
    client = _RecordingClient([LLMResponse(text_blocks=["done"])])
    agent = AgentLoop(config=Config(stream=False), client=client, workspace=tmp_path)
    agent.plan_state = update_plan_state(
        None,
        session_id="sess-pin",
        content="# Refactor Auth\n\n- Replace token store\n",
        status="approved",
        base_dir=tmp_path / "plans",
    )
    pinned = agent._pinned_state()
    assert "Active plan [approved, v1]: Refactor Auth" in pinned
    assert agent.plan_state["path"] in pinned

    store = SessionStore(session_id="sess-pin", base_dir=tmp_path / "sessions")
    store.record(agent)

    agent2 = AgentLoop(config=Config(stream=False), client=client, workspace=tmp_path)
    snap = load_session("sess-pin", base_dir=tmp_path / "sessions")
    restore_into(agent2, snap)
    assert agent2.plan_state is not None
    assert agent2.plan_state["title"] == "Refactor Auth"
    assert agent2.plan_state["status"] == "approved"
    assert agent2.plan_state["version"] == 1


# ---------- 2. Cache-aware L1 compaction & lean L2 summary ----------


def test_cache_aware_l1_defers_while_hot_and_clears_when_cold():
    cfg = Config(
        context_window=1_000_000,
        compact_clear_max_tokens=2_000,
        compact_clear_min_chars=200,
        compact_clear_keep_tokens=0,
        compact_keep_recent=2,
        compact_cache_ttl_seconds=270,
        compact_hot_clear_ratio=0.60,
    )
    ctx = ConversationContext(config=cfg)
    ctx.add_user_message("start")
    big = "x" * 12_000  # ~3,000 heuristic tokens (> 2,000 clear_at, << 600,000 hot ceiling)
    for i in range(4):
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": big}])
    ctx.add_user_message("next")
    ctx.add_assistant_message([{"type": "text", "text": "thinking"}])

    # Simulate a hot prompt cache recorded via provider usage (cache_read_tokens > 0)
    ctx.note_usage({"input_tokens": 120_000, "cache_read_tokens": 100_000})
    client = _RecordingClient([])
    did_hot = asyncio.run(ctx.compact_if_needed(client))
    assert did_hot is False
    assert ctx.cleared_results == 0

    # Once cache goes cold (>= 270s), L1 clears for free
    ctx._last_llm_call_ts = time.time() - 300.0
    did_cold = asyncio.run(ctx.compact_if_needed(client))
    assert did_cold is True
    assert ctx.cleared_results > 0


def test_l2_summarize_follows_main_model_not_aux_model_and_disables_thinking():
    cfg = Config(
        model="expensive-opus",
        compact_model="",
        aux_model="cheap-haiku",
        compact_summary_target_tokens=1000,
        context_window=2000,
        compact_threshold_ratio=0.5,
        compact_keep_recent=2,
    )
    ctx = ConversationContext(config=cfg)
    for i in range(6):
        ctx.add_user_message(f"user msg {i} " + ("word " * 120))
        ctx.add_assistant_message([{"type": "text", "text": f"reply {i} " + ("word " * 120)}])

    client = _RecordingClient([LLMResponse(text_blocks=["## Goal\n- Test summary"])])
    did = asyncio.run(ctx.compact_if_needed(client))
    assert did is True
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "expensive-opus"
    assert client.calls[0]["reasoning_effort"] == "off"
    assert 8192 <= client.calls[0]["max_tokens"] <= 16384


# ---------- 3. Anthropic cache_control breakpoints & fallback ----------


def test_anthropic_cache_control_breakpoints_and_fallback():
    long_sys = "S" * 1500
    orig_tools = [{"name": "read_file", "description": "Read", "input_schema": {"type": "object"}}]
    orig_msgs = [{"role": "user", "content": "Hello"}]
    kwargs = {"model": "claude-sonnet-4-5", "max_tokens": 1024, "system": long_sys, "tools": orig_tools, "messages": orig_msgs}

    cached = AnthropicClient._with_cache_control(kwargs)
    assert isinstance(cached["system"], list)
    assert cached["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert cached["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert cached["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    # Original inputs must not be mutated
    assert "cache_control" not in orig_tools[0]
    assert orig_msgs[0]["content"] == "Hello"

    # Fallback when proxy rejects cache_control
    seen: list[dict[str, Any]] = []

    class _FakeMessages:
        def create(self, **kw):
            seen.append(kw)
            if isinstance(kw.get("system"), list):
                raise RuntimeError("cache_control unsupported")
            return "ok-resp"

    client = AnthropicClient.__new__(AnthropicClient)
    client._client = type("_FakeSDK", (), {"messages": _FakeMessages()})()
    res = client._create_with_fallback(cached, kwargs, max_tokens=1024)
    assert res == "ok-resp"
    assert len(seen) == 2
    assert isinstance(seen[0]["system"], list)
    assert isinstance(seen[1]["system"], str)


# ---------- 4. SubAgent model & reasoning effort routing ----------


def test_subagent_routes_model_and_low_reasoning_effort(tmp_path: Path):
    client = _RecordingClient([LLMResponse(text_blocks=["subagent findings"])])
    parent_cfg = Config(
        model="anthropic/claude-opus-5.5",
        reasoning_effort="high",
        subagent_model="anthropic/claude-haiku-4.5",
        subagent_reasoning_effort="low",
        stream=False,
    )
    session = SubAgentSession(
        parent_config=parent_cfg,
        parent_registry=ToolRegistry(),
        client=client,
        parent_depth=0,
    )
    res = asyncio.run(session.run(SubAgentSpec(prompt="scan files", description="scan", agent_type="explore")))
    assert "subagent findings" in res.summary
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "anthropic/claude-haiku-4.5"
    assert client.calls[0]["reasoning_effort"] == "low"


# ---------- 5. Per-turn cost guard ----------


def test_turn_cost_limit_pauses_autonomous_tool_loop(tmp_path: Path):
    # First LLM call emits a tool call and costs $0.50; limit is $0.20 -> must pause before 2nd LLM call.
    resp1 = LLMResponse(
        text_blocks=["checking"],
        tool_calls=[ToolCall(id="call_1", name="todo_write", input={"todos": [{"content": "step 1", "status": "in_progress"}]})],
        raw_content=[
            {"type": "text", "text": "checking"},
            {"type": "tool_use", "id": "call_1", "name": "todo_write", "input": {"todos": [{"content": "step 1", "status": "in_progress"}]}},
        ],
        usage={"input_tokens": 1000, "output_tokens": 200, "provider_cost_usd": 0.50},
    )
    resp2 = LLMResponse(text_blocks=["should not run"])
    client = _RecordingClient([resp1, resp2])
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        turn_cost_limit_usd=0.20,
        stream=False,
    )
    agent = AgentLoop(config=cfg, client=client, workspace=tmp_path)
    asyncio.run(agent.run_async("do big task"))

    assert agent.last_cost_limit_hit is True
    assert agent.last_stop_reason == "cost_limit"
    assert agent.last_turn_cost_usd >= 0.50
    assert len(client.calls) == 1

    # Turn cost is attached to the assistant message, persists in session snapshot, and appears in _transcript()
    from codelet.web.server import _transcript
    store = SessionStore(session_id="sess-cost", base_dir=tmp_path / "sessions")
    store.record(agent)
    agent2 = AgentLoop(config=Config(stream=False), client=_RecordingClient([]), workspace=tmp_path)
    restore_into(agent2, load_session("sess-cost", base_dir=tmp_path / "sessions"))
    msgs, ts = agent2.context.display_history()
    ui_turns = _transcript(msgs, message_timestamps=ts, message_costs=agent2.context.display_costs())
    asst_turns = [m for m in ui_turns if m["role"] == "assistant"]
    assert asst_turns and asst_turns[-1].get("cost_usd", 0) >= 0.50


# ---------- 6. Web API & WebSocket Plan E2E ----------


def test_web_general_settings_cost_routing_and_ws_plan_lifecycle(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    # Isolate user settings, plans & sessions under tmp_path
    import codelet.agent_loop as agent_loop_mod
    import codelet.persistence.plans as plans_mod
    import codelet.persistence.session as sess_mod
    import codelet.web.server as server_mod
    monkeypatch.setattr(plans_mod, "PLANS_DIR", tmp_path / ".codelet" / "plans")
    monkeypatch.setattr(sess_mod, "SESSION_DIR", tmp_path / ".codelet" / "sessions")
    monkeypatch.setattr(server_mod, "_user_settings_file", lambda: tmp_path / ".codelet" / "settings.json")
    fake_factory = lambda cfg: _RecordingClient([
        LLMResponse(text_blocks=["# Implementation Plan\n\n1. Build feature\n2. Add tests"]),
    ])
    monkeypatch.setattr(server_mod, "build_client", fake_factory)
    monkeypatch.setattr(agent_loop_mod, "build_client", fake_factory)

    app = create_app(auto_refresh=False)
    tc = TestClient(app)

    # 0) Root HTML must carry no-store; static assets use ETag revalidation (`no-cache`) so upgrades never serve stale JS
    assert tc.get("/").headers.get("cache-control") == "no-store"
    static_resp = tc.get("/static/app.js")
    assert static_resp.headers.get("cache-control") == "no-cache"
    assert static_resp.headers.get("etag")

    # 1) General settings round-trip for cost & model routing
    r = tc.post("/api/settings/general", json={
        "compact_model": "claude-haiku-4-5",
        "subagent_model": "claude-sonnet-4-5",
        "subagent_reasoning_effort": "off",
        "aux_model": "gpt-4o-mini",
        "turn_cost_limit_usd": 1.25,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    gen = body["general"]
    assert gen["compact_model"] == "claude-haiku-4-5"
    assert gen["subagent_model"] == "claude-sonnet-4-5"
    assert gen["subagent_reasoning_effort"] == "off"
    assert gen["aux_model"] == "gpt-4o-mini"
    assert gen["turn_cost_limit_usd"] == 1.25

    # 2) WS Plan mode turn -> emits `plan` frame, approves, exports to workspace
    with tc.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()

        ws.send_json({"type": "set_mode", "mode": "plan"})
        ws.receive_json()  # profile frame

        ws.send_json({"type": "prompt", "text": "plan the feature"})
        frames = []
        while True:
            ev = ws.receive_json()
            frames.append(ev)
            if ev["type"] == "turn_done":
                break

        plan_frames = [f for f in frames if f["type"] == "plan"]
        assert len(plan_frames) == 1
        plan = plan_frames[0]["plan"]
        assert plan["title"] == "Implementation Plan"
        assert plan["status"] == "draft"
        assert plan["version"] == 1
        assert Path(plan["path"]).exists()

        # Approve plan via WS
        ws.send_json({"type": "set_plan_status", "status": "approved"})
        approved_ev = ws.receive_json()
        assert approved_ev["type"] == "plan"
        assert approved_ev["plan"]["status"] == "approved"

        # Export plan to workspace
        ws.send_json({"type": "export_plan_workspace", "filename": "PLAN.md"})
        notice_ev = ws.receive_json()
        assert notice_ev["type"] == "notice"
        assert (tmp_path / "PLAN.md").read_text(encoding="utf-8") == plan["content"]

        # Last active session is persisted for auto-reopen on next launch
        sess_res = tc.get("/api/sessions").json()
        assert sess_res["last_session_id"]
        assert sess_res["last_session_explicit"] is True

        # Starting a new conversation clears last_session_id explicitly
        ws.send_json({"type": "new_conversation"})
        for _ in range(11):
            ws.receive_json()
        sess_after_new = tc.get("/api/sessions").json()
        assert sess_after_new["last_session_id"] is None
        assert sess_after_new["last_session_explicit"] is True
