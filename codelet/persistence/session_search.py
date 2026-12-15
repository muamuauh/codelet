"""Incremental SQLite FTS5 cross-session search index (episodic memory).

Indexes `~/.codelet/sessions/*.json` + `*.archive.jsonl` incrementally into
`~/.codelet/sessions/.search.sqlite` so the agent can recall past discussions,
debugging trails, and decisions via the read-only `session_search` tool without
blowing up prompt context or breaking prompt cache.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .session import SESSION_DIR, archive_path

_SCHEMA_VERSION = 1

_SECRET_RE = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?i:\b(?:api[_-]?key|password|passwd|secret|token)\b\s*[:=]\s*['\"]?[^\s'\"\\]{8,})"
)

_CJK_CHAR_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_QUERY_TOKEN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[A-Za-z0-9_./:-]+")


def _redact_secrets(text: str) -> str:
    if not text:
        return ""
    return _SECRET_RE.sub("[REDACTED]", text)


def _tokenize_for_fts(text: str) -> str:
    """Space-separate CJK characters so SQLite unicode61 FTS5 matches Chinese
    substrings reliably across all SQLite builds while keeping ASCII words intact."""
    if not text:
        return ""
    return _CJK_CHAR_RE.sub(r" \1 ", text)


def _build_fts_query(query: str) -> tuple[str, list[str]]:
    """Build a safe FTS5 MATCH expression and return (fts_expr, raw_terms)."""
    raw_terms = [t.strip() for t in _QUERY_TOKEN_RE.findall(query or "") if t.strip()]
    if not raw_terms:
        return "", []
    parts: list[str] = []
    for term in raw_terms[:10]:
        if _CJK_RUN_RE.fullmatch(term):
            spaced = " ".join(term)
            parts.append(f'"{spaced}"')
        else:
            safe = term.replace('"', "")
            if safe:
                parts.append(f'"{safe}"')
    if not parts:
        return "", raw_terms
    return " AND ".join(parts), raw_terms


def _parse_iso_dt(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_msg_text(msg: dict[str, Any]) -> tuple[str, str]:
    """Return (role, compact_text) for one persisted conversation message."""
    role = str(msg.get("role") or "").strip().lower()
    if role not in ("user", "assistant", "compaction"):
        return "", ""
    content = msg.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        tool_names: list[str] = []
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                t = str(blk.get("text") or "").strip()
                if t:
                    parts.append(t)
            elif btype == "tool_use":
                tname = str(blk.get("name") or "").strip()
                if tname:
                    tool_names.append(tname)
        if tool_names and not parts:
            parts.append("[tools: " + ", ".join(tool_names[:8]) + "]")
    text = "\n".join(p for p in parts if p).strip()
    if not text:
        return "", ""
    # Skip internal synthetic reminder tags if that is the entire message.
    if text.startswith("<system-reminder>") and text.endswith("</system-reminder>"):
        return "", ""
    text = _redact_secrets(text)
    if len(text) > 1600:
        text = text[:1600]
    return role, text


def _iter_session_chunks(snapshot: dict[str, Any], session_path: Path) -> list[tuple[str, str]]:
    """Collect (role, text) chunks across archive + live messages of one session."""
    msgs: list[dict[str, Any]] = []
    sid = str(snapshot.get("id") or session_path.stem)
    try:
        apath = archive_path(sid, base_dir=session_path.parent)
    except ValueError:
        apath = None
    if apath is not None and apath.is_file():
        try:
            for line in apath.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    m = row.get("msg") if "msg" in row else row
                    if isinstance(m, dict):
                        msgs.append(m)
        except OSError:
            pass
    elif isinstance(snapshot.get("archived_messages"), list):
        msgs.extend(m for m in snapshot["archived_messages"] if isinstance(m, dict))

    live = snapshot.get("messages")
    if isinstance(live, list):
        msgs.extend(m for m in live if isinstance(m, dict))

    chunks: list[tuple[str, str]] = []
    summary = _redact_secrets(str(snapshot.get("summary") or "").strip())
    if summary:
        chunks.append(("summary", summary[:300]))
    for m in msgs:
        role, text = _extract_msg_text(m)
        if role and text:
            chunks.append((role, text))
    return chunks


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None or str(row[0]) != str(_SCHEMA_VERSION):
        conn.execute("DROP TABLE IF EXISTS indexed_sessions")
        conn.execute("DROP TABLE IF EXISTS session_chunks")
        conn.execute("DELETE FROM meta")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(_SCHEMA_VERSION),),
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS indexed_sessions (
            session_id TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            archive_mtime_ns INTEGER NOT NULL DEFAULT 0,
            archive_size INTEGER NOT NULL DEFAULT 0,
            workspace TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS session_chunks USING fts5(
            session_id UNINDEXED,
            chunk_idx UNINDEXED,
            role UNINDEXED,
            raw_text UNINDEXED,
            search_text,
            tokenize='unicode61'
        )
        """
    )
    conn.commit()


