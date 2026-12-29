"""Session artifact tracking & classification for the Right Inspector Artifacts pane.

Tracks non-code deliverables produced or previewed during a session (Markdown
reports, generated HTML pages/prototypes, SVG diagrams, images, CSV/TSV tables)
alongside the session's active Plan so users can inspect, preview, expand, or
open them without hunting through the filesystem.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAX_SESSION_ARTIFACTS = 30
MAX_PREVIEW_BYTES = 2 * 1024 * 1024  # 2 MiB text/HTML/MD/SVG preview ceiling

_EXT_TO_KIND: dict[str, str] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".html": "html",
    ".htm": "html",
    ".svg": "svg",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".gif": "image",
    ".csv": "csv",
    ".tsv": "csv",
}

_VALID_KINDS = frozenset(_EXT_TO_KIND.values())

# Noisy directories/filenames excluded from automatic turn-end capture (users can
# still preview any of them manually via chat links or the Changes pane).
_AUTO_IGNORE_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".venv", "venv", "dist", "build", "backend-dist", "tests", "test",
})
_AUTO_IGNORE_NAMES = frozenset({
    "claude.md", "agents.md", "soul.md", "user.md", "memory.md",
    "changelog.md", "license.md", "contributing.md", "code_of_conduct.md",
    "security.md", "readme.md", "readme_en.md", "readme_zh.md",
})

_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify_artifact_path(path: str | Path) -> str | None:
    """Return artifact kind (`markdown|html|svg|image|csv`) or None if unsupported."""
    ext = Path(str(path or "")).suffix.lower()
    return _EXT_TO_KIND.get(ext)


def is_auto_capturable_artifact(path: str | Path, *, workspace: Path | None = None) -> bool:
    """Return True when a written/edited file is likely a user-facing deliverable
    worth auto-listing in the session's Artifacts pane."""
    kind = classify_artifact_path(path)
    if kind is None:
        return False
    p = Path(str(path))
    name_low = p.name.lower()
    if name_low in _AUTO_IGNORE_NAMES or name_low.startswith("test_"):
        return False
    check_parts: tuple[str, ...]
    if workspace is not None:
        try:
            rel = p.resolve(strict=False).relative_to(workspace.resolve(strict=False))
            check_parts = tuple(seg.lower() for seg in rel.parts[:-1])
        except (OSError, ValueError):
            check_parts = tuple(seg.lower() for seg in p.parts[:-1])
    else:
        check_parts = tuple(seg.lower() for seg in p.parts[:-1])
    if any(seg in _AUTO_IGNORE_DIRS for seg in check_parts):
        return False
    return True


def artifact_id_for_path(resolved_path: str | Path) -> str:
    norm = os.path.normcase(os.path.normpath(str(resolved_path)))
    digest = hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:10]
    return f"art_{digest}"


def extract_artifact_title(path: Path, kind: str, *, fallback: str = "") -> str:
    """Derive a human-readable title from Markdown H1 or HTML <title>, else filename."""
    default_name = fallback or path.name or "Artifact"
    if kind not in ("markdown", "html") or not path.is_file():
        return default_name
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return default_name
    if kind == "markdown":
        for raw in head.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#"):
                cand = " ".join(line.lstrip("#").strip().split())
                if cand:
                    return cand[:80] + ("…" if len(cand) > 80 else "")
            break
    elif kind == "html":
        m = _HTML_TITLE_RE.search(head)
        if m:
            cand = " ".join(m.group(1).strip().split())
            if cand:
                return cand[:80] + ("…" if len(cand) > 80 else "")
    return default_name


def normalize_artifacts(raw: Any) -> list[dict[str, Any]]:
    """Validate, deduplicate, and bound a persisted session artifact list."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path_str = str(item.get("path") or "").strip()
        if not path_str:
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in _VALID_KINDS:
            kind = classify_artifact_path(path_str) or ""
        if kind not in _VALID_KINDS:
            continue
        aid = str(item.get("id") or "").strip() or artifact_id_for_path(path_str)
        if aid in seen_ids:
            continue
        seen_ids.add(aid)
        rel_path = str(item.get("rel_path") or "").strip() or Path(path_str).name
        title = str(item.get("title") or "").strip() or Path(path_str).name
        source = str(item.get("source") or "auto").strip().lower()
        if source not in ("auto", "manual"):
            source = "auto"
        out.append({
            "id": aid,
            "title": title[:100],
            "path": path_str,
            "rel_path": rel_path,
            "kind": kind,
            "updated_at": str(item.get("updated_at") or "").strip() or _utcnow_iso(),
            "source": source,
        })
        if len(out) >= MAX_SESSION_ARTIFACTS:
            break
    return out


def upsert_artifact(
    existing: list[dict[str, Any]] | None,
    *,
    path: str | Path,
    workspace: Path | None = None,
    title: str | None = None,
    source: str = "auto",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Insert or refresh an artifact entry (most-recent first) and return `(list, entry)`."""
    raw_p = Path(str(path)).expanduser()
    if workspace is not None and not raw_p.is_absolute():
        resolved = (workspace / raw_p).resolve(strict=False)
    else:
        resolved = raw_p.resolve(strict=False)

    kind = classify_artifact_path(resolved)
    if kind is None:
        return normalize_artifacts(existing), None

    rel_path = resolved.name
    if workspace is not None:
        try:
            rel_path = resolved.relative_to(workspace.resolve(strict=False)).as_posix()
        except ValueError:
            rel_path = str(resolved)
    else:
        rel_path = str(resolved)

    aid = artifact_id_for_path(resolved)
    resolved_title = (title or "").strip() or extract_artifact_title(resolved, kind, fallback=resolved.name)
    entry = {
        "id": aid,
        "title": resolved_title[:100],
        "path": str(resolved),
        "rel_path": rel_path,
        "kind": kind,
        "updated_at": _utcnow_iso(),
        "source": "manual" if source == "manual" else "auto",
    }
    cur = [it for it in normalize_artifacts(existing) if it["id"] != aid]
    cur.insert(0, entry)
    if len(cur) > MAX_SESSION_ARTIFACTS:
        cur = cur[:MAX_SESSION_ARTIFACTS]
    return cur, entry
