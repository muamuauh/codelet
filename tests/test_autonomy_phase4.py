"""Phase 4 tests: Post-session Auto-Reflect & Event-Driven Watchers with Silent Triage."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from codelet.autonomy import (
    WatcherManager,
    accept_experience_proposal,
    propose_experience_card,
)
from codelet.config import AutonomyConfig, Config
from codelet.llm.base import LLMClient, LLMResponse


class _Phase4StubClient(LLMClient):
    supports_reflect = True
    supports_triage = True

    def __init__(self, reply: str) -> None:
        self.reply = reply

    def chat(self, **kw: Any) -> LLMResponse:
        return LLMResponse(
            text_blocks=[self.reply],
            raw_content=[{"type": "text", "text": self.reply}],
            stop_reason="end_turn",
        )


def test_auto_reflect_proposes_validates_and_persists_experience_card(tmp_path: Path):
    cfg = Config(autonomy=AutonomyConfig(auto_reflect_enabled=True, auto_reflect_min_tool_calls=4))

    # Below threshold -> skipped
    good_json = json.dumps({
        "worth_saving": True,
        "key": "pytest-utf8-env",
        "scope": "dom",
        "category": "tooling",
        "cue": "When running pytest with Chinese output on Windows",
        "lesson": "Set PYTHONUTF8=1 before invoking pytest to avoid GBK codec errors.",
        "evidence": "Observed UnicodeEncodeError during test run and resolved with PYTHONUTF8=1",
        "confidence": "high",
    })
    assert asyncio.run(propose_experience_card(
        client=_Phase4StubClient(good_json),
        config=cfg,
        telemetry=None,
        user_text="跑测试",
        assistant_text="好了",
        tool_calls_count=2,
    )) is None

    # Above threshold -> returns proposal
    prop = asyncio.run(propose_experience_card(
        client=_Phase4StubClient(good_json),
        config=cfg,
        telemetry=None,
        user_text="修复中文测试报错",
        assistant_text="已用 PYTHONUTF8=1 修复",
        edited_files=["tests/test_a.py"],
        tool_calls_count=5,
    ))
    assert prop is not None and prop["key"] == "pytest-utf8-env" and prop["scope"] == "dom"

    # Secret-bearing proposal is rejected
    secret_json = json.dumps({
        "worth_saving": True,
        "key": "bad-secret-card",
        "scope": "dom",
        "category": "tooling",
        "cue": "When calling API",
        "lesson": "Use key sk-1234567890abcdef1234567890abcdef directly",
        "evidence": "test",
        "confidence": "high",
    })
    assert asyncio.run(propose_experience_card(
        client=_Phase4StubClient(secret_json),
        config=cfg,
        telemetry=None,
        user_text="api",
        assistant_text="done",
        tool_calls_count=5,
    )) is None

    # Accepting persists to .codelet/experience/ and updates INDEX.md
    ok, msg = accept_experience_proposal(tmp_path, prop)
    assert ok is True, msg
    assert (tmp_path / ".codelet" / "experience" / "pytest-utf8-env.md").is_file()
    assert (tmp_path / ".codelet" / "experience" / "INDEX.md").is_file()


def test_watcher_manager_detects_new_log_errors_and_respects_toggle(tmp_path: Path):
    log_file = tmp_path / "app.log"
    log_file.write_text("INFO startup complete\nERROR historical error ignored\n", encoding="utf-8")

    emitted: list[dict[str, Any]] = []
    cfg = Config(autonomy=AutonomyConfig(
        watchers_enabled=False,
        watchers=[{
            "id": "w1",
            "name": "应用报错监控",
            "kind": "log_pattern",
            "path": "app.log",
            "pattern": "ERROR|Traceback",
            "enabled": True,
        }],
    ))
    triage_client = _Phase4StubClient(json.dumps({
        "diagnosis": "数据库连接超时导致请求失败",
        "suggested_prompt": "检查 app.log 报错并定位数据库连接配置",
    }))
    mgr = WatcherManager(
        broadcast=emitted.append,
        get_config=lambda: cfg,
        get_workspace=lambda: str(tmp_path),
        get_client=lambda: triage_client,
    )

    # Toggle OFF -> no alerts
    assert asyncio.run(mgr.tick_once()) == []

    # Toggle ON: first tick baselines EOF (does not alert on historical lines)
    cfg.autonomy.watchers_enabled = True
    assert asyncio.run(mgr.tick_once()) == []

    # Append a new error line -> triggers silent triage and broadcasts alert
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write("ERROR database connection refused\n")
    alerts = asyncio.run(mgr.tick_once())
    assert len(alerts) == 1
    assert "数据库连接超时" in alerts[0]["diagnosis"]
    assert len(emitted) == 1 and emitted[0]["type"] == "watcher_alert"

    # Subsequent tick with no new lines does not repeat alert
    assert asyncio.run(mgr.tick_once()) == []


def test_web_phase4_watchers_and_reflect_endpoints(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.llm.models import ModelCatalog

    log_file = tmp_path / "run.log"
    log_file.write_text("INFO boot\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: _Phase4StubClient("{}"))

    from codelet.web.server import create_app
    app = create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False)

    with TestClient(app) as client:
        # 1. Accept reflect proposal via API
        r_acc = client.post("/api/autonomy/reflect/accept", json={
            "proposal": {
                "key": "win-shell-semicolon",
                "scope": "dom",
                "category": "tooling",
                "cue": "When chaining commands in Windows PowerShell 5.1",
                "lesson": "Use semicolon instead of && for PowerShell 5.1 compatibility.",
                "evidence": "PowerShell 5.1 parser rejects &&",
                "confidence": "high",
            }
        })
        assert r_acc.status_code == 200 and r_acc.json()["ok"] is True
        assert (tmp_path / ".codelet" / "experience" / "win-shell-semicolon.md").is_file()

        # 2. Add watcher, enable watchers, baseline tick, append error, trigger tick
        r_add = client.post("/api/autonomy/watchers", json={
            "name": "运行日志",
            "kind": "log_pattern",
            "path": "run.log",
            "pattern": "ERROR",
        })
        assert r_add.status_code == 200 and r_add.json()["ok"] is True
        wid = r_add.json()["watcher"]["id"]

        client.post("/api/settings/autonomy", json={"watchers_enabled": True})
        assert client.post("/api/autonomy/watchers/tick").json()["alerts"] == []

        with log_file.open("a", encoding="utf-8") as fh:
            fh.write("ERROR crash in worker\n")
        tick2 = client.post("/api/autonomy/watchers/tick").json()
        assert len(tick2["alerts"]) == 1

        # 3. Delete watcher
        r_del = client.delete(f"/api/autonomy/watchers/{wid}").json()
        assert r_del["ok"] is True and r_del["watchers"] == []

        # 4. Autonomy Inbox & Workspace Profile endpoints
        inbox = client.get("/api/autonomy/inbox")
        assert inbox.status_code == 200
        ij = inbox.json()
        assert ij["ok"] is True
        assert len(ij["watcher_alerts"]) >= 1
        assert isinstance(ij["checkpoints"], list)

        r_prof = client.post("/api/workspace/profile", json={
            "python_path": "C:/python/python.exe",
            "verify_command": "pytest -q",
            "sandbox_mode": "read-only",
            "supervisor_level_cap": "conservative",
            "extra_allowed_domains": "api.example.com, data.test.org",
        })
        assert r_prof.status_code == 200 and r_prof.json()["ok"] is True
        got_prof = client.get("/api/workspace/profile").json()
        assert got_prof["ok"] is True
        assert got_prof["profile"]["sandbox_mode"] == "read-only"
        assert got_prof["profile"]["extra_allowed_domains"] == ["api.example.com", "data.test.org"]


def test_sandbox_implicitly_allows_reading_user_experience_and_memory(tmp_path: Path):
    from codelet.config import SandboxConfig
    from codelet.workspace import check_path_access

    sbx = SandboxConfig(mode="workspace-write")
    exp_dir = Path.home() / ".codelet" / "experience"
    mem_dir = Path.home() / ".codelet" / "memory"
    pdata_dir = Path.home() / ".codelet" / "plugin-data" / "quant-ops"
    _, err_exp = check_path_access(exp_dir / "sample.md", mode="read", sandbox=sbx, workspace=tmp_path)
    _, err_mem = check_path_access(mem_dir / "note.md", mode="read", sandbox=sbx, workspace=tmp_path)
    _, err_pdata_r = check_path_access(pdata_dir / "scheduler.json", mode="read", sandbox=sbx, workspace=tmp_path)
    _, err_pdata_w = check_path_access(pdata_dir / "scheduler.json", mode="write", sandbox=sbx, workspace=tmp_path)
    assert err_exp is None
    assert err_mem is None
    assert err_pdata_r is None
    assert err_pdata_w is not None
    # Secrets inside ~/.codelet remain hard-blocked even for read.
    _, err_sec = check_path_access(Path.home() / ".codelet" / "secrets.dpapi.json", mode="read", sandbox=sbx, workspace=tmp_path)
    assert err_sec is not None


def test_reflect_deduplication_and_undo_flow(tmp_path: Path):
    import json
    from codelet.autonomy.reflector import (
        accept_experience_proposal_detail,
        propose_experience_card,
        undo_experience_proposal,
    )
    from codelet.config import Config

    cfg = Config()
    cfg.autonomy.auto_reflect_enabled = True
    cfg.autonomy.auto_reflect_min_tool_calls = 1

    # 1. Accept a new DOM card -> detail includes markdown & display_path
    first = {
        "key": "pytest-utf8-env",
        "scope": "dom",
        "category": "tooling",
        "cue": "在 Windows 终端跑包含中文输出的 pytest 时",
        "lesson": "运行前设置 PYTHONUTF8=1 避免 GBK 编码报错。",
        "evidence": "gbk codec can't encode",
        "confidence": "high",
    }
    res1 = accept_experience_proposal_detail(tmp_path, first)
    assert res1["ok"] is True
    assert res1["existed"] is False
    assert res1["display_path"] == ".codelet/experience/pytest-utf8-env.md"
    assert "PYTHONUTF8=1" in res1["markdown"]
    card_path = tmp_path / ".codelet" / "experience" / "pytest-utf8-env.md"
    assert card_path.is_file()

    # 2. Proposing a near-identical card is deduplicated (returns None)
    dup_payload = json.dumps({"worth_saving": True, **first}, ensure_ascii=False)
    dup = asyncio.run(propose_experience_card(
        client=_Phase4StubClient(dup_payload),
        config=cfg,
        telemetry=None,
        user_text="帮我修下中文编码报错",
        assistant_text="已加 PYTHONUTF8=1",
        tool_calls_count=3,
        workspace=tmp_path,
    ))
    assert dup is None

    # 3. Updating the same key records previous_markdown, and undo restores it cleanly
    updated = {**first, "lesson": "运行前设置 PYTHONUTF8=1 并避开 conda run 转发中文。"}
    res2 = accept_experience_proposal_detail(tmp_path, updated)
    assert res2["ok"] is True and res2["existed"] is True
    assert res2["previous_markdown"] == res1["markdown"]
    ok_u1, _ = undo_experience_proposal(tmp_path, key="pytest-utf8-env", scope="dom", previous_markdown=res2["previous_markdown"])
    assert ok_u1 is True
    assert card_path.read_text(encoding="utf-8") == res1["markdown"]

    # 4. Undoing a brand-new card deletes it from disk
    ok_u2, _ = undo_experience_proposal(tmp_path, key="pytest-utf8-env", scope="dom", previous_markdown=None)
    assert ok_u2 is True
    assert not card_path.exists()