def _open_index(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        _init_db(conn)
        return conn
    except sqlite3.DatabaseError:
        # Close handle first (required on Windows before unlinking corrupted DB).
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(db_path) + suffix).unlink(missing_ok=True)
            except OSError:
                pass
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        _init_db(conn)
        return conn


def sync_index(
    *,
    base_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, int]:
    """Incrementally sync all session snapshots in `base_dir` into the FTS5 DB."""
    root = Path(base_dir) if base_dir is not None else SESSION_DIR
    db = Path(db_path) if db_path is not None else (root / ".search.sqlite")
    if not root.is_dir():
        return {"indexed": 0, "skipped": 0, "removed": 0}

    conn = _open_index(db)
    indexed = skipped = removed = 0
    try:
        existing: dict[str, tuple[int, int, int, int]] = {
            row[0]: (int(row[1]), int(row[2]), int(row[3]), int(row[4]))
            for row in conn.execute(
                "SELECT session_id, mtime_ns, size, archive_mtime_ns, archive_size FROM indexed_sessions"
            ).fetchall()
        }
        seen_ids: set[str] = set()

        for path in sorted(root.glob("*.json")):
            if path.name.startswith(".") or path.name.endswith(".tmp"):
                continue
            sid = path.stem
            seen_ids.add(sid)
            try:
                st = path.stat()
            except OSError:
                continue
            a_mtime = a_size = 0
            try:
                apath = archive_path(sid, base_dir=root)
                if apath.is_file():
                    ast = apath.stat()
                    a_mtime, a_size = ast.st_mtime_ns, ast.st_size
            except (ValueError, OSError):
                pass

            sig = (st.st_mtime_ns, st.st_size, a_mtime, a_size)
            if existing.get(sid) == sig:
                skipped += 1
                continue

            try:
                snapshot = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(snapshot, dict):
                continue

            ws = str(snapshot.get("workspace") or "").strip()
            summary = _redact_secrets(str(snapshot.get("summary") or "").strip())[:160]
            updated_at = str(snapshot.get("updated_at") or snapshot.get("created_at") or "").strip()
            model = str(snapshot.get("model") or "").strip()
            chunks = _iter_session_chunks(snapshot, path)

            conn.execute("DELETE FROM session_chunks WHERE session_id = ?", (sid,))
            conn.execute(
                """
                INSERT OR REPLACE INTO indexed_sessions
                    (session_id, mtime_ns, size, archive_mtime_ns, archive_size, workspace, summary, updated_at, model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, sig[0], sig[1], sig[2], sig[3], ws, summary, updated_at, model),
            )
            if chunks:
                conn.executemany(
                    "INSERT INTO session_chunks (session_id, chunk_idx, role, raw_text, search_text) VALUES (?, ?, ?, ?, ?)",
                    [
                        (sid, idx, role, raw_txt, _tokenize_for_fts(raw_txt))
                        for idx, (role, raw_txt) in enumerate(chunks)
                    ],
                )
            indexed += 1

        stale_ids = [sid for sid in existing if sid not in seen_ids]
        for sid in stale_ids:
            conn.execute("DELETE FROM session_chunks WHERE session_id = ?", (sid,))
            conn.execute("DELETE FROM indexed_sessions WHERE session_id = ?", (sid,))
            removed += 1

        if indexed or removed:
            conn.commit()
    finally:
        conn.close()
    return {"indexed": indexed, "skipped": skipped, "removed": removed}


def _make_snippet(text: str, terms: list[str], max_len: int = 240) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= max_len:
        return flat
    lower = flat.lower()
    hit_pos = -1
    for term in terms:
        pos = lower.find(term.lower())
        if pos != -1 and (hit_pos == -1 or pos < hit_pos):
            hit_pos = pos
    if hit_pos == -1:
        return flat[: max_len - 1] + "…"
    start = max(0, hit_pos - max_len // 3)
    end = min(len(flat), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + flat[start:end] + suffix


def search_sessions(
    query: str,
    *,
    base_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    workspace: str | None = None,
    days: int | None = None,
    limit: int = 6,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Search across persisted sessions using SQLite FTS5 with automatic incremental sync."""
    root = Path(base_dir) if base_dir is not None else SESSION_DIR
    db = Path(db_path) if db_path is not None else (root / ".search.sqlite")
    if not root.is_dir():
        return []

    fts_expr, terms = _build_fts_query(query)
    if not fts_expr:
        return []

    sync_index(base_dir=root, db_path=db)

    limit = max(1, min(15, int(limit or 6)))
    ws_filter = str(workspace or "").strip().replace("\\", "/").lower()
    cutoff: datetime | None = None
    if days is not None and int(days) > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(days))

    conn = _open_index(db)
    try:
        rows = conn.execute(
            """
            SELECT
                c.session_id,
                c.role,
                c.raw_text,
                bm25(session_chunks) AS rank,
                s.summary,
                s.workspace,
                s.updated_at,
                s.model
            FROM session_chunks c
            JOIN indexed_sessions s ON s.session_id = c.session_id
            WHERE session_chunks MATCH ?
            ORDER BY rank ASC, s.updated_at DESC
            LIMIT ?
            """,
            (fts_expr, limit * 10),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    grouped: dict[str, dict[str, Any]] = {}
    for sid, role, raw_text, rank, summary, ws, updated_at, model in rows:
        if exclude_session_id and sid == exclude_session_id:
            continue
        if ws_filter:
            ws_norm = str(ws or "").replace("\\", "/").lower()
            if ws_filter not in ws_norm:
                continue
        if cutoff is not None:
            dt = _parse_iso_dt(updated_at)
            if dt is not None and dt < cutoff:
                continue
        entry = grouped.get(sid)
        if entry is None:
            if len(grouped) >= limit:
                continue
            entry = {
                "session_id": sid,
                "summary": summary or "(untitled)",
                "workspace": ws or "",
                "updated_at": updated_at or "",
                "model": model or "",
                "score": round(-float(rank or 0.0), 3),
                "matches": [],
            }
            grouped[sid] = entry
        if len(entry["matches"]) < 3:
            entry["matches"].append({
                "role": role,
                "snippet": _make_snippet(raw_text, terms),
            })

    return list(grouped.values())


def get_session_excerpt(
    session_id: str,
    *,
    base_dir: Path | str | None = None,
    max_chars: int = 4000,
) -> dict[str, Any] | None:
    """Return a compact, secret-redacted digest of one past session by ID."""
    root = Path(base_dir) if base_dir is not None else SESSION_DIR
    sid = str(session_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    path = root / f"{sid}.json"
    if not path.is_file():
        return None
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(snapshot, dict):
        return None

    chunks = _iter_session_chunks(snapshot, path)
    lines: list[str] = []
    used = 0
    for role, text in chunks:
        if role == "summary":
            continue
        piece = f"[{role}] {text}"
        if used + len(piece) + 2 > max_chars:
            rem = max_chars - used - 20
            if rem > 40:
                lines.append(piece[:rem] + "…")
            lines.append("... (truncated)")
            break
        lines.append(piece)
        used += len(piece) + 2

    return {
        "session_id": sid,
        "summary": _redact_secrets(str(snapshot.get("summary") or "").strip())[:160],
        "workspace": str(snapshot.get("workspace") or "").strip(),
        "updated_at": str(snapshot.get("updated_at") or snapshot.get("created_at") or "").strip(),
        "model": str(snapshot.get("model") or "").strip(),
        "excerpt": "\n\n".join(lines),
    }
