"""Regression tests for P0/P1/P2 audit fixes across auth, persistence, LLM cancellation,
tool scheduling, managed paging, and telemetry."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codelet.activity import TurnReport
from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.llm.cancellation import StreamControl, check_cancelled
from codelet.llm.failures import ModelFailure
from codelet.llm.invocation import invoke_model
from codelet.persistence.session import (
    archive_path,
    delete_session,
    load_session,
    notes_path,
    rename_session,
)
from codelet.telemetry import Telemetry
from codelet.tool_scheduler import dispatch_tools
from codelet.web.server import create_app


def test_desktop_auth_middleware_runs_before_workspace_headers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    app = create_app(auto_refresh=False, desktop_token="secret-tok-123")
    client = TestClient(app)

    # Without desktop token, every protected endpoint MUST return 403 (never 409 oracle)
    r1 = client.get("/api/storage")
    assert r1.status_code == 403
    r2 = client.get(
        "/api/storage",
        headers={"X-Codelet-Connection": "fake-conn", "X-Codelet-Session": "fake-sid"},
    )
    assert r2.status_code == 403
    r3 = client.post(
        "/api/upload",
        headers={"X-Codelet-Connection": "fake-conn"},
    )
    assert r3.status_code == 403


def test_session_id_path_traversal_rejected(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    outside = tmp_path / "settings.json"
    outside.write_text('{"keep": true}', encoding="utf-8")

    for bad in ("", ".", "..", "../settings", r"..\settings", "a/b", r"a\b", "x\x00y"):
        with pytest.raises(ValueError):
            load_session(bad, base_dir=sessions_dir)
        with pytest.raises(ValueError):
            rename_session(bad, "hacked", base_dir=sessions_dir)
        with pytest.raises(ValueError):
            delete_session(bad, base_dir=sessions_dir)
        with pytest.raises(ValueError):
            archive_path(bad, base_dir=sessions_dir)
        with pytest.raises(ValueError):
            notes_path(bad, base_dir=sessions_dir)

    assert outside.exists() and json.loads(outside.read_text(encoding="utf-8")) == {"keep": True}


def test_model_failure_handles_none_and_case_insensitive_headers() -> None:
    class _RateErr(Exception):
        status_code = 429

        def __init__(self, headers: Any) -> None:
            super().__init__("rate limited")
            self.response = SimpleNamespace(headers=headers)

    # response.headers is None must not raise AttributeError
    mf_none = ModelFailure(_RateErr(None))
    assert mf_none.kind == "rate_limit"
    assert mf_none.retry_delay == 1.0

    # Plain dict with mixed-case headers must respect X-Should-Retry and Retry-After
    mf_no = ModelFailure(_RateErr({"X-Should-Retry": "False", "Retry-After": "1"}))
    assert mf_no.retry_delay is None

    mf_delay = ModelFailure(_RateErr({"Retry-After": "2.5"}))
    assert mf_delay.retry_delay == 2.5


@pytest.mark.asyncio
async def test_tool_scheduler_serializes_same_file_read_write_and_bash_barrier() -> None:
    active: list[str] = []
    overlap_detected = False
    order: list[str] = []

    async def dispatch(call: ToolCall, batch: int) -> dict[str, Any]:
        nonlocal overlap_detected
        tag = f"{call.name}:{call.id}"
        if call.name in ("write_file", "read_file") and any(a.startswith(("write_file:", "read_file:")) for a in active):
            overlap_detected = True
        if call.name == "bash" and active:
            overlap_detected = True
        active.append(tag)
        order.append(f"start:{call.id}")
        await asyncio.sleep(0.03)
        order.append(f"end:{call.id}")
        active.remove(tag)
        return {"id": call.id, "ok": True}

    calls = [
        ToolCall(id="w1", name="write_file", input={"path": "same.py", "content": "x = 1\n"}),
        ToolCall(id="r1", name="read_file", input={"path": "same.py"}),
        ToolCall(id="b1", name="bash", input={"command": "pytest"}),
    ]
    res = await dispatch_tools(calls, dispatch, lambda c, e: {"id": c.id, "err": str(e)})
    assert [r["id"] for r in res] == ["w1", "r1", "b1"]
    assert not overlap_detected
    assert order.index("end:w1") < order.index("start:r1")
    assert order.index("end:r1") < order.index("start:b1")


@pytest.mark.asyncio
async def test_stream_cancel_calls_stream_end_and_check_cancelled() -> None:
    ended = []
    got_first = asyncio.Event()

    class _Sink:
        wants_stream = True

        def text_delta(self, s: str) -> None:
            got_first.set()

        def stream_end(self) -> None:
            ended.append(True)

        def notice(self, msg: str, level: str = "info") -> None:
            pass

    def _blocking_chat(on_text=None, on_reasoning=None) -> LLMResponse:
        on_text("hello")
        import time
        for _ in range(100):
            check_cancelled()
            time.sleep(0.02)
        return LLMResponse(text_blocks=["hello"], raw_content=[{"type": "text", "text": "hello"}])

    async def _wait_first(q: asyncio.Queue):
        return await q.get()

    task = asyncio.create_task(invoke_model(_blocking_chat, _Sink(), streaming=True, wait_first=_wait_first))
    await asyncio.wait_for(got_first.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended == [True]

    # Standalone check_cancelled raises when stopped
    ctrl = StreamControl()
    ctrl.stopped.set()
    with pytest.raises(asyncio.CancelledError):
        ctrl.run(check_cancelled)


@pytest.mark.asyncio
async def test_aborted_turn_updates_last_stop_reason_and_cost(tmp_path: Path) -> None:
    calls = 0

    class _FailSecondClient(LLMClient):
        def chat(self, *, messages, **kwargs) -> LLMResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                tc = ToolCall(id="t1", name="echo_ro", input={})
                return LLMResponse(
                    tool_calls=[tc],
                    raw_content=[{"type": "tool_use", "id": "t1", "name": "echo_ro", "input": {}}],
                    stop_reason="tool_use",
                    usage={"input_tokens": 1000, "output_tokens": 100, "provider_cost_usd": 0.0123},
                )
            raise RuntimeError("boom on step 2")

    from codelet.tools.base import Tool, ToolRegistry, ToolResult

    class _EchoRO(Tool):
        read_only = True
        name = "echo_ro"
        description = "echo"
        input_schema = {"type": "object", "properties": {}}

        def execute(self, params: dict[str, Any]) -> ToolResult:
            return ToolResult(output="ok")

    reg = ToolRegistry()
    reg.register(_EchoRO())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={})
    agent = AgentLoop(config=cfg, registry=reg, client=_FailSecondClient(), workspace=tmp_path)
    agent.decision_client = None

    with pytest.raises(Exception):
        await agent.run_async("do work")

    assert agent.last_stop_reason == "error"
    assert agent.last_turn_cost_usd == pytest.approx(0.0123, rel=1e-4)
    assert agent.reports[-1]["status"] == "error"


def test_telemetry_cache_write_reported_and_activity_path_normalization() -> None:
    tel = Telemetry()
    row = tel.record_chat("claude-sonnet-4-5", {"input_tokens": 5000, "output_tokens": 100, "cache_write_tokens": 4000})
    assert row.cache_reported is True

    agent = SimpleNamespace(
        telemetry=tel,
        _cache_key="s1",
        config=SimpleNamespace(model="m1"),
        last_checkpoint=None,
    )
    rep = TurnReport(agent)
    rep.edit("./src\\app.py", (2, 1))
    rep.edit("src/app.py", (3, 0))
    assert rep.data["files"] == {"src/app.py": [5, 1]}


def test_resume_background_session_across_workspace_sends_panels_without_error(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from codelet.web import server as srv

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    frames: list[dict] = []
    fake_agent = SimpleNamespace(
        workspace=str(ws_b),
        context=SimpleNamespace(messages=[], message_timestamps=[]),
        plan_state=None,
        tools_state=lambda: [],
        skills_state=lambda: [],
        panels_state=lambda: [{"id": "demo", "title": "Demo"}],
        telemetry=SimpleNamespace(snapshot=lambda: {}),
        _applied_plugins=SimpleNamespace(names=[], details={}, ui={}, dispose_all=lambda reg: None),
        registry=None,
        plugins_state=lambda: [],
    )
    bg_sink = SimpleNamespace(_out=None, turn_events=[], pending_meta={}, attached=False)
    bg_turn = SimpleNamespace(
        session_id="sess-bg-1",
        workspace=str(ws_b),
        agent=fake_agent,
        store=SimpleNamespace(id="sess-bg-1"),
        sink=bg_sink,
        task=SimpleNamespace(done=lambda: False),
        title_finalized=True,
        base_msg_count=0,
        pending_user_text="",
    )

    conn = srv.Connection.__new__(srv.Connection)
    conn.workspace = str(ws_a)
    conn.outbound = None
    conn.agent = fake_agent
    conn.store = None
    conn.sink = None
    conn.busy = False
    conn.managed = None
    conn.managed_mgr = None
    conn._bg_sessions = {"sess-bg-1": bg_turn}
    conn._active_turn_task = None
    conn._title_finalized = False
    conn._turn_base_msg_count = 0
    conn._turn_user_text = ""
    conn.send = lambda f: frames.append(f)
    conn._leave_managed = lambda **kw: False
    conn._detach_foreground_if_busy = lambda: False
    conn._wire_plugin_host = lambda a: None
    conn._sync_plugins_setting_for_workspace = lambda: None
    conn._workspace_data = lambda: {"workspace": conn.workspace}
    conn._running_session_ids = lambda: ["sess-bg-1"]
    conn._recent_compaction_banner = lambda: None
    conn._profile_data = lambda: {"profile": "default"}
    conn._commands_data = lambda: []
    conn._todos_frame = lambda: {"type": "todos", "todos": []}
    conn._cockpit_snapshot = lambda: {}
    conn._plugins_frame = lambda a: {"type": "plugins", "plugins": []}

    monkeypatch.setattr(srv, "_save_last_session_id", lambda sid: None)
    monkeypatch.setattr(srv, "_paginate_messages", lambda msgs: {"messages": [], "has_more": False, "next_before": 0})
    monkeypatch.setattr(srv, "_transcript_is_multi_day", lambda h: False)
    monkeypatch.setattr(srv, "_transcript_has_past_day", lambda h: False)

    asyncio.run(conn._resume("sess-bg-1"))
    panel_frames = [f for f in frames if f.get("type") == "panels"]
    assert len(panel_frames) == 1
    assert panel_frames[0]["panels"] == [{"id": "demo", "title": "Demo"}]
