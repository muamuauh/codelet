"""Phase 4 tests: Web settings API, live hot-reload, and sandbox self-test endpoint."""
from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

import codelet.web.server as srv_mod
from codelet.web.server import create_app


def test_sandbox_settings_api_save_and_self_test(tmp_path: Path, monkeypatch) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    r0 = client.get("/api/settings")
    assert r0.status_code == 200
    sbx0 = r0.json()["sandbox"]
    assert sbx0["mode"] == "workspace-write"
    assert sbx0["backend"] == "auto"
    assert sbx0["network"] == "allowlist"
    assert isinstance(sbx0["available_backends"], list)
    assert "pypi.org" in sbx0["allowed_domains"]
    assert "huggingface.co" in sbx0["allowed_domains"]

    # Reject invalid mode
    r_bad = client.post("/api/settings/sandbox", json={"mode": "invalid"})
    assert r_bad.status_code == 400

    # Save valid custom sandbox settings
    r1 = client.post(
        "/api/settings/sandbox",
        json={
            "mode": "read-only",
            "backend": "auto",
            "network": "off",
            "allowed_domains": ["pypi.org", "github.com"],
            "memory_limit_mb": 2048,
            "max_processes": 32,
        },
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert body1["sandbox"]["mode"] == "read-only"
    assert body1["sandbox"]["network"] == "off"
    assert body1["sandbox"]["memory_limit_mb"] == 2048
    assert body1["sandbox"]["max_processes"] == 32

    # Self-test endpoint runs real sandbox verification
    if os.name == "nt":
        r_test = client.post(
            "/api/settings/sandbox/test",
            json={"mode": "workspace-write", "backend": "native", "network": "allowlist"},
        )
        assert r_test.status_code == 200
        rep = r_test.json()
        assert rep["ok"] is True, rep
        assert rep["backend"] == "windows_native"
        assert len(rep["checks"]) == 3
