"""Tests for append-only session archive JSONL, mtime caches, and resumed pagination."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.llm.base import LLMClient, LLMResponse
from codelet.persistence.session import (
    SessionStore,
    archive_path,
    delete_session,
    list_sessions,
    load_session,
    restore_into,
)
from codelet.plugins.builtin.cockpit import CockpitStore
from codelet.web.server import RESUME_PAGE_SIZE, create_app


class _StubClient(LLMClient):
    provider_name = "abstract"

    def chat(self, *, messages, system, tools, model, max_tokens=8192, **kw) -> LLMResponse:
        return LLMResponse(text_blocks=["ok"])


def test_archive_sidecar_is_append_only_and_hydrates_on_load(tmp_path: Path):
    sess_dir = tmp_path / "sessions"
    agent = AgentLoop(config=Config(stream=False), client=_StubClient(), workspace=tmp_path)
    agent.context.add_user_message("seed prompt")
    agent.context.add_assistant_message([{"type": "text", "text": "reply 1"}])
    agent.context.archived_messages = [
        {"role": "user", "content": "old q1"},
        {"role": "assistant", "content": [{"type": "text", "text": "old a1"}]},
    ]
    agent.context.archived_timestamps = [100.0, 101.0]
    agent.context.archived_costs = [0.0, 0.012]

    store = SessionStore(session_id="sess-arch", base_dir=sess_dir)
    json_path = store.record(agent)
    arch_file = archive_path("sess-arch", sess_dir)

    assert arch_file.is_file()
    raw_main = json.loads(json_path.read_text(encoding="utf-8"))
    # Main snapshot stays lean: archived_messages are NOT duplicated inline.
    assert "archived_messages" not in raw_main
    assert raw_main["archived_count"] == 2

    # Appending 1 more archived message writes only the delta line.
    agent.context.archived_messages.append({"role": "user", "content": "old q2"})
    agent.context.archived_timestamps.append(102.0)
    agent.context.archived_costs.append(0.0)
    store.record(agent)
    lines = [ln for ln in arch_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3

    # load_session() + restore_into() hydrate archived history transparently.
    snap = load_session("sess-arch", base_dir=sess_dir)
    assert len(snap["archived_messages"]) == 3
    assert snap["archived_costs"][1] == 0.012

    agent2 = AgentLoop(config=Config(stream=False), client=_StubClient(), workspace=tmp_path)
    restore_into(agent2, snap)
    assert len(agent2.context.archived_messages) == 3
    assert agent2.context.archived_costs[1] == 0.012

    # delete_session removes both .json and .archive.jsonl
    delete_session("sess-arch", base_dir=sess_dir)
    assert not json_path.exists()
    assert not arch_file.exists()


def test_list_sessions_uses_mtime_cache(tmp_path: Path, monkeypatch):
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    p = sess_dir / "s1.json"
    p.write_text(json.dumps({
        "id": "s1",
        "summary": "hello",
        "updated_at": "2026-12-01T10:00:00",
        "messages": [{"role": "user", "content": "hi"}],
    }), encoding="utf-8")

    reads = 0
    orig_read_text = Path.read_text

    def _counting_read(self, *args, **kwargs):
        nonlocal reads
        if self == p:
            reads += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read)
    r1 = list_sessions(sess_dir)
    r2 = list_sessions(sess_dir)
    assert len(r1) == 1 and len(r2) == 1
    assert reads == 1  # second call served entirely from mtime+size cache


def test_cockpit_store_summary_caches_until_new_record(tmp_path: Path):
    store = CockpitStore(tmp_path / "cockpit_usage.jsonl")
    store.record({"model": "m1", "input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.01})
    s1 = store.summary()
    assert s1["all_time"]["calls"] == 1
    assert getattr(store, "_summary_cache", None) is not None

    # Second call uses cache; recording a new call invalidates cache immediately
    s2 = store.summary()
    assert s2["all_time"]["calls"] == 1
    store.record({"model": "m1", "input_tokens": 2000, "output_tokens": 200, "cost_usd": 0.02})
    s3 = store.summary()
    assert s3["all_time"]["calls"] == 2


def test_web_resumed_paginates_large_session_and_loads_older_via_api(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    import codelet.agent_loop as agent_loop_mod
    import codelet.persistence.session as sess_mod
    import codelet.web.server as server_mod
    sess_dir = tmp_path / ".codelet" / "sessions"
    monkeypatch.setattr(sess_mod, "SESSION_DIR", sess_dir)
    monkeypatch.setattr(server_mod, "_user_settings_file", lambda: tmp_path / ".codelet" / "settings.json")
    monkeypatch.setattr(server_mod, "build_client", lambda cfg: _StubClient())
    monkeypatch.setattr(agent_loop_mod, "build_client", lambda cfg: _StubClient())

    # Create a 20-exchange (40 UI messages) session on disk
    agent = AgentLoop(config=Config(stream=False), client=_StubClient(), workspace=tmp_path)
    for i in range(20):
        agent.context.add_user_message(f"question {i}")
        agent.context.add_assistant_message([{"type": "text", "text": f"answer {i}"}])
    store = SessionStore(session_id="big-sess", base_dir=sess_dir)
    store.record(agent)

    app = create_app(auto_refresh=False)
    tc = TestClient(app)

    with tc.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "resume", "id": "big-sess"})
        resumed = ws.receive_json()
        assert resumed["type"] == "resumed"
        assert resumed["total_messages"] == 40
        assert len(resumed["messages"]) == RESUME_PAGE_SIZE
        assert resumed["has_older"] is True
        assert resumed["loaded_start"] == 40 - RESUME_PAGE_SIZE
        # Drain todos, telemetry, cockpit
        for _ in range(3):
            ws.receive_json()

    # Load older batch via REST pagination endpoint
    older = tc.get(f"/api/sessions/big-sess/messages?before={resumed['loaded_start']}&limit=25").json()
    assert older["loaded_start"] == 0
    assert older["has_older"] is False
    assert len(older["messages"]) == 40 - RESUME_PAGE_SIZE
    assert older["messages"][0]["text"] == "question 0"


def test_directory_bundle_plugin_forwards_setup_app_and_grouped_schema(tmp_path: Path):
    from codelet.plugins.loader import _load_from_dir, _normalize_settings_schema

    # 1) Hybrid directory bundle (plugin.py with setup_app + skills/*.md)
    hybrid = tmp_path / "hybrid-ops"
    (hybrid / "skills").mkdir(parents=True)
    (hybrid / "skills" / "demo.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n", encoding="utf-8")
    (hybrid / "plugin.py").write_text(
        "class HybridOps:\n"
        "    name = 'hybrid-ops'\n"
        "    description = 'hybrid'\n"
        "    settings_schema = [\n"
        "        {'key': 'a', 'label': 'A', 'type': 'string', 'group': 'Basic'},\n"
        "        {'key': 'b', 'label': 'B', 'type': 'boolean', 'section': 'Advanced', 'collapsed': True, 'group_description': 'Extra'},\n"
        "    ]\n"
        "    def __init__(self):\n"
        "        self.app_called = False\n"
        "    def setup(self, ctx): pass\n"
        "    def setup_app(self, app): self.app_called = True\n"
        "PLUGIN = HybridOps()\n",
        encoding="utf-8",
    )
    loaded = _load_from_dir(hybrid)
    assert loaded is not None
    assert hasattr(loaded, "setup_app")
    loaded.setup_app(None)
    assert loaded._inner.app_called is True

    norm = _normalize_settings_schema(loaded.settings_schema)
    assert norm[0]["group"] == "Basic"
    assert norm[1]["group"] == "Advanced"
    assert norm[1]["collapsed"] is True
    assert norm[1]["group_description"] == "Extra"

    # 2) Pure skill pack must NOT falsely claim setup_app
    pure = tmp_path / "pure-skills"
    (pure / "skills").mkdir(parents=True)
    (pure / "skills" / "only.md").write_text("---\nname: only\ndescription: d\n---\nbody\n", encoding="utf-8")
    loaded_pure = _load_from_dir(pure)
    assert loaded_pure is not None
    assert not hasattr(loaded_pure, "setup_app")
