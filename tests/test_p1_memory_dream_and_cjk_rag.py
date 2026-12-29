"""P1 Memory Self-Optimization, `/dream` Consolidation & Chinese RAG tests."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from codelet.dream import format_dream_markdown, run_dream
from codelet.experience import ExperienceEntry, ExperienceLibrary, render_card
from codelet.knowledge import UnifiedKnowledgeIndex, tokenize_mixed
from codelet.plugins.builtin.memory import Memory, MemoryStore, MemoryTool, render as render_memory
from codelet.plugins.builtin.rag import RagIndex
from codelet.web.server import create_app


# ---------- 1. Chinese & mixed-language RAG + Knowledge tokenization ----------


def test_rag_index_supports_chinese_and_mixed_queries(tmp_path: Path):
    (tmp_path / "risk_guide.md").write_text(
        "# 实盘风控手册\n\n运行实盘交易脚本前必须开启风控检查，严禁跳过 --dry-run 校验。\n",
        encoding="utf-8",
    )
    (tmp_path / "other.md").write_text(
        "# Frontend Guide\n\nUse CSS variables for theme colors.\n",
        encoding="utf-8",
    )
    idx = RagIndex(str(tmp_path), ["**/*.md"], chunk_lines=30, max_files=20, max_bytes=100_000)
    hits = idx.search("实盘风控检查", k=3)
    assert hits and hits[0].file == "risk_guide.md"

    mixed_hits = idx.search("dry_run 风控", k=3)
    assert mixed_hits and mixed_hits[0].file == "risk_guide.md"

    assert "实盘" in tokenize_mixed("实盘风控")
    assert "dry_run" in tokenize_mixed("dry_run 风控")


# ---------- 2. Hermes-style bounded curated memory + hit tracking + unified search ----------


def test_memory_bounded_budget_fail_loud_and_update_allowed(tmp_path: Path):
    dirs = {"project": tmp_path / "proj_mem", "user": tmp_path / "user_mem"}
    # Tight 220-char budget for project scope to trigger fail-loud curation pressure
    store = MemoryStore(dirs, scope_budgets={"project": 220, "user": 220})
    tool = MemoryTool(store)

    r1 = tool.execute({
        "action": "write", "key": "rule-one", "type": "project",
        "description": "Always run pytest before pushing changes to main branch here",
        "content": "Run pytest -q before git push.",
    })
    assert not r1.is_error

    r2 = tool.execute({
        "action": "write", "key": "rule-two", "type": "project",
        "description": "Keep all configuration templates inside configs directory only",
        "content": "Never scatter yaml files in repo root.",
    })
    assert not r2.is_error

    # Adding a 3rd NEW key exceeds the 220-char curated ceiling -> fail-loud error!
    r3 = tool.execute({
        "action": "write", "key": "rule-three", "type": "project",
        "description": "Another long fact that pushes the curated project index over budget",
        "content": "Overflow body.",
    })
    assert r3.is_error and "budget full" in r3.output and "/dream" in r3.output

    # Updating/merging an EXISTING key is ALWAYS allowed even at budget ceiling!
    r_upd = tool.execute({
        "action": "write", "key": "rule-one", "type": "project",
        "description": "Run pytest and ruff before pushing to main",
        "content": "Merged rule.",
    })
    assert not r_upd.is_error and "Updated" in r_upd.output


def test_memory_and_experience_hit_tracking_and_unified_cjk_search(tmp_path: Path):
    proj_mem = tmp_path / "proj_mem"
    user_mem = tmp_path / "user_mem"
    proj_exp = tmp_path / "proj_exp"
    user_exp = tmp_path / "user_exp"

    store = MemoryStore({"project": proj_mem, "user": user_mem})
    mtool = MemoryTool(store)
    mtool.execute({
        "action": "write", "key": "conda-utf8", "type": "project",
        "description": "Windows 下中文输出需设置 PYTHONUTF8=1",
        "content": "避免 GBK 编码错误。",
    })
    # Viewing increments hits & last_used on disk
    mtool.execute({"action": "view", "key": "conda-utf8"})
    mtool.execute({"action": "view", "key": "conda-utf8"})
    m = store.find("conda-utf8")
    assert m is not None and m.hits == 2 and bool(m.last_used)

    # Experience view with record_hit=True increments hits on disk and preserves across updates
    lib = ExperienceLibrary(project_dir=proj_exp, user_dir=user_exp)
    lib.record(
        key="sandbox-pipe-quirk",
        scope="dom",
        category="windows",
        cue="Windows 受限令牌下原生命令管道到 PowerShell cmdlet 报 Access Denied",
        lesson="优先使用原生 CLI 参数（如 git log -n 20）或 Python 替代管道。",
        evidence="test_sandbox_guards observed",
        confidence="high",
    )
    e1 = lib.view("sandbox-pipe-quirk", record_hit=True)
    assert e1 is not None and e1.hits == 1
    # Updating the card preserves its accumulated hits
    lib.record(
        key="sandbox-pipe-quirk",
        scope="dom",
        category="windows",
        cue="Windows 受限令牌下原生命令管道到 PowerShell cmdlet 报 Access Denied",
        lesson="优先使用原生 CLI 参数或 Python 替代命名管道。",
        evidence="re-verified",
        confidence="high",
    )
    e2 = lib.view("sandbox-pipe-quirk")
    assert e2 is not None and e2.hits == 1

    # UnifiedKnowledgeIndex searches across BOTH stores with Chinese query
    uk = UnifiedKnowledgeIndex(
        project_memory_dir=proj_mem,
        user_memory_dir=user_mem,
        project_experience_dir=proj_exp,
        user_experience_dir=user_exp,
    )
    cjk_hits = uk.search("受限令牌 管道")
    assert cjk_hits and cjk_hits[0].key == "sandbox-pipe-quirk"
    assert "2×" in uk.render_frozen_snapshot() or "1×" in uk.render_frozen_snapshot()


# ---------- 3. `/dream` Sleep-Time Consolidation (Dry-Run + Reversible Apply + Skill Drafts) ----------


def test_dream_consolidation_dry_run_and_reversible_apply(tmp_path: Path):
    ws = tmp_path / "repo"
    proj_mem = ws / ".codelet" / "memory"
    user_mem = tmp_path / "user_mem"
    proj_exp = ws / ".codelet" / "experience"
    user_exp = tmp_path / "user_exp"
    for d in (proj_mem, user_mem, proj_exp, user_exp):
        d.mkdir(parents=True)

    today = date.today().isoformat()
    old_day = (date.today() - timedelta(days=90)).isoformat()

    # 1. Near-duplicate experience cards (same key across scopes: high+hits wins over medium+0)
    (proj_exp / "git-stash-pitfall.md").write_text(render_card(ExperienceEntry(
        key="git-stash-pitfall", scope="dom", category="git",
        cue="git stash pop fails on untracked conflict",
        lesson="Check git status before popping stash and keep backups.",
        evidence="session-1", confidence="high", updated=today, hits=4,
    )), encoding="utf-8")
    (user_exp / "git-stash-pitfall.md").write_text(render_card(ExperienceEntry(
        key="git-stash-pitfall", scope="inv", category="git",
        cue="git stash pop fails on untracked conflict",
        lesson="Check git status before popping stash.",
        evidence="session-old", confidence="medium", updated=old_day, hits=0,
    )), encoding="utf-8")

    # 2. Stale zero-hit low-confidence experience card -> should be archived
    (proj_exp / "old-flaky-note.md").write_text(render_card(ExperienceEntry(
        key="old-flaky-note", scope="dom", category="misc",
        cue="temporary workaround for old dep",
        lesson="Pin old library version temporarily.",
        evidence="run-0", confidence="low", updated=old_day, hits=0,
    )), encoding="utf-8")

    # 3. Stale zero-hit project memory -> archived; user preference -> NEVER auto-archived!
    (proj_mem / "old-branch.md").write_text(render_memory(Memory(
        key="old-branch", type="project", description="Temp branch feature-x",
        body="Temporary note.", source="chat", updated=old_day, scope="project",
        path=proj_mem / "old-branch.md", hits=0,
    )), encoding="utf-8")
    (user_mem / "reply-lang.md").write_text(render_memory(Memory(
        key="reply-lang", type="user", description="Always reply in Simplified Chinese",
        body="User preference.", source="user", updated=old_day, scope="user",
        path=user_mem / "reply-lang.md", hits=0,
    )), encoding="utf-8")

    # Dry-run first: detects everything, mutates nothing!
    dry = run_dream(
        workspace=ws,
        project_memory_dir=proj_mem,
        user_memory_dir=user_mem,
        project_experience_dir=proj_exp,
        user_experience_dir=user_exp,
        apply=False,
        include_session_audit=False,
    )
    assert dry["applied"] is False
    assert len(dry["duplicates"]) == 1
    assert len(dry["stale"]) == 2  # old-flaky-note + old-branch (NOT reply-lang!)
    assert any(p["key"] == "git-stash-pitfall" for p in dry["promotion_candidates"])
    assert any(d["slug"] == "workflow-git-stash-pitfall" for d in dry["skill_drafts"])
    assert (proj_exp / "old-flaky-note.md").is_file()
    assert not (ws / ".codelet" / "dream_drafts").exists()
    md_dry = format_dream_markdown(dry)
    assert "/dream apply" in md_dry

    # Apply: reversibly archives loser duplicate + stale items, keeps user pref, writes SKILL.md draft!
    applied = run_dream(
        workspace=ws,
        project_memory_dir=proj_mem,
        user_memory_dir=user_mem,
        project_experience_dir=proj_exp,
        user_experience_dir=user_exp,
        apply=True,
        include_session_audit=False,
    )
    assert applied["applied"] is True
    assert len(applied["archived_files"]) == 3
    assert not (user_exp / "git-stash-pitfall.md").exists()
    assert (proj_exp / "git-stash-pitfall.md").is_file()
    assert not (proj_exp / "old-flaky-note.md").exists()
    assert not (proj_mem / "old-branch.md").exists()
    # User preference is strictly protected from stale pruning
    assert (user_mem / "reply-lang.md").is_file()
    # Archived files exist reversibly on disk
    assert all(Path(p).is_file() for p in applied["archived_files"])
    # Draft skill created in `.codelet/dream_drafts/` (NOT auto-activated in `.codelet/skills/`)
    draft_path = ws / ".codelet" / "dream_drafts" / "workflow-git-stash-pitfall" / "SKILL.md"
    assert draft_path.is_file()
    assert "draft: true" in draft_path.read_text(encoding="utf-8")
    assert not (ws / ".codelet" / "skills" / "workflow-git-stash-pitfall").exists()


def test_web_api_dream_endpoint(tmp_path: Path):
    app = create_app(auto_refresh=False)
    with TestClient(app) as client:
        res = client.post("/api/dream", json={"apply": False, "workspace": str(tmp_path)})
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["report"]["applied"] is False
        assert "记忆睡眠整理预览" in data["markdown"]
