"""Tests for real-session process auditing and /evolve audit|reflect integration."""
from __future__ import annotations

import json
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import RecordingSink
from codelet.llm.base import LLMClient, LLMResponse
from codelet.session_audit import (
    analyze_session_snapshot,
    audit_recent_sessions,
    format_audit_markdown,
    format_reflect_prompt,
)
from codelet.tools.base import ToolRegistry


class _StubClient(LLMClient):
    def chat(self, *, on_text: Any = None, **kw: Any) -> LLMResponse:
        return LLMResponse(
            text_blocks=["ok"],
            raw_content=[{"type": "text", "text": "ok"}],
            stop_reason="end_turn",
        )


def _sample_snapshot(sid: str = "20261208-100000-abcd") -> dict[str, Any]:
    return {
        "id": sid,
        "updated_at": "2026-12-08T10:05:00",
        "model": "test-model",
        "workspace": "E:/codes/codelet",
        "summary": "fix bug in foo.py",
        "compactions": 1,
        "telemetry": {
            "input_tokens": 1000,
            "cache_read_tokens": 4000,
            "cost_usd": 0.042,
        },
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "foo.py"}},
                    {"type": "tool_use", "id": "t2", "name": "read_file", "input": {"path": "foo.py"}},
                    {"type": "tool_use", "id": "t3", "name": "edit_file", "input": {"path": "foo.py"}},
                    {"type": "tool_use", "id": "t4", "name": "edit_file", "input": {"path": "bar.py"}},
                    {"type": "tool_use", "id": "t5", "name": "bash", "input": {"command": "pytest -q"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "ok"},
                    {"type": "tool_result", "tool_use_id": "t4", "is_error": True, "content": "target not found in file"},
                    {"type": "tool_result", "tool_use_id": "t5", "is_error": False, "content": "1 passed"},
                ],
            },
        ],
    }


def test_analyze_session_snapshot_metrics(tmp_path):
    snap = _sample_snapshot()
    p = tmp_path / f"{snap['id']}.json"
    p.write_text(json.dumps(snap), encoding="utf-8")

    m = analyze_session_snapshot(snap, p)
    assert m["tool_calls"] == 5
    assert m["tool_errors"] == 1
    assert m["edit_calls"] == 2
    assert m["read_before_edit"] == 0.5  # foo.py was read; bar.py was not
    assert m["verified_after_edit"] is True  # bash ran after edits
    assert m["repeat_calls"] == 1  # duplicate read_file(foo.py) before edit
    assert m["cache_hit_ratio"] == 0.8
    assert len(m["error_samples"]) == 1
    assert m["error_samples"][0]["tool"] == "edit_file"


def test_audit_recent_sessions_and_formatters(tmp_path):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    snap = _sample_snapshot()
    (sdir / f"{snap['id']}.json").write_text(json.dumps(snap), encoding="utf-8")

    err_log = tmp_path / "tool_errors.jsonl"
    err_log.write_text(
        json.dumps({"ts": "2026-12-08T10:00:00", "tool": "bash", "error_kind": "env", "workspace": "E:/codes/codelet", "output": "cmd not found"}) + "\n",
        encoding="utf-8",
    )
    usage_log = tmp_path / "cockpit_usage.jsonl"
    usage_log.write_text(
        json.dumps({"cost_usd": 0.05, "input_tokens": 500, "cache_read_tokens": 1500}) + "\n",
        encoding="utf-8",
    )

    rep = audit_recent_sessions(
        recent=5,
        sessions_dir=sdir,
        tool_errors_path=err_log,
        usage_path=usage_log,
    )
    assert rep["sessions_audited"] == 1
    assert rep["tool_errors_log"]["total"] == 1
    assert rep["cockpit_usage"]["cache_hit_ratio"] == 0.75

    md = format_audit_markdown(rep)
    assert "Session Audit" in md
    assert "read_before_edit" in md
    assert "Global Tool Error Log" in md

    brief = format_reflect_prompt(rep)
    assert "Self-Evolution Reflection Brief" in brief
    assert "INV" in brief and "DOM" in brief


