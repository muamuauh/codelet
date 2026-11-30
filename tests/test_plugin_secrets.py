"""Plugin secrets: encrypted store, settings_schema type "secret", ctx.secret /
ctx.secret_env, redaction of tool output, and the Settings endpoint."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from codelet import secret_store as ss
from codelet.plugins.base import PluginContext
from codelet.plugins.loader import AppliedPlugins, list_available_plugins
from codelet.secret_store import SecretStore, mask, redact, register_redaction, secret_key
from codelet.tools.base import Tool, ToolRegistry, ToolResult


@pytest.fixture()
def store(tmp_path, monkeypatch) -> SecretStore:
    s = SecretStore(tmp_path / "vault")
    monkeypatch.setattr(ss, "_default_store", s)
    return s


# ---------------------------------------------------------------- store


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip_and_no_plaintext_on_disk(tmp_path):
    s = SecretStore(tmp_path)
    assert s.storage == "dpapi"
    s.set("plugin.p.k", "s3cret-value-xyz")
    assert s.get("plugin.p.k") == "s3cret-value-xyz"
    raw = s.path.read_text(encoding="utf-8")
    assert "s3cret" not in raw and json.loads(raw)["storage"] == "dpapi"
    s.delete("plugin.p.k")
    assert s.get("plugin.p.k") is None and not s.has("plugin.p.k")


def test_file_backend_roundtrip(tmp_path):
    s = SecretStore(tmp_path, backend="file")
    s.set("a", "value-123456")
    assert s.get("a") == "value-123456"
    if os.name != "nt":
        assert (s.path.stat().st_mode & 0o777) == 0o600
    s.set("a", "")                                   # empty == delete
    assert s.get("a") is None


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_undecryptable_entry_reads_as_unset(tmp_path):
    s = SecretStore(tmp_path)
    s.base_dir.mkdir(parents=True, exist_ok=True)
    s.path.write_text(json.dumps({"version": 1, "entries": {"x": "bm90LWRwYXBp"}}), encoding="utf-8")
    assert s.get("x") is None


def test_mask_and_redaction():
    assert mask("") == "" and mask("abcd") == "••••"
    assert mask("abcdefgh") == "••••gh" and mask("sk-abcdefghijkl") == "••••ijkl"
    register_redaction("short")                       # < 6 chars: ignored, too risky
    assert redact("a short word") == "a short word"
    register_redaction("pw-9f8e7d6c")
    assert redact("SMTP_PASSWORD=pw-9f8e7d6c\n") == "SMTP_PASSWORD=[REDACTED]\n"


# ---------------------------------------------------------------- plugin API


def test_ctx_secret_and_secret_env(store):
    store.set(secret_key("mail", "smtp_password"), "smtp-pass-424242")
    ctx = PluginContext(ToolRegistry(), plugin_name="mail")
    assert ctx.has("secrets") and ctx.api_version >= 3
    assert ctx.secret("smtp_password") == "smtp-pass-424242"
    assert ctx.secret("missing") is None
    env = ctx.secret_env({"SMTP_PASSWORD": "smtp_password", "LLM_KEY": "missing"})
    assert env == {"SMTP_PASSWORD": "smtp-pass-424242"}
    assert "smtp-pass-424242" not in redact("pw is smtp-pass-424242")      # registered on read


class _SecretPlugin:
    name = "vaulty"
    settings_schema = [
        {"key": "host", "label": "Host", "type": "string", "default": "smtp.example.com"},
        {"key": "password", "label": "Password", "type": "secret"},
    ]

    def setup(self, ctx: PluginContext) -> None:
        pass


def test_listing_exposes_only_masked_state(store):
    store.set(secret_key("vaulty", "password"), "listing-secret-777")
    applied = AppliedPlugins()
    applied.mount_instance("vaulty", _SecretPlugin(), ToolRegistry(), {}, host=None)
    from codelet.plugins import loader

    rows = list_available_plugins(
        {"config": {"vaulty": {"host": "h", "password": "legacy-plaintext-999"}}},
        applied=applied, plugin_dirs=[],
    )
    # discovered plugins come from plugin_dirs; build the row through the same helpers instead
    schema = loader._normalize_settings_schema(_SecretPlugin.settings_schema)
    assert loader._public_config({"host": "h", "password": "legacy-plaintext-999"}, schema) == {"host": "h"}
    view = loader._secrets_view("vaulty", schema)
    assert view == {"password": {"set": True, "preview": mask("listing-secret-777")}}
    assert all("listing-secret-777" not in json.dumps(r) for r in rows)


def test_tool_output_is_redacted_after_mount(store):
    from codelet.agent_loop import AgentLoop
    from codelet.config import Config, PermissionMode
    from codelet.events import RecordingSink
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall

    store.set(secret_key("vaulty", "password"), "tool-leak-secret-31337")

    class Leaky(Tool):
        read_only = True
        @property
        def name(self) -> str: return "leak"
        @property
        def description(self) -> str: return "prints env"
        @property
        def input_schema(self) -> dict[str, Any]: return {"type": "object", "properties": {}}
        def execute(self, params: dict[str, Any]) -> ToolResult:
            return ToolResult(output="SMTP_PASSWORD=tool-leak-secret-31337")

    class Script(LLMClient):
        def __init__(self) -> None:
            self.n = 0
        def chat(self, **kw: Any) -> LLMResponse:
            self.n += 1
            if self.n == 1:
                c = ToolCall(id="t1", name="leak", input={})
                return LLMResponse(text_blocks=[], tool_calls=[c], stop_reason="tool_use",
                                   raw_content=[{"type": "tool_use", "id": "t1", "name": "leak", "input": {}}])
            return LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")

    reg = ToolRegistry()
    reg.register(Leaky())
    sink = RecordingSink()
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg, client=Script(), sink=sink)
    agent._applied_plugins.mount_instance("vaulty", _SecretPlugin(), agent.registry, {}, host=agent)
    agent.run("go")
    blob = json.dumps(agent.context.messages) + json.dumps(sink.events)
    assert "tool-leak-secret-31337" not in blob and "SMTP_PASSWORD=[REDACTED]" in blob


# ---------------------------------------------------------------- endpoint


_PLUGIN_SRC = '''
from codelet.plugins.base import PluginContext

class P:
    name = "mailer"
    description = "test"
    settings_schema = [
        {"key": "host", "label": "Host", "type": "string", "default": "smtp.example.com"},
        {"key": "smtp_password", "label": "SMTP password", "type": "secret"},
    ]
    def setup(self, ctx: PluginContext) -> None:
        pass

PLUGIN = P()
'''


def test_settings_endpoint_stores_secrets_encrypted_not_in_settings_json(tmp_path, monkeypatch, store):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.web.server import create_app

    (tmp_path / ".codelet" / "plugins").mkdir(parents=True)
    (tmp_path / ".codelet" / "plugins" / "mailer.py").write_text(_PLUGIN_SRC, encoding="utf-8")
    settings_file = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: settings_file)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws.json")
    client = TestClient(create_app(auto_refresh=False))

    r = client.post("/api/settings/plugin", json={
        "name": "mailer",
        "config": {"host": "smtp.qq.com", "smtp_password": "sneaky-plaintext-1"},   # must be stripped
        "secrets": {"smtp_password": "endpoint-secret-555"},
    }).json()
    assert r["ok"] is True
    on_disk = settings_file.read_text(encoding="utf-8")
    assert "endpoint-secret-555" not in on_disk and "sneaky-plaintext-1" not in on_disk
    assert json.loads(on_disk)["plugins"]["config"]["mailer"] == {"host": "smtp.qq.com"}
    assert store.get(secret_key("mailer", "smtp_password")) == "endpoint-secret-555"
    row = next(p for p in r["plugins"] if p["name"] == "mailer")
    assert row["secrets"]["smtp_password"] == {"set": True, "preview": mask("endpoint-secret-555")}
    assert "endpoint-secret-555" not in json.dumps(r)

    bad = client.post("/api/settings/plugin", json={"name": "mailer", "config": {}, "secrets": {"host": "x"}})
    assert bad.status_code == 400

    r = client.post("/api/settings/plugin", json={"name": "mailer", "config": {}, "secrets": {"smtp_password": None}}).json()
    assert r["ok"] and store.get(secret_key("mailer", "smtp_password")) is None
