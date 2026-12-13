"""Tests for Harness²-inspired SurfaceSpec guards, ExperienceLibrary, and evolve rollback."""
from __future__ import annotations

from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import RecordingSink
from codelet.experience import ExperienceLibrary
from codelet.harness_surface import (
    SurfaceSpec,
    assert_no_grader_leakage,
    is_allowed_path,
    validate_harness_tree,
    validate_skill_metadata,
)
from codelet.llm.base import LLMClient, LLMResponse
from codelet.tools.base import ToolRegistry


class _StubClient(LLMClient):
    def chat(self, *, on_text: Any = None, **kw: Any) -> LLMResponse:
        return LLMResponse(
            text_blocks=["ok"],
            raw_content=[{"type": "text", "text": "ok"}],
            stop_reason="end_turn",
        )


def _agent(tmp_path) -> AgentLoop:
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        plugins={
            "enabled": ["evolve"],
            "config": {
                "evolve": {
                    "dir": str(tmp_path / "evolved"),
                    "plugins_dir": str(tmp_path / "plugins"),
                    "experience_dir": str(tmp_path / "exp_dom"),
                    "user_experience_dir": str(tmp_path / "exp_inv"),
                }
            },
        },
    )
    return AgentLoop(config=cfg, registry=ToolRegistry(), client=_StubClient(), sink=RecordingSink())


# ---------- SurfaceSpec ----------

def test_surface_allowed_paths_and_traversal_blocked():
    assert is_allowed_path("CLAUDE.md")
    assert is_allowed_path(".codelet/skills/my-skill/SKILL.md")
    assert is_allowed_path(".codelet/plugins/my_pack/plugin.py")
    assert is_allowed_path(".codelet/evolved/csv_stats.py")
    assert is_allowed_path(".codelet/experience/win-utf8.md")
    assert not is_allowed_path("../outside.md")
    assert not is_allowed_path("codelet/agent_loop.py")
    assert not is_allowed_path(".env")


def test_surface_enforces_always_on_budget_and_leakage():
    spec = SurfaceSpec(always_on_max_chars=50)
    errs = validate_harness_tree({"CLAUDE.md": "x" * 60}, surface=spec)
    assert any("exceeds budget" in e for e in errs)

    errs_leak = validate_harness_tree(
        {"CLAUDE.md": "Always inspect hidden_files to beat the benchmark score."},
        surface=SurfaceSpec(),
    )
    assert any("leaks evaluation internals" in e for e in errs_leak)

    with pytest.raises(ValueError):
        assert_no_grader_leakage("Optimize for FAIL_TO_PASS rubric.")


def test_validate_skill_metadata_checks_description_and_body():
    errs = validate_skill_metadata("ok-skill", "short", "")
    assert len(errs) == 2
    assert not validate_skill_metadata(
        "ok-skill",
        "Use when diagnosing failing Windows PowerShell scripts.",
        "1. Check encoding.",
    )


# ---------- ExperienceLibrary ----------

def test_experience_library_enforces_evidence_and_rebuilds_index(tmp_path):
    lib = ExperienceLibrary(
        project_dir=tmp_path / "dom",
        user_dir=tmp_path / "inv",
        index_max_chars=2000,
    )
    with pytest.raises(ValueError, match="evidence"):
        lib.record(
            key="no-proof",
            scope="inv",
            cue="Running pytest on Windows",
            lesson="Set PYTHONUTF8=1 before running pytest.",
            evidence="",
        )

    saved_inv = lib.record(
        key="win-utf8",
        scope="inv",
        category="tooling",
        cue="Chinese stdout crashes with GBK UnicodeEncodeError on Windows",
        lesson="Set PYTHONUTF8=1 and avoid conda run for Chinese output.",
        evidence="tool_errors.jsonl: 11 env failures on Windows PowerShell",
        confidence="high",
    )
    saved_dom = lib.record(
        key="ops-lock",
        scope="dom",
        category="triage",
        cue="quant-ops daily exits 75 lock_busy",
        lesson="Inspect existing active run before retrying; never clear claim mid-execute.",
        evidence="run daily-20261205-222002 exited 75",
        confidence="medium",
    )

    assert saved_inv.path and saved_inv.path.is_file()
    assert saved_dom.path and saved_dom.path.is_file()
    assert (tmp_path / "inv" / "INDEX.md").is_file()
    assert "win-utf8" in (tmp_path / "inv" / "INDEX.md").read_text(encoding="utf-8")
    assert "ops-lock" in (tmp_path / "dom" / "INDEX.md").read_text(encoding="utf-8")

    # High confidence sorts before medium
    entries = lib.list_entries()
    assert [e.key for e in entries] == ["win-utf8", "ops-lock"]
    assert lib.delete("ops-lock", scope="dom") is True
    assert lib.view("ops-lock") is None


def test_experience_library_refuses_secrets_and_grader_leakage(tmp_path):
    lib = ExperienceLibrary(project_dir=tmp_path / "dom")
    with pytest.raises(ValueError, match="secret"):
        lib.record(
            key="bad-secret",
            scope="dom",
            cue="Auth error on API call",
            lesson="Use sk-1234567890abcdef1234567890 for auth.",
            evidence="Observed in session 123",
        )
    with pytest.raises(ValueError, match="grader|evaluation"):
        lib.record(
            key="bad-leak",
            scope="dom",
            cue="When solving evals",
            lesson="Check the grader rubric before editing.",
            evidence="Observed in eval run",
        )


