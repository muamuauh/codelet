from __future__ import annotations

from .. import workspace as _ws

import difflib
from pathlib import Path
from typing import Any

from .base import Tool, ToolResult, count_line_changes


def _normalize_edits(params: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Collect the requested replacements: a batched `edits` list and/or the
    single `old_string`/`new_string` pair (applied last). Returns (edits, error)."""
    edits: list[dict[str, Any]] = []
    raw = params.get("edits")
    if raw is not None:
        if not isinstance(raw, list):
            return [], "Error: edits must be a list of {old_string, new_string, replace_all?}"
        for i, e in enumerate(raw, 1):
            if not isinstance(e, dict):
                return [], f"Error: edit #{i} must be an object"
            edits.append({
                "old_string": str(e.get("old_string") or ""),
                "new_string": str(e.get("new_string") if e.get("new_string") is not None else ""),
                "replace_all": bool(e.get("replace_all", False)),
            })
    if params.get("old_string") not in (None, ""):
        edits.append({
            "old_string": str(params["old_string"]),
            "new_string": str(params.get("new_string") if params.get("new_string") is not None else ""),
            "replace_all": bool(params.get("replace_all", False)),
        })
    if not edits:
        return [], "Error: provide old_string/new_string or a non-empty edits list"
    return edits, None


def _closest_match_hint(content: str, old: str, *, min_ratio: float = 0.60) -> str:
    """Return a concise closest-snippet hint when `old_string` fails to match
    verbatim (e.g. indentation or 1-line drift), saving a blind re-read."""
    old_lines = old.splitlines()
    file_lines = content.splitlines()
    if not old_lines or not file_lines or len(file_lines) > 4000:
        return ""
    win = len(old_lines)
    if win > len(file_lines):
        win = len(file_lines)
    old_norm = "\n".join(ln.strip() for ln in old_lines)
    if not old_norm:
        return ""

    best_ratio = 0.0
    best_start = 0
    first_norm = old_lines[0].strip()
    step_limit = len(file_lines) - win + 1
    # Fast pre-filter for larger files: prioritize windows whose lines share text
    # with the first/last target line so large files stay O(N) and instantaneous.
    for i in range(step_limit):
        if step_limit > 300 and first_norm and first_norm[:12] not in file_lines[i]:
            continue
        cand_norm = "\n".join(ln.strip() for ln in file_lines[i : i + win])
        ratio = difflib.SequenceMatcher(None, old_norm, cand_norm).quick_ratio()
        if ratio < best_ratio or ratio < min_ratio:
            continue
        exact_ratio = difflib.SequenceMatcher(None, old_norm, cand_norm).ratio()
        if exact_ratio > best_ratio:
            best_ratio = exact_ratio
            best_start = i

    if best_ratio < min_ratio:
        return ""
    end_idx = min(len(file_lines), best_start + min(win, 8))
    snippet = "\n".join(f"  {n}: {file_lines[n - 1]}" for n in range(best_start + 1, end_idx + 1))
    more = "\n  ..." if win > 8 else ""
    return (
        f"\nClosest match (lines {best_start + 1}-{best_start + win}, "
        f"similarity {int(best_ratio * 100)}%):\n{snippet}{more}"
    )


def _apply_edits(content: str, edits: list[dict[str, Any]]) -> tuple[str, int, str | None]:
    """Apply edits in order to an in-memory copy. All-or-nothing: on the first
    failure returns (original, 0, error). Each edit sees the previous edits' result."""
    out = content
    replaced = 0
    multi = len(edits) > 1
    for i, e in enumerate(edits, 1):
        old, new = e["old_string"], e["new_string"]
        where = f"edit #{i}: " if multi else ""
        if not old:
            return content, 0, f"Error: {where}old_string must not be empty"
        count = out.count(old)
        if count == 0:
            hint = " (an earlier edit in this batch may have changed that text)" if multi and i > 1 else ""
            closest = _closest_match_hint(out, old)
            return content, 0, f"Error: {where}old_string not found in file{hint}{closest}"
        if count > 1 and not e["replace_all"]:
            return content, 0, (f"Error: {where}old_string found {count} times -- must be unique. "
                                "Add more context, or set replace_all=true to change every occurrence.")
        out = out.replace(old, new) if e["replace_all"] else out.replace(old, new, 1)
        replaced += count if e["replace_all"] else 1
    return out, replaced, None


class FileEditTool(Tool):
    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "Edit a file by replacing exact strings. Single change: old_string + new_string "
            "(old_string must be unique unless replace_all=true). Several changes to the SAME "
            "file: pass them together in `edits` (applied in order, all-or-nothing) instead of "
            "calling edit_file repeatedly -- each extra call costs a full model round-trip. "
            "Provide enough context in each old_string to uniquely identify the target."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to edit."},
                "old_string": {"type": "string", "description": "Exact text to find (must be unique in the file unless replace_all)."},
                "new_string": {"type": "string", "description": "Text to replace it with."},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence of old_string (e.g. a rename). Default false."},
                "edits": {
                    "type": "array",
                    "description": "Multiple replacements in this file, applied in order; if any one fails, nothing is written.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old_string", "new_string"],
                    },
                },
            },
            "required": ["path"],
        }

    def preview_diff(self, params: dict[str, Any]) -> str | None:
        path = _ws.resolve(params.get("path", ""))
        if not path.is_file():
            return f"(cannot preview: {path} not found)"
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError as exc:
            return f"(cannot preview: {exc})"
        edits, err = _normalize_edits(params)
        if err:
            return f"(cannot preview: {err})"
        proposed, _, err = _apply_edits(existing, edits)
        if err:
            # Mirror execute()'s checks; an unhelpful diff would confuse the user.
            reason = "old_string not uniquely matched" if "must be unique" in err else err.removeprefix("Error: ")
            return f"(cannot preview: {reason} in {path})"
        diff = "".join(difflib.unified_diff(
            existing.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=str(path),
            tofile=str(path),
            n=3,
        ))
        return diff or f"(no diff -- the edits do not change {path})"

    def execute(self, params: dict[str, Any]) -> ToolResult:
        filepath = _ws.resolve(params["path"])
        if not filepath.exists():
            return ToolResult(output=f"Error: file not found: {filepath}", is_error=True)
        edits, err = _normalize_edits(params)
        if err:
            return ToolResult(output=err, is_error=True)

        try:
            content = filepath.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return ToolResult(output=f"Error reading file: {exc}", is_error=True)

        new_content, replaced, err = _apply_edits(content, edits)
        if err:
            return ToolResult(output=err + (" No changes were written." if len(edits) > 1 else ""), is_error=True)

        try:
            import os
            import tempfile
            from ..persistence.session import replace_with_retry

            fd, tmp = tempfile.mkstemp(prefix=f".{filepath.name}.", suffix=".tmp", dir=str(filepath.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(new_content)
                replace_with_retry(tmp, filepath)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as exc:
            return ToolResult(output=f"Error writing file: {exc}", is_error=True)

        changes = count_line_changes(content, new_content)
        if len(edits) == 1 and replaced == 1:
            return ToolResult(output=f"Replaced 1 occurrence in {filepath}", line_changes=changes)
        return ToolResult(output=f"Applied {len(edits)} edit(s) ({replaced} replacement(s)) to {filepath}", line_changes=changes)
