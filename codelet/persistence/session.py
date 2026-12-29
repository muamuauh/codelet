"""Session persistence -- JSON snapshots of ConversationContext.

Sessions live at `~/.codelet/sessions/{id}.json`. Each save fully
overwrites the file (atomic via tmp + rename) so an interrupted save can
never produce a half-written corrupted snapshot.

Snapshot shape:
    {
      "id": "20260503-153045-abcd",
      "created_at": "2026-05-03T15:30:45.123456",
      "updated_at": "2026-05-03T15:42:11.987654",
      "model": "claude-sonnet-4-5",
      "provider": "anthropic",
      "profile": "anthropic",
      "summary": "find all TODOs",   // first user message, truncated (used as a title)
      "system_prompt": "...",
      "messages": [...],            // ConversationContext.messages verbatim
      "compactions": 2,
      "archived_messages": [...],   // display-only history compaction removed
      "depth": 0,
      "todos": [...],               // serialized TodoStore items (optional)
      "telemetry": {...}            // optional summary, see _telemetry_dump
    }

The CLI exposes `/resume <id>` which calls `load_session` and reconstructs the
context. Tool registries / hooks / skills are NOT serialized -- those are
re-derived from the current settings.json on resume.

Project registry: snapshots live in one global folder, but a `SessionStore`
given a `project_dir` also appends a lightweight entry (id, title, updated_at,
model) to `{project_dir}/sessions.json`. That lets `/sessions` show "sessions
touched from this working directory" separately from the global list.
"""
from __future__ import annotations

from .. import workspace as _ws
from .usage import dump_usage, hydrate_usage
from .history import ArchiveIndex

import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import asdict
from datetime import datetime
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from ..agent_loop import AgentLoop


SESSION_DIR = Path.home() / ".codelet" / "sessions"
PROJECT_REGISTRY_NAME = "sessions.json"
# Bounded LRU caches so long-running web/desktop processes never leak RAM across sessions.
_CACHE_LOCK = threading.RLock()
_SESSION_META_CACHE_MAX = 2048
_NOTES_CACHE_MAX = 16
# In-memory metadata cache for `list_sessions()`: path_str -> (mtime_ns, size, summary_dict).
_SESSION_META_CACHE: "OrderedDict[str, tuple[int, int, dict[str, Any]]]" = OrderedDict()
# In-memory cache for `{id}.notes.jsonl`: path_str -> (mtime_ns, size, notes_list).
_NOTES_CACHE: "OrderedDict[str, tuple[int, int, list[dict[str, Any]]]]" = OrderedDict()
# In-memory cache for `{id}.archive.jsonl`: path_str -> (mtime_ns, size, (msgs, ts, costs)).
_ARCHIVE_CACHE_MAX = 16
_ARCHIVE_CACHE: "OrderedDict[str, tuple[int, int, tuple[list[dict[str, Any]], list[float], list[float]]]]" = OrderedDict()


def _lru_set(cache: OrderedDict, key: str, value: Any, max_size: int) -> None:
    with _CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)


def _lru_get(cache: OrderedDict, key: str) -> Any:
    with _CACHE_LOCK:
        val = cache.get(key)
        if val is not None:
            cache.move_to_end(key)
        return val


def _lru_pop(cache: OrderedDict, key: str) -> None:
    with _CACHE_LOCK:
        cache.pop(key, None)


def _validate_session_id(session_id: str, base_dir: Path | None = None) -> str:
    """Reject empty or path-traversing session IDs before touching disk."""
    sid = str(session_id or "")
    if (
        not sid
        or sid in (".", "..")
        or ".." in sid
        or "/" in sid
        or "\\" in sid
        or "\x00" in sid
        or any(ord(ch) < 32 for ch in sid)
        or Path(sid).name != sid
    ):
        raise ValueError(f"invalid session id: {session_id!r}")
    root = (base_dir or SESSION_DIR).resolve()
    candidate = (root / f"{sid}.json").resolve()
    if candidate.parent != root:
        raise ValueError(f"invalid session id: {session_id!r}")
    return sid


def archive_path(session_id: str, base_dir: Path | None = None) -> Path:
    """Append-only JSONL sidecar storing compacted-away display history."""
    sid = _validate_session_id(session_id, base_dir)
    return (base_dir or SESSION_DIR) / f"{sid}.archive.jsonl"


def notes_path(session_id: str, base_dir: Path | None = None) -> Path:
    """Append-only JSONL sidecar storing unlimited display-only plugin notes."""
    sid = _validate_session_id(session_id, base_dir)
    return (base_dir or SESSION_DIR) / f"{sid}.notes.jsonl"


