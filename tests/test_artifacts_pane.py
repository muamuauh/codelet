"""Tests for unified Artifacts & Plan pane (backend registry, preview APIs, WS sync, UI contracts)."""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse
from codelet.persistence import session as session_mod
from codelet.persistence.artifacts import (
    classify_artifact_path,
    extract_artifact_title,
    is_auto_capturable_artifact,
    normalize_artifacts,
    upsert_artifact,
)
from codelet.persistence.session import SessionStore, load_session, restore_into
from codelet.tools.base import ToolRegistry
from codelet.web.server import create_app


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"

# Minimal valid 1x1 transparent PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class _NoopClient(LLMClient):
    def chat(self, **kwargs: Any) -> LLMResponse:
        return LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")


def test_artifact_classification_filtering_and_upsert(tmp_path):
    assert classify_artifact_path("docs/research.md") == "markdown"
    assert classify_artifact_path("out/demo.html") == "html"
    assert classify_artifact_path("charts/flow.svg") == "svg"
    assert classify_artifact_path("shots/ui.png") == "image"
    assert classify_artifact_path("data/results.csv") == "csv"
    assert classify_artifact_path("src/app.py") is None

    # Auto-capture includes deliverables, skips noisy config/test/README files
    assert is_auto_capturable_artifact(tmp_path / "docs" / "research_report.md", workspace=tmp_path) is True
    assert is_auto_capturable_artifact(tmp_path / "preview.html", workspace=tmp_path) is True
    assert is_auto_capturable_artifact(tmp_path / "README.md", workspace=tmp_path) is False
    assert is_auto_capturable_artifact(tmp_path / "CLAUDE.md", workspace=tmp_path) is False
    assert is_auto_capturable_artifact(tmp_path / "tests" / "fixture.html", workspace=tmp_path) is False
    assert is_auto_capturable_artifact(tmp_path / "node_modules" / "pkg" / "index.html", workspace=tmp_path) is False

    md_file = tmp_path / "report.md"
    md_file.write_text("# 2026 Market Research\n\nBody text.\n", encoding="utf-8")
    html_file = tmp_path / "dashboard.html"
    html_file.write_text("<html><head><title>Sales Dashboard</title></head><body>Hi</body></html>", encoding="utf-8")

    assert extract_artifact_title(md_file, "markdown") == "2026 Market Research"
    assert extract_artifact_title(html_file, "html") == "Sales Dashboard"

    arts, e1 = upsert_artifact([], path=md_file, workspace=tmp_path)
    arts, e2 = upsert_artifact(arts, path=html_file, workspace=tmp_path)
    assert e1 is not None and e2 is not None
    assert [a["kind"] for a in arts] == ["html", "markdown"]
    # Re-upserting md_file moves it back to the top without duplicates
    arts, _ = upsert_artifact(arts, path=md_file, workspace=tmp_path)
    assert len(arts) == 2
    assert arts[0]["title"] == "2026 Market Research"
    assert len(normalize_artifacts(arts)) == 2


def test_session_persistence_roundtrips_artifacts(tmp_path):
    report = tmp_path / "audit.md"
    report.write_text("# Security Audit\n", encoding="utf-8")
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(), client=_NoopClient(), workspace=tmp_path)
    agent.context.add_user_message("audit")
    agent.artifacts, _ = upsert_artifact([], path=report, workspace=tmp_path)

    store = SessionStore(session_id="sess-art-1", base_dir=tmp_path)
    store.record(agent)

    snap = load_session("sess-art-1", base_dir=tmp_path)
    fresh = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(), client=_NoopClient(), workspace=tmp_path)
    restore_into(fresh, snap)
    assert len(fresh.artifacts) == 1
    assert fresh.artifacts[0]["title"] == "Security Audit"
    assert fresh.artifacts[0]["kind"] == "markdown"