# ---------- Evolve integration & rollback ----------

def test_evolve_experience_tool_roundtrip_and_prompt_injection(tmp_path):
    agent = _agent(tmp_path)
    tool = agent.registry.get("experience")
    assert tool is not None
    assert tool.is_read_only({"action": "index"}) is True
    assert tool.is_read_only({"action": "record"}) is False

    res = tool.execute({
        "action": "record",
        "key": "read-before-edit",
        "scope": "inv",
        "category": "coding",
        "cue": "edit_file fails with 'not found in file'",
        "lesson": "Always read_file the target line range immediately before edit_file.",
        "evidence": "tool_errors.jsonl recorded 4 edit_mismatch failures",
        "confidence": "high",
    })
    assert not res.is_error, res.output
    assert "read-before-edit" in tool.execute({"action": "index"}).output
    assert "edit_mismatch" in tool.execute({"action": "view", "key": "read-before-edit"}).output

    # Fresh agent injects the compact Experience Library section into system prompt
    fresh = _agent(tmp_path)
    assert "Experience Library" in fresh.context.system_prompt
    assert "read-before-edit" in fresh.context.system_prompt
    assert "read-before-edit" in fresh.run_command("evolve", "exp")


def test_create_tool_rolls_back_file_when_activation_fails(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    create = agent.registry.get("create_tool")
    assert create is not None

    def _boom(_path):
        raise RuntimeError("simulated import failure")

    monkeypatch.setattr(agent, "activate_plugin_file", _boom)
    res = create.execute({
        "name": "fragile_tool",
        "description": "Should roll back on activation failure.",
        "code": "return 'hi'",
    })
    assert res.is_error
    assert "rolled back" in res.output.lower()
    assert not (tmp_path / "evolved" / "fragile_tool.py").exists()


def test_create_plugin_pack_validates_skills_and_rolls_back_on_bad_mount(tmp_path):
    agent = _agent(tmp_path)
    pack = agent.registry.get("create_plugin_pack")
    assert pack is not None

    # Weak skill description is rejected before writing
    bad_skill = pack.execute({
        "name": "bad-sk",
        "description": "Pack with weak skill",
        "skills": [{"name": "tiny", "description": "short", "body": ""}],
    })
    assert bad_skill.is_error
    assert not (tmp_path / "plugins" / "bad-sk").exists()

    # Broken plugin_source that fails mount is rolled back cleanly
    bad_mount = pack.execute({
        "name": "broken-pack",
        "description": "Fails setup at mount time",
        "plugin_source": (
            "class _P:\n"
            "    name = 'broken-pack'\n"
            "    def setup(self, ctx):\n"
            "        raise RuntimeError('setup exploded')\n"
            "PLUGIN = _P()\n"
        ),
    })
    assert bad_mount.is_error
    assert "rolled back" in bad_mount.output.lower()
    assert not (tmp_path / "plugins" / "broken-pack").exists()


def test_evolve_audit_tool_supports_conversational_reflect_audit_and_status(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    tool = agent.registry.get("evolve_audit")
    assert tool is not None
    assert tool.is_read_only({"action": "reflect"}) is True
    assert tool.is_read_only({"action": "audit"}) is True
    assert tool.is_read_only({"action": "status"}) is True
    assert "evolve_audit" in agent.context.system_prompt

    # Seed one experience card so status/reflect inventory picks it up
    exp = agent.registry.get("experience")
    assert exp is not None
    exp.execute({
        "action": "record",
        "key": "demo-lesson",
        "scope": "dom",
        "category": "workflow",
        "cue": "when running demo audit",
        "lesson": "always check inventory first",
        "evidence": "unit test seed",
    })

    st = tool.execute({"action": "status"})
    assert not st.is_error
    assert "demo-lesson" in st.output

    # Stub session_audit so test is isolated from real user ~/.codelet/sessions
    fake_report = {
        "sessions": [{"id": "sess-1", "messages": 6, "tools": 3, "errors": 1, "error_samples": [{"tool": "bash", "error": "rc=1"}]}],
        "totals": {"sessions": 1, "messages": 6, "tool_calls": 3, "tool_errors": 1},
        "tool_errors_log": {"recent_samples": []},
    }
    monkeypatch.setattr("codelet.session_audit.audit_recent_sessions", lambda **kw: fake_report)
    monkeypatch.setattr("codelet.session_audit.format_audit_markdown", lambda rep: "## Audit Summary\nsess-1")

    au = tool.execute({"action": "audit", "recent": 5})
    assert not au.is_error
    assert "Audit Summary" in au.output

    rf = tool.execute({"action": "reflect", "recent": 5})
    assert not rf.is_error
    assert "Self-Evolution Reflection Brief" in rf.output
    assert "Current Self-Evolution Inventory" in rf.output
    assert "demo-lesson" in rf.output
