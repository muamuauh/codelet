"""Tests for startup & settings latency optimizations:
1. Sandbox backend detection TTL cache + force_refresh.
2. SecretStore mtime-validated in-memory cache consistency across set/delete/external writes.
3. MCPPlugin non-blocking concurrent background connect for remote HTTP servers.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from codelet.config import SandboxConfig
from codelet.plugins.base import PluginContext
from codelet.plugins.builtin import mcp as mcp_mod
from codelet.sandbox import clear_backend_detect_cache, detect_available_backends
from codelet.secret_store import SecretStore
from codelet.tools.base import ToolRegistry


def test_secret_store_cache_avoids_redundant_decode_and_stays_consistent(tmp_path: Path, monkeypatch) -> None:
    store = SecretStore(base_dir=tmp_path, backend="file")
    decode_calls = 0
    orig_decode = store._decode

    def counting_decode(token: str) -> str:
        nonlocal decode_calls
        decode_calls += 1
        return orig_decode(token)

    monkeypatch.setattr(store, "_decode", counting_decode)

    store.set("k1", "val1")
    # Set populates plain cache directly -> 0 decodes
    assert store.get("k1") == "val1"
    assert store.get("k1") == "val1"
    assert decode_calls == 0

    # Fresh instance reads once from disk and caches decoded value
    store2 = SecretStore(base_dir=tmp_path, backend="file")
    decode_calls_2 = 0
    orig_decode_2 = store2._decode

    def counting_decode_2(token: str) -> str:
        nonlocal decode_calls_2
        decode_calls_2 += 1
        return orig_decode_2(token)

    monkeypatch.setattr(store2, "_decode", counting_decode_2)
    assert store2.get("k1") == "val1"
    assert store2.get("k1") == "val1"
    assert store2.get("k1") == "val1"
    assert decode_calls_2 == 1

    # Delete invalidates cache cleanly
    store2.delete("k1")
    assert store2.get("k1") is None


def test_sandbox_detect_cache_hits_and_force_refresh(monkeypatch) -> None:
    import codelet.sandbox as sbx_mod

    clear_backend_detect_cache()
    probe_counts = {"wsl": 0, "docker": 0}

    def fake_wsl(cfg):
        probe_counts["wsl"] += 1
        return False

    def fake_docker(cfg):
        probe_counts["docker"] += 1
        return True

    monkeypatch.setattr(sbx_mod._WSL_BWRAP, "is_available", fake_wsl)
    monkeypatch.setattr(sbx_mod._DOCKER, "is_available", fake_docker)
    monkeypatch.setattr(sbx_mod._WSL_BWRAP, "availability_detail", lambda cfg: "off")
    monkeypatch.setattr(sbx_mod._DOCKER, "availability_detail", lambda cfg: "ok")

    cfg = SandboxConfig(mode="workspace-write", backend="native")
    first = detect_available_backends(cfg)
    second = detect_available_backends(cfg)
    assert len(first) == 4 and len(second) == 4
    assert probe_counts["wsl"] == 1
    assert probe_counts["docker"] == 1

    # force_refresh re-probes
    detect_available_backends(cfg, force_refresh=True)
    assert probe_counts["wsl"] == 2
    assert probe_counts["docker"] == 2
    clear_backend_detect_cache()


def test_mcp_http_servers_connect_in_background_without_blocking_setup(monkeypatch) -> None:
    connected_evt = threading.Event()
    gate_evt = threading.Event()

    class SlowFakeHttpClient(mcp_mod.MCPServerClient):
        transport = "http"

        def __init__(self, name: str, url: str, **kw: Any) -> None:
            super().__init__(name)
            self.url = url

        def connect(self) -> list[dict[str, Any]]:
            gate_evt.wait(timeout=2.0)
            self.tools = [{"name": "search_docs", "description": "Search docs", "inputSchema": {"type": "object"}}]
            self.connected = True
            self.connecting = False
            connected_evt.set()
            return self.tools

    monkeypatch.setattr(mcp_mod, "HttpMCPClient", SlowFakeHttpClient)

    reg = ToolRegistry()
    ctx = PluginContext(
        registry=reg,
        config={"servers": {"remote_docs": {"transport": "http", "url": "https://example.invalid/mcp"}}},
        plugin_name="mcp",
    )
    t0 = time.perf_counter()
    mcp_mod.PLUGIN.setup(ctx)
    setup_ms = (time.perf_counter() - t0) * 1000
    try:
        # setup() must return immediately without waiting for remote HTTP handshake
        assert setup_ms < 200.0
        runtime = ctx.service("mcp")
        rows_before = runtime.status_rows()
        assert rows_before[0]["connecting"] is True
        assert rows_before[0]["connected"] is False

        # Release simulated network handshake -> tool registers automatically in background
        gate_evt.set()
        assert connected_evt.wait(timeout=3.0)
        # Wait briefly for post-connect registration lock
        deadline = time.monotonic() + 2.0
        while reg.get("mcp__remote_docs__search_docs") is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert reg.get("mcp__remote_docs__search_docs") is not None
        assert runtime.status_rows()[0]["connected"] is True
    finally:
        for fn in ctx.disposers:
            fn()


def test_global_read_endpoints_do_not_409_during_session_switch_race(tmp_path: Path, monkeypatch) -> None:
    """Regression: GET /api/sessions and /api/settings must return 200 even if the
    client's X-Codelet-Session header momentarily lags behind the server's active store
    during startup auto-resume or background app-plugin restore."""
    from fastapi.testclient import TestClient
    import codelet.web.server as srv_mod

    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: tmp_path / "settings.json")
    app = srv_mod.create_app(auto_refresh=False)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws_info = None
            for _ in range(20):
                ev = ws.receive_json()
                if ev.get("type") == "workspace":
                    ws_info = ev
                    break
            assert ws_info is not None
            stale_headers = {
                "X-Codelet-Connection": ws_info["connection_id"],
                "X-Codelet-Session": "stale-session-id-during-resume",
            }
            r_sess = client.get("/api/sessions", headers=stale_headers)
            assert r_sess.status_code == 200
            assert "groups" in r_sess.json()

            r_set = client.get("/api/settings", headers=stale_headers)
            assert r_set.status_code == 200
            assert "general" in r_set.json()
