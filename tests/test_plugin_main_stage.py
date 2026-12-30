"""Tests for Plugin API v6 (Main Stage placement, nav_entry, sandboxed HTML/JS `register_app`,
JSON-RPC bridge endpoints, and Main Stage Automations / Plugin UI contracts)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse
from codelet.plugins.base import PluginContext
from codelet.plugins.loader import AppliedPlugins, PluginHandle
from codelet.plugins.runtime import CAPABILITIES, PLUGIN_API_VERSION
from codelet.tools.base import ToolRegistry
from codelet.web.server import create_app


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


class _NoopClient(LLMClient):
    def chat(self, **kwargs: Any) -> LLMResponse:
        return LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")


def test_plugin_api_v6_capabilities_and_panel_registration():
    assert PLUGIN_API_VERSION >= 6
    assert "main_stage_panels" in CAPABILITIES
    assert "plugin_apps" in CAPABILITIES

    reg = ToolRegistry()
    ctx = PluginContext(reg, plugin_name="demo-plug")

    # 1. Declarative panel with placement="both", nav_entry=True, layout="grid"
    ctx.register_panel(
        "ops-board",
        "Ops Board",
        lambda: {"sections": [{"title": "Status", "items": [{"label": "Health", "value": "OK"}]}]},
        placement="both",
        nav_entry=True,
        icon="📈",
        layout="grid",
    )

    # 2. Sandboxed custom HTML/JS App via register_app
    ctx.register_app(
        "custom-canvas",
        "Custom Canvas",
        "<!doctype html><html><head><title>Canvas</title></head><body>Hi</body></html>",
        on_rpc=lambda m, p: {"echo": m, "params": p},
        placement="main",
        nav_entry=True,
        icon="⚡",
        description="Interactive custom dashboard",
    )

    assert len(ctx.panels) == 2
    p_board, p_app = ctx.panels
    assert p_board.placement == "both"
    assert p_board.nav_entry is True
    assert p_board.layout == "grid"
    assert p_board.app_html is None

    assert p_app.placement == "main"
    assert p_app.nav_entry is True
    assert p_app.app_html is not None
    assert callable(p_app.on_rpc)

    with pytest.raises(ValueError):
        ctx.register_panel("bad", "Bad", lambda: {}, placement="invalid_place")


@pytest.mark.asyncio
async def test_agent_loop_panels_state_app_html_and_rpc_dispatch():
    reg = ToolRegistry()
    loop = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg, client=_NoopClient())

    submitted: list[tuple[str, str]] = []
    loop.prompt_submitter = lambda text, source: (submitted.append((text, source)) or True)

    ctx = PluginContext(reg, plugin_name="quant-ui", host=loop)

    async def _rpc_handler(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "add":
            return {"ok": True, "sum": int(params.get("a", 0)) + int(params.get("b", 0))}
        return {"ok": False, "error": f"unknown method {method}"}

    ctx.register_app(
        "quant-canvas",
        "Quant Canvas",
        lambda: "<html><head></head><body><div id='app'>OK</div></body></html>",
        on_rpc=_rpc_handler,
        placement="both",
        nav_entry=True,
        icon="📈",
    )

    handle = PluginHandle(name="quant-ui", panels=list(ctx.panels))
    loop._applied_plugins = AppliedPlugins(handles=[handle])
    for p in ctx.panels:
        loop._applied_plugins.panels[p.id] = p

    state = loop.panels_state()
    assert len(state) == 1
    assert state[0]["id"] == "quant-canvas"
    assert state[0]["placement"] == "both"
    assert state[0]["nav_entry"] is True
    assert state[0]["is_app"] is True

    html, err = loop.render_app_html("quant-canvas")
    assert err is None
    assert "<div id='app'>OK</div>" in (html or "")

    # Built-in host RPCs + custom async plugin RPC
    r_ping = await loop.invoke_panel_rpc("quant-canvas", "host/ping", {})
    assert r_ping["ok"] is True and r_ping["panel_id"] == "quant-canvas"

    r_add = await loop.invoke_panel_rpc("quant-canvas", "add", {"a": 17, "b": 25})
    assert r_add == {"ok": True, "sum": 42}

    r_prompt = await loop.invoke_panel_rpc("quant-canvas", "host/submit_prompt", {"text": "analyze pnl"})
    assert r_prompt["ok"] is True
    assert r_prompt["ui_action"] == "open_chat"
    assert submitted == [("analyze pnl", "quant-ui")]

    r_missing = await loop.invoke_panel_rpc("nonexistent", "host/ping", {})
    assert r_missing["ok"] is False


def test_http_panel_app_html_bridge_and_rpc_endpoints(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Open a WS connection so there is an active viewer agent, mount a sandboxed plugin app onto it,
    # and hit `/api/panels/{id}/app` and `/api/panels/{id}/rpc`.
    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()

        # Mount a live plugin app onto the active connection's agent
        ctx = PluginContext(ToolRegistry(), plugin_name="live-demo")
        ctx.register_app(
            "demo-app",
            "Demo App",
            "<!doctype html><html><head><title>Demo</title></head><body>Hello App</body></html>",
            on_rpc=lambda m, p: {"echo": m, "x": p.get("x")},
        )
        # Access live connection from server closure via `/api/panels` check after registering
        # on the active WebSocket connection's agent via app state/gc lookup.
        import gc
        from codelet.web.server import Connection
        conns = [obj for obj in gc.get_objects() if isinstance(obj, Connection) and obj.agent is not None]
        assert conns, "expected active Connection"
        for c in conns:
            for p in ctx.panels:
                c.agent._applied_plugins.panels[p.id] = p

        r_html = client.get("/api/panels/demo-app/app")
        assert r_html.status_code == 200
        body = r_html.json()
        assert body["ok"] is True
        assert "window.codeletApp" in body["html"]
        assert "Hello App" in body["html"]

        r_rpc = client.post("/api/panels/demo-app/rpc", json={"method": "double", "params": {"x": 21}})
        assert r_rpc.status_code == 200
        assert r_rpc.json() == {"ok": True, "result": {"echo": "double", "x": 21}}

        r_404 = client.get("/api/panels/unknown-app/app")
        assert r_404.status_code == 404


def test_main_stage_router_automations_and_sandboxed_app_ui_contracts():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")

    # Main stage host + Automations Master-Detail + Plugin Stage + Dynamic Sidebar Nav
    assert 'id="side-plugin-nav"' in html
    assert 'id="main-stage-host"' in html
    assert 'id="stage-automations"' in html
    assert 'id="stage-plugin"' in html
    assert 'id="ms-freq-bar"' in html
    assert 'id="ms-pl-dock"' in html

    # JS Main Stage router, Automations visual editor, Side<->Main popout, and Sandbox RPC bridge
    assert "function setMainView(" in app_js
    assert "function renderSidePluginNav(" in app_js
    assert "function openPluginInMainStage(" in app_js
    assert "function dockPluginToInspector(" in app_js
    assert "function loadSandboxedPluginApp(" in app_js
    assert "function renderMainAutomationsSchedules(" in app_js
    assert 'd.type === "codelet_rpc"' in app_js
    assert 'iframe.setAttribute("sandbox", "allow-scripts")' in app_js
    assert "allow-same-origin" not in app_js

    # CSS lossless stage toggle and sandbox frame
    assert "#main.is-stage-view > #scroller" in css
    assert ".pl-app-frame" in css
