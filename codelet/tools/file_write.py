from __future__ import annotations

from .. import workspace as _ws

import difflib
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult, count_line_changes


class FileWriteTool(Tool):
    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Write content to a file. Creates parent directories if missing. "
            "Overwrites if the file exists."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative path to the file."},
                "content": {"type": "string", "description": "The content to write."},
            },
            "required": ["path", "content"],
        }

    def preview_diff(self, params: dict[str, Any]) -> str | None:
        path = _ws.resolve(params.get("path", ""))
        proposed = params.get("content", "") or ""
        try:
            existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        except OSError:
            existing = ""
        label_old = str(path) if path.is_file() else f"{path} (new file)"
        diff = "".join(difflib.unified_diff(
            existing.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=label_old,
            tofile=str(path),
            n=3,
        ))
        return diff or f"(no diff -- writing identical content to {path})"

    def execute(self, params: dict[str, Any]) -> ToolResult:
        filepath = _ws.resolve(params["path"])
        content = params.get("content", "")
        try:
            old = None
            size = filepath.stat().st_size
            if size <= 512_000 and filepath.is_file():
                old = filepath.read_text(encoding="utf-8")
        except FileNotFoundError:
            old = ""
        except (OSError, UnicodeError):
            old = None
        try:
            import os
            import tempfile
            from ..persistence.session import replace_with_retry

            filepath.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{filepath.name}.", suffix=".tmp", dir=str(filepath.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(content)
                replace_with_retry(tmp, filepath)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return ToolResult(output=f"Wrote {len(content)} chars to {filepath}",
                              line_changes=count_line_changes(old, content) if old is not None else None)
        except Exception as exc:
            return ToolResult(output=f"Error writing file: {exc}", is_error=True)
