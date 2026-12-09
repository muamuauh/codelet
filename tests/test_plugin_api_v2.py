"""Plugin API v2: capabilities, managed background tasks, notify / submit_prompt /
refresh_panel host hooks, UI overrides (branding/theme/css), API-version gating,
create_plugin_pack(plugin_source=...), and the web wiring end to end."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import RecordingSink
from codelet.llm.base import LLMClient, LLMResponse
from codelet.plugins.base import PluginContext
from codelet.plugins.loader import apply_plugins, list_available_plugins
from codelet.plugins.runtime import (
    CAPABILITIES,
    PLUGIN_API_VERSION,
    BackgroundTask,
    file_data_uri,
    merge_ui,
    validate_branding,
    validate_theme,
)
from codelet.tools.base import ToolRegistry


class _Client(LLMClient):
    def chat(self, *, on_text: Any = None, **kw: Any) -> LLMResponse:
        return LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}],
                           stop_reason="end_turn")


def _wait_for(pred, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _loop_with(*plugins: Any, sink: RecordingSink | None = None) -> AgentLoop:
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO),
                      registry=ToolRegistry(), client=_Client(), sink=sink or RecordingSink())
    for p in plugins:
        agent._applied_plugins.mount_instance(p.name, p, agent.registry, {}, host=agent)
    agent._sync_from_applied()
    return agent


# ---------------------------------------------------------------- capabilities

def test_capabilities_and_version_exposed():
    ctx = PluginContext(ToolRegistry(), plugin_name="x")
    assert ctx.api_version == PLUGIN_API_VERSION >= 2
    for cap in ("background", "notify", "submit_prompt", "branding", "theme", "css", "refresh_panel"):
        assert ctx.has(cap) and cap in CAPABILITIES
    assert not ctx.has("teleport")


def test_min_api_version_gate_skips_plugin():
    class Future:
        name = "future"
        min_api_version = PLUGIN_API_VERSION + 1
        def setup(self, ctx): raise AssertionError("must not run")

    applied = apply_plugins(ToolRegistry(), {}, extra=[Future()], plugin_dirs=[])
    assert "future" not in applied.names
    assert "plugin API" in applied.skipped["future"]


# ---------------------------------------------------------------- background tasks

def test_background_interval_runs_and_stops_on_unmount():
    ticks: list[float] = []

    class Ticker:
        name = "ticker"
        def setup(self, ctx: PluginContext) -> None:
            ctx.background(lambda: ticks.append(time.monotonic()), interval=0.01)

    agent = _loop_with(Ticker())
    assert _wait_for(lambda: len(ticks) >= 3)
    handle = agent._applied_plugins.handles["ticker"]
    task = handle.background_tasks[0]
    agent.unmount_plugin("ticker")
    assert not task.alive
    n = len(ticks)
    time.sleep(0.05)
    assert len(ticks) == n


def test_background_not_started_without_live_host():
    started = threading.Event()

    class P:
        name = "p"
        def setup(self, ctx: PluginContext) -> None:
            assert ctx.live is False
            assert ctx.background(started.set) is None

    applied = apply_plugins(ToolRegistry(), {}, extra=[P()], plugin_dirs=[])  # host=None (listing)
    assert "p" in applied.names
    time.sleep(0.05)
    assert not started.is_set()


def test_background_task_passes_itself_and_supports_async():
    seen: list[Any] = []

    def body(task):
        seen.append(task)

    async def abody():
        seen.append("async")

    t1 = BackgroundTask(body, interval=None, delay=0, name="t1").start()
    t2 = BackgroundTask(abody, interval=None, delay=0, name="t2").start()
    assert _wait_for(lambda: len(seen) == 2)
    t1.stop(); t2.stop()
    assert t1 in seen and "async" in seen


def test_background_errors_are_reported_not_fatal():
    sink = RecordingSink()
    calls: list[int] = []

    class Boom:
        name = "boom"
        def setup(self, ctx: PluginContext) -> None:
            def bad():
                calls.append(1)
                raise ValueError("nope")
            ctx.background(bad, interval=0.01)

    agent = _loop_with(Boom(), sink=sink)
    assert _wait_for(lambda: len(calls) >= 3)          # keeps its schedule after failing
    agent.unmount_plugin("boom")
    notices = [e for e in sink.events if e[0] == "notice" and "nope" in e[1]]
    assert len(notices) == 1                            # rate-limited to one report
    assert notices[0][2] == "warn" and notices[0][1].startswith("[boom]")


def test_background_rejects_non_positive_interval():
    with pytest.raises(ValueError):
        BackgroundTask(lambda: None, interval=0, delay=0, name="x")


# ---------------------------------------------------------------- host hooks

def test_notify_routes_to_sink_from_thread():
    sink = RecordingSink()

    class N:
        name = "n"
        def setup(self, ctx: PluginContext) -> None:
            ctx.background(lambda: ctx.notify("hello", level="warn"))

    agent = _loop_with(N(), sink=sink)
    assert _wait_for(lambda: ("notice", "[n] hello", "warn") in sink.events)
    agent.unmount_plugin("n")


def test_submit_prompt_requires_ui_submitter():
    holder: dict[str, PluginContext] = {}

    class S:
        name = "s"
        def setup(self, ctx: PluginContext) -> None:
            holder["ctx"] = ctx

    agent = _loop_with(S())
    ctx = holder["ctx"]
    assert ctx.submit_prompt("run") is False             # CLI / no UI
    got: list[tuple[str, str]] = []
    agent.prompt_submitter = lambda text, source: got.append((text, source))
    assert ctx.submit_prompt("run") is True
    assert ctx.submit_prompt("   ") is False
    assert got == [("run", "s")]


def test_refresh_panel_pushes_panel_data():
    frames: list[dict] = []
    holder: dict[str, PluginContext] = {}

    class Pn:
        name = "pn"
        def setup(self, ctx: PluginContext) -> None:
            holder["ctx"] = ctx
            ctx.register_panel("pp", "P", lambda: {"markdown": "**hi**"})

    agent = _loop_with(Pn())
    agent.plugin_event_sink = frames.append
    holder["ctx"].refresh_panel("pp")
    assert frames and frames[0]["type"] == "panel_data" and frames[0]["markdown"] == "**hi**"


def test_polling_panel_advertises_policy_and_skips_push_render():
    frames = []
    calls = []

    class Pn:
        name = "polling"

        def setup(self, ctx: PluginContext) -> None:
            def render(params):
                calls.append(params)
                return {"markdown": "status"}

            ctx.register_panel("poll", "Status", render, auto_refresh_seconds=60)

    agent = _loop_with(Pn())
    agent.plugin_event_sink = frames.append
    assert agent.panels_state()[0]["auto_refresh_seconds"] == 60
    agent.plugin_refresh_panel("poll")
    assert calls == frames == []
    assert agent.render_panel("poll", {"action": "example"})["markdown"] == "status"
    assert agent.render_panel("poll")["markdown"] == "status"
    assert calls == [{"action": "example"}, {}]


def test_data_dir_is_per_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    ctx = PluginContext(ToolRegistry(), plugin_name="my plugin/../x")
    d = ctx.data_dir
    assert d.is_dir() and d.parent == tmp_path / ".codelet" / "plugin-data"
    assert "/" not in d.name and "\\" not in d.name


# ---------------------------------------------------------------- UI overrides

def test_branding_theme_css_merge_and_revert():
    class Brand:
        name = "brand"
        def setup(self, ctx: PluginContext) -> None:
            ctx.set_branding(app_name="QuantDesk", logo_text="Q")
            ctx.set_theme({"accent": "#7c3aed"})
            ctx.set_theme({"--bg": "#000"}, mode="dark")
            ctx.add_css(".x { color: red }")

    class Later:
        name = "later"
        def setup(self, ctx: PluginContext) -> None:
            ctx.set_branding(app_name="Override")

    agent = _loop_with(Brand(), Later())
    ui = agent.ui_overrides_state()
    assert ui["branding"] == {"app_name": "Override", "logo_text": "Q"}
    assert ui["sources"]["branding.app_name"] == "later"
    assert ui["theme"]["light"] == {"--accent": "#7c3aed"}
    assert ui["theme"]["dark"] == {"--accent": "#7c3aed", "--bg": "#000"}
    assert ui["css"] == [{"plugin": "brand", "css": ".x { color: red }"}]
    rows = {r["name"]: r for r in list_available_plugins({}, applied=agent._applied_plugins)}
    assert rows.get("brand", {}).get("contributes_ui") in (True, None)  # extra plugins aren't listed

    agent.unmount_plugin("later")
    assert agent.ui_overrides_state()["branding"]["app_name"] == "QuantDesk"
    agent.unmount_plugin("brand")
    ui = agent.ui_overrides_state()
    assert ui["branding"] == {} and ui["css"] == [] and ui["theme"] == {"light": {}, "dark": {}}


def test_invalid_branding_aborts_setup_with_reason():
    class Bad:
        name = "bad"
        def setup(self, ctx: PluginContext) -> None:
            ctx.set_branding(app_title="nope")

    applied = apply_plugins(ToolRegistry(), {}, extra=[Bad()], plugin_dirs=[])
    assert "bad" not in applied.names
    assert "unknown branding field" in applied.skipped["bad"]


def test_validators():
    with pytest.raises(ValueError):
        validate_branding({"logo_url": "file:///etc/passwd"})
    with pytest.raises(ValueError):
        validate_branding({"logo_text": "toolong"})
    assert validate_branding({"logo_url": "data:image/png;base64,AAA"})["logo_url"].startswith("data:")
    with pytest.raises(ValueError):
        validate_theme({"accent": "red; } body { display:none"}, "both")
    with pytest.raises(ValueError):
        validate_theme({"bad name": "red"}, "both")
    with pytest.raises(ValueError):
        validate_theme({"accent": "red"}, "sepia")
    assert validate_theme({"accent": "red"}, "LIGHT") == ("light", {"--accent": "red"})
    ctx = PluginContext(ToolRegistry(), plugin_name="c")
    with pytest.raises(ValueError):
        ctx.add_css("</style><script>alert(1)</script>")


def test_file_data_uri(tmp_path):
    svg = tmp_path / "logo.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    assert file_data_uri(svg).startswith("data:image/svg+xml;base64,")
    txt = tmp_path / "a.txt"
    txt.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        file_data_uri(txt)


def test_merge_ui_ignores_empty():
    merged = merge_ui([("a", {}), ("b", {"branding": {"app_name": "B"}})])
    assert merged["branding"] == {"app_name": "B"}


# ---------------------------------------------------------------- create_plugin_pack

_PACK_SRC = '''
from codelet.plugins.base import PluginContext

class P:
    name = "handmade"
    description = "hand-written pack"
    def setup(self, ctx: PluginContext) -> None:
        ctx.register_command("hm", lambda args: "hm ok")
        ctx.set_branding(app_name="Handmade")

PLUGIN = P()
'''


def test_create_plugin_pack_with_plugin_source(tmp_path):
    from codelet.plugins.builtin.evolve import CreatePluginPackTool

    agent = _loop_with()
    tool = CreatePluginPackTool(agent, plugins_dir=tmp_path)
    res = tool.execute({"name": "handmade", "description": "d", "plugin_source": _PACK_SRC})
    assert not res.is_error, res.output
    assert (tmp_path / "handmade" / "plugin.py").read_text(encoding="utf-8").strip() == _PACK_SRC.strip()
    assert agent.run_command("hm") == "hm ok"
    assert agent.ui_overrides_state()["branding"]["app_name"] == "Handmade"


def test_create_plugin_pack_plugin_source_validation(tmp_path):
    from codelet.plugins.builtin.evolve import CreatePluginPackTool

    tool = CreatePluginPackTool(None, plugins_dir=tmp_path)
    r = tool.execute({"name": "x", "description": "d", "plugin_source": "def broken(:\n PLUGIN=1"})
    assert r.is_error and "compile" in r.output
    r = tool.execute({"name": "x", "description": "d", "plugin_source": "x = 1"})
    assert r.is_error and "PLUGIN" in r.output
    r = tool.execute({"name": "x", "description": "d", "plugin_source": _PACK_SRC,
                      "tools": [{"name": "t", "code": "return 1"}]})
    assert r.is_error and "not both" in r.output
    preview = tool.preview_diff({"name": "x", "description": "d", "plugin_source": _PACK_SRC})
    assert preview and "--- plugin.py ---" in preview and "Handmade" in preview


# ---------------------------------------------------------------- web wiring

_WEB_PLUGIN = '''
from codelet.plugins.base import PluginContext

class Waker:
    name = "waker"
    description = "wakes the agent"
    def setup(self, ctx: PluginContext) -> None:
        ctx.set_branding(app_name="WakeDesk")
        ctx.register_panel("wk", "Wake", lambda: {"markdown": "tick"})
        def go():
            ctx.notify("waking")
            ctx.submit_prompt("scheduled check")
        ctx.background(go, delay=0.05)

PLUGIN = Waker()
'''


@pytest.fixture()
def web_client(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.llm.models import ModelCatalog
    from codelet.web.server import create_app

    plugdir = tmp_path / "ws" / ".codelet" / "plugins"
    plugdir.mkdir(parents=True)
    (plugdir / "waker.py").write_text(_WEB_PLUGIN, encoding="utf-8")
    cwd = os.getcwd()
    os.chdir(tmp_path / "ws")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: _Client())
    monkeypatch.setattr("codelet.plugins.builtin.cockpit.default_usage_path", lambda: tmp_path / "u.jsonl")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    try:
        yield TestClient(create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False))
    finally:
        os.chdir(cwd)


def test_web_plugin_branding_and_wakeup(web_client):
    with web_client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "set_plugin_enabled", "name": "waker", "enabled": True})
        frames: list[dict] = []
        for _ in range(80):
            f = ws.receive_json()
            frames.append(f)
            if f["type"] == "turn_done":
                break
        types = [f["type"] for f in frames]
        ui = [f["ui_overrides"] for f in frames
              if f["type"] == "plugins" and f.get("ui_overrides", {}).get("branding")]
        assert ui and ui[-1]["branding"]["app_name"] == "WakeDesk"
        assert any(f["type"] == "notice" and f["message"] == "[waker] waking" for f in frames)
        ext = [f for f in frames if f["type"] == "external_prompt"]
        assert ext and ext[0]["source"] == "waker" and "scheduled check" in ext[0]["text"]
        assert "turn_done" in types and types.index("external_prompt") < types.index("turn_done")

        ws.send_json({"type": "set_plugin_enabled", "name": "waker", "enabled": False})
        for _ in range(20):
            f = ws.receive_json()
            if f["type"] == "plugins":
                assert f["ui_overrides"]["branding"] == {}
                break
        else:
            raise AssertionError("no plugins frame after disabling")


def test_plugin_confirm_capability_and_fail_closed():
    import asyncio
    from codelet.plugins.runtime import use_turn_context

    seen: list[tuple[str, str]] = []
    ctx_ref: list[PluginContext] = []

    class GuardPlugin:
        name = "guard"
        def setup(self, ctx: PluginContext) -> None:
            assert ctx.has("confirm")
            ctx_ref.append(ctx)

    async def _approve(tool: str, preview: str) -> bool:
        seen.append((tool, preview))
        return "ALLOW_ME" in preview

    agent = AgentLoop(
        config=Config(),
        registry=ToolRegistry(),
        client=_Client(),
        sink=RecordingSink(),
        confirm_callback=_approve,
    )
    apply_plugins(agent.registry, {}, extra=[GuardPlugin()], plugin_dirs=[], host=agent)
    ctx = ctx_ref[0]

    # Interactive user turn -> delegates to confirm_callback
    assert asyncio.run(ctx.confirm("🛡 guard confirm", "ALLOW_ME\n+line")) is True
    assert seen[-1] == ("🛡 guard confirm", "ALLOW_ME\n+line")
    assert asyncio.run(ctx.confirm("🛡 guard confirm", "DENY_ME")) is False

    # Automated background turn -> fail-closed unless allow_automated=True
    with use_turn_context(source="cron", permission_mode="auto"):
        assert asyncio.run(ctx.confirm("🛡 guard confirm", "ALLOW_ME")) is False
        assert asyncio.run(ctx.confirm("🛡 guard confirm", "ALLOW_ME", allow_automated=True)) is True

    # Non-interactive host (no confirm_callback) -> fail-closed
    agent_headless = AgentLoop(
        config=Config(),
        registry=ToolRegistry(),
        client=_Client(),
        sink=RecordingSink(),
        confirm_callback=None,
    )
    ctx_headless = PluginContext(agent_headless.registry, host=agent_headless, plugin_name="guard")
    assert asyncio.run(ctx_headless.confirm("🛡 guard confirm", "ALLOW_ME")) is False
