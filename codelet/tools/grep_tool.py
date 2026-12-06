from __future__ import annotations

from .. import workspace as _ws

import fnmatch
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult

MAX_MATCHES = 100
MAX_LINE_CHARS = 300
MAX_CONTEXT_LINES = 10
_UNSET_RG = object()
_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build",
})


def _clip_line(line: str) -> str:
    return line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + "…"


class GrepTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "grep"

    @property
    def description(self) -> str:
        return (
            "Search file contents using regex or literal text (read-only). "
            "Always prefer this tool over running rg/grep/Select-String in bash. "
            "Uses ripgrep (rg) if available, else Python re."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex pattern (or literal string when fixed_strings=true)."},
                "path": {"type": "string", "description": "File or directory to search (default: '.')."},
                "include": {"type": "string", "description": "Glob to filter files (e.g. '*.py')."},
                "ignore_case": {"type": "boolean", "description": "Case-insensitive search (default: false)."},
                "fixed_strings": {"type": "boolean", "description": "Treat pattern as a literal string rather than regex (default: false)."},
                "context_lines": {"type": "integer", "description": "Lines of context to show before and after each match (0-10, default: 0)."},
                "files_only": {"type": "boolean", "description": "Return only matching file paths without line content (default: false)."},
            },
            "required": ["pattern"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        pattern = str(params["pattern"])
        search_path = _ws.resolve(params.get("path", ".")).resolve()
        include = params.get("include")
        ignore_case = bool(params.get("ignore_case", False))
        fixed_strings = bool(params.get("fixed_strings", False))
        files_only = bool(params.get("files_only", False))
        try:
            context_lines = max(0, min(MAX_CONTEXT_LINES, int(params.get("context_lines") or 0)))
        except (TypeError, ValueError):
            context_lines = 0

        rg_bin = getattr(self, "_rg_bin", _UNSET_RG)
        if rg_bin is _UNSET_RG:
            rg_bin = shutil.which("rg")
            self._rg_bin = rg_bin
        if rg_bin:
            return self._rg_search(
                pattern,
                search_path,
                include,
                ignore_case=ignore_case,
                fixed_strings=fixed_strings,
                context_lines=context_lines,
                files_only=files_only,
            )
        return self._python_search(
            pattern,
            search_path,
            include,
            ignore_case=ignore_case,
            fixed_strings=fixed_strings,
            context_lines=context_lines,
            files_only=files_only,
        )

    def _rg_search(
        self,
        pattern: str,
        path: Path,
        include: str | None,
        *,
        ignore_case: bool = False,
        fixed_strings: bool = False,
        context_lines: int = 0,
        files_only: bool = False,
    ) -> ToolResult:
        cmd = ["rg", "--no-heading"]
        if files_only:
            cmd.append("--files-with-matches")
        else:
            cmd.extend(["--line-number", "--max-count", str(MAX_MATCHES)])
            if context_lines > 0:
                cmd.extend(["-C", str(context_lines)])
        if ignore_case:
            cmd.append("-i")
        if fixed_strings:
            cmd.append("-F")
        if include:
            cmd.extend(["--glob", include])
        cmd.extend(["--", pattern, str(path)])
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30
            )
            if result.returncode == 2:
                err = (result.stderr or "").strip() or "ripgrep error"
                return ToolResult(output=err, is_error=True)
            output = result.stdout.strip()
            if not output:
                return ToolResult(output="No matches found.")
            lines = [_clip_line(ln) for ln in output.split("\n")]
            cap = MAX_MATCHES * (1 + 2 * context_lines) if (not files_only and context_lines > 0) else MAX_MATCHES
            if len(lines) > cap:
                lines = lines[:cap]
                lines.append(f"... (truncated at {cap} lines)")
            return ToolResult(output="\n".join(lines))
        except Exception as exc:
            return ToolResult(output=f"Error running rg: {exc}", is_error=True)

    @staticmethod
    def _iter_files(path: Path, include: str | None) -> list[Path]:
        if path.is_file():
            return [path]
        if not path.is_dir():
            return []
        found: list[Path] = []
        for root, dirs, filenames in os.walk(path):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                if include and not fnmatch.fnmatch(fname, include):
                    continue
                found.append(Path(root) / fname)
        return found

    def _python_search(
        self,
        pattern: str,
        path: Path,
        include: str | None,
        *,
        ignore_case: bool = False,
        fixed_strings: bool = False,
        context_lines: int = 0,
        files_only: bool = False,
    ) -> ToolResult:
        flags = re.IGNORECASE if ignore_case else 0
        raw_pat = re.escape(pattern) if fixed_strings else pattern
        try:
            regex = re.compile(raw_pat, flags)
        except re.error as exc:
            return ToolResult(output=f"Invalid regex: {exc}", is_error=True)

        matches: list[str] = []
        match_count = 0
        files = self._iter_files(path, include)

        for fp in files:
            try:
                if fp.stat().st_size > 2_000_000:
                    continue
                with fp.open("rb") as fh:
                    sample = fh.read(4096)
                    if b"\x00" in sample:
                        continue
                all_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue

            hit_indices = [i for i, line in enumerate(all_lines) if regex.search(line)]
            if not hit_indices:
                continue

            if files_only:
                matches.append(str(fp))
                match_count += 1
                if match_count >= MAX_MATCHES:
                    matches.append(f"... (truncated at {MAX_MATCHES} files)")
                    return ToolResult(output="\n".join(matches))
                continue

            if context_lines <= 0:
                for idx in hit_indices:
                    matches.append(_clip_line(f"{fp}:{idx + 1}:{all_lines[idx].rstrip()}"))
                    match_count += 1
                    if match_count >= MAX_MATCHES:
                        matches.append(f"... (truncated at {MAX_MATCHES} matches)")
                        return ToolResult(output="\n".join(matches))
            else:
                emitted: set[int] = set()
                n_total = len(all_lines)
                for idx in hit_indices:
                    lo = max(0, idx - context_lines)
                    hi = min(n_total - 1, idx + context_lines)
                    for j in range(lo, hi + 1):
                        if j in emitted:
                            continue
                        emitted.add(j)
                        sep = ":" if j == idx else "-"
                        matches.append(_clip_line(f"{fp}:{j + 1}{sep}{all_lines[j].rstrip()}"))
                    match_count += 1
                    if match_count >= MAX_MATCHES:
                        matches.append(f"... (truncated at {MAX_MATCHES} matches)")
                        return ToolResult(output="\n".join(matches))

        if not matches:
            return ToolResult(output="No matches found.")
        return ToolResult(output="\n".join(matches))