def test_evolve_slash_audit_and_reflect(tmp_path, monkeypatch):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    snap = _sample_snapshot("20261208-120000-test")
    (sdir / f"{snap['id']}.json").write_text(json.dumps(snap), encoding="utf-8")

    import codelet.session_audit as sa

    monkeypatch.setattr(sa, "SESSION_DIR", sdir)
    monkeypatch.setattr(sa, "TOOL_ERRORS_LOG", tmp_path / "missing_err.jsonl")
    monkeypatch.setattr(sa, "DEFAULT_USAGE_LOG", tmp_path / "missing_use.jsonl")

    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        plugins={
            "enabled": ["evolve"],
            "config": {
                "evolve": {
                    "dir": str(tmp_path / "evolved"),
                    "experience_dir": str(tmp_path / "exp_dom"),
                    "user_experience_dir": str(tmp_path / "exp_inv"),
                }
            },
        },
    )
    agent = AgentLoop(config=cfg, registry=ToolRegistry(), client=_StubClient(), sink=RecordingSink())
    out_audit = agent.run_command("evolve", "audit 3")
    assert "20261208-120000-test" in out_audit
    out_reflect = agent.run_command("evolve", "reflect 3")
    assert "Self-Evolution Reflection Brief" in out_reflect


def test_evolve_reflect_dispatches_to_agent_prompt(tmp_path, monkeypatch):
    import asyncio
    from rich.console import Console
    from codelet.cli import _handle_slash
    from codelet.web.server import Connection

    sdir = tmp_path / "sessions"
    sdir.mkdir()
    snap = _sample_snapshot("20261208-120000-test")
    (sdir / f"{snap['id']}.json").write_text(json.dumps(snap), encoding="utf-8")

    import codelet.session_audit as sa

    monkeypatch.setattr(sa, "SESSION_DIR", sdir)
    monkeypatch.setattr(sa, "TOOL_ERRORS_LOG", tmp_path / "missing_err.jsonl")
    monkeypatch.setattr(sa, "DEFAULT_USAGE_LOG", tmp_path / "missing_use.jsonl")

    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        plugins={
            "enabled": ["evolve"],
            "config": {
                "evolve": {
                    "dir": str(tmp_path / "evolved"),
                    "experience_dir": str(tmp_path / "exp_dom"),
                    "user_experience_dir": str(tmp_path / "exp_inv"),
                }
            },
        },
    )
    agent = AgentLoop(config=cfg, registry=ToolRegistry(), client=_StubClient(), sink=RecordingSink())
    console = Console(record=True)

    # CLI: /evolve audit prints only; /evolve reflect returns prompt to run
    handled_a, prompt_a = _handle_slash("/evolve audit 3", agent, console, {}, None)
    assert handled_a is True and prompt_a is None
    handled_r, prompt_r = _handle_slash("/evolve reflect 3", agent, console, {}, None)
    assert handled_r is True and prompt_r is not None
    assert "Self-Evolution Reflection Brief" in prompt_r

    # Web: /evolve audit emits markdown notice; /evolve reflect calls _on_prompt
    frames: list[dict[str, Any]] = []
    submitted: list[str] = []
    conn = Connection.__new__(Connection)
    conn.agent = agent
    conn.send = lambda f: frames.append(f)

    async def _fake_on_prompt(text: str, attachments=None):
        submitted.append(text)

    conn._on_prompt = _fake_on_prompt  # type: ignore[method-assign]

    asyncio.run(conn._on_slash("/evolve audit 3"))
    assert not submitted
    assert any(f.get("type") == "notice" and f.get("format") == "markdown" for f in frames)

    frames.clear()
    asyncio.run(conn._on_slash("/evolve reflect 3"))
    assert len(submitted) == 1
    assert "Self-Evolution Reflection Brief" in submitted[0]
    assert not any(f.get("type") == "turn_done" for f in frames)


