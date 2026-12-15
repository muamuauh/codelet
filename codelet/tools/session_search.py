"""Read-only `session_search` tool -- cross-session episodic memory via SQLite FTS5."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..persistence.session_search import get_session_excerpt, search_sessions
from .base import Tool, ToolResult

_MAX_OUTPUT_CHARS = 6000


class SessionSearchTool(Tool):
    read_only = True

    def __init__(self, sessions_dir: Path | str | None = None) -> None:
        self._sessions_dir = Path(sessions_dir).expanduser() if sessions_dir else None

    @property
    def name(self) -> str:
        return "session_search"

    @property
    def description(self) -> str:
        return (
            "Search past codelet conversation sessions (SQLite FTS5 episodic memory) "
            "to recall prior debugging trails, decisions, commands, or discussions across sessions. "
            "Pass `query` to find matching sessions, or `session_id` to read a compact digest of one session. "
            "Read-only and automatically redacts secrets."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keywords or phrase to search in past sessions (supports English and Chinese).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional exact session ID to inspect a compact excerpt of that session.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional workspace path or folder name filter (e.g. 'quant-agent').",
                },
                "days": {
                    "type": "integer",
                    "description": "Optional lookback window in days (e.g. 7 or 30).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max sessions to return (default 6, max 15).",
                },
            },
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        sid = str(params.get("session_id") or "").strip()
        if sid:
            excerpt = get_session_excerpt(sid, base_dir=self._sessions_dir, max_chars=4200)
            if excerpt is None:
                return ToolResult(output=f"Session '{sid}' not found.", is_error=True)
            header = [
                f"Session: {excerpt['session_id']}",
                f"Title: {excerpt['summary'] or '(untitled)'}",
            ]
            if excerpt.get("workspace"):
                header.append(f"Workspace: {excerpt['workspace']}")
            if excerpt.get("updated_at"):
                header.append(f"Updated: {excerpt['updated_at'][:19]}")
            if excerpt.get("model"):
                header.append(f"Model: {excerpt['model']}")
            body = excerpt.get("excerpt") or "(empty session)"
            return ToolResult(output="\n".join(header) + "\n\n" + body)

        query = str(params.get("query") or "").strip()
        if not query:
            return ToolResult(
                output="Error: provide `query` to search past sessions, or `session_id` to inspect one.",
                is_error=True,
            )

        workspace = str(params.get("workspace") or "").strip() or None
        raw_days = params.get("days")
        days: int | None = None
        if raw_days is not None and str(raw_days).strip() != "":
            try:
                days = int(raw_days)
            except (TypeError, ValueError):
                return ToolResult(output="Error: `days` must be an integer.", is_error=True)
        raw_limit = params.get("limit")
        limit = 6
        if raw_limit is not None and str(raw_limit).strip() != "":
            try:
                limit = max(1, min(15, int(raw_limit)))
            except (TypeError, ValueError):
                return ToolResult(output="Error: `limit` must be an integer.", is_error=True)

        hits = search_sessions(
            query,
            base_dir=self._sessions_dir,
            workspace=workspace,
            days=days,
            limit=limit,
        )
        if not hits:
            return ToolResult(output=f"No past sessions matched query: {query!r}")

        lines: list[str] = [f"Found {len(hits)} matching session(s) for {query!r}:"]
        for i, hit in enumerate(hits, 1):
            ws_tag = f" · ws={Path(hit['workspace']).name}" if hit.get("workspace") else ""
            when = f" · {hit['updated_at'][:16]}" if hit.get("updated_at") else ""
            lines.append(f"\n{i}. `{hit['session_id']}` — {hit['summary']}{ws_tag}{when}")
            for m in hit.get("matches") or []:
                lines.append(f"   - [{m['role']}] {m['snippet']}")
        lines.append("\nTip: call `session_search(session_id=\"...\")` to read a fuller excerpt of any session above.")
        out = "\n".join(lines)
        if len(out) > _MAX_OUTPUT_CHARS:
            out = out[: _MAX_OUTPUT_CHARS - 20] + "\n... (truncated)"
        return ToolResult(output=out)
