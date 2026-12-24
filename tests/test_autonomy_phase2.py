"""Phase 2 tests: Next-Step suggestions, StuckDetector, Inline Nudges & Workspace Pulse."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.autonomy import (
    StuckDetector,
    build_workspace_pulse,
    collect_inline_nudges,
    generate_next_steps,
)
from codelet.config import AutonomyConfig, Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall


class _SugClient(LLMClient):
    supports_suggestions = True

    def __init__(self, reply: str) -> None:
        self.reply = reply

    def chat(self, **kwargs: Any) -> LLMResponse:
        return LLMResponse(
            text_blocks=[self.reply],
            raw_content=[{"type": "text", "text": self.reply}],
            stop_reason="end_turn",
        )


def test_stuck_detector_repeat_and_consecutive_errors():
    sd = StuckDetector(threshold=3)
    assert sd.observe("read_file", {"path": "a.py"}, is_error=False) is None
    assert sd.observe("read_file", {"path": "a.py"}, is_error=False) is None
    hit = sd.observe("read_file", {"path": "a.py"}, is_error=False)
    assert hit is not None and hit["kind"] == "repeat_call"
    assert sd.interventions == 1

    # Consecutive errors across different inputs also trigger once cooldown ends
    sd2 = StuckDetector(threshold=2)
    assert sd2.observe("bash", {"command": "c1"}, is_error=True) is None
    hit2 = sd2.observe("bash", {"command": "c2"}, is_error=True)
    assert hit2 is not None and hit2["kind"] == "consecutive_errors"


def test_stuck_detector_serial_probe_loop_and_parallel_reset():
    sd = StuckDetector(threshold=5, nudge_interval=20, serial_probe_threshold=6)
    # 5 sequential probes -> not yet triggered
    for i in range(5):
        assert sd.observe("bash", {"command": f"echo {i}"}, is_error=False, batch_size=1, enable_periodic_nudge=True) is None
    # A parallel batch resets the serial streak
    assert sd.observe("grep", {"pattern": "x"}, is_error=False, batch_size=2, enable_periodic_nudge=True) is None
    # Now 6 consecutive single-tool probes trigger `serial_probe_loop`
    for i in range(5):
        assert sd.observe("bash", {"command": f"probe {i}"}, is_error=False, batch_size=1, enable_periodic_nudge=True) is None
    hit = sd.observe("grep", {"pattern": "y"}, is_error=False, batch_size=1, enable_periodic_nudge=True)
    assert hit is not None
    assert hit["kind"] == "serial_probe_loop"
    assert "<efficiency_hint>" in hit["directive"]
    assert sd.mid_turn_nudges == 1


def test_adaptive_step_effort_steps_down_and_protects_claude(tmp_path: Path):
    from codelet.config import LLMProvider

    # Non-Claude OpenAI-compat model with medium effort -> steps down to low after 3 probe rounds
    cfg_ds = Config(
        provider=LLMProvider.OPENAI,
        model="deepseek/deepseek-v4.1-flash",
        reasoning_effort="medium",
        autonomy=AutonomyConfig(adaptive_step_effort_enabled=True),
    )
    loop_ds = AgentLoop(config=cfg_ds, client=_SugClient("ok"), workspace=tmp_path)
    for _ in range(2):
        loop_ds._update_adaptive_step_effort(
            auto_cfg=cfg_ds.autonomy, round_all_probes=True,
            round_had_progress=False, round_had_error=False, had_intervention=False,
        )
        assert loop_ds._step_effort_override is None
    loop_ds._update_adaptive_step_effort(
        auto_cfg=cfg_ds.autonomy, round_all_probes=True,
        round_had_progress=False, round_had_error=False, had_intervention=False,
    )
    assert loop_ds._step_effort_override == "low"
    # Restores immediately on progress or error or intervention
    loop_ds._update_adaptive_step_effort(
        auto_cfg=cfg_ds.autonomy, round_all_probes=True,
        round_had_progress=False, round_had_error=True, had_intervention=False,
    )
    assert loop_ds._step_effort_override is None
    assert loop_ds._readonly_probe_rounds == 0

    # Anthropic/Claude model is never mutated mid-turn to protect prompt cache
    cfg_cl = Config(
        provider=LLMProvider.ANTHROPIC,
        model="claude-sonnet-4-5",
        reasoning_effort="high",
        autonomy=AutonomyConfig(adaptive_step_effort_enabled=True),
    )
    loop_cl = AgentLoop(config=cfg_cl, client=_SugClient("ok"), workspace=tmp_path)
    for _ in range(5):
        loop_cl._update_adaptive_step_effort(
            auto_cfg=cfg_cl.autonomy, round_all_probes=True,
            round_had_progress=False, round_had_error=False, had_intervention=False,
        )
    assert loop_cl._step_effort_override is None


def test_agent_loop_stuck_detector_injects_directive_when_enabled(tmp_path: Path):
    class _RepeatingClient(LLMClient):
        def __init__(self) -> None:
            self.calls = 0
            self.saw_stuck = False

        def chat(self, *, messages: Any = None, **kw: Any) -> LLMResponse:
            self.calls += 1
            if any("<stuck_detector>" in json.dumps(m, ensure_ascii=False) for m in (messages or [])):
                self.saw_stuck = True
                return LLMResponse(
                    text_blocks=["已换路处理"],
                    raw_content=[{"type": "text", "text": "已换路处理"}],
                    stop_reason="end_turn",
                )
            if self.calls <= 3:
                call = ToolCall(id=f"r{self.calls}", name="read_file", input={"path": "missing.py"})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[call],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": call.id, "name": "read_file", "input": call.input}],
                )
            return LLMResponse(text_blocks=["end"], raw_content=[{"type": "text", "text": "end"}], stop_reason="end_turn")

    cli = _RepeatingClient()
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        autonomy=AutonomyConfig(stuck_detector_enabled=True, stuck_repeat_threshold=2),
    )
    loop = AgentLoop(config=cfg, client=cli, workspace=tmp_path)
    out = loop.run("检查 missing.py")
    assert cli.saw_stuck is True
    assert "换路" in out
    assert loop.autonomy_audit.summary()["stuck_interventions"] >= 1


def test_inline_nudges_rules():
    n1 = collect_inline_nudges(edited_files=["codelet/a.py"], ran_tests=False, context_ratio=0.80, dirty_files_count=15)
    ids = {n["id"] for n in n1}
    assert ids == {"unverified_edits", "high_context", "many_dirty_files"}

    n2 = collect_inline_nudges(edited_files=["codelet/a.py"], ran_tests=True, context_ratio=0.30, dirty_files_count=2)
    assert n2 == []


def test_generate_next_steps_parses_and_caps_items():
    cfg = Config(autonomy=AutonomyConfig(proactive_suggestions_enabled=True))
    raw = json.dumps([
        {"label": "运行单测", "prompt": "跑 pytest"},
        {"label": "检查 diff", "prompt": "看 git diff"},
        {"label": "写文档", "prompt": "更新 README"},
        {"label": "多余第四条", "prompt": "不应返回"},
    ])
    items = asyncio.run(generate_next_steps(
        client=_SugClient(raw),
        config=cfg,
        telemetry=None,
        user_text="修了 bug",
        assistant_text="已修改 a.py",
        edited_files=["a.py"],
        ran_tests=False,
    ))
    assert len(items) == 3
    assert items[0]["label"] == "运行单测"

    assert asyncio.run(generate_next_steps(
        client=_SugClient("bad json"), config=cfg, telemetry=None,
        user_text="hi", assistant_text="hello",
    )) == []


def test_workspace_pulse_and_endpoint_respects_toggle(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from codelet.llm.models import ModelCatalog

    repo = tmp_path / "pulse_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")

    pulse = build_workspace_pulse(repo)
    assert pulse["dirty_count"] == 1
    assert pulse["git_branch"]
    assert len(pulse["actions"]) >= 2

    monkeypatch.chdir(repo)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("codelet.agent_loop.build_client", lambda config: _SugClient("[]"))

    from codelet.web.server import create_app
    app = create_app(catalog=ModelCatalog(cache_path=tmp_path / "m.json"), auto_refresh=False)
    with TestClient(app) as client:
        r_off = client.get("/api/autonomy/pulse").json()
        assert r_off["enabled"] is False and r_off["pulse"] is None

        client.post("/api/settings/autonomy", json={"workspace_pulse_enabled": True})
        r_on = client.get("/api/autonomy/pulse").json()
        assert r_on["enabled"] is True
        assert r_on["pulse"]["dirty_count"] == 1
