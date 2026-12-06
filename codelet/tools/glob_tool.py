from __future__ import annotations

from .. import workspace as _ws

import fnmatch
import heapq
import os
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult

MAX_RESULTS = 150
_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", ".tox",
})


def _glob_matches_pruned(directory: Path, pattern: str) -> list[tuple[float, Path]]:
    """Walk `directory` while pruning heavy dirs (node_modules/.git/etc.) and matching `pattern`."""
    norm_pat = pattern.replace("\\", "/")
    # If pattern explicitly targets a skipped dir (e.g. ".git/**"), don't prune that dir.
    explicit_parts = {p for p in norm_pat.split("/") if p and "*" not in p and "?" not in p}
    skip = _SKIP_DIRS - explicit_parts
    # Support patterns with or without leading `**/`.
    stripped_pat = norm_pat[3:] if norm_pat.startswith("**/") else None
    is_basename_only = stripped_pat is not None and "/" not in stripped_pat

    results: list[tuple[float, Path]] = []
    base_str = str(directory)
    base_len = len(base_str) + (0 if base_str.endswith(os.sep) else 1)
    for root, dirs, files in os.walk(base_str):
        dirs[:] = [d for d in dirs if d not in skip]
        rel_dir = root[base_len:].replace("\\", "/") if len(root) > base_len else ""
        for fname in files:
            if is_basename_only:
                matched = fnmatch.fnmatch(fname, stripped_pat)
            else:
                rel = f"{rel_dir}/{fname}" if rel_dir else fname
                matched = fnmatch.fnmatch(rel, norm_pat) or (
                    stripped_pat is not None and fnmatch.fnmatch(rel, stripped_pat)
                )
            if not matched:
                continue
            full = os.path.join(root, fname)
            try:
                mtime = os.stat(full).st_mtime
            except OSError:
                mtime = 0.0
            results.append((mtime, Path(full)))
    return results


class GlobTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "glob"

    @property
    def description(self) -> str:
        return "Find files matching a glob pattern. Returns paths sorted by modification time."

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern (e.g. '**/*.py'). Patterns without '**/' are auto-prefixed.",
                },
                "directory": {
                    "type": "string",
                    "description": "Directory to search in (default: current directory).",
                },
            },
            "required": ["pattern"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        pattern = params["pattern"]
        directory = _ws.resolve(params.get("directory", ".")).resolve()

        if not directory.is_dir():
            return ToolResult(output=f"Error: directory not found: {directory}", is_error=True)

        if not pattern.startswith("**/") and "/" not in pattern and "\\" not in pattern:
            pattern = f"**/{pattern}"

        try:
            scored = _glob_matches_pruned(directory, pattern)
            total = len(scored)
            top = heapq.nlargest(MAX_RESULTS, scored, key=lambda x: x[0])
            matches = [p for _, p in top]
        except Exception as exc:
            return ToolResult(output=f"Error: {exc}", is_error=True)

        if not matches:
            return ToolResult(output="No files matched.")

        lines = [str(p) for p in matches]
        if total > MAX_RESULTS:
            lines.append(f"... and {total - MAX_RESULTS} more")
        return ToolResult(output="\n".join(lines))
