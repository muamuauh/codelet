"""Tests for GET /api/workspace/files (@-mention full-workspace indexing,
directory drill-down, fuzzy path matching, and secret exclusion)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from codelet.web.server import create_app


def test_workspace_files_lists_subdirs_drills_down_fuzzy_matches_and_hides_secrets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    # Root files + secrets + nested source & plugin files
    (tmp_path / "README.md").write_text("# demo\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".env.bak.20260806-224332").write_text("SECRET=2\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("KEY=placeholder\n", encoding="utf-8")
    (tmp_path / "secrets.dpapi.json").write_text("{}", encoding="utf-8")
    (tmp_path / "cert.pem").write_text("pem", encoding="utf-8")

    # Huge data folder should NOT starve sibling source folders under BFS
    big_data = tmp_path / "a_huge_data"
    big_data.mkdir()
    for i in range(600):
        (big_data / f"row_{i:04d}.csv").write_text("x", encoding="utf-8")

    plugin_dir = tmp_path / ".codelet" / "plugins" / "quant-ops"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "trends.py").write_text("print('trends')\n", encoding="utf-8")
    (plugin_dir / "sidebar.css").write_text(".bar {}\n", encoding="utf-8")

    src_dir = tmp_path / "src" / "ui"
    src_dir.mkdir(parents=True)
    (src_dir / "chart.py").write_text("pass\n", encoding="utf-8")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # 1. Empty query: returns top-level directories + nested files, hides all secrets
    r = client.get("/api/workspace/files", params={"workspace": str(tmp_path), "limit": 80})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    paths = [f["path"] for f in data["files"]]
    assert ".env" not in paths
    assert ".env.bak.20260806-224332" not in paths
    assert "secrets.dpapi.json" not in paths
    assert "cert.pem" not in paths
    assert ".env.example" in paths
    assert "src/" in paths
    assert any(p.endswith("trends.py") for p in paths)
    assert any(p.endswith("chart.py") for p in paths)

    # 2. Fuzzy cross-segment search finds nested plugin file
    r2 = client.get("/api/workspace/files", params={"workspace": str(tmp_path), "q": "ops/tr", "limit": 40})
    assert r2.status_code == 200
    paths2 = [f["path"] for f in r2.json()["files"]]
    assert ".codelet/plugins/quant-ops/trends.py" in paths2

    # 3. Directory prefix drill-down (e.g. "src/") lists immediate children first
    r3 = client.get("/api/workspace/files", params={"workspace": str(tmp_path), "q": "src/", "limit": 40})
    assert r3.status_code == 200
    paths3 = [f["path"] for f in r3.json()["files"]]
    assert "src/ui/" in paths3
    assert "src/ui/chart.py" in paths3
