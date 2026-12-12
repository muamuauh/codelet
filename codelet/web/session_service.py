"""Session history and branching, independent of HTTP and WebSocket transports."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..persistence import session
from ..persistence.session import load_notes, load_session
from .history import HistoryView

if TYPE_CHECKING:
    from .managed import ManagedSessionManager
    from .server import Connection


class SessionService:
    def __init__(self, managed: ManagedSessionManager, connections: set[Connection]):
        self.managed = managed
        self.connections = connections

    def resolve(self, session_id: str) -> tuple[HistoryView, bool]:
        """Keep only the compact index and materialize the requested page."""
        ms = self.managed.get(session_id)
        if ms is not None:
            notes = load_notes(ms.id, ms.store.base_dir, legacy_inline=ms.notes)
            return HistoryView(ms.agent.context, notes=notes), True
        for conn in list(self.connections):
            if conn.store is not None and conn.store.id == session_id and conn.agent is not None:
                return HistoryView(conn.agent.context), False
            bg = conn._bg_sessions.get(session_id)
            if bg is not None:
                return HistoryView(bg.agent.context), False
        snap = load_session(session_id, lazy_archive=True, include_usage=False)
        ctx = SimpleNamespace(**{**snap, "messages": snap.get("messages") or []})
        return HistoryView(ctx, notes=snap.get("plugin_notes")), bool(snap.get("owner"))

    @staticmethod
    def search(session_id: str, all_ui: HistoryView, query: str, limit: int) -> dict[str, Any]:
        qlow = query.lower()
        lim = max(1, min(100, int(limit or 30)))
        matches: list[dict[str, Any]] = []
        for idx, item in enumerate(all_ui):
            role = str(item.get("role") or "")
            hay = str(item.get("text") or "")
            if not hay:
                parts: list[str] = []
                for step in (item.get("steps") or []):
                    if not isinstance(step, dict):
                        continue
                    if step.get("type") == "tool":
                        parts.append(
                            f"{step.get('name', '')} {step.get('summary', '')} "
                            f"{json.dumps(step.get('input', ''), ensure_ascii=False) if isinstance(step.get('input'), (dict, list)) else ''} "
                            f"{step.get('output', '')}"
                        )
                    elif step.get("text"):
                        parts.append(str(step.get("text")))
                if not parts and item.get("tools"):
                    for t in (item.get("tools") or []):
                        if isinstance(t, dict):
                            parts.append(f"{t.get('name', '')} {t.get('summary', '')} {t.get('output', '')}")
                        elif isinstance(t, str):
                            parts.append(t)
                hay = " ".join(parts)
            pos = hay.lower().find(qlow)
            if pos < 0:
                continue
            start = max(0, pos - 48)
            end = min(len(hay), pos + len(query) + 96)
            snippet = ("…" if start > 0 else "") + hay[start:end].replace("\n", " ") + ("…" if end < len(hay) else "")
            ts = float(item.get("ts") or 0.0)
            date_key = datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts > 0 else ""
            matches.append({
                "index": idx,
                "role": role,
                "ts": ts,
                "date_key": date_key,
                "snippet": snippet,
            })
            if len(matches) >= lim:
                break
        return {
            "session_id": session_id,
            "query": query,
            "total": len(matches),
            "matches": matches,
        }

    @staticmethod
    def fork(session_id: str, up_to: Any = None) -> dict[str, Any]:
        """Branch the persisted snapshot without retaining its owner or usage journal."""
        snap = load_session(session_id)
        new_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        fork_snap = dict(snap)
        fork_snap["id"] = new_id
        fork_snap.pop("owner", None)
        if isinstance(fork_snap.get("telemetry"), dict):
            fork_snap["telemetry"].pop("journal", None)
        base_title = str(snap.get("title") or snap.get("summary") or session_id)[:40]
        fork_snap["title"] = f"{base_title} (fork)"
        if up_to is not None:
            try:
                n = max(1, int(up_to))
                if isinstance(fork_snap.get("messages"), list):
                    fork_snap["messages"] = fork_snap["messages"][:n]
                if isinstance(fork_snap.get("message_timestamps"), list):
                    fork_snap["message_timestamps"] = fork_snap["message_timestamps"][:n]
                if isinstance(fork_snap.get("message_costs"), list):
                    fork_snap["message_costs"] = fork_snap["message_costs"][:n]
            except (TypeError, ValueError):
                pass
        fork_snap["branch"] = {"parent": session_id, "at": len(fork_snap.get("messages") or [])}
        fork_snap.pop("reports", None)
        fork_snap["summary"] = fork_snap["title"]
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        fork_snap["created_at"] = now_iso
        fork_snap["updated_at"] = now_iso
        out_path = session.SESSION_DIR / f"{new_id}.json"
        session._write_atomic(out_path, fork_snap)
        return {"ok": True, "session_id": new_id, "title": fork_snap["title"]}
