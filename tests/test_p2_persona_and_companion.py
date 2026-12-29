"""P2 Persona (`SOUL.md` / `USER.md`), Task Isolation, and opt-in `companion` plugin tests."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from codelet.config import Config, PermissionMode
from codelet.persona import (
    MAX_SOUL_CHARS,
    build_persona_section,
    format_persona_status,
    init_persona_templates,
)
from codelet.plugins.loader import apply_plugins
from codelet.system_prompt import build_system_prompt
from codelet.tools.base import ToolRegistry


def test_persona_zero_overhead_when_absent(tmp_path: Path):
    sec = build_persona_section(persona_dir=tmp_path)
    assert sec == ""


def test_persona_templates_task_isolation_and_secret_guard(tmp_path: Path):
    res = init_persona_templates(persona_dir=tmp_path)
    assert len(res["created"]) == 2
    assert (tmp_path / "SOUL.md").is_file()
    assert (tmp_path / "USER.md").is_file()

    # Running init again never overwrites user edits
    (tmp_path / "SOUL.md").write_text("# Custom Soul\n直率、克制、有观点。", encoding="utf-8")
    res2 = init_persona_templates(persona_dir=tmp_path)
    assert res2["created"] == [] and len(res2["skipped"]) == 2
    assert "直率、克制、有观点" in (tmp_path / "SOUL.md").read_text(encoding="utf-8")

    # Standard workspace outside PLAN includes BOTH USER.md and SOUL.md + Task Isolation Rule
    sec_std = build_persona_section(persona_dir=tmp_path, risk_tier="standard", permission_mode="normal")
    assert "Custom Soul" in sec_std
    assert "USER.md" in sec_std
    assert "Task Isolation Rule" in sec_std

    # High-stakes workspace suppresses SOUL.md banter, keeps USER.md + strict isolation notice!
    sec_hs = build_persona_section(persona_dir=tmp_path, risk_tier="high-stakes", permission_mode="ask")
    assert "Custom Soul" not in sec_hs
    assert "USER.md" in sec_hs
    assert "Task Isolation Active" in sec_hs

    # PLAN mode also suppresses SOUL.md banter
    sec_plan = build_persona_section(persona_dir=tmp_path, risk_tier="standard", permission_mode="plan")
    assert "Custom Soul" not in sec_plan
    assert "Task Isolation Active" in sec_plan

    # Over-length SOUL.md is bounded to protect prompt KV cache
    (tmp_path / "SOUL.md").write_text("line\n" * 1000, encoding="utf-8")
    sec_trunc = build_persona_section(persona_dir=tmp_path, risk_tier="standard", permission_mode="normal")
    assert "truncated to protect prompt cache" in sec_trunc
    assert len(sec_trunc) < MAX_SOUL_CHARS + 2000

    # Secret inside USER.md is safely skipped instead of leaking into system prompt
    (tmp_path / "USER.md").write_text("OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx1234", encoding="utf-8")
    sec_secret = build_persona_section(persona_dir=tmp_path, risk_tier="standard", permission_mode="normal")
    assert "sk-abcdefghijklmnop" not in sec_secret
    status_md = format_persona_status(persona_dir=tmp_path)
    assert "疑似密钥" in status_md


def test_build_system_prompt_accepts_persona_section():
    prompt = build_system_prompt(
        ToolRegistry(),
        permission_mode="normal",
        persona_section="## Partner Profile & Voice\nCustom partner note.",
    )
    assert "Custom partner note." in prompt


def test_companion_plugin_opt_in_and_respects_task_isolation(tmp_path: Path):
    # Dormant by default
    reg0 = ToolRegistry()
    applied0 = apply_plugins(reg0, {})
    assert "companion" not in applied0.names

    # Enabled on standard workspace
    reg1 = ToolRegistry()
    host_std = SimpleNamespace(
        config=Config(risk_tier="standard", permission_mode=PermissionMode.NORMAL),
        workspace=tmp_path,
        todo_store=None,
    )
    applied1 = apply_plugins(
        reg1,
        {"enabled": ["companion"], "config": {"companion": {"tone": "warm", "companion_name": "小扣"}}},
        host=host_std,
    )
    assert "companion" in applied1.names
    assert any("小扣" in s and "tone=warm" in s for s in applied1.prompt_sections)
    assert "companion" in applied1.commands
    brief = applied1.commands["companion"]("brief")
    assert "小扣" in brief and "warm" in brief
    status = applied1.commands["companion"]("status")
    assert "活跃" in status

    # Enabled on high-stakes workspace -> Task Isolation pauses companion warmth!
    reg2 = ToolRegistry()
    host_hs = SimpleNamespace(
        config=Config(risk_tier="high-stakes", permission_mode=PermissionMode.ASK),
        workspace=tmp_path,
        todo_store=None,
    )
    applied2 = apply_plugins(
        reg2,
        {"enabled": ["companion"], "config": {"companion": {"tone": "warm", "companion_name": "小扣"}}},
        host=host_hs,
    )
    assert any("Task Isolation Active" in s for s in applied2.prompt_sections)
    assert "严格任务隔离中" in applied2.commands["companion"]("status")