def test_artifacts_http_preview_apis_and_security_guards(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")

    (tmp_path / "report.md").write_text("# Findings\n\nAll good.\n", encoding="utf-8")
    (tmp_path / "page.html").write_text("<html><head><title>Demo</title></head><body><h1>Hi</h1></body></html>", encoding="utf-8")
    (tmp_path / "pic.png").write_bytes(_TINY_PNG)
    (tmp_path / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # 1. Markdown & HTML content endpoints
    r_md = client.get("/api/artifacts/content", params={"path": "report.md", "workspace": str(tmp_path)})
    assert r_md.status_code == 200
    body_md = r_md.json()
    assert body_md["kind"] == "markdown"
    assert body_md["title"] == "Findings"
    assert "All good." in body_md["content"]

    r_html = client.get("/api/artifacts/content", params={"path": "page.html", "workspace": str(tmp_path)})
    assert r_html.status_code == 200
    assert r_html.json()["kind"] == "html"
    assert r_html.json()["title"] == "Demo"

    # 2. Image content returns raw_url and raw endpoint serves image bytes safely
    r_img = client.get("/api/artifacts/content", params={"path": "pic.png", "workspace": str(tmp_path)})
    assert r_img.status_code == 200
    raw_url = r_img.json()["raw_url"]
    r_raw = client.get(raw_url)
    assert r_raw.status_code == 200
    assert r_raw.headers["content-type"] == "image/png"
    assert r_raw.headers["x-content-type-options"] == "nosniff"
    assert r_raw.content == _TINY_PNG

    # 3. Raw endpoint refuses HTML (must render inside sandboxed iframe srcdoc, never same-origin)
    r_raw_html = client.get("/api/artifacts/raw", params={"path": "page.html", "workspace": str(tmp_path)})
    assert r_raw_html.status_code == 400

    # 4. Sensitive files (.env) and out-of-workspace paths are blocked with 403
    r_env = client.get("/api/artifacts/content", params={"path": ".env", "workspace": str(tmp_path)})
    assert r_env.status_code == 403


def test_ws_pin_remove_and_resume_artifacts_and_ui_sandbox_contract(tmp_path, monkeypatch):
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(session_mod, "SESSION_DIR", sess_dir)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.chdir(tmp_path)

    html_file = tmp_path / "proto.html"
    html_file.write_text("<html><head><title>Proto</title></head><body>Demo</body></html>", encoding="utf-8")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    def _recv_until(ws, target_type: str, limit: int = 30) -> dict[str, Any]:
        for _ in range(limit):
            frame = ws.receive_json()
            if frame.get("type") == target_type:
                return frame
        raise AssertionError(f"did not receive {target_type}")

    with client.websocket_connect("/ws") as ws:
        for _ in range(8):
            ws.receive_json()
        ws.send_json({"type": "pin_artifact", "path": "proto.html"})
        art_frame = _recv_until(ws, "artifacts")
        assert len(art_frame["artifacts"]) == 1
        aid = art_frame["artifacts"][0]["id"]
        assert art_frame["artifacts"][0]["title"] == "Proto"

        ws.send_json({"type": "remove_artifact", "id": aid})
        art_frame2 = _recv_until(ws, "artifacts")
        assert art_frame2["artifacts"] == []

    # Frontend UI & sandbox security contract
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    assert 'id="art-select"' in html
    assert 'id="artifact-active"' in html
    assert 'id="plan-more-btn"' in html
    assert 'function renderArtifactsHub(' in app_js
    assert 'function openFileArtifact(' in app_js
    assert 'iframe.setAttribute("sandbox", "allow-scripts")' in app_js
    assert "allow-same-origin" not in app_js
    assert ".art-html-frame" in css


def test_should_capture_turn_as_plan_blocks_soft_plan_and_edited_turns():
    from codelet.persistence.plans import should_capture_turn_as_plan
    from codelet.plugins.base import TurnPolicy

    # 1. Soft-routed plan (read_only=False) in AUTO mode must NOT overwrite plan_state
    a_soft = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(), client=_NoopClient())
    a_soft._turn = TurnPolicy("plan", read_only=False, note="soft")
    assert should_capture_turn_as_plan(a_soft) is False

    # 2. Strict read-only plan turn with no edits -> capture
    a_ro = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=ToolRegistry(), client=_NoopClient())
    a_ro._turn = TurnPolicy("plan", read_only=True, note="strict")
    assert should_capture_turn_as_plan(a_ro) is True

    # 3. PLAN permission mode with no edits -> capture
    a_plan = AgentLoop(config=Config(permission_mode=PermissionMode.PLAN), registry=ToolRegistry(), client=_NoopClient())
    assert should_capture_turn_as_plan(a_plan) is True

    # 4. Any turn that edited workspace files -> never capture as draft plan
    a_plan.last_edited_files = ["src/qtf/analysis/attribution.py"]
    assert should_capture_turn_as_plan(a_plan) is False
    a_ro.last_edited_files = ["src/qtf/analysis/attribution.py"]
    assert should_capture_turn_as_plan(a_ro) is False

    # 5. Approving a plan clears soft `plan` turn policy so post-approval execution never re-captures
    a_soft._apply_plan_decision("T", "# Plan", {"decision": "approve", "target_mode": "auto"}, PermissionMode.AUTO)
    assert a_soft._turn is not None and a_soft._turn.label == "edit"
