"""Tests for Hermes-inspired upgrades:
1. SQLite FTS5 cross-session episodic search (`session_search`)
2. Lightweight procedural skill management (`skill_manage`) & Auto-Reflect skill hints
3. Runtime mid-turn periodic reflection nudge (cache-preserving tool_result tail)
4. Workspace Profile toolset presets & Experience/Memory hygiene (GC + archive)
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.autonomy import StuckDetector, propose_experience_card
from codelet.config import AutonomyConfig, Config, PermissionMode
from codelet.experience import ExperienceLibrary, format_hygiene_markdown
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.persistence.session_search import get_session_excerpt, search_sessions, sync_index
from codelet.plugins.base import PluginContext
from codelet.plugins.builtin.evolve import EvolveAuditTool, ExperienceTool, SkillManageTool
from codelet.plugins.builtin.memory import MemoryPlugin
from codelet.skills.loader import Skill, SkillIndex
from codelet.tools.base import ToolRegistry
from codelet.tools.session_search import SessionSearchTool
from codelet.web.server import Connection


# ---------- 1. session_search (SQLite FTS5) ----------

def _write_session(
    base_dir: Path,
    sid: str,
    *,
    workspace: str,
    summary: str,
    messages: list[dict[str, Any]],
    updated_at: str,
    archive_messages: list[dict[str, Any]] | None = None,
) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "id": sid,
        "workspace": workspace,
        "summary": summary,
        "updated_at": updated_at,
        "model": "test-model",
        "messages": messages,
    }
    p = base_dir / f"{sid}.json"
    p.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    if archive_messages:
        ap = base_dir / f"{sid}.archive.jsonl"
        ap.write_text(
            "\n".join(json.dumps({"msg": m}, ensure_ascii=False) for m in archive_messages) + "\n",
            encoding="utf-8",
        )
    return p


def test_session_search_fts5_cjk_english_archive_redaction_and_incremental(tmp_path: Path):
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(days=45)).isoformat()
    recent_iso = (now - timedelta(days=1)).isoformat()

    _write_session(
        tmp_path,
        "20261214-001",
        workspace="E:/codes/quant-agent",
        summary="排查 Docker 代理报错",
        updated_at=recent_iso,
        archive_messages=[
            {"role": "user", "content": "WSL2 的 Docker 代理超时了，怎么修？"},
            {"role": "assistant", "content": "在 .wslconfig 启用 mirrored 模式并设置 HTTP_PROXY，注意不要泄露 sk-secretkey1234567890abcd。"},
        ],
        messages=[
            {"role": "user", "content": "确认权益归因图表柱子贴底问题"},
            {"role": "assistant", "content": "已修复 equity_chart 窗口上下限留边距。"},
        ],
    )
    _write_session(
        tmp_path,
        "20261030-002",
        workspace="E:/codes/codelet",
        summary="旧版本发布记录",
        updated_at=old_iso,
        messages=[
            {"role": "user", "content": "如何给 codelet 发版？"},
            {"role": "assistant", "content": "使用 scripts/bump-version.py 更新 6 处版本号。"},
        ],
    )

    # First sync indexes both sessions; second sync skips both.
    s1 = sync_index(base_dir=tmp_path)
    assert s1["indexed"] == 2 and s1["skipped"] == 0
    s2 = sync_index(base_dir=tmp_path)
    assert s2["indexed"] == 0 and s2["skipped"] == 2

    # Chinese substring inside archived messages matches and secrets are redacted.
    hits = search_sessions("代理超时", base_dir=tmp_path)
    assert len(hits) == 1
    assert hits[0]["session_id"] == "20261214-001"
    excerpt = get_session_excerpt("20261214-001", base_dir=tmp_path)
    assert excerpt is not None
    assert "sk-secretkey1234567890abcd" not in excerpt["excerpt"]
    assert "[REDACTED]" in excerpt["excerpt"]

    # Workspace filter + English identifier match.
    hits_ws = search_sessions("equity_chart", base_dir=tmp_path, workspace="quant-agent")
    assert len(hits_ws) == 1 and hits_ws[0]["session_id"] == "20261214-001"
    assert search_sessions("equity_chart", base_dir=tmp_path, workspace="other-repo") == []

    # Days lookback excludes the 45-day-old session.
    assert len(search_sessions("bump-version", base_dir=tmp_path, days=7)) == 0
    assert len(search_sessions("bump-version", base_dir=tmp_path, days=60)) == 1

    # Corrupting the SQLite file triggers clean automatic rebuild.
    db_file = tmp_path / ".search.sqlite"
    db_file.write_bytes(b"not a valid sqlite database")
    hits_rebuilt = search_sessions("柱子贴底", base_dir=tmp_path)
    assert len(hits_rebuilt) == 1 and hits_rebuilt[0]["session_id"] == "20261214-001"

    # Tool interface returns formatted results and excerpts.
    tool = SessionSearchTool(sessions_dir=tmp_path)
    assert tool.read_only is True
    r_list = tool.execute({"query": "代理超时"})
    assert not r_list.is_error and "20261214-001" in r_list.output
    r_detail = tool.execute({"session_id": "20261214-001"})
    assert not r_detail.is_error and "equity_chart" in r_detail.output


def test_memory_plugin_registers_session_search(tmp_path: Path):
    reg = ToolRegistry()
    skills = SkillIndex()
    host = SimpleNamespace(tools=reg, skills=skills)
    ctx = PluginContext(
        registry=reg,
        host=host,
        config={"dir": str(tmp_path / "mem"), "user_dir": str(tmp_path / "umem"), "sessions_dir": str(tmp_path / "sess")},
    )
    MemoryPlugin().setup(ctx)
    assert reg.get("memory") is not None
    assert reg.get("session_search") is not None
    assert reg.get("session_search").read_only is True


# ---------- 2. skill_manage + Auto-Reflect suggest_skill ----------

def test_skill_manage_lifecycle_guards_and_hot_reload(tmp_path: Path):
    skills = SkillIndex()
    skills.add(Skill(name="plugin-creator", description="builtin", body="core", scope="builtin"))
    host = SimpleNamespace(skills=skills)
    tool = SkillManageTool(
        host,
        project_skills_dir=tmp_path / "proj_skills",
        user_skills_dir=tmp_path / "user_skills",
    )

    assert tool.is_read_only({"action": "list"}) is True
    assert tool.is_read_only({"action": "read"}) is True
    assert tool.is_read_only({"action": "create"}) is False
    assert tool.is_read_only({"action": "patch"}) is False

    # Create a project SOP skill + verify preview_diff + live index update.
    create_params = {
        "action": "create",
        "name": "release-flow",
        "description": "Bump versions and verify CI before tagging a release",
        "body": "# Release SOP\n\n1. Run bump-version.py\n2. Run pytest",
        "triggers": ["release", "tag"],
        "category": "workflow",
    }
    diff = tool.preview_diff(create_params)
    assert diff and "+name: release-flow" in diff
    res = tool.execute(create_params)
    assert not res.is_error
    assert skills.get("release-flow") is not None
    assert "Run bump-version.py" in skills.get("release-flow").body

    # Patch via old_string -> new_string + append.
    patch_res = tool.execute({
        "action": "patch",
        "name": "release-flow",
        "old_string": "2. Run pytest",
        "new_string": "2. Run pytest and node tests",
        "append": "3. Push tag to origin",
    })
    assert not patch_res.is_error
    assert "node tests" in skills.get("release-flow").body
    assert "Push tag to origin" in skills.get("release-flow").body

    # Secret injection is blocked on patch.
    bad = tool.execute({
        "action": "patch",
        "name": "release-flow",
        "append": "Use api_key=sk-supersecretkey1234567890",
    })
    assert bad.is_error and "secret" in bad.output.lower()

    # Builtin skill is protected from modification.
    prot = tool.execute({
        "action": "patch",
        "name": "plugin-creator",
        "append": "tampered",
    })
    assert prot.is_error and "cannot be modified" in prot.output

    # Delete removes disk file and live index entry.
    del_res = tool.execute({"action": "delete", "name": "release-flow"})
    assert not del_res.is_error
    assert skills.get("release-flow") is None


def test_auto_reflect_parses_optional_suggest_skill(tmp_path: Path):
    class _ReflectClient(LLMClient):
        supports_reflect = True

        def chat(self, **kw: Any) -> LLMResponse:
            payload = json.dumps({
                "worth_saving": True,
                "key": "wsl-docker-mirror-reset",
                "scope": "inv",
                "category": "tooling",
                "cue": "WSL2 报 docker-desktop-user-distro Exec format error 时",
                "lesson": "先 wsl --shutdown 并重启 Docker Desktop，再立刻在 login shell 中运行评测。",
                "evidence": "本次 SWE-bench 评测重启后恢复正常",
                "confidence": "high",
                "suggest_skill": {
                    "name": "wsl-docker-recovery",
                    "reason": "包含 4 步可复用恢复流程，适合沉淀为 SKILL.md",
                },
            }, ensure_ascii=False)
            return LLMResponse(
                text_blocks=[payload],
                raw_content=[{"type": "text", "text": payload}],
                stop_reason="end_turn",
            )

    cfg = Config(autonomy=AutonomyConfig(auto_reflect_enabled=True, auto_reflect_min_tool_calls=2))
    prop = asyncio.run(propose_experience_card(
        client=_ReflectClient(),
        config=cfg,
        telemetry=None,
        user_text="帮我修 WSL Docker 报错",
        assistant_text="已按 4 步重启恢复并验证通过",
        tool_calls_count=5,
        workspace=tmp_path,
    ))
    assert prop is not None
    assert prop["suggest_skill"] == {
        "name": "wsl-docker-recovery",
        "reason": "包含 4 步可复用恢复流程，适合沉淀为 SKILL.md",
    }


# ---------- 3. Mid-turn periodic reflection nudge ----------

def test_stuck_detector_periodic_nudge_and_progress_reset():
    sd = StuckDetector(threshold=5, nudge_interval=4)
    # 3 non-progress calls -> no nudge yet; progress resets counter.
    for i in range(3):
        assert sd.observe("read_file", {"path": f"f{i}.py"}, is_error=False, enable_stuck=False, enable_periodic_nudge=True) is None
    assert sd.observe("edit_file", {"path": "f0.py"}, is_error=False, is_progress=True, enable_stuck=False, enable_periodic_nudge=True) is None
    # Now 4 consecutive non-progress calls trigger periodic_reflection.
    for i in range(3):
        assert sd.observe("grep", {"pattern": f"p{i}"}, is_error=False, enable_stuck=False, enable_periodic_nudge=True) is None
    hit = sd.observe("grep", {"pattern": "p3"}, is_error=False, enable_stuck=False, enable_periodic_nudge=True)
    assert hit is not None and hit["kind"] == "periodic_reflection"
    assert "<mid_turn_reflection>" in hit["directive"]
    assert sd.mid_turn_nudges == 1


def test_agent_loop_mid_turn_nudge_attaches_to_tool_result_without_breaking_cache(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")

    class _DriftingClient(LLMClient):
        def __init__(self) -> None:
            self.calls = 0
            self.systems: list[str] = []
            self.saw_in_tool_result = False
            self.extra_user_messages = 0

        def chat(self, *, messages: Any = None, system: str = "", **kw: Any) -> LLMResponse:
            self.calls += 1
            self.systems.append(system)
            for m in (messages or []):
                if m.get("role") == "user":
                    content = m.get("content")
                    if isinstance(content, str) and "<mid_turn_reflection>" in content:
                        self.extra_user_messages += 1
                    elif isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get("type") == "tool_result" and "<mid_turn_reflection>" in str(b.get("content") or ""):
                                self.saw_in_tool_result = True
            if self.saw_in_tool_result:
                return LLMResponse(
                    text_blocks=["已自查并直接给出结论"],
                    raw_content=[{"type": "text", "text": "已自查并直接给出结论"}],
                    stop_reason="end_turn",
                )
            if self.calls <= 5:
                call = ToolCall(id=f"c{self.calls}", name="read_file", input={"path": "a.py", "offset": self.calls})
                return LLMResponse(
                    text_blocks=[],
                    tool_calls=[call],
                    stop_reason="tool_use",
                    raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}],
                )
            return LLMResponse(text_blocks=["done"], raw_content=[{"type": "text", "text": "done"}], stop_reason="end_turn")

    cli = _DriftingClient()
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        autonomy=AutonomyConfig(
            stuck_detector_enabled=False,
            mid_turn_nudge_enabled=True,
            mid_turn_nudge_interval=4,
        ),
    )
    loop = AgentLoop(config=cfg, client=cli, workspace=tmp_path)
    out = loop.run("调研 a.py")
    assert cli.saw_in_tool_result is True
    assert cli.extra_user_messages == 0  # attached to tool_result, not a separate user message
    assert len(set(cli.systems)) == 1    # system prompt remained byte-identical across calls
    assert "结论" in out


# ---------- 4. Workspace tool presets + Experience/Memory GC hygiene ----------

def test_workspace_tool_presets_trim_and_restore_tools(tmp_path: Path):
    cfg = Config(permission_mode=PermissionMode.AUTO)
    loop = AgentLoop(config=cfg, client=None, workspace=tmp_path)
    # Register a couple of non-minimal tools to verify trimming.
    loop.registry.register(SkillManageTool(loop, project_skills_dir=tmp_path / "sk"))

    Connection._apply_workspace_tool_preset(loop, {"tool_preset": "coding-minimal"})
    status_min = {t["name"]: t["enabled"] for t in loop.tools_state()}
    assert status_min["read_file"] is True
    assert status_min["edit_file"] is True
    assert status_min["bash"] is True
    assert status_min["web_fetch"] is False
    assert status_min["skill_manage"] is False

    Connection._apply_workspace_tool_preset(loop, {"tool_preset": "read-only"})
    status_ro = {t["name"]: t["enabled"] for t in loop.tools_state()}
    assert status_ro["read_file"] is True
    assert status_ro["glob"] is True
    assert status_ro["write_file"] is False
    assert status_ro["bash"] is False

    Connection._apply_workspace_tool_preset(loop, {"tool_preset": "full"})
    status_full = {t["name"]: t["enabled"] for t in loop.tools_state()}
    assert status_full["web_fetch"] is True
    assert status_full["write_file"] is True


def test_experience_hygiene_gc_and_archive(tmp_path: Path):
    lib = ExperienceLibrary(project_dir=tmp_path / "dom", user_dir=tmp_path / "inv")
    lib.record(
        key="powershell-encoding",
        scope="inv",
        category="tooling",
        cue="Windows PowerShell 跑 Python 打印中文乱码时",
        lesson="设置 PYTHONUTF8=1 并直接使用 env python，不要走 conda run",
        evidence="实测 conda run 中转 GBK 报错",
        confidence="high",
    )
    lib.record(
        key="powershell-utf8-dup",
        scope="dom",
        category="tooling",
        cue="Windows PowerShell 跑 Python 打印中文乱码",
        lesson="设置 PYTHONUTF8=1 并直接使用 env python，不要走 conda run",
        evidence="同上重复记录",
        confidence="low",
    )
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "huge.md").write_text("# Huge\n" + ("long detail " * 300), encoding="utf-8")

    report = lib.audit_hygiene(memory_dirs=[mem_dir])
    assert report["experience_total"] == 2
    assert len(report["duplicate_cards"]) == 1
    assert any(s["key"] == "powershell-utf8-dup" for s in report["stale_cards"])
    assert len(report["memory_oversized"]) == 1
    md = format_hygiene_markdown(report)
    assert "Potential duplicate experience cards" in md
    assert "Oversized memory files" in md

    # Archive via ExperienceTool moves card out of active index into _archive/.
    exp_tool = ExperienceTool(lib)
    res = exp_tool.execute({"action": "archive", "key": "powershell-utf8-dup", "scope": "dom"})
    assert not res.is_error
    assert lib.view("powershell-utf8-dup") is None
    assert (tmp_path / "dom" / "_archive" / "powershell-utf8-dup.md").is_file()

    # EvolveAuditTool action='hygiene' works directly.
    audit_tool = EvolveAuditTool(tmp_path / "evolved", lib)
    h_res = audit_tool.execute({"action": "hygiene"})
    assert not h_res.is_error and "Memory & Experience Hygiene" in h_res.output
