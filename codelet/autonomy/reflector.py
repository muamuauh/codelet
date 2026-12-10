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
You are a concise post-turn reflection extractor for a personal coding agent (codelet).
Decide whether this completed turn uncovered ONE genuinely reusable engineering lesson
worth saving as an experience card (INV = general cross-repo habit, DOM = project-specific convention/pitfall).

Rules:
1. If the turn was trivial or contains no reusable lesson, return: {"worth_saving": false}
2. NEVER include secrets, API keys, passwords, tokens, or personal credentials.
3. Reply with ONLY a compact JSON object, no markdown fences:
{
  "worth_saving": true,
  "key": "kebab-case-short-key",
  "scope": "inv" | "dom",
  "category": "tooling" | "pitfall" | "workflow",
  "cue": "When <concrete situation>",
  "lesson": "<clear, actionable rule>",
  "evidence": "<brief concrete evidence from this turn>",
  "confidence": "medium" | "high"
}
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

    model = config.aux_model or config.model
    prompt = (
        f"Tool calls: {tool_calls_count}, stuck interventions: {stucks}, verify runs: {verifies}\n"
        f"Edited files: {', '.join((edited_files or [])[:10]) or '(none)'}\n"
        f"User request: {(user_text or '')[:600]}\n"
        f"Assistant conclusion: {(assistant_text or '')[:1200]}\n"
    )
    kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "system": _REFLECT_SYSTEM,
        "tools": [],
        "model": model,
        "max_tokens": 360,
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

    return {
        "key": key,
        "scope": scope,
        "category": category,
        "cue": cue,
        "lesson": lesson,
        "evidence": evidence,
        "confidence": confidence,
    }


def accept_experience_proposal(
    workspace: str | Path,
    proposal: dict[str, Any],
) -> tuple[bool, str]:
    """Validate and persist an accepted candidate experience card into ExperienceLibrary."""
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
    err = validate_entry(entry)
    if err:
        return False, err

    ws = Path(workspace).expanduser().resolve()
    lib = ExperienceLibrary(project_dir=ws / ".codelet" / "experience")
    saved = lib.record(
        key=entry.key,
        cue=entry.cue,
        lesson=entry.lesson,
        evidence=entry.evidence,
        scope=entry.scope,
        category=entry.category,
        confidence=entry.confidence,
    )
    fname = saved.path.name if saved.path is not None else f"{saved.key}.md"
    return True, f"已入库 {scope.upper()} 经验卡 `{saved.key}` → {fname}"
