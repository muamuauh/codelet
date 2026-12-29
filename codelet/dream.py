"""Sleep-time memory & experience consolidation (`/dream`).

Inspired by Claude Auto Dream, Letta Sleep-Time Compute, and Hermes Agent's
Observe -> Distill -> Reuse -> Refine loop. Runs zero-LLM deterministic hygiene
and consolidation across `memory` and `experience` stores:

1. Deduplicate near-identical entries (reversibly archiving weaker copies into
   `<store_dir>/_dream_archive/<date>/`).
2. Decay & archive stale zero-hit entries to prevent "memory rot" while
   preserving `type=user` preferences and `confidence=high` lessons.
3. Surface `dom -> inv` promotion candidates and generate reviewable `SKILL.md`
   drafts in `<workspace>/.codelet/dream_drafts/` (never auto-activated).
4. Summarize recent session health / prompt-cache efficiency when available.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from pathlib import Path
import shutil
from typing import Any

from . import workspace as _ws
from .experience import (
    DEFAULT_PROJECT_DIR as DEFAULT_EXP_PROJECT_DIR,
    DEFAULT_USER_DIR as DEFAULT_EXP_USER_DIR,
    ExperienceEntry,
    ExperienceLibrary,
    normalize_key,
)
from .knowledge import DEFAULT_COMBINED_BUDGET_CHARS, UnifiedKnowledgeIndex, tokenize_mixed
from .plugins.builtin.memory import (
    DEFAULT_DIR as DEFAULT_MEM_DIR,
    DEFAULT_USER_DIR as DEFAULT_MEM_USER_DIR,
    Memory,
    MemoryStore,
)

_CONF_RANK = {"high": 3, "medium": 2, "low": 1}


def _token_set(text: str) -> set[str]:
    return set(tokenize_mixed(text))


def _overlap_ratio(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, min(len(a), len(b)))


def _age_days(iso_str: str, today: date) -> int | None:
    raw = str(iso_str or "").strip()[:10]
    if not raw:
        return None
    try:
        return max(0, (today - date.fromisoformat(raw)).days)
    except ValueError:
        return None


def _archive_file(src: Path, archive_root: Path) -> Path:
    archive_root.mkdir(parents=True, exist_ok=True)
    dest = archive_root / src.name
    if dest.exists():
        stem, suf = src.stem, src.suffix
        i = 2
        while (archive_root / f"{stem}-{i}{suf}").exists():
            i += 1
        dest = archive_root / f"{stem}-{i}{suf}"
    shutil.move(str(src), str(dest))
    return dest


def _exp_rank(e: ExperienceEntry) -> tuple[int, int, str, str]:
    return (_CONF_RANK.get(e.confidence, 0), int(e.hits or 0), e.updated or "", e.key)


def _mem_rank(m: Memory) -> tuple[int, str, str]:
    return (int(m.hits or 0), m.updated or "", m.key)


def _render_skill_draft(slug: str, cards: list[ExperienceEntry]) -> str:
    cues = [c.cue for c in cards if c.cue]
    desc = (cues[0] if cues else f"Procedure distilled from {slug}")[:140]
    steps = "\n".join(
        f"{idx}. **{c.key}** ({c.cue})\n   - {c.lesson}\n   - Evidence: {c.evidence}"
        for idx, c in enumerate(cards, start=1)
    )
    return (
        "---\n"
        f"name: {slug}\n"
        f"description: {desc}\n"
        "draft: true\n"
        f"generated_by: codelet /dream ({date.today().isoformat()})\n"
        "---\n\n"
        f"# {slug} (Draft Skill)\n\n"
        "> Generated automatically by `/dream` from verified high-utility experience cards.\n"
        "> Review and move into `.codelet/skills/` (or `~/.codelet/skills/`) to activate.\n\n"
        "## Distilled Procedure\n\n"
        f"{steps}\n"
    )


def run_dream(
    *,
    workspace: str | Path | None = None,
    project_memory_dir: Path | None = None,
    user_memory_dir: Path | None = None,
    project_experience_dir: Path | None = None,
    user_experience_dir: Path | None = None,
    apply: bool = False,
    stale_days: int = 60,
    skill_hit_threshold: int = 3,
    include_session_audit: bool = True,
) -> dict[str, Any]:
    """Run sleep-time consolidation across memory and experience stores."""
    ws = Path(workspace).expanduser().resolve() if workspace else _ws.current()
    proj_mem = project_memory_dir or (ws / DEFAULT_MEM_DIR)
    user_mem = user_memory_dir or Path(DEFAULT_MEM_USER_DIR).expanduser()
    proj_exp = project_experience_dir or (ws / DEFAULT_EXP_PROJECT_DIR)
    user_exp = user_experience_dir or Path(DEFAULT_EXP_USER_DIR).expanduser()

    today = date.today()
    today_str = today.isoformat()

    uk = UnifiedKnowledgeIndex(
        project_memory_dir=proj_mem,
        user_memory_dir=user_mem,
        project_experience_dir=proj_exp,
        user_experience_dir=user_exp,
    )
    budget_before = uk.budget_stats(max_chars=DEFAULT_COMBINED_BUDGET_CHARS)

    mem_store = MemoryStore({"project": proj_mem, "user": user_mem})
    exp_lib = ExperienceLibrary(project_dir=proj_exp, user_dir=user_exp)

    # ---- Phase 1: Deduplication candidates ----
    exp_entries = exp_lib.list_entries()
    exp_tokens = [_token_set(f"{e.key} {e.cue} {e.lesson}") for e in exp_entries]
    exp_dup_losers: dict[Path, dict[str, Any]] = {}
    for i in range(len(exp_entries)):
        ei = exp_entries[i]
        if ei.path is None or ei.path in exp_dup_losers:
            continue
        for j in range(i + 1, len(exp_entries)):
            ej = exp_entries[j]
            if ej.path is None or ej.path in exp_dup_losers:
                continue
            same_key = ei.key == ej.key
            sim = 1.0 if same_key else _overlap_ratio(exp_tokens[i], exp_tokens[j])
            if same_key or sim >= 0.70:
                winner, loser = (ei, ej) if _exp_rank(ei) >= _exp_rank(ej) else (ej, ei)
                if loser.path is not None and loser.path not in exp_dup_losers:
                    exp_dup_losers[loser.path] = {
                        "store": "experience",
                        "loser": f"{loser.scope}/{loser.key}",
                        "winner": f"{winner.scope}/{winner.key}",
                        "similarity": round(sim, 2),
                        "path": str(loser.path),
                    }

    mem_entries = mem_store.all()
    mem_tokens = [_token_set(f"{m.key} {m.description} {m.body[:600]}") for m in mem_entries]
    mem_dup_losers: dict[Path, dict[str, Any]] = {}
    for i in range(len(mem_entries)):
        mi = mem_entries[i]
        if mi.path in mem_dup_losers:
            continue
        for j in range(i + 1, len(mem_entries)):
            mj = mem_entries[j]
            if mj.scope != mi.scope or mj.path in mem_dup_losers:
                continue
            sim = _overlap_ratio(mem_tokens[i], mem_tokens[j])
            if sim >= 0.75:
                winner, loser = (mi, mj) if _mem_rank(mi) >= _mem_rank(mj) else (mj, mi)
                mem_dup_losers[loser.path] = {
                    "store": "memory",
                    "loser": f"{loser.scope}/{loser.key}",
                    "winner": f"{winner.scope}/{winner.key}",
                    "similarity": round(sim, 2),
                    "path": str(loser.path),
                }

    # ---- Phase 2: Stale zero-hit decay candidates ----
    stale_candidates: list[dict[str, Any]] = []
    stale_paths: list[tuple[str, Path]] = []
    for e in exp_entries:
        if e.path is None or e.path in exp_dup_losers:
            continue
        age = _age_days(e.updated, today)
        if int(e.hits or 0) > 0 or e.confidence == "high":
            continue
        if (e.confidence == "low" and (age is None or age >= min(30, stale_days))) or (
            age is not None and age >= stale_days
        ):
            stale_candidates.append({
                "store": "experience",
                "key": f"{e.scope}/{e.key}",
                "confidence": e.confidence,
                "age_days": age,
                "hits": int(e.hits or 0),
                "path": str(e.path),
            })
            stale_paths.append(("experience", e.path))

    for m in mem_entries:
        if m.path in mem_dup_losers or m.type == "user":
            continue
        age = _age_days(m.updated, today)
        if int(m.hits or 0) == 0 and age is not None and age >= stale_days:
            stale_candidates.append({
                "store": "memory",
                "key": f"{m.scope}/{m.key}",
                "type": m.type,
                "age_days": age,
                "hits": 0,
                "path": str(m.path),
            })
            stale_paths.append(("memory", m.path))

    # ---- Phase 3: Promotion & Procedural Skill Drafts ----
    active_exp = [
        e for e in exp_entries
        if e.path is not None and e.path not in exp_dup_losers and all(p != e.path for _, p in stale_paths)
    ]
    promotion_candidates: list[dict[str, Any]] = [
        {
            "key": e.key,
            "category": e.category,
            "hits": int(e.hits or 0),
            "cue": e.cue,
        }
        for e in active_exp
        if e.scope == "dom" and e.confidence == "high" and int(e.hits or 0) >= skill_hit_threshold
    ]

    existing_skill_names: set[str] = set()
    for sdir in (ws / ".codelet" / "skills", Path.home() / ".codelet" / "skills"):
        if sdir.is_dir():
            for child in sdir.iterdir():
                if child.is_dir() and (child / "SKILL.md").is_file():
                    existing_skill_names.add(child.name.lower())

    skill_drafts: list[dict[str, Any]] = []
    draft_payloads: list[tuple[str, str]] = []
    # High-utility single cards
    for e in active_exp:
        if e.confidence == "high" and int(e.hits or 0) >= skill_hit_threshold:
            slug = normalize_key(f"workflow-{e.key}")
            if slug and slug not in existing_skill_names and all(d["slug"] != slug for d in skill_drafts):
                skill_drafts.append({
                    "slug": slug,
                    "source_keys": [e.key],
                    "reason": f"high-confidence card hit {e.hits}×",
                })
                draft_payloads.append((slug, _render_skill_draft(slug, [e])))
    # Category clusters with >= 2 verified medium/high cards
    by_cat: dict[str, list[ExperienceEntry]] = defaultdict(list)
    for e in active_exp:
        if e.confidence in ("high", "medium") and e.category and e.category != "general":
            by_cat[e.category].append(e)
    for cat, cards in sorted(by_cat.items()):
        if len(cards) >= 2:
            slug = normalize_key(f"{cat}-playbook")
            if slug and slug not in existing_skill_names and all(d["slug"] != slug for d in skill_drafts):
                skill_drafts.append({
                    "slug": slug,
                    "source_keys": [c.key for c in cards[:5]],
                    "reason": f"{len(cards)} verified cards in category '{cat}'",
                })
                draft_payloads.append((slug, _render_skill_draft(slug, cards[:5])))

    # ---- Apply (reversible archiving + draft generation) ----
    archived_files: list[str] = []
    written_drafts: list[str] = []
    if apply:
        exp_touched = False
        for path in list(exp_dup_losers.keys()):
            if path.is_file():
                dst = _archive_file(path, path.parent / "_dream_archive" / today_str)
                archived_files.append(str(dst))
                exp_touched = True
        for path in list(mem_dup_losers.keys()):
            if path.is_file():
                dst = _archive_file(path, path.parent / "_dream_archive" / today_str)
                archived_files.append(str(dst))
        for store_kind, path in stale_paths:
            if path.is_file():
                dst = _archive_file(path, path.parent / "_dream_archive" / today_str)
                archived_files.append(str(dst))
                if store_kind == "experience":
                    exp_touched = True
        if exp_touched:
            exp_lib.rebuild_index()

        drafts_root = ws / ".codelet" / "dream_drafts"
        for slug, content in draft_payloads:
            dpath = drafts_root / slug / "SKILL.md"
            dpath.parent.mkdir(parents=True, exist_ok=True)
            dpath.write_text(content, encoding="utf-8")
            written_drafts.append(str(dpath))

    budget_after = uk.budget_stats(max_chars=DEFAULT_COMBINED_BUDGET_CHARS)

    # ---- Phase 4: Optional zero-LLM session health digest ----
    session_digest: dict[str, Any] | None = None
    if include_session_audit:
        try:
            from .session_audit import audit_recent_sessions

            audit = audit_recent_sessions(recent=8)
            session_digest = {
                "sessions_analyzed": audit.get("sessions_analyzed", 0),
                "cache_hit_rate": audit.get("cache_hit_rate"),
                "findings": list(audit.get("findings") or [])[:4],
            }
        except Exception:
            session_digest = None

    return {
        "applied": bool(apply),
        "date": today_str,
        "budget_before": budget_before,
        "budget_after": budget_after,
        "duplicates": [*exp_dup_losers.values(), *mem_dup_losers.values()],
        "stale": stale_candidates,
        "promotion_candidates": promotion_candidates,
        "skill_drafts": skill_drafts,
        "archived_files": archived_files,
        "written_drafts": written_drafts,
        "session_digest": session_digest,
    }


def format_dream_markdown(report: dict[str, Any]) -> str:
    """Format a `/dream` consolidation report as concise Simplified Chinese Markdown."""
    applied = bool(report.get("applied"))
    b_before = report.get("budget_before") or {}
    b_after = report.get("budget_after") or b_before
    dups = report.get("duplicates") or []
    stale = report.get("stale") or []
    promos = report.get("promotion_candidates") or []
    drafts = report.get("skill_drafts") or []
    archived = report.get("archived_files") or []
    written = report.get("written_drafts") or []
    digest = report.get("session_digest")

    header = "### 🌙 记忆睡眠整理报告（已执行可逆整理）" if applied else "### 🌙 记忆睡眠整理预览（Dry-Run）"
    lines = [
        header,
        f"- **知识库体量**：Memory `{b_after.get('memory_entries', 0)}` 条 · Experience `{b_after.get('experience_entries', 0)}` 条",
        f"- **索引预算**：`{b_before.get('total_index_chars', 0)}` → `{b_after.get('total_index_chars', 0)}` / `{b_after.get('budget_chars', DEFAULT_COMBINED_BUDGET_CHARS)}` 字符（`{b_after.get('budget_pct', 0)}%`）",
    ]

    if dups:
        lines.append(f"\n**重复条目（{len(dups)} 项）**")
        for d in dups[:8]:
            lines.append(f"- [{d['store']}] `{d['loser']}` ≈ `{d['winner']}`（相似度 {d['similarity']}）")
    if stale:
        lines.append(f"\n**陈旧零命中条目（{len(stale)} 项）**")
        for s in stale[:8]:
            age_txt = f"{s['age_days']}天" if s.get("age_days") is not None else "未知时间"
            lines.append(f"- [{s['store']}] `{s['key']}`（{age_txt} · 0 次命中）")
    if promos:
        lines.append(f"\n**推荐晋升为全局跨项目习惯（`dom → inv`，{len(promos)} 项）**")
        for p in promos[:6]:
            lines.append(f"- `{p['key']}`（命中 {p['hits']}×）— {p['cue']}")
    if drafts:
        lines.append(f"\n**可提炼为程序性 Skill 草案（{len(drafts)} 项）**")
        for dr in drafts[:6]:
            lines.append(f"- `{dr['slug']}`（来源：{', '.join(dr['source_keys'])} · {dr['reason']}）")

    if applied:
        if archived:
            lines.append(f"\n- 已可逆归档 **{len(archived)}** 个冗余/陈旧文件至 `_dream_archive/{report.get('date')}/`。")
        if written:
            lines.append(f"- 已生成 **{len(written)}** 份待审 Skill 草案至 `.codelet/dream_drafts/`（需人工审阅后移入 `.codelet/skills/` 才生效）。")
        if not archived and not written:
            lines.append("\n- 当前知识库很干净，无需归档或新建草案。")
    else:
        if dups or stale or drafts:
            lines.append("\n> 输入 `/dream apply` 执行可逆归档并生成待审 Skill 草案（所有改动均可回退，绝不自动覆盖线上技能）。")
        else:
            lines.append("\n> 当前知识库状态健康，无重复或陈旧待清理项。")

    if digest and digest.get("sessions_analyzed"):
        hit_rate = digest.get("cache_hit_rate")
        rate_s = f"{hit_rate:.1f}%" if isinstance(hit_rate, (int, float)) else "n/a"
        lines.append(f"\n**近期会话健康**（最近 {digest['sessions_analyzed']} 次会话 · Prompt Cache 命中率 `{rate_s}`）")
        for f in digest.get("findings") or []:
            lines.append(f"- {f}")

    return "\n".join(lines)
