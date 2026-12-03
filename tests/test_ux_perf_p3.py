"""P3 performance & UX tests: shell cache, cross-bucket session search, fork, and Jev settings API."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from codelet.persistence import session as sess_mod
from codelet.tools import bash_tool
from codelet.web.server import create_app


def test_resolve_shell_caches_by_env(monkeypatch):
    bash_tool._SHELL_CACHE.clear()
    calls = {"n": 0}
    orig_which = bash_tool.shutil.which

    def fake_which(name):
        calls["n"] += 1
        return orig_which(name)

    monkeypatch.setattr(bash_tool.shutil, "which", fake_which)
    monkeypatch.setenv("CODELET_SHELL", "pwsh")
    r1 = bash_tool.resolve_shell()
    r2 = bash_tool.resolve_shell()
    assert r1 == r2
    assert calls["n"] == 1

    # Changing CODELET_SHELL bypasses previous key cleanly.
    monkeypatch.setenv("CODELET_SHELL", "cmd")
    r3 = bash_tool.resolve_shell()
    assert r3[0] in ("cmd", "sh")


def test_session_search_and_fork_and_decision_settings_api(tmp_path: Path, monkeypatch):
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(sess_mod, "SESSION_DIR", sess_dir)
    import codelet.web.server as srv_mod
    monkeypatch.setattr(srv_mod, "load_session", lambda sid: sess_mod.load_session(sid, sess_dir))

    # Write a fake session snapshot with searchable messages and notes.
    sid = "sess-search-1"
    snap = {
        "id": sid,
        "title": "Alpha Session",
        "messages": [
            {"role": "user", "content": "Investigate quantum_flux calibration issue"},
            {"role": "assistant", "content": [{"type": "text", "text": "Found root cause in flux.py"}]},
        ],
        "message_timestamps": [1733000000.0, 1733000060.0],
        "message_costs": [0.0, 0.01],
        "plugin_notes": [
            {"ts": 1733000100.0, "text": "nightly-check completed with zero errors", "level": "info", "source": "ops"}
        ],
    }
    (sess_dir / f"{sid}.json").write_text(json.dumps(snap), encoding="utf-8")

    # Point user settings file to tmp_path so tests never touch ~/.codelet/settings.json
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "profile": "zenmux",
        "profiles": {
            "zenmux": {
                "provider": "openai",
                "base_url": "https://zenmux.ai/api/v1",
                "api_key": "sk-test-zenmux-9999",
            }
        }
    }), encoding="utf-8")
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)

    monkeypatch.chdir(tmp_path)
    app = create_app()
    client = TestClient(app)

    # 1. Search hits message text and plugin notes across transcript
    r = client.get(f"/api/sessions/{sid}/search", params={"q": "quantum_flux"})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert "quantum_flux" in body["matches"][0]["snippet"]

    r_note = client.get(f"/api/sessions/{sid}/search", params={"q": "nightly-check"})
    assert r_note.status_code == 200
    assert r_note.json()["total"] == 1

    # 2. Fork creates a brand-new session copy
    r_fork = client.post(f"/api/sessions/{sid}/fork", json={"up_to_message": 1})
    assert r_fork.status_code == 200
    fork_data = r_fork.json()
    assert fork_data["ok"] is True
    new_id = fork_data["session_id"]
    assert new_id != sid
    forked_snap = sess_mod.load_session(new_id, sess_dir)
    assert len(forked_snap["messages"]) == 1
    assert "(fork)" in forked_snap["title"]

    # 3. Decision model settings GET & POST
    r_get = client.get("/api/settings")
    assert r_get.status_code == 200
    assert "decision_model" in r_get.json()

    r_save = client.post("/api/settings/decision-model", json={
        "enabled": True,
        "source": "profile",
        "profile_name": "zenmux",
        "model": "typesafe/jev-1.14",
        "protocol": "auto",
        "confidence_threshold": 0.85,
        "features": {"intent_router": True, "dynamic_effort": True, "safe_readonly_bash": False},
    })
    assert r_save.status_code == 200
    saved = r_save.json()
    assert saved["ok"] is True
    assert saved["decision_model"]["enabled"] is True
    assert saved["decision_model"]["model"] == "typesafe/jev-1.14"
    assert saved["decision_model"]["api_key_configured"] is True
    assert saved["decision_model"]["features"]["safe_readonly_bash"] is False


def test_group_transcript_buckets_keeps_cross_midnight_turn_together():
    from datetime import datetime
    from codelet.web.server import _group_transcript_buckets

    t_user = datetime(2026, 12, 2, 23, 59, 55).timestamp()
    t_asst = datetime(2026, 12, 3, 0, 0, 8).timestamp()
    t_next = datetime(2026, 12, 3, 0, 5, 0).timestamp()
    msgs = [
        {"role": "user", "text": "late night question", "ts": t_user},
        {"role": "assistant", "text": "reply after midnight", "ts": t_asst},
        {"role": "user", "text": "morning follow-up", "ts": t_next},
    ]
    buckets = _group_transcript_buckets(msgs, "day")
    assert len(buckets) == 2
    assert buckets[0]["key"] == "2026-12-02"
    assert buckets[0]["start_idx"] == 0 and buckets[0]["end_idx"] == 2
    assert buckets[1]["key"] == "2026-12-03"
    assert buckets[1]["start_idx"] == 2 and buckets[1]["end_idx"] == 3


def test_completed_todo_batches_archived_capped_at_5_and_persisted(tmp_path: Path):
    from codelet.agent_loop import AgentLoop
    from codelet.config import Config
    from codelet.llm.base import LLMClient, LLMResponse
    from codelet.persistence.session import SessionStore, load_session, restore_into
    from codelet.tools.todo_write import Todo

    class _NoopClient(LLMClient):
        def chat(self, **kwargs):
            return LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")

    agent = AgentLoop(Config(), client=_NoopClient(), workspace=tmp_path)
    # Archive 7 completed batches -> only newest 5 are retained.
    for i in range(7):
        agent.todo_store.replace([Todo(content=f"batch-{i}-a", status="completed"), Todo(content=f"batch-{i}-b", status="completed")])
        assert agent.todo_store.archive_completed() == 2
        assert agent.todo_store.todos == []

    assert len(agent.todo_store.completed_history) == 5
    assert agent.todo_store.completed_history[0]["items"][0]["content"] == "batch-6-a"
    assert agent.todo_store.completed_history[-1]["items"][0]["content"] == "batch-2-a"

    # Persist to disk and restore into a brand-new AgentLoop.
    store = SessionStore("todo-hist-1", base_dir=tmp_path)
    store.record(agent)
    snap = load_session("todo-hist-1", base_dir=tmp_path)
    restored = AgentLoop(Config(), client=_NoopClient(), workspace=tmp_path)
    restore_into(restored, snap)
    assert restored.todo_store.todos == []
    assert len(restored.todo_store.completed_history) == 5
    assert restored.todo_store.completed_history[0]["items"][0]["content"] == "batch-6-a"
