"""Tests for codelet Desktop backend extensions (health, token auth, shutdown)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from codelet.web.server import DESKTOP_COOKIE, create_app


def test_health_endpoint_browser_mode():
    app = create_app(auto_refresh=False)
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["desktop"] is False
    assert isinstance(body["pid"], int)
    assert body["cwd"]


def test_browser_mode_has_no_token_restriction():
    app = create_app(auto_refresh=False)
    client = TestClient(app)
    assert client.get("/").status_code == 200
    assert client.get("/api/profile").status_code == 200


def test_desktop_token_protects_api_and_index_but_allows_health():
    tok = "secret-desktop-token-123"
    app = create_app(auto_refresh=False, desktop_token=tok)
    client = TestClient(app)

    # /api/health is always accessible for Electron readiness polling
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["desktop"] is True

    # Without token: index and API endpoints return 403
    assert client.get("/").status_code == 403
    assert client.get("/api/profile").status_code == 403
    assert client.get("/api/sessions").status_code == 403
    assert client.post("/api/shutdown").status_code == 403

    # Wrong token is also rejected
    assert client.get("/api/profile", headers={"X-Codelet-Token": "wrong"}).status_code == 403

    # Valid header unlocks API
    ok_hdr = client.get("/api/profile", headers={"X-Codelet-Token": tok})
    assert ok_hdr.status_code == 200

    # Entry URL /?desktop_token=<tok> sets HttpOnly cookie and redirects to /
    entry = client.get(f"/?desktop_token={tok}", follow_redirects=False)
    assert entry.status_code == 302
    assert entry.headers["location"] == "/"
    assert entry.cookies.get(DESKTOP_COOKIE) == tok

    # Subsequent requests using the cookie succeed without repeating the query param
    assert client.get("/").status_code == 200
    assert client.get("/api/profile").status_code == 200


def test_desktop_token_protects_websocket():
    tok = "ws-secret-token-456"
    app = create_app(auto_refresh=False, desktop_token=tok)
    client = TestClient(app)

    # Rejects unauthenticated websocket
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws"):
            pass
    assert exc.value.code == 1008

    # Accepts authenticated websocket via header or cookie
    with client.websocket_connect("/ws", headers={"X-Codelet-Token": tok}) as ws:
        frame = ws.receive_json()
        assert frame["type"] == "profile"


def test_shutdown_disposes_active_plugins(monkeypatch):
    from codelet.plugins.loader import AppliedPlugins

    tok = "shutdown-tok"
    app = create_app(auto_refresh=False, desktop_token=tok)
    client = TestClient(app)

    exited = []
    monkeypatch.setattr("os._exit", lambda code: exited.append(code))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class _SyncThread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr("threading.Thread", _SyncThread)

    dispose_calls = []
    orig_dispose = AppliedPlugins.dispose_all

    def _spy_dispose(self, registry=None):
        dispose_calls.append(len(self.handles))
        return orig_dispose(self, registry)

    monkeypatch.setattr(AppliedPlugins, "dispose_all", _spy_dispose)

    with client.websocket_connect("/ws", headers={"X-Codelet-Token": tok}) as ws:
        ws.receive_json()
        r = client.post("/api/shutdown", headers={"X-Codelet-Token": tok})
        assert r.status_code == 200
        assert r.json() == {"status": "shutting down"}

    assert len(dispose_calls) >= 1
    assert exited == [0]


def test_settings_apply_masks_secret_and_never_writes_plaintext_key(tmp_path, monkeypatch):
    import json
    import os

    fake_settings = tmp_path / "settings.json"
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")
    monkeypatch.delenv("CODELET_TEST_SECRET_KEY", raising=False)

    tok = "settings-tok-789"
    app = create_app(auto_refresh=False, desktop_token=tok)
    client = TestClient(app)

    # Guarded by desktop token
    assert client.get("/api/settings").status_code == 403
    assert client.post("/api/settings/apply", json={}).status_code == 403

    hdrs = {"X-Codelet-Token": tok}
    res = client.post(
        "/api/settings/apply",
        headers=hdrs,
        json={
            "profile": "myrelay",
            "provider": "openai",
            "base_url": "https://example.invalid/v1",
            "model": "gpt-4.1-mini",
            "api_key_env": "CODELET_TEST_SECRET_KEY",
            "api_key": "sk-super-secret-value-9876",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["active_profile"] == "myrelay"
    assert body["api_key_configured"] is True
    # Raw key must NEVER appear in API responses or on disk
    assert "sk-super-secret-value-9876" not in json.dumps(body)
    assert body["api_key_preview"] == "sk-••••9876"

    saved_text = fake_settings.read_text(encoding="utf-8")
    assert "sk-super-secret-value-9876" not in saved_text
    saved = json.loads(saved_text)
    assert saved["profile"] == "myrelay"
    assert saved["profiles"]["myrelay"]["base_url"] == "https://example.invalid/v1"
    assert saved["profiles"]["myrelay"]["api_key_env"] == "CODELET_TEST_SECRET_KEY"
    assert "api_key" not in saved["profiles"]["myrelay"]
    assert os.environ.get("CODELET_TEST_SECRET_KEY") == "sk-super-secret-value-9876"

    # Clear key removes in-memory env var
    clr = client.post(
        "/api/settings/apply",
        headers=hdrs,
        json={
            "profile": "myrelay",
            "provider": "openai",
            "base_url": "https://example.invalid/v1",
            "model": "gpt-4.1-mini",
            "api_key_env": "CODELET_TEST_SECRET_KEY",
            "clear_api_key": True,
        },
    )
    assert clr.status_code == 200
    assert "CODELET_TEST_SECRET_KEY" not in os.environ
    assert clr.json()["profiles"]["myrelay"]["api_key_configured"] is False

    # Delete profile
    dl = client.post("/api/settings/apply", headers=hdrs, json={"delete_profile": "myrelay"})
    assert dl.status_code == 200
    assert "myrelay" not in json.loads(fake_settings.read_text(encoding="utf-8")).get("profiles", {})


def test_settings_test_endpoint_missing_key():
    app = create_app(auto_refresh=False)
    client = TestClient(app)
    r = client.post(
        "/api/settings/test",
        json={
            "provider": "openai",
            "base_url": "https://example.invalid/v1",
            "api_key_env": "NON_EXISTENT_TEST_KEY_XYZ",
            "api_key": "",
        },
    )
    assert r.status_code == 200
    # Either reports missing key or uses active fallback; must never 500
    assert "ok" in r.json()


def test_profile_custom_model_directory_and_display_names(tmp_path, monkeypatch):
    import json

    fake_settings = tmp_path / "settings.json"
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")
    monkeypatch.setenv("CODELET_DIR_KEY", "sk-dir-test-1234")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    res = client.post(
        "/api/settings/apply",
        json={
            "profile": "relay1",
            "provider": "openai",
            "base_url": "https://relay.example.com/v1",
            "model": "deepseek-flash",
            "api_key_env": "CODELET_DIR_KEY",
            "models": [
                {"id": "deepseek-flash", "display_name": "DeepSeek-V4.1-Flash"},
                {"id": "deepseek-v4-pro", "display_name": "DeepSeek-V4-Pro"},
            ],
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["profiles"]["relay1"]["models"] == [
        {"id": "deepseek-flash", "display_name": "DeepSeek-V4.1-Flash"},
        {"id": "deepseek-v4-pro", "display_name": "DeepSeek-V4-Pro"},
    ]

    # /api/profile reflects custom display names & ordering
    prof = client.get("/api/profile").json()
    assert prof["models"][:2] == ["deepseek-flash", "deepseek-v4-pro"]
    by_id = {m["id"]: m for m in prof["model_catalog"]}
    assert by_id["deepseek-flash"]["display_name"] == "DeepSeek-V4.1-Flash"
    assert by_id["deepseek-flash"]["custom"] is True
    assert by_id["deepseek-v4-pro"]["display_name"] == "DeepSeek-V4-Pro"

    saved = json.loads(fake_settings.read_text(encoding="utf-8"))
    assert len(saved["profiles"]["relay1"]["models"]) == 2


def test_discover_models_reads_relay_docs_with_configured_llm(monkeypatch):
    from codelet.llm.base import LLMResponse
    from codelet.web.server import _parse_discovered_models, _strip_html_to_text

    # Helper unit checks
    assert "Hello" in _strip_html_to_text("<html><script>bad()</script><body><p>Hello</p></body></html>")
    assert "bad()" not in _strip_html_to_text("<html><script>bad()</script><body><p>Hello</p></body></html>")
    parsed = _parse_discovered_models('```json\n{"models":[{"id":"m1","display_name":"Model One"}]}\n```')
    assert parsed == [{"id": "m1", "display_name": "Model One"}]

    # Mock httpx.AsyncClient to return relay HTML docs + /models list
    class _FakeResp:
        def __init__(self, status_code, text="", json_data=None):
            self.status_code = status_code
            self.text = text
            self._json = json_data

        def json(self):
            return self._json

    class _FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            if url.endswith("/v1/models"):
                return _FakeResp(200, '{"data":[{"id":"deepseek-flash"}]}', {"data": [{"id": "deepseek-flash"}]})
            return _FakeResp(
                200,
                "<html><body><h1>Supported Models</h1><p>deepseek-flash (DeepSeek-V4.1-Flash), deepseek-v4-pro (DeepSeek-V4-Pro)</p></body></html>",
            )

    class _FakeLLMClient:
        def chat(self, **kw):
            return LLMResponse(
                text_blocks=[
                    '{"models":[{"id":"deepseek-flash","display_name":"DeepSeek-V4.1-Flash"},{"id":"deepseek-v4-pro","display_name":"DeepSeek-V4-Pro"}]}'
                ]
            )

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr("codelet.web.server.build_client", lambda cfg: _FakeLLMClient())

    app = create_app(auto_refresh=False)
    client = TestClient(app)
    r = client.post(
        "/api/settings/discover-models",
        json={
            "provider": "openai",
            "base_url": "https://my-relay.example/v1",
            "model": "deepseek-flash",
            "api_key": "sk-test-relay-1234",
            "use_llm": True,
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["models"] == [
        {"id": "deepseek-flash", "display_name": "DeepSeek-V4.1-Flash"},
        {"id": "deepseek-v4-pro", "display_name": "DeepSeek-V4-Pro"},
    ]
    assert data["source"] in ("docs+api", "docs", "llm+api")


def test_sessions_grouped_by_workspace_folder(tmp_path, monkeypatch):
    import json
    from codelet.persistence.session import list_sessions_by_workspace

    sessions_dir = tmp_path / "global_sessions"
    sessions_dir.mkdir()
    ws_a = tmp_path / "proj_alpha"
    ws_b = tmp_path / "proj_beta"
    ws_a.mkdir()
    ws_b.mkdir()

    (sessions_dir / "s1.json").write_text(json.dumps({
        "id": "s1",
        "workspace": str(ws_a),
        "summary": "Alpha task 1",
        "updated_at": "2026-11-27T10:00:00",
        "messages": [{"role": "user", "content": "hi"}],
    }), encoding="utf-8")
    (sessions_dir / "s2.json").write_text(json.dumps({
        "id": "s2",
        "workspace": str(ws_b),
        "summary": "Beta task 1",
        "updated_at": "2026-11-27T11:00:00",
        "messages": [{"role": "user", "content": "yo"}],
    }), encoding="utf-8")

    groups = list_sessions_by_workspace(base_dir=sessions_dir, current_workspace=ws_a)
    assert len(groups) == 2
    assert groups[0]["name"] == "proj_alpha"
    assert groups[0]["is_current"] is True
    assert [x["id"] for x in groups[0]["sessions"]] == ["s1"]
    assert groups[1]["name"] == "proj_beta"
    assert groups[1]["is_current"] is False
    assert [x["id"] for x in groups[1]["sessions"]] == ["s2"]


def test_cockpit_historical_session_inspection(tmp_path, monkeypatch):
    import json

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "hist-1").with_suffix(".json").write_text(json.dumps({
        "id": "hist-1",
        "workspace": str(tmp_path),
        "summary": "Review parser edge cases",
        "system_prompt": "You are codelet.",
        "permission_mode": "plan",
        "messages": [
            {"role": "user", "content": "Inspect parser.py"},
            {"role": "assistant", "content": "Looks clean!"},
        ],
        "telemetry": {"input_tokens": 1200, "output_tokens": 350, "cost_usd": 0.012, "calls": 2},
    }), encoding="utf-8")

    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", sessions_dir)
    app = create_app(auto_refresh=False)
    client = TestClient(app)

    r = client.get("/api/cockpit?session_id=hist-1")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["viewing_history"] is True
    assert body["session_id"] == "hist-1"
    assert body["session_title"] == "Review parser edge cases"
    assert body["mode"] == "plan"
    assert body["cache"]["total_calls"] == 2
    assert body["context"]["used"] > 0


def test_per_workspace_persistence_plugins_tools_skills_and_ui_state(tmp_path, monkeypatch):
    ws_a = tmp_path / "ws_alpha"
    ws_b = tmp_path / "ws_beta"
    ws_a.mkdir()
    ws_b.mkdir()

    states_file = tmp_path / "workspace_states.json"
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: states_file)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.chdir(ws_a)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # First session in ws_a: enable a plugin, disable a tool & skill, save fold UI state
    with client.websocket_connect("/ws") as ws:
        # Drain initial handshake frames
        init_frames = [ws.receive_json() for _ in range(8)]
        init_tools = next(f for f in init_frames if f["type"] == "tools")["tools"]
        init_skills = next(f for f in init_frames if f["type"] == "skills")["skills"]
        sample_tool = init_tools[0]["name"]
        sample_skill = init_skills[0]["name"] if init_skills else None

        ws.send_json({"type": "set_plugin_enabled", "name": "rag", "enabled": True})
        # Drain emitted frames until cockpit
        while True:
            f = ws.receive_json()
            if f["type"] == "cockpit":
                break

        ws.send_json({"type": "set_tool_enabled", "name": sample_tool, "enabled": False})
        assert ws.receive_json()["type"] == "tools"

        if sample_skill:
            ws.send_json({"type": "set_skill_enabled", "name": sample_skill, "enabled": False})
            assert ws.receive_json()["type"] == "skills"

        ws.send_json({
            "type": "set_ui_state",
            "nav_open": {"nav-sessions": False, "nav-plugins": True},
            "ws_groups_open": {str(ws_a).lower(): False},
        })

    # Reopen (new WS connection in ws_a): must restore plugin, disabled tool/skill, and UI fold state!
    with client.websocket_connect("/ws") as ws:
        frames = [ws.receive_json() for _ in range(8)]
        ws_frame = next(f for f in frames if f["type"] == "workspace")
        plugins_frame = next(f for f in frames if f["type"] == "plugins")["plugins"]
        tools_frame = next(f for f in frames if f["type"] == "tools")["tools"]
        skills_frame = next(f for f in frames if f["type"] == "skills")["skills"]

        assert any(p["name"] == "rag" and p["enabled"] for p in plugins_frame)
        assert any(t["name"] == sample_tool and t["enabled"] is False for t in tools_frame)
        if sample_skill:
            assert any(s["name"] == sample_skill and s["enabled"] is False for s in skills_frame)
        assert ws_frame["ui_state"]["nav_open"]["nav-sessions"] is False
        assert ws_frame["ui_state"]["ws_groups_open"][str(ws_a).lower()] is False

    # Open in ws_b: unseen workspace inherits built-in plugin defaults (rag enabled),
    # while per-workspace tools and ui_state stay isolated from ws_a; explicitly
    # disabling rag in ws_b stays scoped to ws_b without turning it off in ws_a.
    monkeypatch.chdir(ws_b)
    with client.websocket_connect("/ws") as ws:
        frames = [ws.receive_json() for _ in range(8)]
        ws_frame = next(f for f in frames if f["type"] == "workspace")
        plugins_frame = next(f for f in frames if f["type"] == "plugins")["plugins"]
        tools_frame = next(f for f in frames if f["type"] == "tools")["tools"]

        assert any(p["name"] == "rag" and p["enabled"] is True for p in plugins_frame)
        assert any(t["name"] == sample_tool and t["enabled"] is True for t in tools_frame)
        assert ws_frame["ui_state"] == {}

        ws.send_json({"type": "set_plugin_enabled", "name": "rag", "enabled": False})
        while True:
            f = ws.receive_json()
            if f["type"] == "cockpit":
                break

    monkeypatch.chdir(ws_a)
    with client.websocket_connect("/ws") as ws:
        frames = [ws.receive_json() for _ in range(8)]
        plugins_frame = next(f for f in frames if f["type"] == "plugins")["plugins"]
        assert any(p["name"] == "rag" and p["enabled"] is True for p in plugins_frame)


def test_persists_selected_model_and_thinking_effort(tmp_path, monkeypatch):
    ws_a = tmp_path / "ws_model_a"
    ws_b = tmp_path / "ws_model_b"
    ws_a.mkdir()
    ws_b.mkdir()

    states_file = tmp_path / "workspace_states.json"
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: states_file)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.chdir(ws_a)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Pick a specific model & thinking effort in ws_a
    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_model", "model": "anthropic/claude-opus-4.5"})
        p1 = ws.receive_json()
        assert p1["type"] == "profile" and p1["model"] == "anthropic/claude-opus-4.5"
        assert ws.receive_json()["type"] == "cockpit"

        ws.send_json({"type": "set_effort", "effort": "high"})
        p2 = ws.receive_json()
        assert p2["type"] == "profile" and p2["reasoning_effort"] == "high"
        assert ws.receive_json()["type"] == "cockpit"

        ws.send_json({"type": "set_mode", "mode": "auto"})
        p3 = ws.receive_json()
        assert p3["type"] == "profile" and p3["mode"] == "auto"
        assert ws.receive_json()["type"] == "cockpit"

    # Reconnect in ws_a -> must remember model, reasoning_effort, and execution mode
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "profile"
        assert first["model"] == "anthropic/claude-opus-4.5"
        assert first["reasoning_effort"] == "high"
        assert first["mode"] == "auto"

    # Brand new ws_b inherits the last-used defaults, and can override independently
    monkeypatch.chdir(ws_b)
    with client.websocket_connect("/ws") as ws:
        first_b = ws.receive_json()
        assert first_b["type"] == "profile"
        assert first_b["model"] == "anthropic/claude-opus-4.5"
        assert first_b["reasoning_effort"] == "high"
        assert first_b["mode"] == "auto"
        for _ in range(7):
            ws.receive_json()
        ws.send_json({"type": "set_model", "model": "deepseek/deepseek-v4"})
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "set_effort", "effort": "low"})
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "plan"})
        ws.receive_json()
        ws.receive_json()

    # Returning to ws_a still restores ws_a's own remembered model, effort & mode
    monkeypatch.chdir(ws_a)
    with client.websocket_connect("/ws") as ws:
        first_a2 = ws.receive_json()
        assert first_a2["type"] == "profile"
        assert first_a2["model"] == "anthropic/claude-opus-4.5"
        assert first_a2["reasoning_effort"] == "high"
        assert first_a2["mode"] == "auto"


def test_transcript_groups_multi_step_tools_and_thinking_before_final_answer():
    from codelet.web.server import _transcript

    messages = [
        {"role": "user", "content": "Check repo"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "First read README"},
                {"type": "text", "text": "Let me inspect README first."},
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "README.md"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "# codelet", "is_error": False},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t2", "name": "bash", "input": {"command": "pytest -q"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t2", "content": "354 passed", "is_error": False},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "All checks passed"},
                {"type": "text", "text": "Everything looks healthy!"},
            ],
        },
    ]

    grouped = _transcript(messages)
    assert len(grouped) == 2
    assert grouped[0]["role"] == "user"
    assert grouped[0]["text"] == "Check repo"

    asst = grouped[1]
    assert asst["role"] == "assistant"
    assert asst["text"] == "Everything looks healthy!"
    assert asst["tools"] == ["read_file", "bash"]
    step_types = [s["type"] for s in asst["steps"]]
    assert step_types == ["thinking", "note", "tool", "tool", "thinking"]
    assert asst["steps"][2]["name"] == "read_file"
    assert asst["steps"][2]["output"] == "# codelet"
    assert asst["steps"][3]["name"] == "bash"
    assert asst["steps"][3]["output"] == "354 passed"


def test_cockpit_recognizes_active_resumed_session_as_live(tmp_path, monkeypatch):
    import json

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    sid = "sess-main-live"
    (sessions_dir / f"{sid}.json").write_text(json.dumps({
        "id": sid,
        "workspace": str(tmp_path),
        "summary": "main",
        "system_prompt": "You are codelet.",
        "permission_mode": "ask",
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ],
        "telemetry": {"input_tokens": 500, "output_tokens": 120, "cost_usd": 0.005, "calls": 1},
    }), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", sessions_dir)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        # Drain initial handshake frames
        for _ in range(8):
            ws.receive_json()

        # Resume `main` -> should emit resumed + todos + telemetry + live cockpit frame with session_id == sid
        ws.send_json({"type": "resume", "id": sid})
        f1 = ws.receive_json()
        assert f1["type"] == "resumed" and f1["id"] == sid
        frames = [ws.receive_json() for _ in range(3)]
        by_type = {f["type"]: f for f in frames}
        assert "telemetry" in by_type
        assert by_type["telemetry"]["session"]["input_tokens"] == 500
        assert by_type["telemetry"]["session"]["output_tokens"] == 120
        f_ck = by_type["cockpit"]
        assert f_ck["session_id"] == sid
        assert f_ck["viewing_history"] is False

        # Querying /api/cockpit?session_id=<sid> while active MUST return live (not viewing_history)
        r = client.get(f"/api/cockpit?session_id={sid}")
        assert r.status_code == 200
        body = r.json()
        assert body["session_id"] == sid
        assert body["viewing_history"] is False


def test_settings_general_and_plugin_config_endpoints(tmp_path, monkeypatch):
    import json

    fake_settings = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # 1. GET /api/settings returns general defaults + plugins with declarative settings_schema
    init = client.get("/api/settings").json()
    assert "general" in init
    assert init["general"]["max_turns"] >= 1
    assert "plugins" in init
    plugins_by_name = {p["name"]: p for p in init["plugins"]}
    assert "rag" in plugins_by_name
    assert "cockpit" in plugins_by_name
    assert "sandbox" not in plugins_by_name
    rag_keys = [f["key"] for f in plugins_by_name["rag"]["settings_schema"]]
    assert "inject" in rag_keys and "top_k" in rag_keys

    # 2. POST /api/settings/general persists and hot-applies to active connections
    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()

        r_gen = client.post(
            "/api/settings/general",
            json={
                "language": "en",
                "close_behavior": "quit",
                "max_turns": 45,
                "max_tokens": 16384,
                "context_window": 256000,
                "compact_threshold_ratio": 0.8,
                "compact_keep_recent": 8,
                "models_auto_refresh": False,
                "models_cache_ttl": 3600,
            },
        )
        assert r_gen.status_code == 200
        gen_body = r_gen.json()
        assert gen_body["ok"] is True
        assert gen_body["version"]
        assert gen_body["general"]["language"] == "en"
        assert gen_body["general"]["close_behavior"] == "quit"
        assert gen_body["general"]["max_turns"] == 45
        assert gen_body["general"]["max_tokens"] == 16384
        assert gen_body["general"]["context_window"] == 256000
        assert gen_body["general"]["compact_threshold_ratio"] == 0.8
        assert gen_body["general"]["compact_keep_recent"] == 8
        assert gen_body["general"]["models_auto_refresh"] is False
        assert gen_body["general"]["models_cache_ttl"] == 3600

        saved = json.loads(fake_settings.read_text(encoding="utf-8"))
        assert saved["language"] == "en"
        assert saved["close_behavior"] == "quit"
        assert saved["max_turns"] == 45
        assert saved["models_cache_ttl_seconds"] == 3600

        # 3. Enable `rag`, then POST /api/settings/plugin -> persists & hot-reloads active plugin
        ws.send_json({"type": "set_plugin_enabled", "name": "rag", "enabled": True})
        # Drain plugin enable response frames (plugins/tools/skills/commands/cockpit)
        seen_plugins = False
        for _ in range(6):
            frame = ws.receive_json()
            if frame.get("type") == "plugins":
                seen_plugins = True
                break
        assert seen_plugins

        r_pl = client.post(
            "/api/settings/plugin",
            json={"name": "rag", "config": {"inject": True, "top_k": 5}},
        )
        assert r_pl.status_code == 200
        pl_body = r_pl.json()
        assert pl_body["ok"] is True
        assert pl_body["reloaded"] is True
        rag_entry = next(p for p in pl_body["plugins"] if p["name"] == "rag")
        assert rag_entry["config"]["inject"] is True
        assert rag_entry["config"]["top_k"] == 5

        saved2 = json.loads(fake_settings.read_text(encoding="utf-8"))
        assert saved2["plugins"]["config"]["rag"] == {"inject": True, "top_k": 5}

        # Reset plugin config back to defaults ({})
        r_reset = client.post("/api/settings/plugin", json={"name": "rag", "config": {}})
        assert r_reset.status_code == 200
        saved3 = json.loads(fake_settings.read_text(encoding="utf-8"))
        assert "rag" not in saved3.get("plugins", {}).get("config", {})


def test_custom_plugin_settings_schema_discovered_in_settings_view(tmp_path, monkeypatch):
    from codelet.plugins.loader import list_available_plugins

    plugin_dir = tmp_path / ".codelet" / "plugins"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "my_custom.py").write_text(
        'class _MyPlugin:\n'
        '    name = "my_custom"\n'
        '    description = "Custom plugin with settings"\n'
        '    settings_schema = [\n'
        '        {"key": "endpoint", "label": "Endpoint", "type": "string", "default": "https://example.com"},\n'
        '        {"key": "retries", "label": "Retries", "type": "number", "default": 3, "min": 0, "max": 10},\n'
        '    ]\n'
        '    def setup(self, ctx):\n'
        '        pass\n'
        'PLUGIN = _MyPlugin()\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    items = list_available_plugins({"config": {"my_custom": {"retries": 7}}})
    entry = next(p for p in items if p["name"] == "my_custom")
    assert entry["builtin"] is False
    assert [f["key"] for f in entry["settings_schema"]] == ["endpoint", "retries"]
    assert entry["config"] == {"retries": 7}


def test_gen_release_notes_categorizes_english_changes():
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "desktop" / "scripts" / "gen-release-notes.py"
    spec = importlib.util.spec_from_file_location("gen_release_notes", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    commits = [
        ("e65c091", "feat(settings): add About tab and language switcher"),
        ("e4f5a2b", "fix(llm): parse nested prompt_tokens_details cache write fields"),
        ("1234abc", "refactor(ui): simplify provider card layout"),
        ("8d1e6f9", "test: isolate global SESSION_DIR via conftest"),
    ]
    md = mod.build_release_notes("v0.1.4", "v0.1.3", commits)
    assert "## What's Changed in v0.1.4" in md
    assert "### ✨ New Features" in md
    assert "**settings**: Add About tab and language switcher (`e65c091`)" in md
    assert "### 🐛 Bug Fixes" in md
    assert "**llm**: Parse nested prompt_tokens_details cache write fields (`e4f5a2b`)" in md
    assert "### ⚡ Improvements" in md
    assert "**ui**: Simplify provider card layout (`1234abc`)" in md
    assert "### 📝 Docs & Tests" in md
    assert "### 📦 Downloads" in md
    assert "**Full Changelog**: https://github.com/muamuauh/codelet/compare/v0.1.3...v0.1.4" in md


def test_session_persists_and_restores_full_telemetry_across_resume(tmp_path, monkeypatch):
    from codelet.llm.base import LLMClient, LLMResponse

    class _MetricClient(LLMClient):
        def chat(self, *, on_text=None, **kw):
            return LLMResponse(
                text_blocks=["ok"],
                raw_content=[{"type": "text", "text": "ok"}],
                stop_reason="end_turn",
                usage={
                    "input_tokens": 200,
                    "cache_read_tokens": 1800,
                    "output_tokens": 100,
                    "cache_exclusive": True,
                    "latency_ms": 2000.0,
                    "ttft_ms": 400.0,
                },
            )

    settings_file = tmp_path / "settings.json"
    settings_file.write_text('{"plugins": {"enabled": ["cockpit"]}}\n', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _MetricClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.plugins.builtin.cockpit.default_usage_path", lambda: tmp_path / "usage.jsonl")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: settings_file)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # 1. Run one turn to record telemetry + persist snapshot
    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "prompt", "text": "hello metrics"})
        sid = None
        for _ in range(40):
            f = ws.receive_json()
            if f["type"] == "sessions_changed" and f.get("active_session_id"):
                sid = f["active_session_id"]
            if f["type"] == "turn_done":
                break
        assert sid

        # 2. Switch to a brand new conversation -> telemetry resets to 0
        ws.send_json({"type": "new_conversation"})
        cleared_frames = {}
        for _ in range(14):
            f = ws.receive_json()
            cleared_frames[f["type"]] = f
            if f["type"] == "panels":
                break
        assert cleared_frames["telemetry"]["session"]["input_tokens"] == 0

        # While viewing the saved session as history in Cockpit API, real cache/perf must show!
        hist_ck = client.get(f"/api/cockpit?session_id={sid}").json()
        assert hist_ck["viewing_history"] is True
        assert hist_ck["cache"]["total_cache_read"] == 1800
        assert hist_ck["cache"]["total_uncached_in"] == 200
        assert hist_ck["cache"]["cumulative_hit_pct"] == 90.0
        assert hist_ck["perf"]["samples"] == 1
        assert hist_ck["perf"]["latest_speed_tps"] == 50.0

        # 3. Resume the original session -> Topbar telemetry + Cockpit stats are fully restored!
        ws.send_json({"type": "resume", "id": sid})
        resumed = {}
        for _ in range(6):
            f = ws.receive_json()
            resumed[f["type"]] = f
            if f["type"] == "cockpit":
                break
        assert resumed["telemetry"]["session"]["input_tokens"] == 2000
        assert resumed["telemetry"]["session"]["output_tokens"] == 100
        assert resumed["cockpit"]["cache"]["total_cache_read"] == 1800
        assert resumed["cockpit"]["cache"]["cumulative_hit_pct"] == 90.0
        assert resumed["cockpit"]["perf"]["samples"] == 1
        assert resumed["cockpit"]["perf"]["latest_speed_tps"] == 50.0


def test_settings_filters_example_and_placeholder_profiles(tmp_path, monkeypatch):
    import json
    from codelet.settings import resolve_profile

    proj_cfg = tmp_path / ".codelet" / "settings.json"
    proj_cfg.parent.mkdir(parents=True)
    proj_cfg.write_text(json.dumps({
        "profiles": {
            "custom-inline-example": {
                "provider": "openai",
                "base_url": "https://your-proxy.example.com/v1",
                "model": "your-model-name",
                "api_key": "sk-paste-key-here-or-use-api_key_env-instead",
            },
            "demo-example": {
                "provider": "openai",
                "base_url": "https://api.example.com/v1",
                "model": "your-model-name",
                "api_key": "sk-your-api-key",
            },
            "real-relay": {
                "provider": "openai",
                "base_url": "https://relay.acme.dev/v1",
                "model": "gpt-4o",
                "api_key": "sk-real-secret-123456",
            },
        },
    }), encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "user_settings.json")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")

    # resolve_profile must treat placeholder API keys as unconfigured (None).
    res_example = resolve_profile(json.loads(proj_cfg.read_text(encoding="utf-8")), "custom-inline-example")
    assert res_example["api_key"] is None

    app = create_app(auto_refresh=False)
    client = TestClient(app)
    data = client.get("/api/settings").json()
    assert "custom-inline-example" not in data["profiles"]
    assert "demo-example" not in data["profiles"]
    assert "real-relay" in data["profiles"]
    assert data["profiles"]["real-relay"]["api_key_configured"] is True


def test_plan_mode_turn_done_includes_mode_and_plan_review_assets(tmp_path, monkeypatch):
    from codelet.llm.base import LLMClient, LLMResponse
    from codelet.system_prompt import MODE_DESCRIPTIONS

    class _PlanClient(LLMClient):
        def chat(self, *, on_text=None, **kw):
            text = "## Implementation Plan\n\n1. Inspect module\n2. Apply change"
            if on_text:
                on_text(text)
            return LLMResponse(
                text_blocks=[text],
                raw_content=[{"type": "text", "text": text}],
                stop_reason="end_turn",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _PlanClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    assert "inline comments" in MODE_DESCRIPTIONS["plan"]

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    html = client.get("/").text
    assert 'id="plan-sel-bar"' in html
    assert 'id="plan-comment-pop"' in html

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "plan"})
        assert ws.receive_json()["mode"] == "plan"
        assert ws.receive_json()["type"] == "cockpit"

        ws.send_json({"type": "prompt", "text": "Draft a plan"})
        done_frame = None
        for _ in range(30):
            f = ws.receive_json()
            if f["type"] == "turn_done":
                done_frame = f
                break
        assert done_frame is not None
        assert done_frame.get("mode") == "plan"


def test_context_note_usage_ignores_anomalous_tiny_delta_tokens():
    from codelet.config import Config
    from codelet.context import ConversationContext

    ctx = ConversationContext(Config(context_window=1_000_000))
    ctx.set_system_prompt("You are codelet. " * 200)
    ctx.add_user_message("Inspect the repository")
    ctx.add_assistant_message([{"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls"}}])
    ctx.add_tool_results([{"type": "tool_result", "tool_use_id": "t1", "content": "file_entry\n" * 1500}])

    baseline = ctx.estimate_tokens()
    assert baseline > 3_000

    # A relay reporting uncached-only `input_tokens: 4` without `cached_tokens`
    # must NOT collapse the context window estimate to 4 / 1.00M.
    ctx.note_usage({"input_tokens": 4, "output_tokens": 500})
    assert ctx._anchor is None
    assert ctx.estimate_tokens() >= baseline

    # A realistic provider total IS accepted normally.
    ctx.note_usage({"input_tokens": 12_000, "output_tokens": 500})
    assert ctx._anchor is not None
    assert ctx.estimate_tokens() == 12_000


def test_switch_away_and_back_during_running_turn_preserves_context_and_replays_live_events(tmp_path, monkeypatch):
    import json
    import threading
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall
    from codelet.tools.base import Tool, ToolResult

    tool_started = threading.Event()
    release_tool = threading.Event()

    class _SlowTool(Tool):
        read_only = True

        @property
        def name(self) -> str:
            return "slow_probe"

        @property
        def description(self) -> str:
            return "Slow read-only probe for concurrency test."

        @property
        def input_schema(self) -> dict:
            return {"type": "object", "properties": {}}

        def execute(self, params: dict) -> ToolResult:
            tool_started.set()
            release_tool.wait(timeout=10.0)
            return ToolResult(output="probe-ok")

    class _TwoStepClient(LLMClient):
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, *, messages=None, on_text=None, **kw):
            self.calls += 1
            if self.calls == 1:
                tc = ToolCall(id="toolu_test_1", name="slow_probe", input={})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[tc],
                    raw_content=[{"type": "tool_use", "id": tc.id, "name": tc.name, "input": {}}],
                    stop_reason="tool_use",
                    usage={"input_tokens": 1000, "output_tokens": 50},
                )
            # Second call MUST see matching tool_use right before tool_result (no 400!).
            assert len(messages) >= 3
            assert messages[-2]["role"] == "assistant"
            assert messages[-2]["content"][0]["type"] == "tool_use"
            assert messages[-2]["content"][0]["id"] == "toolu_test_1"
            assert messages[-1]["role"] == "user"
            assert messages[-1]["content"][0]["type"] == "tool_result"
            assert messages[-1]["content"][0]["tool_use_id"] == "toolu_test_1"
            if on_text:
                on_text("all done cleanly")
            return LLMResponse(
                text_blocks=["all done cleanly"],
                raw_content=[{"type": "text", "text": "all done cleanly"}],
                stop_reason="end_turn",
                usage={"input_tokens": 1500, "output_tokens": 60},
            )

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "sess-b.json").write_text(json.dumps({
        "id": "sess-b",
        "workspace": str(tmp_path),
        "summary": "Other conversation",
        "system_prompt": "You are codelet.",
        "permission_mode": "auto",
        "messages": [
            {"role": "user", "content": "hi B"},
            {"role": "assistant", "content": "hello from B"},
        ],
        "telemetry": {"input_tokens": 400, "output_tokens": 80, "calls": 1},
    }), encoding="utf-8")

    from codelet.tools.base import ToolRegistry
    orig_default = ToolRegistry.default

    def _default_with_slow():
        reg = orig_default()
        reg.register(_SlowTool())
        return reg

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.tools.base.ToolRegistry.default", classmethod(lambda cls: _default_with_slow()))
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _TwoStepClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", sessions_dir)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "auto"})
        ws.receive_json()
        ws.receive_json()

        # 1. Start turn in Session A; wait until slow_probe is running mid-turn.
        ws.send_json({"type": "prompt", "text": "run slow probe"})
        sid_a = None
        for _ in range(30):
            f = ws.receive_json()
            if f["type"] == "sessions_changed" and f.get("active_session_id"):
                sid_a = f["active_session_id"]
            if f["type"] == "tool_start" and f.get("name") == "slow_probe":
                break
        assert sid_a
        assert tool_started.wait(timeout=5.0)

        # 2. Switch to Session B while Session A is still running!
        ws.send_json({"type": "resume", "id": "sess-b"})
        res_b = None
        for _ in range(10):
            f = ws.receive_json()
            if f["type"] == "resumed":
                res_b = f
            if f["type"] == "cockpit" and res_b is not None:
                break
        assert res_b is not None
        assert res_b["id"] == "sess-b"
        assert res_b["busy"] is False
        assert sid_a in res_b.get("running_sessions", [])

        # 3. Switch BACK to Session A while it is STILL running!
        ws.send_json({"type": "resume", "id": sid_a})
        res_a = None
        for _ in range(10):
            f = ws.receive_json()
            if f["type"] == "resumed":
                res_a = f
            if f["type"] == "cockpit" and res_a is not None:
                break
        assert res_a is not None
        assert res_a["id"] == sid_a
        assert res_a["busy"] is True
        assert any(e.get("type") == "tool_start" and e.get("name") == "slow_probe" for e in res_a["live_events"])

        # 4. Release tool -> Session A finishes cleanly with NO 400 error and streams final text!
        release_tool.set()
        seen_text = ""
        seen_err = None
        for _ in range(30):
            f = ws.receive_json()
            if f["type"] == "text_delta":
                seen_text += f.get("text", "")
            if f["type"] == "error":
                seen_err = f.get("message")
            if f["type"] == "turn_done":
                break
        assert seen_err is None
        assert "all done cleanly" in seen_text


def test_max_turns_hit_emits_turn_done_flag_and_default_is_60(tmp_path, monkeypatch):
    from codelet.config import Config
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall

    assert Config().max_turns == 60

    class _LoopClient(LLMClient):
        def chat(self, **kw):
            tc = ToolCall(id="loop-1", name="glob", input={"pattern": "*.py"})
            return LLMResponse(
                text_blocks=[],
                tool_calls=[tc],
                raw_content=[{"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}],
                stop_reason="tool_use",
            )

    settings_file = tmp_path / "settings.json"
    settings_file.write_text('{"max_turns": 2}\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _LoopClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: settings_file)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "auto"})
        ws.receive_json()
        ws.receive_json()

        ws.send_json({"type": "prompt", "text": "loop until max_turns"})
        done_frame = None
        notices = []
        for _ in range(40):
            f = ws.receive_json()
            if f["type"] == "notice":
                notices.append(f.get("message", ""))
            if f["type"] == "turn_done":
                done_frame = f
                break
        assert done_frame is not None
        assert done_frame.get("max_turns_hit") is True
        assert done_frame.get("max_turns") == 2
        assert not any("max_turns" in n for n in notices)


def test_session_preserves_created_at_and_message_tool_timestamps_across_resume(tmp_path, monkeypatch):
    import json
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall

    class _ToolOnceClient(LLMClient):
        def __init__(self):
            self.n = 0

        def chat(self, **kw):
            self.n += 1
            if self.n == 1:
                tc = ToolCall(id="ts-call-1", name="glob", input={"pattern": "*.txt"})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[tc],
                    raw_content=[{"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}],
                    stop_reason="tool_use",
                )
            return LLMResponse(
                text_blocks=["done"],
                raw_content=[{"type": "text", "text": "done"}],
                stop_reason="end_turn",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _ToolOnceClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "auto"})
        ws.receive_json()
        ws.receive_json()

        ws.send_json({"type": "prompt", "text": "find txt files"})
        sid = None
        saw_start_ts = False
        saw_res_ts = False
        for _ in range(40):
            f = ws.receive_json()
            if f["type"] == "sessions_changed" and f.get("active_session_id"):
                sid = f["active_session_id"]
            if f["type"] == "tool_start" and isinstance(f.get("ts"), (int, float)) and f["ts"] > 0:
                saw_start_ts = True
            if f["type"] == "tool_result" and isinstance(f.get("ts"), (int, float)) and f["ts"] > 0:
                saw_res_ts = True
            if f["type"] == "turn_done":
                break
        assert sid and saw_start_ts and saw_res_ts

        # Inspect persisted snapshot: created_at, message_timestamps, and tool_timestamps exist.
        snap_path = tmp_path / "sessions" / f"{sid}.json"
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        orig_created = "2026-11-28T08:00:00"
        snap["created_at"] = orig_created
        snap_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")

        # Switch away and resume -> created_at preserved, message ts & tool started_at/duration_ms returned!
        ws.send_json({"type": "new_conversation"})
        for _ in range(14):
            if ws.receive_json()["type"] == "panels":
                break
        ws.send_json({"type": "resume", "id": sid})
        res = ws.receive_json()
        assert res["type"] == "resumed"
        assert res["messages"][0]["ts"] > 0
        asst = res["messages"][1]
        assert asst["ts"] > 0
        tstep = next(s for s in asst["steps"] if s["type"] == "tool")
        assert tstep["started_at"] > 0
        assert tstep["duration_ms"] is not None and tstep["duration_ms"] >= 0
        for _ in range(3):
            ws.receive_json()

        # Run a second turn and ensure created_at is NOT overwritten!
        ws.send_json({"type": "prompt", "text": "second turn"})
        for _ in range(40):
            if ws.receive_json()["type"] == "turn_done":
                break
        snap2 = json.loads(snap_path.read_text(encoding="utf-8"))
        assert snap2["created_at"] == orig_created


def test_btw_accepts_image_and_text_file_attachments(tmp_path, monkeypatch):
    import base64
    from codelet.llm.base import LLMClient, LLMResponse

    captured: list[dict] = []

    class _BtwCaptureClient(LLMClient):
        def chat(self, *, messages, tools, on_text=None, **kw):
            captured.append({"messages": messages, "tools": tools})
            ans = "got image and log excerpt"
            if on_text:
                on_text(ans)
            return LLMResponse(
                text_blocks=[ans],
                raw_content=[{"type": "text", "text": ans}],
                stop_reason="end_turn",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _BtwCaptureClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Verify index.html exposes btw attach controls
    html = client.get("/").text
    assert 'id="btw-attachments"' in html
    assert 'id="btw-attach"' in html
    assert 'id="btw-file-input"' in html

    # Upload a tiny PNG + a UTF-8 log file via /api/upload
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    up = client.post(
        "/api/upload",
        files=[
            ("files", ("shot.png", png_bytes, "image/png")),
            ("files", ("notes.txt", b"ERROR: connection timeout on port 8080\n", "text/plain")),
        ],
    )
    assert up.status_code == 200
    uploaded = up.json()["files"]
    assert len(uploaded) == 2

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()

        ws.send_json({
            "type": "btw_ask",
            "text": "What failed here?",
            "include_context": True,
            "attachments": uploaded,
        })
        btw_start = None
        btw_done = None
        for _ in range(20):
            f = ws.receive_json()
            if f["type"] == "btw_start":
                btw_start = f
            if f["type"] == "btw_done":
                btw_done = f
                break
        assert btw_start is not None
        assert btw_done is not None
        assert len(btw_start.get("attachments") or []) == 2
        assert btw_start["attachments"][0]["is_image"] is True
        assert btw_start["attachments"][1]["is_image"] is False

    assert len(captured) == 1
    assert captured[0]["tools"] == []
    user_msg = captured[0]["messages"][-1]
    assert user_msg["role"] == "user"
    assert isinstance(user_msg["content"], list)
    text_blocks = [b["text"] for b in user_msg["content"] if b.get("type") == "text"]
    img_blocks = [b for b in user_msg["content"] if b.get("type") == "image"]
    assert len(img_blocks) == 1
    assert img_blocks[0]["source"]["media_type"] == "image/png"
    assert any("connection timeout on port 8080" in t for t in text_blocks)
    assert any("What failed here?" in t for t in text_blocks)


def test_todo_reminder_injection_and_ws_set_todos(tmp_path, monkeypatch):
    import json
    from codelet.llm.base import LLMClient, LLMResponse
    from codelet.tools.todo_write import Todo

    seen_messages: list[list[dict]] = []

    class _CaptureClient(LLMClient):
        def chat(self, *, messages, on_text=None, **kw):
            seen_messages.append(messages)
            return LLMResponse(
                text_blocks=["ok"],
                raw_content=[{"type": "text", "text": "ok"}],
                stop_reason="end_turn",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _CaptureClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    html = client.get("/").text
    assert 'id="tasks-complete-all"' in html
    assert 'id="tasks-clear"' in html
    assert 'id="tb-clear"' in html

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()

        # 1. User sets a checklist with an open item via set_todos
        ws.send_json({
            "type": "set_todos",
            "todos": [
                {"content": "Step 1", "status": "completed"},
                {"content": "Step 2", "status": "in_progress"},
                {"content": "Step 3", "status": "pending"},
            ],
        })
        f_todos = ws.receive_json()
        assert f_todos["type"] == "todos"
        assert [t["status"] for t in f_todos["todos"]] == ["completed", "in_progress", "pending"]

        # 2. Sending a prompt should transiently attach <todo_reminder> to API messages
        #    WITHOUT polluting the persisted user message.
        ws.send_json({"type": "prompt", "text": "continue"})
        sid = None
        for _ in range(30):
            f = ws.receive_json()
            if f["type"] == "sessions_changed" and f.get("active_session_id"):
                sid = f["active_session_id"]
            if f["type"] == "turn_done":
                break
        assert sid
        assert len(seen_messages) == 1
        last_sent = seen_messages[0][-1]["content"]
        assert "<todo_reminder>" in last_sent
        assert "Step 2" in last_sent and "Step 3" in last_sent

        snap = json.loads((tmp_path / "sessions" / f"{sid}.json").read_text(encoding="utf-8"))
        assert snap["messages"][0]["content"] == "continue"

        # 3. Marking all completed via set_todos persists and suppresses further reminders
        ws.send_json({
            "type": "set_todos",
            "todos": [
                {"content": "Step 1", "status": "completed"},
                {"content": "Step 2", "status": "completed"},
                {"content": "Step 3", "status": "completed"},
            ],
        })
        f_done = ws.receive_json()
        assert all(t["status"] == "completed" for t in f_done["todos"])

        ws.send_json({"type": "prompt", "text": "next question"})
        for _ in range(30):
            if ws.receive_json()["type"] == "turn_done":
                break
        assert "<todo_reminder>" not in seen_messages[-1][-1]["content"]

        # 4. Clearing via set_todos([]) empties both live store and persisted snapshot
        ws.send_json({"type": "set_todos", "todos": []})
        f_empty = ws.receive_json()
        assert f_empty["todos"] == []
        snap2 = json.loads((tmp_path / "sessions" / f"{sid}.json").read_text(encoding="utf-8"))
        assert snap2["todos"] == []


def test_general_settings_subagent_and_context_message_ceiling(tmp_path, monkeypatch):
    import json
    from codelet.config import Config
    from codelet.context import ConversationContext

    # Default ceiling raised to 800 so small tool messages no longer trigger premature L2 compaction.
    assert Config().max_context_messages == 800
    ctx = ConversationContext(Config(context_window=1_000_000, compact_threshold_ratio=0.75))
    ctx.add_user_message("seed")
    for i in range(40):  # 81 messages (previously tripped 100 * 0.75 = 75!)
        ctx.add_assistant_message([{"type": "tool_use", "id": f"t{i}", "name": "glob", "input": {"pattern": "*"}}])
        ctx.add_tool_results([{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}])
    assert ctx.should_compact() is False

    fake_settings = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    html = client.get("/").text
    assert 'class="btn ghost sm st-cp-preset"' in html
    assert 'id="st-gen-sub-model"' in html
    assert 'id="st-gen-sub-effort"' in html

    r = client.post(
        "/api/settings/general",
        json={
            "max_context_messages": 600,
            "subagent_max_turns": 25,
            "subagent_max_depth": 3,
            "subagent_max_summary_chars": 12000,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["general"]["max_context_messages"] == 600
    assert body["general"]["subagent_max_turns"] == 25
    assert body["general"]["subagent_max_depth"] == 3
    assert body["general"]["subagent_max_summary_chars"] == 12000

    saved = json.loads(fake_settings.read_text(encoding="utf-8"))
    assert saved["max_context_messages"] == 600
    assert saved["subagent_max_turns"] == 25
    assert saved["subagent_max_depth"] == 3
    assert saved["subagent_max_summary_chars"] == 12000


def test_plan_mode_ask_user_question_roundtrip(tmp_path, monkeypatch):
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall
    from codelet.system_prompt import MODE_DESCRIPTIONS

    assert "ask_user_question" in MODE_DESCRIPTIONS["plan"]

    seen_calls: list[list[dict]] = []

    class _PlanQuestionClient(LLMClient):
        def __init__(self):
            self.step = 0

        def chat(self, *, messages, on_text=None, **kw):
            seen_calls.append(messages)
            self.step += 1
            if self.step == 1:
                call = ToolCall(
                    id="ask_1",
                    name="ask_user_question",
                    input={
                        "questions": [
                            {
                                "header": "Storage",
                                "question": "Where should preferences be persisted?",
                                "options": [
                                    {"label": "SQLite", "description": "Local structured DB", "recommended": True},
                                    {"label": "JSON file", "description": "Simple human-readable file"},
                                ],
                            },
                            {
                                "header": "Scope",
                                "question": "Which platforms should be included?",
                                "multiSelect": True,
                                "options": [
                                    {"label": "Web", "description": "Browser workbench"},
                                    {"label": "CLI", "description": "Terminal REPL"},
                                ],
                            },
                        ],
                    },
                )
                return LLMResponse(
                    tool_calls=[call],
                    raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}],
                    stop_reason="tool_use",
                )
            plan_md = "## Final Plan\n\nUsing JSON file for Web + CLI."
            if on_text:
                on_text(plan_md)
            return LLMResponse(
                text_blocks=[plan_md],
                raw_content=[{"type": "text", "text": plan_md}],
                stop_reason="end_turn",
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda cfg: _PlanQuestionClient())
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "set_mode", "mode": "plan"})
        assert ws.receive_json()["mode"] == "plan"
        assert ws.receive_json()["type"] == "cockpit"

        ws.send_json({"type": "prompt", "text": "Plan a settings sync feature"})
        q_frame = None
        for _ in range(20):
            f = ws.receive_json()
            if f["type"] == "user_question":
                q_frame = f
                break
        assert q_frame is not None
        assert len(q_frame["questions"]) == 2
        assert q_frame["questions"][0]["header"] == "Storage"

        ws.send_json({
            "type": "answer_question",
            "id": q_frame["id"],
            "skipped": False,
            "answers": {
                "q0": {"selected": ["JSON file"], "custom": "Keep atomic writes"},
                "q1": {"selected": ["Web", "CLI"], "custom": ""},
            },
        })

        saw_resolved = False
        done_frame = None
        for _ in range(30):
            f = ws.receive_json()
            if f["type"] == "user_question_resolved" and f["id"] == q_frame["id"]:
                saw_resolved = True
            if f["type"] == "turn_done":
                done_frame = f
                break
        assert saw_resolved
        assert done_frame is not None
        assert done_frame.get("mode") == "plan"

    assert len(seen_calls) == 2
    tool_res_msg = seen_calls[1][-1]
    res_text = tool_res_msg["content"][0]["content"]
    assert "JSON file" in res_text
    assert "Keep atomic writes" in res_text
    assert "Web" in res_text and "CLI" in res_text








