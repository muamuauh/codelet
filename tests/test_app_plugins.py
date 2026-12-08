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
