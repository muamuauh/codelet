"""Phase 4: Post-session Auto-Reflect — extract reusable INV/DOM experience cards
after non-trivial turns and let the user accept them into the Experience Library in one click.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from pathlib import Path
import re
from typing import Any

from ..config import Config
from ..experience import (
    ExperienceEntry,
    ExperienceLibrary,
    normalize_key,
    validate_entry,
)
from ..harness_surface import contains_secret


_REFLECT_SYSTEM = """\
You are a strict, high-signal post-turn reflection extractor for a personal coding agent (codelet).
Decide whether this completed turn uncovered ONE genuinely reusable engineering lesson
worth saving as an experience card:
- `inv` (user-level, ~/.codelet/experience/): general cross-repo workflow/tooling habits.
- `dom` (project-level, <repo>/.codelet/experience/): conventions, pitfalls, or constraints specific to THIS repository.

Rules:
1. Be selective: if the turn was routine Q&A, a trivial edit, or had no real pitfall/new constraint, return: {"worth_saving": false}
2. NEVER extract meta-discussions about codelet's own experience library, slash commands, or settings into a project's `dom` library.
3. Check the existing cards list provided in the prompt: NEVER propose a duplicate of an existing card unless this turn uncovered a genuinely new, concrete update.
4. Match the user's conversation language for `cue`, `lesson`, and `evidence` (e.g. write Simplified Chinese when the user speaks Chinese). Only `key` stays lowercase ASCII kebab-case.
5. NEVER include secrets, API keys, passwords, tokens, or personal credentials.
6. Reply with ONLY a compact JSON object, no markdown fences:
{
  "worth_saving": true,
  "key": "kebab-case-short-key",
  "scope": "inv" | "dom",
  "category": "tooling" | "pitfall" | "workflow",
  "cue": "<concrete trigger situation in user's language>",
  "lesson": "<clear, actionable rule in user's language>",
  "evidence": "<brief concrete evidence from this turn in user's language>",
  "confidence": "medium" | "high",
  "suggest_skill": {"name": "optional-kebab-skill-name", "reason": "optional short reason if this multi-step workflow also warrants a full SKILL.md"}
}
(Omit `suggest_skill` unless this turn established a reusable 3+ step procedural SOP.)
"""


def _parse_reflect_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    if m:
        candidates.insert(0, m.group(1).strip())
    i, j = raw.find("{"), raw.rfind("}")
    if i != -1 and j > i:
        candidates.append(raw[i : j + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _norm_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", (text or "").lower()))


def _is_near_duplicate(cue: str, lesson: str, existing: ExperienceEntry) -> bool:
    a = _norm_words(f"{cue} {lesson}")
    b = _norm_words(f"{existing.cue} {existing.lesson}")
    if not a or not b:
        return False
    overlap = len(a & b) / max(1, min(len(a), len(b)))
    return overlap >= 0.80


def _display_path_for(scope: str, key: str) -> str:
    if scope == "inv":
        return f"~/.codelet/experience/{key}.md"
    return f".codelet/experience/{key}.md"


def _build_library(workspace: str | Path | None) -> ExperienceLibrary:
    if workspace:
        ws = Path(workspace).expanduser().resolve()
        return ExperienceLibrary(project_dir=ws / ".codelet" / "experience")
    return ExperienceLibrary()


async def propose_experience_card(
    *,
    client: Any,
    config: Config,
    telemetry: Any,
    user_text: str,
    assistant_text: str,
    edited_files: list[str] | None = None,
    tool_calls_count: int = 0,
    audit_summary: dict[str, Any] | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any] | None:
    """Use `aux_model` to distill at most one candidate INV/DOM experience card."""
    auto = config.autonomy.normalized()
    stucks = int((audit_summary or {}).get("stuck_interventions") or 0)
    verifies = int((audit_summary or {}).get("verify_runs") or 0)
    if tool_calls_count < auto.auto_reflect_min_tool_calls and stucks == 0 and verifies == 0:
        return None
    if client is None:
        return None
    if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_reflect", False):
        return None

    existing_entries: list[ExperienceEntry] = []
    with contextlib.suppress(Exception):
        existing_entries = _build_library(workspace).list_entries()
    existing_lines = "\n".join(
        f"- [{e.scope.upper()}] {e.key}: {e.cue[:90]}"
        for e in existing_entries[:30]
    ) or "(none)"

    model = config.aux_model or config.model
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", f"{user_text or ''} {assistant_text or ''}"))
    lang_hint = "Simplified Chinese (简体中文)" if has_cjk else "English"
    prompt = (
        f"Preferred output language for cue/lesson/evidence: {lang_hint}\n"
        f"Tool calls: {tool_calls_count}, stuck interventions: {stucks}, verify runs: {verifies}\n"
        f"Edited files: {', '.join((edited_files or [])[:10]) or '(none)'}\n"
        f"Existing experience cards (do NOT duplicate):\n{existing_lines}\n\n"
        f"User request: {(user_text or '')[:600]}\n"
        f"Assistant conclusion: {(assistant_text or '')[:1200]}\n"
    )
    kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "system": _REFLECT_SYSTEM,
        "tools": [],
        "model": model,
        "max_tokens": 1024,
    }
    try:
        sig = inspect.signature(client.chat)
        if "reasoning_effort" in sig.parameters:
            kwargs["reasoning_effort"] = "off"
    except (TypeError, ValueError):
        pass

    try:
        resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=18.0)
    except Exception:
        return None

    if telemetry is not None and getattr(resp, "usage", None):
        with contextlib.suppress(Exception):
            telemetry.record_aux(model, resp.usage, "reflect")

    raw_text = " ".join(getattr(resp, "text_blocks", None) or []).strip()
    parsed = _parse_reflect_json(raw_text)
    if not parsed or not parsed.get("worth_saving"):
        return None

    key = normalize_key(str(parsed.get("key") or ""))
    scope = str(parsed.get("scope") or "dom").strip().lower()
    if scope not in ("inv", "dom"):
        scope = "dom"
    category = str(parsed.get("category") or "workflow").strip().lower()
    cue = str(parsed.get("cue") or "").strip()[:240]
    lesson = str(parsed.get("lesson") or "").strip()[:500]
    evidence = str(parsed.get("evidence") or "auto-reflect").strip()[:240]
    confidence = str(parsed.get("confidence") or "medium").strip().lower()
    if confidence not in ("low", "medium", "high"):
        confidence = "medium"

    if not (key and cue and lesson):
        return None
    if any(contains_secret(s) for s in (key, cue, lesson, evidence)):
        return None

    existing_match: dict[str, Any] | None = None
    for ex in existing_entries:
        if ex.key == key:
            if _is_near_duplicate(cue, lesson, ex) and ex.scope == scope:
                return None
            existing_match = {
                "key": ex.key,
                "scope": ex.scope,
                "cue": ex.cue,
                "lesson": ex.lesson,
                "display_path": _display_path_for(ex.scope, ex.key),
            }
            break
        if _is_near_duplicate(cue, lesson, ex):
            return None

    suggest_skill: dict[str, str] | None = None
    raw_sk = parsed.get("suggest_skill")
    if isinstance(raw_sk, dict):
        sk_name = normalize_key(str(raw_sk.get("name") or ""))
        sk_reason = str(raw_sk.get("reason") or "").strip()[:180]
        if sk_name and sk_reason and not contains_secret(sk_reason):
            suggest_skill = {"name": sk_name, "reason": sk_reason}

    return {
        "key": key,
        "scope": scope,
        "category": category,
        "cue": cue,
        "lesson": lesson,
        "evidence": evidence,
        "confidence": confidence,
        "workspace": str(Path(workspace).expanduser().resolve()) if workspace else "",
        "display_path": _display_path_for(scope, key),
        "existing": existing_match,
        "suggest_skill": suggest_skill,
    }


def accept_experience_proposal_detail(
    workspace: str | Path,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Validate and persist a candidate experience card, returning metadata for view/undo."""
    key = normalize_key(str(proposal.get("key") or ""))
    scope = str(proposal.get("scope") or "dom").strip().lower()
    if scope not in ("inv", "dom"):
        scope = "dom"
    entry = ExperienceEntry(
        key=key,
        scope=scope,
        category=str(proposal.get("category") or "workflow").strip().lower() or "workflow",
        cue=str(proposal.get("cue") or "").strip(),
        lesson=str(proposal.get("lesson") or "").strip(),
        evidence=str(proposal.get("evidence") or "auto-reflect").strip(),
        confidence=str(proposal.get("confidence") or "medium").strip().lower() or "medium",
    )
    errs = validate_entry(entry)
    if errs:
        msg = "; ".join(errs) if isinstance(errs, list) else str(errs)
        return {"ok": False, "message": msg}

    lib = _build_library(workspace)
    prev_entry = lib.view(entry.key, scope=entry.scope)
    prev_md: str | None = None
    if prev_entry is not None and prev_entry.path is not None and prev_entry.path.is_file():
        with contextlib.suppress(OSError):
            prev_md = prev_entry.path.read_text(encoding="utf-8")

    saved = lib.record(
        key=entry.key,
        cue=entry.cue,
        lesson=entry.lesson,
        evidence=entry.evidence,
        scope=entry.scope,
        category=entry.category,
        confidence=entry.confidence,
    )
    markdown = ""
    if saved.path is not None and saved.path.is_file():
        with contextlib.suppress(OSError):
            markdown = saved.path.read_text(encoding="utf-8")
    display_path = _display_path_for(saved.scope, saved.key)
    action_lbl = "已更新" if prev_md is not None else "已入库"
    return {
        "ok": True,
        "message": f"{action_lbl} {saved.scope.upper()} 经验卡 {saved.key}",
        "key": saved.key,
        "scope": saved.scope,
        "path": str(saved.path) if saved.path is not None else "",
        "display_path": display_path,
        "markdown": markdown,
        "existed": prev_md is not None,
        "previous_markdown": prev_md,
    }


