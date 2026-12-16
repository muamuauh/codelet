"""Plugin API v4 end to end: app-scope plugins and plugin-owned managed sessions
that run with no viewer, wait for approvals, survive viewers and backend restarts."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from codelet.llm.base import LLMClient, LLMResponse, ToolCall  # noqa: E402

STARTS: list[str] = []

PLUGIN_SRC = '''
import json, pathlib
from codelet.plugins.base import PluginContext

class Duty:
    name = "duty"
    description = "duty officer"
    min_api_version = 4
    settings_schema = [{"key": "mode", "label": "Mode", "type": "string", "default": "auto"}]

    def setup(self, ctx: PluginContext) -> None:
        ctx.register_command("duty", lambda a: "on duty")

    def setup_app(self, app) -> None:
        log = pathlib.Path(app.workspace) / "app_starts.log"
        with log.open("a", encoding="utf-8") as fh:
            fh.write("start\\n")
        s = app.session("main", title="Duty session", mode=app.config.get("mode", "auto"))
        s.note("preflight ok")
        s.submit_prompt("daily check")
        app.on_dispose(lambda: log.open("a", encoding="utf-8").write("stop\\n"))

PLUGIN = Duty()
'''


class Scripted(LLMClient):
    """Writes a file when asked for the daily check (needs approval in ask mode)."""

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, *, messages: Any = None, **kw: Any) -> LLMResponse:
        self.calls += 1
        last = messages[-1] if messages else {}
        content = last.get("content")
        is_tool_result = isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        if not is_tool_result and "daily check" in json.dumps(content):
            call = ToolCall(id=f"w{self.calls}", name="write_file", input={"path": "report.txt", "content": "ok"})
            return LLMResponse(text_blocks=[], tool_calls=[call], stop_reason="tool_use",
                               raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}])
        return LLMResponse(text_blocks=["checked"], raw_content=[{"type": "text", "text": "checked"}],
                           stop_reason="end_turn")


def _wait(pred, timeout: float = 15.0, step: float = 0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("timed out waiting for condition")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    repo = tmp_path / "plugin_repo"
    (repo / ".codelet" / "plugins").mkdir(parents=True)
    (repo / ".codelet" / "plugins" / "duty.py").write_text(PLUGIN_SRC, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: Scripted())
    from codelet.llm.models import ModelCatalog
    monkeypatch.setattr("codelet.plugins.builtin.cockpit.default_usage_path", lambda: tmp_path / "u.jsonl")

    def make_app():
        from codelet.web.server import create_app
        return create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False)

    return {"repo": repo, "elsewhere": elsewhere, "make_app": make_app, "tmp": tmp_path}


def _managed(client) -> list[dict[str, Any]]:
    return client.get("/api/sessions").json().get("managed") or []


def _until(ws, pred, limit: int = 80) -> dict[str, Any]:
    """Receive frames until one matches `pred` (never blocks past the matching frame)."""
    for _ in range(limit):
        f = ws.receive_json()
        if pred(f):
            return f
    raise AssertionError("expected frame not received")


def test_app_scope_runs_once_and_session_runs_headless(env):
    repo: Path = env["repo"]
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws1, client.websocket_connect("/ws") as ws2:
            ws1.receive_json(); ws2.receive_json()
            ms = _wait(lambda: [m for m in _managed(client) if m["owner"] == "duty" and not m["busy"]
                                and (repo / "report.txt").exists()])
        # two viewers mounted the plugin twice; the app scope started once
        assert (repo / "app_starts.log").read_text(encoding="utf-8").count("start") == 1
        info = ms[0]
        assert info["workspace"] == str(repo.resolve()) and info["title"] == "Duty session"
        assert info["unread"] is True                     # nobody was viewing when it ran
        snap = json.loads((env["tmp"] / "_test_sessions" / f"{info['id']}.json").read_text(encoding="utf-8"))
        assert snap["owner"] == "duty"
        assert [n["text"] for n in snap["plugin_notes"]] == ["preflight ok"]
        assert any("daily check" in json.dumps(m["content"]) for m in snap["messages"])

        # A viewer opening it gets messages + the note, and it stops being unread.
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
            ws.send_json({"type": "resume", "id": info["id"]})
            res = _until(ws, lambda f: f["type"] == "resumed")
            roles = [m["role"] for m in res["messages"]]
            assert "plugin_note" in roles and "user" in roles and "assistant" in roles
            assert res["managed"]["owner"] == "duty"
            assert not _managed(client)[0]["unread"]
            # deleting a managed session is refused
            ws.send_json({"type": "delete_session", "id": info["id"]})
            assert "managed by the duty plugin" in _until(ws, lambda f: f["type"] == "notice")["message"]


def test_approval_waits_without_viewer_then_resolves(env):
    repo: Path = env["repo"]
    (env["tmp"] / "settings.json").write_text(json.dumps({"plugins": {"config": {"duty": {"mode": "ask"}}}}),
                                              encoding="utf-8")
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
        info = _wait(lambda: [m for m in _managed(client) if m["attention"]])[0]
        assert info["busy"] and not (repo / "report.txt").exists()     # waiting for a human
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
            ws.send_json({"type": "resume", "id": info["id"]})
            req = _until(ws, lambda f: f["type"] == "permission_request")
            assert req["tool"] == "write_file" and req["session_id"] == info["id"]
            ws.send_json({"type": "approve", "id": req["id"]})
            done = _until(ws, lambda f: f["type"] == "turn_done")
            assert done["session_id"] == info["id"]
        assert (repo / "report.txt").read_text(encoding="utf-8") == "ok"
        assert not _managed(client)[0]["attention"]


def test_disable_stops_app_scope_and_restart_restores_it(env):
    repo: Path = env["repo"]
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
            _wait(lambda: _managed(client))
        reg = json.loads((env["tmp"] / "_test_app_plugins.json").read_text(encoding="utf-8"))
        assert reg["duty"]["workspace"] == str(repo.resolve())

    # backend restart (no browser connected yet): restored from the registry
    with TestClient(env["make_app"]()) as client:
        _wait(lambda: _managed(client))
        assert (repo / "app_starts.log").read_text(encoding="utf-8").count("start") == 2
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": False})
            _wait(lambda: not _managed(client))
        log = (repo / "app_starts.log").read_text(encoding="utf-8")
        assert log.count("stop") >= 2                        # restart stop + disable stop
        assert "duty" not in json.loads((env["tmp"] / "_test_app_plugins.json").read_text(encoding="utf-8"))


def test_updating_app_plugin_config_while_viewing_managed_session_keeps_plugins_enabled(env):
    """Regression: saving config for an app-scope plugin (e.g. quant-ops) while
    viewing its managed session must not dispose the managed session's plugins."""
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
            info = _wait(lambda: _managed(client))[0]
            # Wait for initial managed turn to finish so reload is not deferred by busy.
            _wait(lambda: not _managed(client)[0]["busy"])
            ws.send_json({"type": "resume", "id": info["id"]})
            _until(ws, lambda f: f["type"] == "resumed")

            resp = client.post(
                "/api/settings/plugin",
                json={"name": "duty", "config": {"mode": "auto", "note": "updated"}},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True
            by_name = {p["name"]: p for p in data["plugins"]}
            assert by_name["duty"]["enabled"] is True
            # Managed session stays alive (not stopped/disposed by hot config restart).
            assert _managed(client)[0]["id"] == info["id"]


def test_toggling_app_plugin_off_and_on_while_viewing_managed_session_preserves_other_plugins(env):
    """Regression: disabling an app-scope plugin (e.g. quant-ops) while viewing its
    managed session must demote the viewer to a normal foreground session with all
    other plugins still enabled (never 0/N), and re-enabling must restore all plugins
    and re-attach cleanly to the revived managed session."""
    (env["tmp"] / "settings.json").write_text(
        json.dumps({"plugins": {"enabled": ["cockpit", "memory", "duty"]}}),
        encoding="utf-8",
    )
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            _until(ws, lambda f: f["type"] == "plugins")
            info = _wait(lambda: _managed(client))[0]
            _wait(lambda: not _managed(client)[0]["busy"])
            ws.send_json({"type": "resume", "id": info["id"]})
            _until(ws, lambda f: f["type"] == "resumed")
            pl_init = _until(ws, lambda f: f["type"] == "plugins")
            by_init = {p["name"]: p["enabled"] for p in pl_init["plugins"]}
            assert by_init["duty"] is True and by_init["cockpit"] is True and by_init["memory"] is True

            # Disable `duty` while viewing its own managed session.
            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": False})
            pl_off = _until(ws, lambda f: f["type"] == "plugins")
            by_off = {p["name"]: p["enabled"] for p in pl_off["plugins"]}
            assert by_off["duty"] is False
            assert by_off["cockpit"] is True
            assert by_off["memory"] is True
            _wait(lambda: not _managed(client))

            # Verify /api/settings agrees with the live WS frame.
            settings_off = {p["name"]: p["enabled"] for p in client.get("/api/settings").json()["plugins"]}
            assert settings_off["duty"] is False
            assert settings_off["cockpit"] is True
            assert settings_off["memory"] is True

            # Re-enable `duty` from the demoted conversation.
            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": True})
            pl_on = _until(ws, lambda f: f["type"] == "plugins")
            by_on = {p["name"]: p["enabled"] for p in pl_on["plugins"]}
            assert by_on["duty"] is True
            assert by_on["cockpit"] is True
            assert by_on["memory"] is True
            reborn = _wait(lambda: _managed(client))[0]
            assert reborn["id"] == info["id"]


def test_toggling_app_plugin_after_jumping_from_another_workspace_preserves_target_plugins(env, monkeypatch):
    """Regression: jumping directly into a managed session from a different workspace
    (with an empty plugin allowlist) must sync workspace plugin settings so toggling
    an app plugin does not overwrite the managed workspace's plugins with the old one."""
    from codelet.web.server import _save_workspace_state

    repo: Path = env["repo"]
    elsewhere: Path = env["elsewhere"]
    _save_workspace_state(str(repo), {"plugins_enabled": ["cockpit", "memory", "duty"]})
    _save_workspace_state(str(elsewhere), {"plugins_enabled": []})

    with TestClient(env["make_app"]()) as client:
        # First start duty in `repo` so its managed session exists.
        with client.websocket_connect("/ws") as ws_seed:
            _until(ws_seed, lambda f: f["type"] == "plugins")
            info = _wait(lambda: _managed(client))[0]
            _wait(lambda: not _managed(client)[0]["busy"])

        # Now open a fresh connection starting in `elsewhere` (which has plugins_enabled=[]).
        monkeypatch.chdir(elsewhere)
        with client.websocket_connect("/ws") as ws:
            init_pl = _until(ws, lambda f: f["type"] == "plugins")
            assert not any(p["enabled"] for p in init_pl["plugins"])

            # Jump directly to `repo`'s managed session and toggle `duty` off.
            ws.send_json({"type": "resume", "id": info["id"]})
            _until(ws, lambda f: f["type"] == "resumed")
            pl_init = _until(ws, lambda f: f["type"] == "plugins")
            by_init = {p["name"]: p["enabled"] for p in pl_init["plugins"]}
            assert by_init["duty"] is True and by_init["cockpit"] is True and by_init["memory"] is True

            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": False})
            pl_off = _until(ws, lambda f: f["type"] == "plugins")
            by_off = {p["name"]: p["enabled"] for p in pl_off["plugins"]}
            assert by_off["duty"] is False
            assert by_off["cockpit"] is True
            assert by_off["memory"] is True


def test_reenabling_app_plugin_from_normal_session_mounts_it_inside_revived_managed_session(env):
    """Regression: re-enabling an app-scope plugin from a normal session must persist
    the updated `plugins_enabled` BEFORE `mount_plugin()` so the newly spawned
    ManagedSession mounts the plugin itself (plus all sibling plugins)."""
    (env["tmp"] / "settings.json").write_text(
        json.dumps({"plugins": {"enabled": ["cockpit", "memory", "duty"]}}),
        encoding="utf-8",
    )
    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            pl_init = _until(ws, lambda f: f["type"] == "plugins")
            by_init = {p["name"]: p["enabled"] for p in pl_init["plugins"]}
            assert by_init["duty"] is True and by_init["cockpit"] is True and by_init["memory"] is True
            _wait(lambda: _managed(client))
            _wait(lambda: not _managed(client)[0]["busy"])

            # Toggle off & back on while staying in the normal foreground session.
            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": False})
            pl_off = _until(ws, lambda f: f["type"] == "plugins")
            by_off = {p["name"]: p["enabled"] for p in pl_off["plugins"]}
            assert by_off["duty"] is False and by_off["cockpit"] is True and by_off["memory"] is True
            _wait(lambda: not _managed(client))

            ws.send_json({"type": "set_plugin_enabled", "name": "duty", "enabled": True})
            pl_on = _until(ws, lambda f: f["type"] == "plugins")
            by_on = {p["name"]: p["enabled"] for p in pl_on["plugins"]}
            assert by_on["duty"] is True and by_on["cockpit"] is True and by_on["memory"] is True

            reborn = _wait(lambda: _managed(client))[0]
            _wait(lambda: not _managed(client)[0]["busy"])
            # Now view the revived managed session and confirm its own agent has all 3 plugins!
            ws.send_json({"type": "resume", "id": reborn["id"]})
            _until(ws, lambda f: f["type"] == "resumed")
            ms_pl = _until(ws, lambda f: f["type"] == "plugins")
            by_ms = {p["name"]: p["enabled"] for p in ms_pl["plugins"]}
            assert by_ms["duty"] is True
            assert by_ms["cockpit"] is True
            assert by_ms["memory"] is True


def test_builtin_plugins_persist_as_global_defaults_for_new_workspaces(env, monkeypatch):
    """Enabling built-in plugins in one workspace must persist them to `__defaults__`
    so switching to a brand-new workspace does not drop all built-ins to OFF, while
    never leaking project-local plugins and still respecting an explicit `[]` list."""
    from codelet.web.server import _load_workspace_state, _save_workspace_state

    repo: Path = env["repo"]
    fresh_ws: Path = env["tmp"] / "brand_new_ws"
    fresh_ws.mkdir()
    empty_ws: Path = env["tmp"] / "explicitly_empty_ws"
    empty_ws.mkdir()
    _save_workspace_state(str(empty_ws), {"plugins_enabled": []})

    with TestClient(env["make_app"]()) as client:
        with client.websocket_connect("/ws") as ws:
            _until(ws, lambda f: f["type"] == "plugins")
            ws.send_json({"type": "set_plugin_enabled", "name": "cockpit", "enabled": True})
            _until(ws, lambda f: f["type"] == "plugins")
            ws.send_json({"type": "set_plugin_enabled", "name": "memory", "enabled": True})
            _until(ws, lambda f: f["type"] == "plugins")

        defaults = _load_workspace_state("__defaults__")
        assert set(defaults.get("plugins_enabled") or []) == {"cockpit", "memory"}
        assert "duty" not in (defaults.get("plugins_enabled") or [])

        # Brand-new unseen workspace inherits built-in defaults (no project-local leak).
        monkeypatch.chdir(fresh_ws)
        with client.websocket_connect("/ws") as ws_new:
            pl_new = _until(ws_new, lambda f: f["type"] == "plugins")
            by_new = {p["name"]: p["enabled"] for p in pl_new["plugins"]}
            assert by_new["cockpit"] is True
            assert by_new["memory"] is True
            assert "duty" not in by_new

        # Workspace with explicit `plugins_enabled: []` stays OFF.
        monkeypatch.chdir(empty_ws)
        with client.websocket_connect("/ws") as ws_empty:
            pl_empty = _until(ws_empty, lambda f: f["type"] == "plugins")
            assert not any(p["enabled"] for p in pl_empty["plugins"])

        # Turning off a built-in updates `__defaults__` too.
        monkeypatch.chdir(repo)
        with client.websocket_connect("/ws") as ws_repo:
            _until(ws_repo, lambda f: f["type"] == "plugins")
            ws_repo.send_json({"type": "set_plugin_enabled", "name": "memory", "enabled": False})
            _until(ws_repo, lambda f: f["type"] == "plugins")
        assert _load_workspace_state("__defaults__").get("plugins_enabled") == ["cockpit"]
