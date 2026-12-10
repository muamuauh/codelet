"""Phase 3 tests: Verify-Before-Finish self-repair, Background Goal Runs & Cockpit Audit."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.autonomy import detect_verify_command, run_verification
from codelet.config import AutonomyConfig, Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall


def test_detect_and_run_verification(tmp_path: Path):
    assert detect_verify_command(tmp_path, "echo ok") == "echo ok"
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}), encoding="utf-8")
    assert detect_verify_command(tmp_path) == "npm test"

    ok_res = run_verification(tmp_path, f'"{sys.executable}" -c "print(123)"')
    assert ok_res.ok is True and "123" in ok_res.output

    bad_res = run_verification(tmp_path, f'"{sys.executable}" -c "import sys; print(\'boom\'); sys.exit(2)"')
    assert bad_res.ok is False and bad_res.exit_code == 2 and "boom" in bad_res.output


def test_agent_loop_verify_before_finish_auto_repairs(tmp_path: Path):
    """End-to-end: model writes broken code and tries to finish; Verify-Before-Finish
    runs verification, fails, injects `<verify_failed>`, and model repairs on retry."""

    class _RepairClient(LLMClient):
        def __init__(self) -> None:
            self.step = 0

        def chat(self, *, messages: Any = None, **kw: Any) -> LLMResponse:
            self.step += 1
            if self.step == 1:
                call = ToolCall(id="w1", name="write_file", input={"path": "val.txt", "content": "bad\n"})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[call],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "w1", "name": "write_file", "input": call.input}],
                )
            if self.step == 2:
                return LLMResponse(text_blocks=["初版完成"], raw_content=[{"type": "text", "text": "初版完成"}], stop_reason="end_turn")
            if self.step == 3:
                assert any("<verify_failed" in json.dumps(m, ensure_ascii=False) for m in (messages or []))
                call = ToolCall(id="w2", name="write_file", input={"path": "val.txt", "content": "good\n"})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[call],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "w2", "name": "write_file", "input": call.input}],
                )
            return LLMResponse(text_blocks=["已修复并通过验收"], raw_content=[{"type": "text", "text": "已修复并通过验收"}], stop_reason="end_turn")

    verify_cmd = f'"{sys.executable}" -c "import pathlib, sys; sys.exit(0 if pathlib.Path(\'val.txt\').read_text().strip()==\'good\' else 1)"'
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        autonomy=AutonomyConfig(
            verify_before_finish_enabled=True,
            verify_command=verify_cmd,
            verify_max_retries=2,
        ),
    )
    loop = AgentLoop(config=cfg, client=_RepairClient(), workspace=tmp_path)
    out = loop.run("写 val.txt 为 good")
    assert "通过验收" in out
    assert (tmp_path / "val.txt").read_text(encoding="utf-8").strip() == "good"
    assert loop.autonomy_audit.summary()["verify_runs"] == 2


def test_background_goal_runs_api_and_toggle(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.llm.models import ModelCatalog

    class _QuickClient(LLMClient):
        def chat(self, **kw: Any) -> LLMResponse:
            return LLMResponse(text_blocks=["目标已完成"], raw_content=[{"type": "text", "text": "目标已完成"}], stop_reason="end_turn")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: _QuickClient())

    from codelet.web.server import create_app
    app = create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False)

    with TestClient(app) as client:
        # Disabled by default -> 403
        r_denied = client.post("/api/autonomy/goals", json={"prompt": "检查代码"})
        assert r_denied.status_code == 403

        # Enable goal_runs_enabled
        client.post("/api/settings/autonomy", json={"goal_runs_enabled": True, "goal_default_budget_usd": 1.5})
        r_ok = client.post("/api/autonomy/goals", json={"title": "自动体检", "prompt": "帮我体检一下项目"})
        assert r_ok.status_code == 200
        goal = r_ok.json()["goal"]
        assert goal["title"] == "自动体检" and goal["budget_usd"] == 1.5

        # Wait briefly for background turn to finish and check list & cancel endpoints
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            goals = client.get("/api/autonomy/goals").json()["goals"]
            if goals and goals[0]["status"] == "completed":
                break
            time.sleep(0.05)
        goals = client.get("/api/autonomy/goals").json()["goals"]
        assert goals and goals[0]["id"] == goal["id"]

        r_cancel = client.post(f"/api/autonomy/goals/{goal['id']}/cancel")
        assert r_cancel.status_code == 200 and r_cancel.json()["ok"] is True