def test_session_audit_prompt_cache_analysis_and_evolve_cache_action(tmp_path, monkeypatch):
    from codelet.session_audit import format_cache_markdown

    sdir = tmp_path / "sessions"
    sdir.mkdir()
    snap = _sample_snapshot("20261216-100000-lowc")
    snap["compactions"] = 2
    snap["telemetry"] = {
        "cost_usd": 0.25,
        "turns": [
            {
                "kind": "chat",
                "model": "test-model",
                "input_tokens": 10000,
                "cache_read_tokens": 0,
                "cache_reported": True,
                "cache_hint": "prefix_changed",
                "prefix_change": "system,tools",
            },
            {
                "kind": "chat",
                "model": "test-model",
                "input_tokens": 10000,
                "cache_read_tokens": 4000,
                "cache_reported": True,
                "prefix_change": "stable",
            },
        ],
    }
    (sdir / f"{snap['id']}.json").write_text(json.dumps(snap), encoding="utf-8")

    # 8 chat turns so trend (earlier vs recent half) and low-hit findings trigger.
    usage_rows = [
        {"kind": "chat", "model": "model-a", "input_tokens": 10000, "cache_read_tokens": 8000, "cache_reported": True, "cost_usd": 0.01, "prefix_change": "stable"},
        {"kind": "chat", "model": "model-a", "input_tokens": 10000, "cache_read_tokens": 8000, "cache_reported": True, "cost_usd": 0.01, "prefix_change": "stable"},
        {"kind": "chat", "model": "model-a", "input_tokens": 10000, "cache_read_tokens": 0, "cache_reported": True, "cache_hint": "first_call", "cost_usd": 0.02, "prefix_change": "baseline"},
        {"kind": "chat", "model": "model-a", "input_tokens": 10000, "cache_read_tokens": 7000, "cache_reported": True, "cost_usd": 0.01, "prefix_change": "stable"},
        {"kind": "chat", "model": "model-b", "input_tokens": 10000, "cache_read_tokens": 0, "cache_reported": True, "cache_hint": "prefix_changed", "cost_usd": 0.03, "prefix_change": "system"},
        {"kind": "chat", "model": "model-b", "input_tokens": 10000, "cache_read_tokens": 0, "cache_reported": True, "cache_hint": "prefix_changed", "cost_usd": 0.03, "prefix_change": "tools"},
        {"kind": "chat", "model": "model-b", "input_tokens": 10000, "cache_read_tokens": 0, "cache_reported": True, "cache_hint": "compacted", "cost_usd": 0.03, "prefix_change": "history"},
        {"kind": "chat", "model": "model-b", "input_tokens": 10000, "cache_read_tokens": 0, "cache_reported": True, "cache_hint": "compacted", "cost_usd": 0.03, "prefix_change": "history"},
    ]
    usage_log = tmp_path / "cockpit_usage.jsonl"
    usage_log.write_text("\n".join(json.dumps(r) for r in usage_rows) + "\n", encoding="utf-8")

    rep = audit_recent_sessions(
        recent=5,
        sessions_dir=sdir,
        tool_errors_path=tmp_path / "missing_err.jsonl",
        usage_path=usage_log,
    )
    cu = rep["cockpit_usage"]
    assert cu["reported_calls"] == 8
    assert cu["long_zero_calls"] == 5
    assert cu["actionable_zero_calls"] == 4  # excludes first_call
    assert cu["long_zero_by_hint"]["prefix_changed"] == 2
    assert cu["long_zero_by_hint"]["compacted"] == 2
    assert cu["prefix_changes"]["system"] == 1
    assert cu["prefix_changes"]["tools"] == 1
    assert cu["trend"] is not None and cu["trend"]["delta"] < 0
    assert len(cu["by_model"]) == 2
    assert any("Low prompt cache hit rate" in f for f in rep["findings"])
    assert any("Prompt prefix instability" in f for f in rep["findings"])
    assert any("post-compaction" in f for f in rep["findings"])

    cache_md = format_cache_markdown(rep)
    assert "Prompt Cache Analysis" in cache_md
    assert "prefix_changed" in cache_md
    assert "model-b" in cache_md

    brief = format_reflect_prompt(rep)
    assert "Prompt Cache Optimization" in brief
    assert "20261216-100000-lowc" in brief

    # Verify /evolve cache slash command and evolve_audit(action='cache')
    import codelet.session_audit as sa

    monkeypatch.setattr(sa, "SESSION_DIR", sdir)
    monkeypatch.setattr(sa, "TOOL_ERRORS_LOG", tmp_path / "missing_err.jsonl")
    monkeypatch.setattr(sa, "DEFAULT_USAGE_LOG", usage_log)

    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        plugins={
            "enabled": ["evolve"],
            "config": {
                "evolve": {
                    "dir": str(tmp_path / "evolved"),
                    "experience_dir": str(tmp_path / "exp_dom"),
                    "user_experience_dir": str(tmp_path / "exp_inv"),
                }
            },
        },
    )
    agent = AgentLoop(config=cfg, registry=ToolRegistry(), client=_StubClient(), sink=RecordingSink())
    cmd_out = agent.run_command("evolve", "cache 5")
    assert "Prompt Cache Analysis" in cmd_out and "Cache Findings" in cmd_out

    tool = agent.registry.get("evolve_audit")
    assert tool is not None
    res = tool.execute({"action": "cache", "recent": 5})
    assert not res.is_error
    assert "Prompt Cache Analysis" in res.output and "prefix_changed" in res.output
