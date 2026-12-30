"""Plan persistence -- real Markdown files + versioned session plan state.

Each session's active plan is written to `~/.codelet/plans/{session_id}.md`
(atomic via tmp + retry rename so Windows concurrent readers never break saves)
and mirrored inside the session snapshot so resuming any conversation restores
its plan, approval status, and revision history in the Right Inspector `Plan` tab.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .session import _replace_with_retry


PLANS_DIR = Path.home() / ".codelet" / "plans"
MAX_PLAN_HISTORY = 10
VALID_PLAN_STATUS = frozenset({"draft", "approved", "completed"})
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utcnow_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def _safe_session_id(session_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", (session_id or "").strip()).strip("._")
    return cleaned or "session"


def extract_plan_title(content: str, limit: int = 80) -> str:
    """Derive a concise title from the first Markdown heading or non-empty line."""
    for raw in (content or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        if line:
            line = " ".join(line.split())
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return "Plan"


def plan_file_path(session_id: str, *, base_dir: Path | None = None) -> Path:
    root = base_dir or PLANS_DIR
    return root / f"{_safe_session_id(session_id)}.md"


def _write_text_atomic(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        _replace_with_retry(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def write_plan_file(session_id: str, content: str, *, base_dir: Path | None = None) -> Path:
    """Write a session's plan Markdown to `~/.codelet/plans/{session_id}.md`."""
    path = plan_file_path(session_id, base_dir=base_dir)
    return _write_text_atomic(path, content)


def delete_plan_file(session_id: str, *, base_dir: Path | None = None) -> None:
    path = plan_file_path(session_id, base_dir=base_dir)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def normalize_plan_state(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize a persisted plan dictionary."""
    if not isinstance(raw, dict):
        return None
    content = str(raw.get("content") or "")
    if not content.strip():
        return None
    status = str(raw.get("status") or "draft").strip().lower()
    if status not in VALID_PLAN_STATUS:
        status = "draft"
    try:
        version = max(1, int(raw.get("version") or 1))
    except (TypeError, ValueError):
        version = 1
    title = str(raw.get("title") or "").strip() or extract_plan_title(content)
    updated_at = str(raw.get("updated_at") or "").strip() or _utcnow_iso()
    path = str(raw.get("path") or "").strip()
    history_out: list[dict[str, Any]] = []
    for item in raw.get("history") or []:
        if not isinstance(item, dict):
            continue
        h_content = str(item.get("content") or "")
        if not h_content.strip():
            continue
        try:
            h_ver = max(1, int(item.get("version") or 1))
        except (TypeError, ValueError):
            h_ver = 1
        h_status = str(item.get("status") or "draft").strip().lower()
        if h_status not in VALID_PLAN_STATUS:
            h_status = "draft"
        history_out.append({
            "version": h_ver,
            "updated_at": str(item.get("updated_at") or ""),
            "status": h_status,
            "title": str(item.get("title") or "").strip() or extract_plan_title(h_content),
            "content": h_content,
        })
    if len(history_out) > MAX_PLAN_HISTORY:
        history_out = history_out[-MAX_PLAN_HISTORY:]
    return {
        "title": title,
        "content": content,
        "status": status,
        "version": version,
        "path": path,
        "updated_at": updated_at,
        "history": history_out,
    }


def update_plan_state(
    existing: dict[str, Any] | None,
    *,
    session_id: str,
    content: str,
    status: str = "draft",
    title: str | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Create or bump a session's plan state and persist its `.md` file on disk."""
    norm_status = status.strip().lower() if isinstance(status, str) else "draft"
    if norm_status not in VALID_PLAN_STATUS:
        norm_status = "draft"
    prev = normalize_plan_state(existing)
    now = _utcnow_iso()
    md_path = write_plan_file(session_id, content, base_dir=base_dir)
    resolved_title = (title or "").strip() or extract_plan_title(content)

    if prev is None:
        return {
            "title": resolved_title,
            "content": content,
            "status": norm_status,
            "version": 1,
            "path": str(md_path),
            "updated_at": now,
            "history": [],
        }

    history = list(prev.get("history") or [])
    if content.strip() != prev["content"].strip():
        history.append({
            "version": prev["version"],
            "updated_at": prev["updated_at"],
            "status": prev["status"],
            "title": prev["title"],
            "content": prev["content"],
        })
        if len(history) > MAX_PLAN_HISTORY:
            history = history[-MAX_PLAN_HISTORY:]
        version = prev["version"] + 1
    else:
        version = prev["version"]

    return {
        "title": resolved_title,
        "content": content,
        "status": norm_status,
        "version": version,
        "path": str(md_path),
        "updated_at": now,
        "history": history,
    }


def set_plan_status(existing: dict[str, Any] | None, status: str) -> dict[str, Any] | None:
    """Update only the approval status (`draft` / `approved`) of an existing plan."""
    prev = normalize_plan_state(existing)
    if prev is None:
        return None
    norm = status.strip().lower() if isinstance(status, str) else "draft"
    if norm not in VALID_PLAN_STATUS:
        norm = "draft"
    return {
        **prev,
        "status": norm,
        "updated_at": _utcnow_iso(),
    }


def export_plan_to_workspace(
    content: str,
    workspace: str | Path,
    filename: str | None = None,
) -> Path:
    """Export plan Markdown into `workspace`, refusing paths that escape it."""
    ws_root = Path(workspace).resolve()
    raw_name = (filename or "PLAN.md").strip() or "PLAN.md"
    if not raw_name.lower().endswith(".md"):
        raw_name = f"{raw_name}.md"
    target = (ws_root / raw_name).resolve()
    try:
        target.relative_to(ws_root)
    except ValueError as exc:
        raise ValueError("export filename must stay inside the workspace") from exc
    return _write_text_atomic(target, content)


def should_capture_turn_as_plan(agent: Any) -> bool:
    """Return True only when a completed turn was genuinely a read-only planning
    turn that did not mutate workspace files.

    Prevents soft-routed `plan` turns (`read_only=False`) that actually executed
    code edits from overwriting the session's `plan_state` with a post-fix report.
    """
    if getattr(agent, "last_edited_files", None):
        return False
    from ..config import PermissionMode
    cfg = getattr(agent, "config", None)
    if getattr(cfg, "permission_mode", None) == PermissionMode.PLAN:
        return True
    turn = getattr(agent, "_turn", None)
    return bool(
        turn is not None
        and getattr(turn, "label", "") == "plan"
        and getattr(turn, "read_only", False)
    )
