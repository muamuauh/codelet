"""Phase 1 tests: AI Supervisor, Approval Memory, Auto-Checkpoint & Web Settings API."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.autonomy import (
    AISupervisor,
    ApprovalMemory,
    CheckpointManager,
    check_hard_invariant,
)
from codelet.config import AutonomyConfig, Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall


class _SupervisorStubClient(LLMClient):
    """Programmable client returning fixed supervisor responses or raising/sleeping."""

    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if isinstance(self.reply, Exception):
            raise self.reply
        return LLMResponse(
            text_blocks=[self.reply],
            raw_content=[{"type": "text", "text": self.reply}],
            stop_reason="end_turn",
        )


def test_autonomy_config_defaults_and_normalization():
    cfg = AutonomyConfig()
    assert cfg.supervisor_enabled is False
    assert cfg.auto_checkpoint_enabled is False
    assert cfg.proactive_suggestions_enabled is False
    assert cfg.verify_before_finish_enabled is False
    assert cfg.auto_reflect_enabled is False
    assert cfg.watchers_enabled is False

    parsed = AutonomyConfig.from_dict({
        "supervisor_enabled": True,
        "supervisor_level": "invalid-level",
        "supervisor_min_confidence": 2.5,
        "verify_max_retries": 99,
    })
    assert parsed.supervisor_enabled is True
    assert parsed.supervisor_level == "balanced"
    assert parsed.supervisor_min_confidence == 0.99
    assert parsed.verify_max_retries == 6


def test_hard_invariants_block_sensitive_and_destructive_actions():
    assert check_hard_invariant("bash_sandbox_bypass", {"command": "ls"}, "")[0] is True
    assert check_hard_invariant("create_tool", {"name": "foo"}, "")[0] is True
    assert check_hard_invariant("bash", {"command": "git push --force origin main"}, "")[0] is True
    assert check_hard_invariant("bash", {"command": "rm -rf build"}, "")[0] is True
    assert check_hard_invariant("write_file", {"path": ".env"}, "")[0] is True
    assert check_hard_invariant("edit_file", {"path": "../quant-trading/a.py"}, "")[0] is True
    assert check_hard_invariant("bash", {"command": "pytest -q tests/test_foo.py"}, "$ pytest -q")[0] is False


def test_ai_supervisor_risk_matrix_and_fail_closed(tmp_path: Path):
    sv = AISupervisor()

    # 1. Balanced level allows low-risk edit with high confidence
    cfg = Config(autonomy=AutonomyConfig(supervisor_enabled=True, supervisor_level="balanced"))
    client_ok = _SupervisorStubClient(json.dumps({
        "decision": "allow", "risk": "low", "confidence": 0.95, "reason": "工作区内常规代码修改"
    }))
    dec = asyncio.run(sv.evaluate(
        client=client_ok, config=cfg, telemetry=None,
        tool_name="write_file", params={"path": "a.py"}, preview="+print(1)",
        user_goal="写个打印脚本", workspace=tmp_path,
    ))
    assert dec.decision == "allow" and dec.risk == "low"

    # 2. Conservative level escalates write_file even if model says allow/low
    cfg_cons = Config(autonomy=AutonomyConfig(supervisor_enabled=True, supervisor_level="conservative"))
    dec_cons = asyncio.run(sv.evaluate(
        client=client_ok, config=cfg_cons, telemetry=None,
        tool_name="write_file", params={"path": "a.py"}, preview="+print(1)",
        user_goal="写个打印脚本", workspace=tmp_path,
    ))
    assert dec_cons.decision == "ask_human"

    # 3. Balanced level escalates medium risk; autonomous allows medium risk
    client_med = _SupervisorStubClient(json.dumps({
        "decision": "allow", "risk": "medium", "confidence": 0.90, "reason": "运行本地构建脚本"
    }))
    dec_bal_med = asyncio.run(sv.evaluate(
        client=client_med, config=cfg, telemetry=None,
        tool_name="bash", params={"command": "npm run build"}, preview="$ npm run build",
        user_goal="构建项目", workspace=tmp_path,
    ))
    assert dec_bal_med.decision == "ask_human"

    cfg_auto = Config(autonomy=AutonomyConfig(supervisor_enabled=True, supervisor_level="autonomous"))
    dec_auto_med = asyncio.run(sv.evaluate(
        client=client_med, config=cfg_auto, telemetry=None,
        tool_name="bash", params={"command": "npm run build"}, preview="$ npm run build",
        user_goal="构建项目", workspace=tmp_path,
    ))
    assert dec_auto_med.decision == "allow"

    # 4. Hard invariant never even calls the model
    client_never = _SupervisorStubClient(json.dumps({
        "decision": "allow", "risk": "low", "confidence": 1.0, "reason": "should not run"
    }))
    dec_hard = asyncio.run(sv.evaluate(
        client=client_never, config=cfg_auto, telemetry=None,
        tool_name="bash", params={"command": "git push origin main"}, preview="$ git push origin main",
        user_goal="推送", workspace=tmp_path,
    ))
    assert dec_hard.decision == "ask_human" and dec_hard.source == "hard_invariant"
    assert len(client_never.calls) == 0

    # 5. Malformed JSON or exception fails closed -> ask_human
    dec_bad = asyncio.run(sv.evaluate(
        client=_SupervisorStubClient("not json at all"), config=cfg, telemetry=None,
        tool_name="bash", params={"command": "pytest"}, preview="$ pytest",
        user_goal="跑测试", workspace=tmp_path,
    ))
    assert dec_bad.decision == "ask_human" and dec_bad.source == "fallback"

    dec_err = asyncio.run(sv.evaluate(
        client=_SupervisorStubClient(RuntimeError("network down")), config=cfg, telemetry=None,
        tool_name="bash", params={"command": "pytest"}, preview="$ pytest",
        user_goal="跑测试", workspace=tmp_path,
    ))
    assert dec_err.decision == "ask_human" and dec_err.source == "fallback"


def test_approval_memory_remember_match_and_remove(tmp_path: Path):
    mem = ApprovalMemory()
    # Compound shell commands must never be remembered
    assert mem.remember_from_approval(tmp_path, "bash", {"command": "pytest -q; rm -rf tmp"}) is None
    # Hard invariant commands must never be remembered
    assert mem.remember_from_approval(tmp_path, "bash", {"command": "git push origin main"}) is None

    # Safe python -m pytest command remembered as 3-token prefix
    rule = mem.remember_from_approval(tmp_path, "bash", {"command": "python -m pytest -q tests/a.py"})
    assert rule is not None and rule["pattern"] == "python -m pytest"

    hit = mem.match(tmp_path, "bash", {"command": "python -m pytest tests/b.py"})
    assert hit is not None and hit["hits"] == 1
    assert mem.match(tmp_path, "bash", {"command": "python -m http.server"}) is None

    # File write in subdir remembers parent glob
    frule = mem.remember_from_approval(tmp_path, "write_file", {"path": "tests/test_x.py"})
    assert frule is not None and frule["pattern"] == "tests/*"
    assert mem.match(tmp_path, "write_file", {"path": "tests/test_y.py"}) is not None
    assert mem.match(tmp_path, "write_file", {"path": "src/main.py"}) is None

    assert mem.remove_rule(tmp_path, rule["id"]) is True
    assert mem.match(tmp_path, "bash", {"command": "python -m pytest -q"}) is None


def test_checkpoint_manager_creates_and_rolls_back_git_repo(tmp_path: Path):
    repo = tmp_path / "git_ws"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Pre-existing dirty tracked change + pre-existing untracked file
    (repo / "app.py").write_text("v2-dirty\n", encoding="utf-8")
    (repo / "keep_me.txt").write_text("preexisting\n", encoding="utf-8")

    mgr = CheckpointManager()
    cp = mgr.create(repo, label="before autonomous edit")
    assert cp is not None

    # Ensure user's git stash list stays untouched!
    stash_list = subprocess.run(["git", "stash", "list"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert stash_list == ""

    # Autonomous run modifies tracked file and creates a new untracked file
    (repo / "app.py").write_text("v3-broken\n", encoding="utf-8")
    (repo / "created_by_agent.txt").write_text("oops\n", encoding="utf-8")

    ok, msg = mgr.rollback(repo, cp["id"])
    assert ok is True, msg
    assert (repo / "app.py").read_text(encoding="utf-8") == "v2-dirty\n"
    assert (repo / "keep_me.txt").exists()
    assert not (repo / "created_by_agent.txt").exists()


def test_agent_loop_ai_supervisor_auto_approves_and_records_audit(tmp_path: Path):
    """End-to-end: in ASK mode with supervisor_enabled=True, low-risk write_file
    is approved by AI Supervisor without invoking human confirm_callback."""

    class _LoopClient(LLMClient):
        def __init__(self) -> None:
            self.turn = 0

        def chat(self, *, system: str = "", messages: Any = None, **kw: Any) -> LLMResponse:
            if "security & workflow supervisor" in (system or "").lower():
                return LLMResponse(
                    text_blocks=[json.dumps({
                        "decision": "allow", "risk": "low", "confidence": 0.96, "reason": "工作区内创建简单文件"
                    })],
                    raw_content=[{"type": "text", "text": "ok"}],
                    stop_reason="end_turn",
                )
            self.turn += 1
            if self.turn == 1:
                call = ToolCall(id="c1", name="write_file", input={"path": "hello.txt", "content": "hi\n"})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[call],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": "c1", "name": "write_file", "input": call.input}],
                )
            return LLMResponse(
                text_blocks=["done"],
                raw_content=[{"type": "text", "text": "done"}],
                stop_reason="end_turn",
            )

    human_prompts: list[tuple[str, str]] = []

    def _human_confirm(tool_name: str, preview: str) -> bool:
        human_prompts.append((tool_name, preview))
        return False

    cfg = Config(
        permission_mode=PermissionMode.ASK,
        autonomy=AutonomyConfig(supervisor_enabled=True, supervisor_level="balanced"),
    )
    loop = AgentLoop(config=cfg, client=_LoopClient(), confirm_callback=_human_confirm, workspace=tmp_path)
    out = loop.run("创建 hello.txt")
    assert "done" in out
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "hi\n"
    assert human_prompts == []
    summary = loop.autonomy_audit.summary()
    assert summary["ai_allowed"] == 1


def test_web_autonomy_settings_and_rules_endpoints(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.llm.models import ModelCatalog

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: _SupervisorStubClient("{}"))

    from codelet.web.server import create_app
    app = create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False)

    with TestClient(app) as client:
        # 1. Default autonomy settings are all safely off
        r0 = client.get("/api/settings").json()
        assert r0["autonomy"]["supervisor_enabled"] is False
        assert r0["autonomy"]["auto_checkpoint_enabled"] is False

        # 2. Save autonomy settings via POST /api/settings/autonomy
        r1 = client.post("/api/settings/autonomy", json={
            "supervisor_enabled": True,
            "supervisor_level": "autonomous",
            "auto_checkpoint_enabled": True,
            "proactive_suggestions_enabled": True,
        })
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert d1["autonomy"]["supervisor_enabled"] is True
        assert d1["autonomy"]["supervisor_level"] == "autonomous"
        assert d1["autonomy"]["auto_checkpoint_enabled"] is True

        # 3. Invalid supervisor_level is rejected with 400
        r_bad = client.post("/api/settings/autonomy", json={"supervisor_level": "yolo"})
        assert r_bad.status_code == 400

        # 4. Rules & audit endpoints work cleanly
        assert client.get("/api/autonomy/rules").json()["ok"] is True
        assert client.get("/api/autonomy/checkpoints").json()["ok"] is True
        assert client.get("/api/autonomy/audit").json()["ok"] is True