def accept_experience_proposal(
    workspace: str | Path,
    proposal: dict[str, Any],
) -> tuple[bool, str]:
    """Validate and persist an accepted candidate experience card into ExperienceLibrary."""
    res = accept_experience_proposal_detail(workspace, proposal)
    return bool(res.get("ok")), str(res.get("message") or "")


def undo_experience_proposal(
    workspace: str | Path,
    *,
    key: str,
    scope: str = "dom",
    previous_markdown: str | None = None,
) -> tuple[bool, str]:
    """Revert an accepted experience card (delete newly created card or restore prior contents)."""
    norm_key = normalize_key(str(key or ""))
    sc = str(scope or "dom").strip().lower()
    if sc not in ("inv", "dom"):
        sc = "dom"
    if not norm_key:
        return False, "Missing card key"
    lib = _build_library(workspace)
    if previous_markdown is not None:
        base = lib.dir_for(sc)
        dest = base / f"{norm_key}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(previous_markdown, encoding="utf-8")
        lib.rebuild_index(sc)
        return True, f"已恢复原 {sc.upper()} 经验卡 {norm_key}"
    deleted = lib.delete(norm_key, scope=sc)
    if not deleted:
        return False, f"未找到 {sc.upper()} 经验卡 {norm_key}"
    return True, f"已撤销并移除 {sc.upper()} 经验卡 {norm_key}"
