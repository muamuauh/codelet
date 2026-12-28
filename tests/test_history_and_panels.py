"""Tests for unlimited plugin_notes JSONL sidecar, day/week history bucketing,
range message loading, and interactive parameterized plugin panels."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse
from codelet.persistence.session import (
    SessionStore,
    append_note,
    delete_session,
    load_notes,
    load_session,
    notes_path,
)
from codelet.plugins.base import Plugin, PluginContext
from codelet.web.server import (
    _group_transcript_buckets,
    _merge_notes,
    _transcript_has_past_day,
    _transcript_is_multi_day,
    create_app,
)


class _DummyClient(LLMClient):
    provider_name = "abstract"

    def chat(self, messages, tools, system, **kwargs) -> LLMResponse:  # type: ignore[override]
        return LLMResponse(content_blocks=[{"type": "text", "text": "ok"}], stop_reason="end_turn")


# ---------------------------------------------------------------------------
# 1. Unlimited plugin_notes JSONL sidecar
# ---------------------------------------------------------------------------

def test_notes_sidecar_unlimited_and_delete(tmp_path: Path) -> None:
    sid = "sess-notes-650"
    cfg = Config(model="dummy", permission_mode=PermissionMode.AUTO)
    agent = AgentLoop(config=cfg, client=_DummyClient(), workspace=tmp_path)
    store = SessionStore(session_id=sid, base_dir=tmp_path)
    store.extra["owner"] = "quant-ops"
    store.record(agent)

    # Append 650 notes (well past the old 500 hard cap)
    for i in range(650):
        append_note(sid, {"ts": 1700000000.0 + i, "text": f"step {i}", "level": "info", "source": "quant-ops"}, base_dir=tmp_path)

    nfile = notes_path(sid, tmp_path)
    assert nfile.is_file()

    loaded = load_notes(sid, tmp_path)
    assert len(loaded) == 650
    assert loaded[0]["text"] == "step 0"
    assert loaded[-1]["text"] == "step 649"

    # load_session hydrates plugin_notes from sidecar without bloating {id}.json
    raw_json = json.loads((tmp_path / f"{sid}.json").read_text(encoding="utf-8"))
    assert "plugin_notes" not in raw_json
    snap = load_session(sid, base_dir=tmp_path)
    assert len(snap["plugin_notes"]) == 650

    # delete_session cleans up {id}.notes.jsonl too
    delete_session(sid, base_dir=tmp_path)
    assert not (tmp_path / f"{sid}.json").exists()
    assert not nfile.exists()


def test_notes_sidecar_legacy_inline_fallback(tmp_path: Path) -> None:
    sid = "sess-legacy-notes"
    legacy = [{"ts": 1700000001.0, "text": "old note", "level": "info", "source": "ops"}]
    assert load_notes(sid, tmp_path, legacy_inline=legacy) == legacy


def test_merge_notes_linear_preserves_chronological_order() -> None:
    entries = [
        {"role": "user", "text": "u0", "ts": 0.0, "tools": [], "steps": []},
        {"role": "user", "text": "u1", "ts": 100.0, "tools": [], "steps": []},
        {"role": "assistant", "text": "a1", "ts": 200.0, "tools": [], "steps": []},
        {"role": "user", "text": "u2", "ts": 500.0, "tools": [], "steps": []},
    ]
    notes = [
        {"ts": 150.0, "text": "n1", "level": "info", "source": "ops"},
        {"ts": 250.0, "text": "n2", "level": "warn", "source": "ops"},
        {"ts": 600.0, "text": "n3", "level": "info", "source": "ops"},
    ]
    merged = _merge_notes(entries, notes)
    assert [m["text"] for m in merged] == ["u0", "u1", "n1", "a1", "n2", "u2", "n3"]


# ---------------------------------------------------------------------------
# 2. Day / Week bucketing & range API
# ---------------------------------------------------------------------------

def test_group_transcript_buckets_day_and_week() -> None:
    ts_d1 = datetime(2026, 11, 23, 10, 0).timestamp()  # Monday W48
    ts_d2 = datetime(2026, 11, 24, 15, 0).timestamp()  # Tuesday W48
    ts_d3 = datetime(2026, 12, 2, 9, 30).timestamp()   # Wednesday W49

    msgs = [
        {"role": "user", "text": "legacy no-ts", "ts": 0.0},
        {"role": "user", "text": "day1 hello", "ts": ts_d1},
        {"role": "plugin_note", "text": "day1 progress", "ts": ts_d1 + 60},
        {"role": "assistant", "text": "day2 reply", "ts": ts_d2},
        {"role": "plugin_note", "text": "week2 note", "ts": ts_d3},
    ]
    assert _transcript_is_multi_day(msgs) is True
    assert _transcript_is_multi_day(msgs[:3]) is False

    day_buckets = _group_transcript_buckets(msgs, "day")
    assert [b["key"] for b in day_buckets] == ["undated", "2026-11-23", "2026-11-24", "2026-12-02"]
    assert day_buckets[1]["start_idx"] == 1 and day_buckets[1]["end_idx"] == 3
    assert day_buckets[1]["msg_count"] == 1 and day_buckets[1]["note_count"] == 1
    assert day_buckets[1]["preview"] == "day1 hello"

    week_buckets = _group_transcript_buckets(msgs, "week")
    assert [b["key"] for b in week_buckets] == ["undated", "2026-W48", "2026-W49"]
    assert week_buckets[1]["start_idx"] == 1 and week_buckets[1]["end_idx"] == 4
    assert week_buckets[1]["count"] == 3


def test_transcript_has_past_day_and_compaction_does_not_split_day() -> None:
    ts_d1 = datetime(2026, 12, 3, 21, 0).timestamp()
    ts_d2 = datetime(2026, 12, 4, 10, 0).timestamp()

    single_past_day = [
        {"role": "user", "text": "old q", "ts": ts_d1},
        {"role": "assistant", "text": "old a", "ts": ts_d1 + 30},
    ]
    assert _transcript_is_multi_day(single_past_day) is False
    assert _transcript_has_past_day(single_past_day, today=(2026, 12, 8)) is True
    assert _transcript_has_past_day(single_past_day, today=(2026, 12, 3)) is False

    # A compaction summary created on Dec-04 sitting between archived Dec-03 turns
    # and retained Dec-03 tail turns must stay in the Dec-03 bucket rather than
    # creating an out-of-order 1-item Dec-04 fragment.
    msgs_with_compaction = [
        {"role": "user", "text": "d3 early", "ts": ts_d1},
        {"role": "compaction", "text": "summary written next day", "ts": ts_d2},
        {"role": "assistant", "text": "d3 retained tail", "ts": ts_d1 + 120},
        {"role": "user", "text": "d4 fresh turn", "ts": ts_d2 + 60},
    ]
    buckets = _group_transcript_buckets(msgs_with_compaction, "day")
    assert [b["key"] for b in buckets] == ["2026-12-03", "2026-12-04"]
    assert buckets[0]["start_idx"] == 0 and buckets[0]["end_idx"] == 3
    assert buckets[1]["start_idx"] == 3 and buckets[1]["end_idx"] == 4


def test_buckets_and_range_rest_endpoints(tmp_path: Path, monkeypatch) -> None:
    import codelet.persistence.session as sess_mod

    monkeypatch.setattr(sess_mod, "SESSION_DIR", tmp_path)
    sid = "sess-buckets-rest"
    ts_d1 = datetime(2026, 11, 20, 10, 0).timestamp()
    ts_d2 = datetime(2026, 11, 21, 10, 0).timestamp()

    snap = {
        "id": sid,
        "created_at": "2026-11-20T02:00:00",
        "updated_at": "2026-11-21T02:00:00",
        "model": "dummy",
        "provider": "openai",
        "summary": "multi-day ops",
        "workspace": str(tmp_path),
        "owner": "quant-ops",
        "messages": [
            {"role": "user", "content": "check day 1"},
            {"role": "assistant", "content": "day 1 ok"},
            {"role": "user", "content": "check day 2"},
            {"role": "assistant", "content": "day 2 ok"},
        ],
        "message_timestamps": [ts_d1, ts_d1 + 10, ts_d2, ts_d2 + 10],
    }
    (tmp_path / f"{sid}.json").write_text(json.dumps(snap), encoding="utf-8")
    append_note(sid, {"ts": ts_d1 + 5, "text": "d1 note", "level": "info", "source": "quant-ops"}, base_dir=tmp_path)
    append_note(sid, {"ts": ts_d2 + 5, "text": "d2 note", "level": "info", "source": "quant-ops"}, base_dir=tmp_path)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    r_buckets = client.get(f"/api/sessions/{sid}/buckets?granularity=day")
    assert r_buckets.status_code == 200
    body = r_buckets.json()
    assert body["is_managed"] is True
    assert body["total_messages"] == 6
    assert len(body["buckets"]) == 2
    b0, b1 = body["buckets"]
    assert b0["key"] == "2026-11-20" and b0["start_idx"] == 0 and b0["end_idx"] == 3
    assert b1["key"] == "2026-11-21" and b1["start_idx"] == 3 and b1["end_idx"] == 6

    r_slice = client.get(f"/api/sessions/{sid}/messages?start={b0['start_idx']}&end={b0['end_idx']}")
    assert r_slice.status_code == 200
    s_body = r_slice.json()
    assert len(s_body["messages"]) == 3
    assert [m["text"] for m in s_body["messages"]] == ["check day 1", "d1 note", "day 1 ok"]


# ---------------------------------------------------------------------------
# 3. Interactive parameterized plugin panels (plus zero-arg compatibility)
# ---------------------------------------------------------------------------

class _ZeroArgPanelPlugin(Plugin):
    name = "legacy_panel"

    def setup(self, ctx: PluginContext) -> None:
        ctx.register_panel("legacy", "Legacy", lambda: {"markdown": "# Legacy OK"})


class _InteractivePanelPlugin(Plugin):
    name = "ops_reports"

    def setup(self, ctx: PluginContext) -> None:
        def render(params: dict[str, Any]) -> dict[str, Any]:
            date = (params or {}).get("date") or "2026-12-02"
            return {
                "selector": {
                    "param": "date",
                    "label": "Date",
                    "selected": date,
                    "options": [{"value": "2026-12-02", "label": "2026-12-02"}, {"value": "2026-12-01", "label": "2026-12-01"}],
                },
                "items": {
                    "title": "History",
                    "param": "date",
                    "selected": date,
                    "entries": [{"value": "2026-12-02", "label": "2026-12-02"}, {"value": "2026-12-01", "label": "2026-12-01"}],
                },
                "sections": [{"title": "KPI", "items": [{"label": "Date", "value": date}]}],
                "markdown": f"# Report {date}",
                "filename": f"report-{date}.md",
            }

        ctx.register_panel("daily_report", "Daily Report", render)


def test_render_panel_zero_arg_and_parameterized(tmp_path: Path) -> None:
    cfg = Config(model="dummy", permission_mode=PermissionMode.AUTO)
    agent = AgentLoop(
        config=cfg,
        client=_DummyClient(),
        workspace=tmp_path,
    )
    agent._applied_plugins.mount_instance("legacy_panel", _ZeroArgPanelPlugin(), agent.registry, {}, host=agent)
    agent._applied_plugins.mount_instance("ops_reports", _InteractivePanelPlugin(), agent.registry, {}, host=agent)

    # Zero-arg legacy panel still works even when params dict is passed
    legacy = agent.render_panel("legacy", params={"date": "2026-12-01"})
    assert legacy is not None
    assert legacy["markdown"] == "# Legacy OK"

    # Interactive panel receives default empty params and custom params
    rep_default = agent.render_panel("daily_report")
    assert rep_default is not None
    assert rep_default["markdown"] == "# Report 2026-12-02"
    assert rep_default["selector"]["selected"] == "2026-12-02"

    rep_old = agent.render_panel("daily_report", params={"date": "2026-12-01"})
    assert rep_old is not None
    assert rep_old["markdown"] == "# Report 2026-12-01"
    assert rep_old["sections"][0]["items"][0]["value"] == "2026-12-01"


# ---------------------------------------------------------------------------
# 4. OpenAI-compat reasoning_content round-trip & Plan completed status
# ---------------------------------------------------------------------------

def test_openai_compat_reasoning_content_roundtrip() -> None:
    from codelet.llm.anthropic_client import AnthropicClient
    from codelet.llm.openai_compat import OpenAICompatClient

    # Streamed response stores reasoning in raw_content
    resp = OpenAICompatClient._assemble_streamed(
        text="",
        tool_acc={0: {"id": "call_1", "name": "read_file", "args": '{"path":"a.py"}'}},
        usage={},
        finish="tool_calls",
        reasoning="check a.py first",
    )
    assert any(b.get("type") == "reasoning" and b.get("reasoning") == "check a.py first" for b in resp.raw_content)

    # Outbound conversion passes reasoning_content back to the API
    oa_msgs = OpenAICompatClient._to_openai_messages([
        {"role": "user", "content": "audit keys"},
        {"role": "assistant", "content": resp.raw_content},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}]},
    ])
    asst = [m for m in oa_msgs if m["role"] == "assistant"][0]
    assert asst["reasoning_content"] == "check a.py first"
    assert asst["tool_calls"][0]["id"] == "call_1"

    # Non-reasoning conversations do not emit reasoning_content
    plain = OpenAICompatClient._to_openai_messages([
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c1", "name": "ls", "input": {}}]},
    ])
    assert "reasoning_content" not in plain[0]

    # Switching mid-session to Anthropic safely strips OpenAI-only reasoning blocks
    sanitized = AnthropicClient._sanitize_messages([{"role": "assistant", "content": resp.raw_content}])
    assert not any(b.get("type") == "reasoning" for b in sanitized[0]["content"])


def test_plan_completed_status(tmp_path: Path) -> None:
    from codelet.persistence.plans import set_plan_status, update_plan_state

    st = update_plan_state(None, session_id="s1", content="# My Plan\n- step 1", status="draft", base_dir=tmp_path)
    st = set_plan_status(st, "approved")
    assert st is not None and st["status"] == "approved"
    st = set_plan_status(st, "completed")
    assert st is not None and st["status"] == "completed"


def test_queued_message_behavior_general_setting(tmp_path: Path, monkeypatch) -> None:
    import codelet.web.server as srv_mod

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)
    app = create_app(auto_refresh=False)
    client = TestClient(app)

    r0 = client.get("/api/settings")
    assert r0.status_code == 200
    assert r0.json()["general"]["queued_message_behavior"] == "queue"

    r1 = client.post("/api/settings/general", json={"queued_message_behavior": "immediate"})
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert r1.json()["general"]["queued_message_behavior"] == "immediate"

    r_bad = client.post("/api/settings/general", json={"queued_message_behavior": "invalid"})
    assert r_bad.status_code == 400


def test_question_expired_and_rest_answer_fallback() -> None:
    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # REST fallback returns 404 expired when req_id does not exist
    r404 = client.post("/api/questions/nonexistent/answer", json={"skipped": False, "answers": {}})
    assert r404.status_code == 404
    assert r404.json()["expired"] is True

    # WS ping -> pong keepalive and unknown answer_question -> question_expired (never hangs silently)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "ping", "ts": 123})
        ws.send_json({"type": "answer_question", "id": "missing-id", "skipped": False, "answers": {}})
        got_pong = False
        got_expired = False
        for _ in range(30):
            f = ws.receive_json()
            if f.get("type") == "pong" and f.get("ts") == 123:
                got_pong = True
            if f.get("type") == "question_expired" and f.get("id") == "missing-id":
                got_expired = True
            if got_pong and got_expired:
                break
        assert got_pong is True
        assert got_expired is True


def test_app_context_refresh_panel_broadcasts(tmp_path: Path) -> None:
    from codelet.plugins.app import AppContext

    frames: list[dict[str, Any]] = []

    class _FakeHost:
        def broadcast(self, frame: dict[str, Any]) -> None:
            frames.append(frame)

    ctx = AppContext(_FakeHost(), "quant-ops", tmp_path, {})  # type: ignore[arg-type]
    ctx.refresh_panel("quant-ops")
    assert frames == [{"type": "panel_refresh", "id": "quant-ops"}]


def test_manual_compact_persists_session_and_emits_lifecycle_frames(tmp_path: Path, monkeypatch) -> None:
    """Manual compact must persist the compacted messages + archive sidecar to disk
    so switching away and resuming preserves the compaction, and must emit
    compact_start / compact_done / sessions_changed frames."""
    import asyncio
    from codelet.persistence.session import SessionStore, load_session
    from codelet.web.server import Connection

    class _CompactStubClient(_DummyClient):
        def chat(self, *args, **kwargs):
            return LLMResponse(text_blocks=["Summary of earlier work."], stop_reason="end_turn")

    cfg = Config(model="dummy", permission_mode=PermissionMode.AUTO, compact_keep_recent=4)
    agent = AgentLoop(config=cfg, client=_CompactStubClient(), workspace=tmp_path)
    # Seed 10 alternating turns (20 messages) so manual compact definitely summarizes.
    for i in range(10):
        agent.context.add_user_message(f"user turn {i} " + ("x" * 120))
        agent.context.add_assistant_message([{"type": "text", "text": f"assistant reply {i} " + ("y" * 120)}])

    store = SessionStore(session_id="compact-persist-test", base_dir=tmp_path)
    store.record(agent)
    assert len(load_session("compact-persist-test", base_dir=tmp_path)["messages"]) == 20

    frames: list[dict[str, Any]] = []
    conn = Connection.__new__(Connection)
    conn.agent = agent
    conn.store = store
    conn.managed = None
    conn.busy = False
    conn._active_turn_task = None
    conn._bg_sessions = {}
    conn.send = frames.append
    conn._cockpit_snapshot = lambda: {"context": {"used": agent.context.estimate_tokens(), "limit": 100000}}
    conn._running_session_ids = lambda: []

    asyncio.run(conn._on_compact(focus="keep API notes"))

    types = [f["type"] for f in frames]
    assert types[0] == "compact_start"
    assert frames[0]["before_messages"] == 20
    assert frames[0]["focus"] == "keep API notes"
    assert "compact_done" in types
    done = next(f for f in frames if f["type"] == "compact_done")
    assert done["compacted"] is True
    assert done["before_messages"] == 20
    assert done["after_messages"] < 20
    assert "telemetry" in types
    assert "cockpit" in types
    assert "sessions_changed" in types
    assert types[-1] == "turn_done"
    assert conn.busy is False

    # Reload from disk — simulates switching to another session and switching back.
    reloaded = load_session("compact-persist-test", base_dir=tmp_path)
    assert len(reloaded["messages"]) == done["after_messages"]
    assert reloaded["compactions"] == 1
    assert len(reloaded["archived_messages"]) > 0
    assert reloaded["anchor_cleared"] is True
    assert isinstance(reloaded["last_compaction"], dict)
    assert reloaded["last_compaction"]["summary"] == "Summary of earlier work."

    # Simulate pre-compaction stale telemetry turn (327,078 tok) and verify restore_into
    # does NOT revert Cockpit/context estimate back to 327,078 after resuming!
    from codelet.persistence.session import restore_into
    reloaded["telemetry"] = {
        "input_tokens": 327078,
        "output_tokens": 200,
        "cost_usd": 1.0,
        "calls": 1,
        "turns": [{"input_tokens": 327078, "output_tokens": 200, "context_tokens": 327078, "ts": 1000.0, "kind": "chat"}],
        "aux": [{"input_tokens": 10000, "output_tokens": 500, "context_tokens": 0, "ts": 2000.0, "kind": "compaction"}],
    }
    fresh_agent = AgentLoop(config=cfg, client=_CompactStubClient(), workspace=tmp_path)
    restore_into(fresh_agent, reloaded)
    assert fresh_agent.context._anchor is None
    assert fresh_agent.context.estimate_tokens() < 50_000
    assert fresh_agent.context.last_compaction is not None

    # Also verify legacy snapshot (without anchor_cleared field) still avoids stale anchor
    # whenever aux compaction ts > last chat turn ts.
    legacy = dict(reloaded)
    legacy.pop("anchor", None)
    legacy.pop("anchor_cleared", None)
    legacy_agent = AgentLoop(config=cfg, client=_CompactStubClient(), workspace=tmp_path)
    restore_into(legacy_agent, legacy)
    assert legacy_agent.context._anchor is None
    assert legacy_agent.context.estimate_tokens() < 50_000


def test_turn_duration_persisted_and_legacy_fallback(tmp_path: Path) -> None:
    import pytest
    from codelet.context import ConversationContext
    from codelet.persistence.session import SessionStore, load_session, restore_into
    from codelet.web.history import HistoryView

    cfg = Config(model="deepseek-flash", permission_mode=PermissionMode.AUTO)
    agent = AgentLoop(config=cfg, client=_DummyClient(), workspace=tmp_path)
    agent.context.add_user_message("hello")
    agent.context.add_assistant_message([{"type": "text", "text": "world"}])
    agent.context.record_last_assistant_cost(0.0123)
    agent.context.record_last_assistant_duration(31400.0)

    store = SessionStore(session_id="dur-test", base_dir=tmp_path)
    store.record(agent)

    loaded = load_session("dur-test", base_dir=tmp_path)
    restored = AgentLoop(config=cfg, client=_DummyClient(), workspace=tmp_path)
    restore_into(restored, loaded)

    hv = HistoryView(restored.context)
    items = hv[0:10]
    asst = [m for m in items if m["role"] == "assistant"][0]
    assert asst["duration_ms"] == pytest.approx(31400.0, rel=1e-3)
    assert asst["cost_usd"] == pytest.approx(0.0123, rel=1e-3)

    # Legacy session without message_durations infers duration from user -> assistant timestamps
    legacy_ctx = ConversationContext(config=cfg)
    legacy_ctx.messages = [
        {"role": "user", "content": "check tun"},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]
    legacy_ctx.message_timestamps = [1000.0, 1026.5]
    legacy_ctx.message_costs = [0.0, 0.0]
    legacy_items = HistoryView(legacy_ctx)[0:10]
    legacy_asst = [m for m in legacy_items if m["role"] == "assistant"][0]
    assert legacy_asst["duration_ms"] == pytest.approx(26500.0, rel=1e-3)







