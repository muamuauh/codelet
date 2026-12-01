from __future__ import annotations

from .. import workspace as _ws

from pathlib import Path
from typing import Any

from .base import Tool, ToolResult

MAX_FILE_SIZE = 2 * 1024 * 1024  # 2 MB
DEFAULT_READ_LINES = 350
MAX_LINE_CHARS = 2_000


def _read_text_utf8_first(filepath: Path) -> str:
    """Decode text as UTF-8 (stripping BOM if present) first so Chinese files on
    Windows never turn into GBK mojibake; fall back to local encoding only if
    the file contains invalid UTF-8 byte sequences."""
    raw = filepath.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class FileReadTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            f"Read a file's contents (UTF-8 safe). Returns numbered lines; defaults to "
            f"at most {DEFAULT_READ_LINES} lines per call unless `limit` is specified."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "offset": {"type": "integer", "description": "1-based start line (optional)."},
                "limit": {"type": "integer", "description": f"Number of lines to read (optional; defaults to {DEFAULT_READ_LINES})."},
            },
            "required": ["path"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        filepath = _ws.resolve(params["path"])
        if not filepath.exists():
            return ToolResult(output=f"Error: file not found: {filepath}", is_error=True)
        if not filepath.is_file():
            return ToolResult(output=f"Error: not a file: {filepath}", is_error=True)
        if filepath.stat().st_size > MAX_FILE_SIZE:
            return ToolResult(output=f"Error: file too large (>{MAX_FILE_SIZE} bytes)", is_error=True)
        try:
            lines = _read_text_utf8_first(filepath).splitlines(keepends=True)
        except Exception as exc:
            return ToolResult(output=f"Error reading file: {exc}", is_error=True)

        total_lines = len(lines)
        offset = max(1, int(params.get("offset", 1) or 1))
        raw_limit = params.get("limit")
        explicit_limit = raw_limit is not None and int(raw_limit) > 0
        eff_limit = int(raw_limit) if explicit_limit else DEFAULT_READ_LINES

        selected = lines[offset - 1 : offset - 1 + eff_limit]
        numbered: list[str] = []
        for i, line in enumerate(selected, start=offset):
            text = line.rstrip()
            if len(text) > MAX_LINE_CHARS:
                text = text[:MAX_LINE_CHARS] + f"... (+{len(text) - MAX_LINE_CHARS} chars)"
            numbered.append(f"{i:>6}|{text}")

        end_line = offset + len(selected) - 1
        if not explicit_limit and end_line < total_lines:
            numbered.append(
                f"... (showing lines {offset}-{end_line} of {total_lines}; "
                f"pass offset={end_line + 1}, limit={DEFAULT_READ_LINES} to read more)"
            )
        return ToolResult(output="\n".join(numbered) or "(empty file)")
