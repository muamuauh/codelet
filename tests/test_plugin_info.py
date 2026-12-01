"""plugin_info introspection, schema defaults in ctx.config, and the
create_plugin_pack mount report -- the things models used to probe for."""
from __future__ import annotations

import json
from typing import Any

import pytest

from codelet import secret_store as ss
from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import NullSink
from codelet.llm.base import LLMClient, LLMResponse
from codelet.plugins.base import PluginContext
from codelet.plugins.loader import AppliedPlugins
from codelet.secret_store import SecretStore, secret_key
from codelet.tools.base import ToolRegistry


class _NoLLM(LLMClient):
    def chat(self, **kw: Any) -> LLMResponse:  # pragma: no cover
        raise AssertionError


@pytest.fixture()
def store(tmp_path, monkeypatch) -> SecretStore:
    s = SecretStore(tmp_path / "vault")
    monkeypatch.setattr(ss, "_default_store", s)
    return s


SEEN: dict[str, Any] = {}


class Ops:
    name = "ops"
    description = "ops plugin"
    min_api_version = 3
    settings_schema = [
        {"key": "interval", "label": "Interval", "type": "number", "default": 300},
        {"key": "host", "label": "Host", "type": "string", "default": "smtp.example.com"},
        {"key": "tag", "label": "Tag", "type": "string"},                       # no default
        {"key": "password", "label": "Password", "type": "secret"},
    ]

    def setup(self, ctx: PluginContext) -> None:
        SEEN["config"] = dict(ctx.config)
        ctx.register_command("ops", lambda a: "ok")


def test_ctx_config_merges_schema_defaults_under_saved_values(store):
    applied = AppliedPlugins()
    applied.mount_instance("ops", Ops(), ToolRegistry(), {"interval": 60, "password": "leaked-plain"}, host=None)
    assert SEEN["config"] == {"interval": 60, "host": "smtp.example.com"}      # no secret, no None default


def _agent_with_ops(store) -> AgentLoop:
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(),
                      client=_NoLLM(), sink=NullSink())
    agent.config.plugins = {"config": {"ops": {"host": "smtp.qq.com"}}}
    store.set(secret_key("ops", "password"), "ops-secret-value-1")
    agent._applied_plugins.mount_instance("ops", Ops(), agent.registry, agent.config.plugins["config"]["ops"], host=agent)
    agent._sync_from_applied()
    return agent


def test_plugin_info_overview(store, monkeypatch):
    agent = _agent_with_ops(store)
    tool = agent.registry.get("plugin_info")
    assert tool is not None and tool.read_only
    data = json.loads(tool.execute({}).output)
    assert data["plugin_api_version"] >= 3 and "secrets" in data["capabilities"]
    assert "secret" in data["settings_field_types"]
    assert "defaults" in data["config_loading"]
    assert data["secret_storage"]["backend"] == store.storage


def test_plugin_info_details_for_a_plugin(store, monkeypatch):
    import codelet.plugins.loader as loader

    agent = _agent_with_ops(store)
    # resolve_plugin() discovers from disk; point it at our in-memory plugin
    monkeypatch.setattr(loader, "resolve_plugin", lambda name, **kw: Ops() if name == "ops" else None)
    monkeypatch.setattr(loader, "discover_plugins", lambda **kw: [Ops()])
    out = agent.registry.get("plugin_info").execute({"name": "ops"})
    assert not out.is_error, out.output
    data = json.loads(out.output)
    assert data["enabled"] is True and data["min_api_version"] == 3
    assert data["effective_config"] == {"interval": 300, "host": "smtp.qq.com"}
    assert data["secrets"]["password"]["set"] is True
    assert "ops-secret-value-1" not in out.output
    assert data["registered"]["commands"] == ["ops"]
    assert data["source_file"] and data["source_file"].endswith("test_plugin_info.py")
    assert agent.registry.get("plugin_info").execute({"name": "nope"}).is_error


def test_create_plugin_pack_reports_what_was_mounted(tmp_path, store):
    from codelet.plugins.builtin.evolve import CreatePluginPackTool

    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(),
                      client=_NoLLM(), sink=NullSink())
    src = '''
from codelet.plugins.base import PluginContext

class P:
    name = "reporter"
    settings_schema = [{"key": "token", "label": "Token", "type": "secret"},
                       {"key": "n", "label": "N", "type": "number", "default": 2}]
    def setup(self, ctx: PluginContext) -> None:
        ctx.register_command("rep", lambda a: "ok")
        ctx.register_panel("rep-panel", "Rep", lambda: {"markdown": "x"})

PLUGIN = P()
'''
    res = CreatePluginPackTool(agent, plugins_dir=tmp_path).execute(
        {"name": "reporter", "description": "d", "plugin_source": src})
    assert not res.is_error, res.output
    assert "Live now:" in res.output and "/rep" in res.output and "rep-panel" in res.output
    assert "n:number" in res.output and "token:secret" in res.output
    assert "unset: token" in res.output