def append_note(session_id: str, entry: dict[str, Any], base_dir: Path | None = None) -> Path:
    """O(1) append one plugin progress note to `{id}.notes.jsonl`."""
    path = notes_path(session_id, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    _lru_pop(_NOTES_CACHE, str(path))
    return path


def write_notes(session_id: str, notes: list[dict[str, Any]], base_dir: Path | None = None) -> Path:
    """Atomically write all notes to `{id}.notes.jsonl` (used for legacy migration)."""
    path = notes_path(session_id, base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{session_id}-notes-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for item in notes:
                if isinstance(item, dict):
                    fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        _replace_with_retry(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _lru_pop(_NOTES_CACHE, str(path))
    return path


def load_notes(
    session_id: str,
    base_dir: Path | None = None,
    *,
    legacy_inline: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Load all display-only plugin notes from `{id}.notes.jsonl` (with mtime/size cache),
    falling back to legacy inline `plugin_notes` if the sidecar does not exist yet."""
    path = notes_path(session_id, base_dir)
    key = str(path)
    if path.is_file():
        try:
            st = path.stat()
            cached = _lru_get(_NOTES_CACHE, key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return list(cached[2])
            rows: list[dict[str, Any]] = []
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
            _lru_set(_NOTES_CACHE, key, (st.st_mtime_ns, st.st_size, rows), _NOTES_CACHE_MAX)
            return list(rows)
        except OSError:
            pass
    return [dict(n) for n in (legacy_inline or []) if isinstance(n, dict)]


def _load_archive_sidecar_full(path: Path) -> tuple[list[dict[str, Any]], list[float], list[float], list[float]]:
    if not path.is_file():
        return [], [], [], []
    key = str(path)
    try:
        st = path.stat()
        cached = _lru_get(_ARCHIVE_CACHE, key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            c_msgs, c_ts, c_costs, c_durs = cached[2]
            return list(c_msgs), list(c_ts), list(c_costs), list(c_durs)
    except OSError:
        st = None
    msgs: list[dict[str, Any]] = []
    ts: list[float] = []
    costs: list[float] = []
    durs: list[float] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("msg"), dict):
                    continue
                msgs.append(row["msg"])
                ts.append(float(row.get("ts") or 0.0))
                costs.append(float(row.get("cost") or 0.0))
                durs.append(float(row.get("duration_ms") or 0.0))
        if st is not None and st.st_size <= 512 * 1024:
            _lru_set(_ARCHIVE_CACHE, key, (st.st_mtime_ns, st.st_size, (msgs, ts, costs, durs)), _ARCHIVE_CACHE_MAX)
    except OSError:
        pass
    return list(msgs), list(ts), list(costs), list(durs)


def _load_archive_sidecar(path: Path) -> tuple[list[dict[str, Any]], list[float], list[float]]:
    msgs, ts, costs, _ = _load_archive_sidecar_full(path)
    return msgs, ts, costs


def _count_archive_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for ln in fh if ln.strip())
    except OSError:
        return 0


class SessionStore:
    """Owns one session's id and writes snapshots through `record(...)`.

    AgentLoop holds at most one. Calling `record(agent)` after each user
    turn keeps the on-disk snapshot fresh. Construction is cheap (no IO);
    the directory is created lazily on first save.

    If `project_dir` is set, each save also registers this session in
    `{project_dir}/sessions.json` so `/sessions` can list the sessions that
    belong to this working directory. Left None (the default used by tests and
    one-shot saves) the registry is never touched.
    """

    def __init__(
        self,
        session_id: str | None = None,
        base_dir: Path | None = None,
        project_dir: Path | None = None,
        title: str | None = None,
        created_at: str | None = None,
    ) -> None:
        self.id = session_id or _new_session_id()
        self.base_dir = base_dir or SESSION_DIR
        self.project_dir = project_dir
        self.created_at = created_at if (isinstance(created_at, str) and created_at.strip()) else _utcnow_iso()
        self.title: str | None = title.strip() if isinstance(title, str) and title.strip() else None
        # Extra top-level snapshot fields owned by the caller, e.g. a plugin-owned
        # session's `owner` and display-only `plugin_notes`.
        self.extra: dict[str, Any] = {}
        self._flushed_archive_count: int | None = None

    @property
    def path(self) -> Path:
        return self.base_dir / f"{self.id}.json"

    @property
    def archive_file(self) -> Path:
        return archive_path(self.id, self.base_dir)

    def _sync_archive_sidecar(self, agent: "AgentLoop") -> int:
        """Append only newly archived display-history entries to `{id}.archive.jsonl`."""
        ctx = agent.context
        disk = getattr(ctx, "_disk_archive", None)
        if disk is not None:
            if disk.path != self.archive_file:
                raise ValueError("indexed archive belongs to a different session")
            count = len(disk.entries)
            if not ctx.archived_messages:
                return count
            st = disk.path.stat()
            if (disk.size, disk.mtime) != (st.st_size, st.st_mtime_ns):
                raise OSError("another viewer modified this archive")
            self._flushed_archive_count = count
        if not disk and getattr(ctx, "_page_archive", False) and self.archive_file.is_file():
            # A second viewer may have compacted the same session after we loaded it.
            # Do not let a stale, empty in-memory archive truncate that history.
            raise OSError("another viewer created this archive")
        if self._flushed_archive_count is None:
            self._flushed_archive_count = _count_archive_lines(self.archive_file)
        arch = list(getattr(agent.context, "archived_messages", []) or [])
        prefix = len(disk.entries) if disk else 0
        n = prefix + len(arch)
        if n == 0 and not self.archive_file.is_file():
            self._flushed_archive_count = 0
            return 0
        arch_ts = list(getattr(agent.context, "archived_timestamps", []) or [])
        arch_costs = list(getattr(agent.context, "archived_costs", []) or [])
        arch_durs = list(getattr(agent.context, "archived_durations", []) or [])

        if n > self._flushed_archive_count:
            self.archive_file.parent.mkdir(parents=True, exist_ok=True)
            start = self._flushed_archive_count - prefix
            with self.archive_file.open("a", encoding="utf-8") as fh:
                for i in range(start, len(arch)):
                    row = {
                        "msg": arch[i],
                        "ts": float(arch_ts[i]) if i < len(arch_ts) else 0.0,
                        "cost": float(arch_costs[i]) if i < len(arch_costs) else 0.0,
                    }
                    dur_val = float(arch_durs[i]) if i < len(arch_durs) else 0.0
                    if dur_val > 0:
                        row["duration_ms"] = dur_val
                    fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            if disk or getattr(ctx, "_page_archive", False):
                ctx._disk_archive = ArchiveIndex.open(self.archive_file, disk)
                ctx.archived_messages.clear()
                ctx.archived_timestamps.clear()
                ctx.archived_costs.clear()
                if hasattr(ctx, "archived_durations"):
                    ctx.archived_durations.clear()
            self._flushed_archive_count = n
        elif n < self._flushed_archive_count:
            # Rare reset/truncation: rewrite sidecar atomically.
            if n == 0:
                try:
                    self.archive_file.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                self.archive_file.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f"{self.id}-arch-", suffix=".tmp", dir=str(self.archive_file.parent)
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        for i in range(n):
                            row = {
                                "msg": arch[i],
                                "ts": float(arch_ts[i]) if i < len(arch_ts) else 0.0,
                                "cost": float(arch_costs[i]) if i < len(arch_costs) else 0.0,
                            }
                            dur_val = float(arch_durs[i]) if i < len(arch_durs) else 0.0
                            if dur_val > 0:
                                row["duration_ms"] = dur_val
                            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                    _replace_with_retry(tmp_name, self.archive_file)
                except Exception:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
            self._flushed_archive_count = n
        return n

    def record(
        self,
        agent: "AgentLoop",
        *,
        initial_prompt: str | None = None,
        in_progress: dict[str, Any] | None = None,
    ) -> Path:
        """Atomically write a snapshot of `agent` to disk (live context only;
        compacted archive is appended incrementally to `{id}.archive.jsonl`).

        When `in_progress` is provided (mid-turn checkpoint), an `in_progress`
        marker is embedded so an abrupt crash/kill can be detected on next resume;
        passing `in_progress=None` (turn completed/cancelled/handled error)
        clears any prior marker.
        """
        workspace = str(self.project_dir.parent.resolve()) if self.project_dir is not None else str(_ws.current())
        summary = self.title
        if not summary:
            summary = _summarize(agent.context.messages)
        if not summary and initial_prompt:
            summary = _summarize([{"role": "user", "content": initial_prompt}])
        archived_count = self._sync_archive_sidecar(agent)
        snapshot = _serialize(
            agent,
            self.id,
            self.created_at,
            workspace=workspace,
            summary=summary,
            include_archived=False,
            archived_count=archived_count,
            snapshot_path=self.path,
        )
        snapshot.update(self.extra)
        if isinstance(in_progress, dict) and in_progress:
            snapshot["in_progress"] = dict(in_progress)
        else:
            snapshot.pop("in_progress", None)
        path = _write_atomic(self.path, snapshot)
        if self.project_dir is not None:
            # Best-effort: a broken registry must never sink the real save.
            try:
                record_project_session(
                    self.project_dir,
                    session_id=self.id,
                    title=snapshot.get("summary", ""),
                    created_at=snapshot.get("created_at"),
                    updated_at=snapshot["updated_at"],
                    model=snapshot.get("model"),
                    provider=snapshot.get("provider"),
                    message_count=len(snapshot.get("messages") or []),
                )
            except Exception:
                pass
        return path


def save_session(agent: "AgentLoop", store: SessionStore | None = None) -> SessionStore:
    """One-shot save: build a fresh store if needed, write the snapshot, return it."""
    store = store or SessionStore()
    store.record(agent)
    return store


def clear_session_in_progress(session_id: str, base_dir: Path | None = None) -> bool:
    """Atomically remove the `in_progress` crash marker from a saved session."""
    base_dir = base_dir or SESSION_DIR
    try:
        sid = _validate_session_id(session_id, base_dir)
    except ValueError:
        return False
    path = base_dir / f"{sid}.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "in_progress" not in data:
            return False
        data.pop("in_progress", None)
        _write_atomic(path, data)
        return True
    except (OSError, json.JSONDecodeError):
        return False


def load_session(session_id: str, base_dir: Path | None = None, *, lazy_archive: bool = False,
                 include_usage: bool = True) -> dict[str, Any]:
    """Read a snapshot dict from disk, hydrating archived display history from
    `{id}.archive.jsonl` and plugin notes from `{id}.notes.jsonl` when present
    (falling back to legacy inline arrays)."""
    base_dir = base_dir or SESSION_DIR
    session_id = _validate_session_id(session_id, base_dir)
    path = base_dir / f"{session_id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if include_usage and isinstance(data.get("telemetry"), dict):
        hydrate_usage(path, data["telemetry"])
    arch_file = archive_path(session_id, base_dir)
    if lazy_archive and arch_file.is_file():
        for key in ("archived_messages", "archived_timestamps", "archived_costs", "archived_durations"):
            data.pop(key, None)
        data["_disk_archive"] = ArchiveIndex.open(arch_file)
    elif arch_file.is_file():
        msgs, ts, costs, durs = _load_archive_sidecar_full(arch_file)
        data["archived_messages"] = msgs
        data["archived_timestamps"] = ts
        data["archived_costs"] = costs
        data["archived_durations"] = durs
    n_file = notes_path(session_id, base_dir)
    if n_file.is_file():
        data["plugin_notes"] = load_notes(session_id, base_dir)
    return data


def list_sessions(base_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return summaries (id, model, created_at, updated_at, message_count)
    for every snapshot, sorted newest-first by updated_at.

    Cached in memory by `(path, mtime_ns, size)` so unchanged multi-megabyte
    session snapshots are never re-read or re-parsed on sidebar/API polls.
    """
    base_dir = base_dir or SESSION_DIR
    if not base_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for path in base_dir.glob("*.json"):
        key = str(path)
        seen_keys.add(key)
        try:
            st = path.stat()
        except OSError:
            continue
        cached = _lru_get(_SESSION_META_CACHE, key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            out.append(dict(cached[2]))
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        meta = {
            "id": data.get("id", path.stem),
            "model": data.get("model"),
            "provider": data.get("provider"),
            "profile": data.get("profile"),
            "summary": data.get("summary") or "",
            "workspace": data.get("workspace") or "",
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "message_count": len(data.get("messages") or []),
            "branch": data.get("branch"),
            "owner": data.get("owner") or None,
        }
        _lru_set(_SESSION_META_CACHE, key, (st.st_mtime_ns, st.st_size, meta), _SESSION_META_CACHE_MAX)
        out.append(dict(meta))
    out.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
    return out


def list_sessions_by_workspace(
    *,
    base_dir: Path | None = None,
    current_workspace: str | Path | None = None,
    limit_per_group: int = 30,
    all_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Group all saved sessions by workspace folder, current workspace first."""
    cur_ws = str(Path(current_workspace).resolve()) if current_workspace else os.getcwd()
    cur_key = os.path.normcase(os.path.normpath(cur_ws))

    # Map session ids registered in the current project's `.codelet/sessions.json`
    # so older snapshots (saved before `workspace` was recorded) still land under it.
    cur_proj_ids: dict[str, dict[str, Any]] = {}
    for row in list_project_sessions(Path(cur_ws) / ".codelet"):
        sid = row.get("id")
        if sid:
            cur_proj_ids[sid] = row

    all_rows = list(all_rows) if all_rows is not None else list_sessions(base_dir)
    seen_ids: set[str] = set()
    groups_map: dict[str, dict[str, Any]] = {}

    def _ensure_group(ws_path: str) -> dict[str, Any]:
        norm_path = str(Path(ws_path)) if ws_path else ""
        key = os.path.normcase(os.path.normpath(norm_path)) if norm_path else ""
        if key not in groups_map:
            is_cur = bool(key) and key == cur_key
            name = (os.path.basename(norm_path.rstrip("\\/")) or norm_path) if norm_path else "Other"
            groups_map[key] = {
                "workspace": norm_path,
                "name": name,
                "is_current": is_cur,
                "sessions": [],
            }
        return groups_map[key]

    # Always include current workspace group at the top so the user sees where they are.
    _ensure_group(cur_ws)

    for row in all_rows:
        sid = row["id"]
        seen_ids.add(sid)
        ws = row.get("workspace") or ""
        if not ws and sid in cur_proj_ids:
            ws = cur_ws
            row = {**row, "workspace": ws}
            if cur_proj_ids[sid].get("title") and not row.get("summary"):
                row["summary"] = cur_proj_ids[sid]["title"]
        grp = _ensure_group(ws)
        if len(grp["sessions"]) < limit_per_group:
            grp["sessions"].append(row)

    # Also surface any current-project registry entries whose global file is missing/separate.
    for sid, entry in cur_proj_ids.items():
        if sid in seen_ids:
            continue
        grp = _ensure_group(cur_ws)
        if len(grp["sessions"]) < limit_per_group:
            grp["sessions"].append({
                "id": sid,
                "title": entry.get("title") or "",
                "summary": entry.get("title") or "",
                "workspace": cur_ws,
                "created_at": entry.get("created_at") or entry.get("updated_at"),
                "updated_at": entry.get("updated_at"),
                "model": entry.get("model"),
                "provider": entry.get("provider"),
                "message_count": entry.get("message_count", 0),
            })

    groups = list(groups_map.values())
    for g in groups:
        g["sessions"].sort(key=lambda d: d.get("updated_at") or "", reverse=True)

    def _group_sort_key(g: dict[str, Any]) -> tuple[int, int, str]:
        # Current workspace first; non-empty named workspaces next by latest session; "Other" last.
        is_cur_rank = 0 if g["is_current"] else (2 if not g["workspace"] else 1)
        latest = g["sessions"][0].get("updated_at") or "" if g["sessions"] else ""
        return (is_cur_rank, 0 if g["sessions"] else 1, "" if not latest else latest)

    # Sort current first, then others newest-first
    cur_groups = [g for g in groups if g["is_current"]]
    named_groups = [g for g in groups if not g["is_current"] and g["workspace"] and g["sessions"]]
    other_groups = [g for g in groups if not g["workspace"] and g["sessions"]]
    named_groups.sort(key=lambda g: (g["sessions"][0].get("updated_at") or ""), reverse=True)
    return cur_groups + named_groups + other_groups


def rename_session(session_id: str, title: str, *, base_dir: Path | None = None,
                   project_dir: Path | None = None) -> None:
    """Retitle a session: update the snapshot's summary + the project registry."""
    base_dir = base_dir or SESSION_DIR
    session_id = _validate_session_id(session_id, base_dir)
    path = base_dir / f"{session_id}.json"
    snap_ws: str | None = None
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            snap_ws = data.get("workspace") or None
            data["summary"] = title
            _write_atomic(path, data)
        except (OSError, json.JSONDecodeError):
            pass
    for pdir in _candidate_project_dirs(project_dir, snap_ws):
        reg = _read_registry(pdir)
        if isinstance(reg.get(session_id), dict):
            reg[session_id]["title"] = title
            _write_atomic(_registry_path(pdir), reg)


def delete_session(session_id: str, *, base_dir: Path | None = None,
                   project_dir: Path | None = None) -> None:
    """Remove a session snapshot and its project-registry entry."""
    base_dir = base_dir or SESSION_DIR
    session_id = _validate_session_id(session_id, base_dir)
    path = base_dir / f"{session_id}.json"
    snap_ws: str | None = None
    if path.exists():
        try:
            snap_ws = json.loads(path.read_text(encoding="utf-8")).get("workspace") or None
        except (OSError, json.JSONDecodeError):
            pass
    try:
        path.unlink()
    except OSError:
        pass
    _lru_pop(_SESSION_META_CACHE, str(path))
    try:
        archive_path(session_id, base_dir).unlink(missing_ok=True)
        archive_path(session_id, base_dir).with_suffix(".idx").unlink(missing_ok=True)
        _lru_pop(_ARCHIVE_CACHE, str(archive_path(session_id, base_dir)))
    except OSError:
        pass
    if not path.exists() and path.parent == base_dir and base_dir.is_dir():
        for log in base_dir.glob("*.usage.*.jsonl"):
            if re.fullmatch(re.escape(path.stem) + r"\.usage\.[0-9a-f]{16}\.jsonl", log.name):
                try:
                    log.unlink(missing_ok=True)
                except OSError:
                    pass
    n_path = notes_path(session_id, base_dir)
    try:
        n_path.unlink(missing_ok=True)
    except OSError:
        pass
    _lru_pop(_NOTES_CACHE, str(n_path))
    try:
        from .plans import delete_plan_file
        delete_plan_file(session_id)
    except Exception:
        pass
    for pdir in _candidate_project_dirs(project_dir, snap_ws):
        reg = _read_registry(pdir)
        if session_id in reg:
            del reg[session_id]
            _write_atomic(_registry_path(pdir), reg)


def _candidate_project_dirs(project_dir: Path | None, snap_workspace: str | None) -> list[Path | None]:
    out: list[Path | None] = [project_dir]
    if snap_workspace:
        cand = Path(snap_workspace) / ".codelet"
        cur = _project_dir_or_cwd(project_dir)
        if os.path.normcase(str(cand)) != os.path.normcase(str(cur)):
            out.append(cand)
    return out


# ---------- project-local session registry ----------

def _project_dir_or_cwd(project_dir: Path | None) -> Path:
    return Path(project_dir) if project_dir is not None else (_ws.current() / ".codelet")


def _registry_path(project_dir: Path | None) -> Path:
    return _project_dir_or_cwd(project_dir) / PROJECT_REGISTRY_NAME


def _read_registry(project_dir: Path | None) -> dict[str, Any]:
    try:
        data = json.loads(_registry_path(project_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def record_project_session(
    project_dir: Path,
    *,
    session_id: str,
    title: str,
    updated_at: str,
    created_at: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    message_count: int = 0,
) -> Path:
    """Upsert this session's entry into `{project_dir}/sessions.json`."""
    reg = _read_registry(project_dir)
    prev = reg.get(session_id) if isinstance(reg.get(session_id), dict) else {}
    reg[session_id] = {
        "title": title,
        "created_at": created_at or prev.get("created_at") or updated_at,
        "updated_at": updated_at,
        "model": model,
        "provider": provider,
        "message_count": message_count,
    }
    return _write_atomic(_registry_path(project_dir), reg)


def list_project_sessions(project_dir: Path | None = None) -> list[dict[str, Any]]:
    """Sessions touched from this working directory, newest-first. Each dict
    carries its id plus the registered title/updated_at/model/provider/count."""
    reg = _read_registry(project_dir)
    out = [{"id": sid, **entry} for sid, entry in reg.items() if isinstance(entry, dict)]
    out.sort(key=lambda d: d.get("updated_at") or "", reverse=True)
    return out


# ---------- serialization ----------

def _serialize(
    agent: "AgentLoop",
    session_id: str,
    created_at: str,
    *,
    workspace: str | None = None,
    summary: str | None = None,
    include_archived: bool = True,
    archived_count: int | None = None,
    snapshot_path: Path | None = None,
) -> dict[str, Any]:
    cfg = agent.config
    todos: list[dict[str, Any]] = []
    completed_todos: list[dict[str, Any]] = []
    if getattr(agent, "todo_store", None) is not None:
        for t in agent.todo_store.todos:
            todos.append(asdict(t))
        raw_hist = getattr(agent.todo_store, "completed_history", None) or []
        completed_todos = [dict(b) for b in raw_hist[:5] if isinstance(b, dict)]

    tool_counts_raw = getattr(agent, "_tool_call_counts", None) or {}
    tool_counts = {str(k): int(v) for k, v in tool_counts_raw.items() if k and int(v or 0) > 0}
    arch_msgs = list(getattr(agent.context, "archived_messages", []) or [])
    n_arch = len(arch_msgs) if archived_count is None else int(archived_count)

    anchor = getattr(agent.context, "_anchor", None)
    last_comp = getattr(agent.context, "last_compaction", None)
    snap: dict[str, Any] = {
        "id": session_id,
        "created_at": created_at,
        "updated_at": _utcnow_iso(),
        "workspace": workspace if workspace is not None else str(_ws.current()),
        "model": cfg.model,
        "provider": cfg.provider.value,
        "profile": cfg.profile_name,
        "permission_mode": cfg.permission_mode.value,
        "summary": summary if summary is not None else _summarize(agent.context.messages),
        "system_prompt": agent.context.system_prompt,
        "messages": agent.context.messages,
        "compactions": agent.context.compactions,
        "anchor": [int(anchor[0]), int(anchor[1])] if anchor is not None else None,
        "anchor_cleared": anchor is None,
        "last_compaction": dict(last_comp) if isinstance(last_comp, dict) else None,
        "depth": agent.context.depth,
        "todos": todos,
        "completed_todos": completed_todos,
        "tool_call_counts": tool_counts,
        "message_timestamps": list(getattr(agent.context, "message_timestamps", []) or []),
        "message_costs": list(getattr(agent.context, "message_costs", []) or []),
        "message_durations": list(getattr(agent.context, "message_durations", []) or []),
        "tool_timestamps": dict(getattr(agent.context, "tool_timestamps", {}) or {}),
        "reports": list(getattr(agent, "reports", [])),
        "branch": getattr(agent, "branch", None),
        "archived_count": n_arch,
        "plan": getattr(agent, "plan_state", None),
        "artifacts": list(getattr(agent, "artifacts", None) or []),
        "telemetry": _telemetry_dump(agent, snapshot_path),
    }
    if include_archived:
        snap["archived_messages"] = arch_msgs
        snap["archived_timestamps"] = list(getattr(agent.context, "archived_timestamps", []) or [])
        snap["archived_costs"] = list(getattr(agent.context, "archived_costs", []) or [])
        snap["archived_durations"] = list(getattr(agent.context, "archived_durations", []) or [])
    return snap


def _telemetry_dump(agent: "AgentLoop", snapshot_path: Path | None = None) -> dict[str, Any]:
    tele = getattr(agent, "telemetry", None)
    if tele is None:
        return {}
    if snapshot_path is not None and hasattr(tele, "_usage_journal"):
        return dump_usage(snapshot_path, tele)
    if hasattr(tele, "to_dict"):
        return tele.to_dict()
    cum = tele.cumulative
    return {
        "input_tokens": cum.input_tokens,
        "output_tokens": cum.output_tokens,
        "cost_usd": cum.cost_usd,
        "calls": len(tele.turns),
    }


def restore_context_anchor(ctx: Any, snapshot: dict[str, Any], tele: Any) -> None:
    """Restore `ctx._anchor` safely without letting a stale pre-compaction
    `tele.turns[-1]` overwrite a freshly compacted context."""
    ctx._anchor = None
    saved_anchor = snapshot.get("anchor")
    if (
        isinstance(saved_anchor, (list, tuple))
        and len(saved_anchor) == 2
        and int(saved_anchor[0] or 0) > 0
        and 0 <= int(saved_anchor[1] or 0) <= len(getattr(ctx, "messages", []) or [])
    ):
        ctx._anchor = (int(saved_anchor[0]), int(saved_anchor[1]))
        return
    if snapshot.get("anchor_cleared") is True:
        return

    # Legacy snapshots (saved before `anchor_cleared` existed): only anchor from
    # the latest chat turn if no compaction occurred AFTER that turn!
    last_turn_ts = 0.0
    last_turn_tok = 0
    turns = getattr(tele, "turns", None) or []
    for row in reversed(turns):
        ctx_tok = int(getattr(row, "context_tokens", 0) or getattr(row, "input_tokens", 0) or 0)
        if ctx_tok > 0:
            last_turn_tok = ctx_tok
            last_turn_ts = float(getattr(row, "ts", 0.0) or 0.0)
            break
    if last_turn_tok <= 0:
        return

    last_compact_ts = 0.0
    for row in getattr(tele, "aux", None) or []:
        if getattr(row, "kind", "") == "compaction":
            last_compact_ts = max(last_compact_ts, float(getattr(row, "ts", 0.0) or 0.0))
    msgs = getattr(ctx, "messages", None) or []
    mts = getattr(ctx, "message_timestamps", None) or []
    for i, m in enumerate(msgs):
        c = m.get("content") if isinstance(m, dict) else ""
        if isinstance(c, str) and c.lstrip().startswith("<conversation_summary>"):
            if i < len(mts):
                last_compact_ts = max(last_compact_ts, float(mts[i] or 0.0))

    if last_compact_ts > last_turn_ts and last_compact_ts > 0:
        # Context was compacted after the last chat call — heuristic estimate is accurate.
        return

    ctx.note_usage({"total_input_tokens": last_turn_tok, "input_tokens": last_turn_tok})


def restore_into(agent: "AgentLoop", snapshot: dict[str, Any]) -> None:
    """Apply a loaded snapshot to an AgentLoop in place.

    Only conversation/context state is restored. Tool registry, hooks, skills,
    and the active system prompt (including the current model line) come from
    the *current* config so resuming after a model switch or settings change
    never feeds a stale system prompt to the model.
    """
    agent.context.messages = list(snapshot.get("messages") or [])
    if hasattr(agent, "reports"):
        from ..activity import TURN_LIMIT
        agent.reports = list(snapshot.get("reports") or [])[-TURN_LIMIT:]
        agent.branch = snapshot.get("branch")
    if hasattr(agent, "_last_cache_shape"):
        agent._last_cache_shape = None
    snap_id = snapshot.get("id")
    if snap_id and hasattr(agent, "set_cache_key"):
        agent.set_cache_key(str(snap_id))
    snap_prompt = snapshot.get("system_prompt") or ""
    snap_model = str(snapshot.get("model") or "")
    cur_model = str(getattr(getattr(agent, "config", None), "model", "") or "")
    # Preserve the snapshot's exact system_prompt on hot same-model resume so
    # provider prefix caches stay warm across tab switches; rebuild if model
    # changed or the snapshot has no stored prompt.
    if snap_prompt and snap_model and cur_model and snap_model == cur_model:
        agent.context.set_system_prompt(snap_prompt)
    elif hasattr(agent, "rebuild_system_prompt"):
        agent.rebuild_system_prompt()
    elif not agent.context.system_prompt:
        agent.context.set_system_prompt(snap_prompt)
    agent.context.compactions = int(snapshot.get("compactions") or 0)
    agent.context.depth = int(snapshot.get("depth") or 0)
    agent.context._anchor = None
    if hasattr(agent.context, "last_compaction"):
        raw_lc = snapshot.get("last_compaction")
        agent.context.last_compaction = dict(raw_lc) if isinstance(raw_lc, dict) else None
    if hasattr(agent.context, "message_timestamps"):
        raw_mts = snapshot.get("message_timestamps")
        if isinstance(raw_mts, list):
            agent.context.message_timestamps = [float(x or 0.0) for x in raw_mts]
        else:
            agent.context.message_timestamps = []
        if hasattr(agent.context, "message_costs"):
            raw_mcs = snapshot.get("message_costs")
            agent.context.message_costs = [float(x or 0.0) for x in raw_mcs] if isinstance(raw_mcs, list) else []
        if hasattr(agent.context, "message_durations"):
            raw_mds = snapshot.get("message_durations")
            agent.context.message_durations = [float(x or 0.0) for x in raw_mds] if isinstance(raw_mds, list) else []
        agent.context._sync_msg_ts_len()
    if hasattr(agent.context, "tool_timestamps"):
        raw_tts = snapshot.get("tool_timestamps")
        agent.context.tool_timestamps = dict(raw_tts) if isinstance(raw_tts, dict) else {}
    if hasattr(agent.context, "archived_messages"):
        agent.context._disk_archive = snapshot.get("_disk_archive")
        raw_arch = snapshot.get("archived_messages")
        agent.context.archived_messages = list(raw_arch) if isinstance(raw_arch, list) else []
        raw_ats = snapshot.get("archived_timestamps")
        agent.context.archived_timestamps = (
            [float(x or 0.0) for x in raw_ats] if isinstance(raw_ats, list) else []
        )
        if hasattr(agent.context, "archived_costs"):
            raw_acs = snapshot.get("archived_costs")
            agent.context.archived_costs = (
                [float(x or 0.0) for x in raw_acs] if isinstance(raw_acs, list) else []
            )
        if hasattr(agent.context, "archived_durations"):
            raw_ads = snapshot.get("archived_durations")
            agent.context.archived_durations = (
                [float(x or 0.0) for x in raw_ads] if isinstance(raw_ads, list) else []
            )

    # Clean any dangling/orphaned tool blocks from interrupted snapshots.
    if hasattr(agent.context, "sanitize_tool_pairs"):
        agent.context.sanitize_tool_pairs()

    # Restore per-session telemetry (tokens, cache hit rate, latency/speed trend, cost).
    tele = getattr(agent, "telemetry", None)
    if tele is not None and hasattr(tele, "load_dict"):
        tele.load_dict(snapshot.get("telemetry"))
        restore_context_anchor(agent.context, snapshot, tele)
        # Restored disk sessions do not have a guaranteed hot provider cache.
        if hasattr(agent.context, "_last_llm_call_ts"):
            agent.context._last_llm_call_ts = 0.0

    # Restore per-session tool call counts (fallback to tallying `tool_use` blocks
    # in saved messages for older snapshots).
    if hasattr(agent, "_tool_call_counts"):
        saved_counts = snapshot.get("tool_call_counts")
        if isinstance(saved_counts, dict):
            restored_counts: dict[str, int] = {}
            for k, v in saved_counts.items():
                try:
                    n = int(v)
                    if k and n > 0:
                        restored_counts[str(k)] = n
                except (TypeError, ValueError):
                    continue
            agent._tool_call_counts = restored_counts
        else:
            agent._tool_call_counts = count_tool_calls(agent.context.messages)

    # Best-effort todo restore: skip if shape doesn't match so a stale snapshot
    # never blocks resume.
    if hasattr(agent, "todo_store"):
        from ..tools.todo_write import Todo
        agent.todo_store.todos = []
        for entry in snapshot.get("todos") or []:
            try:
                agent.todo_store.todos.append(Todo(
                    content=entry["content"],
                    status=entry.get("status", "pending"),
                    active_form=entry.get("active_form", ""),
                ))
            except (KeyError, TypeError):
                continue
        raw_hist = snapshot.get("completed_todos") or []
        agent.todo_store.completed_history = [
            {
                "ts": float(b.get("ts") or 0.0),
                "items": [
                    {
                        "content": str(it.get("content") or ""),
                        "status": "completed",
                        "activeForm": str(it.get("activeForm") or it.get("active_form") or ""),
                    }
                    for it in (b.get("items") or [])
                    if isinstance(it, dict) and str(it.get("content") or "").strip()
                ],
            }
            for b in raw_hist[:5]
            if isinstance(b, dict) and isinstance(b.get("items"), list) and b.get("items")
        ]
        # Auto-archive any legacy all-completed active checklist on resume so it
        # sits cleanly under "Recently completed" instead of lingering at the top.
        agent.todo_store.archive_completed()

    if hasattr(agent, "plan_state"):
        from .plans import normalize_plan_state
        agent.plan_state = normalize_plan_state(snapshot.get("plan"))
    if hasattr(agent, "artifacts"):
        from .artifacts import normalize_artifacts
        agent.artifacts = normalize_artifacts(snapshot.get("artifacts"))


# ---------- helpers ----------

def count_tool_calls(messages: list[Any]) -> dict[str, int]:
    """Tally tool invocations from `tool_use` blocks across assistant messages."""
    counts: dict[str, int] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = str(block.get("name") or "").strip()
                if name:
                    counts[name] = counts.get(name, 0) + 1
    return counts


def _summarize(messages: list[Any], limit: int = 80) -> str:
    """Title for a session = its first user message, whitespace-collapsed and
    truncated. Cheap (no LLM) and stable, which is all the listing needs."""
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        text = _content_text(msg.get("content"))
        if text:
            text = " ".join(text.split())
            return text if len(text) <= limit else text[: limit - 1] + "…"
    return ""


def _content_text(content: Any) -> str:
    """Plain text from a message's content (str, or Anthropic block list).
    Skips non-text blocks (tool_use / tool_result) so a tool-only first turn
    doesn't yield a junk title."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return " ".join(p for p in parts if p)
    return ""


def _utcnow_iso() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def _new_session_id() -> str:
    stamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(2)}"


def _replace_with_retry(src: str, dst: Path, *, attempts: int = 60, delay: float = 0.02) -> None:
    """`os.replace`, retried briefly on Windows sharing violations.

    On Windows, replacing a file fails with PermissionError while any other handle
    has it open -- e.g. the sidebar listing reading every session file. Readers hold
    it for milliseconds, so a short retry (~1.2 s max) turns a lost save into a
    slightly later one. Measured before this: ~70% of saves failed under a busy reader.
    """
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


replace_with_retry = _replace_with_retry


def _write_atomic(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # Write to a sibling tmp file then rename so a kill mid-write can't leave
    # a half-baked JSON file behind.
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        _replace_with_retry(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path
