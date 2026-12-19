"""Small rebuildable byte index for display-only JSONL history."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def describe(message: dict[str, Any]) -> tuple[str, str]:
    """Classify a raw message for grouping without retaining tools, images or long text."""
    role = message.get("role") or ""
    value = message.get("content")
    if isinstance(value, str):
        if role == "user":
            if value.lstrip().startswith("<conversation_summary>"):
                return "compaction", ""
            if value.startswith("<auto_continue>"):
                return "auto_continue", ""
        return role or "other", value[:96]
    blocks = [b for b in value or [] if isinstance(b, dict)]
    text = "".join(str(b["text"])[:96] for b in blocks if b.get("type") == "text" and b.get("text"))[:96]
    if role == "user":
        has_result = any(b.get("type") == "tool_result" for b in blocks)
        has_image = any(b.get("type") == "image" for b in blocks)
        if text or has_image:
            return ("user_result" if has_result else "user"), (text or "[image]")
        return ("skip" if has_result else "reset"), ""
    if role == "assistant":
        if any(b.get("type") == "tool_use" for b in blocks):
            return "assistant", ""
        if text or any(b.get("type") in ("thinking", "reasoning")
                       and str(b.get("thinking") or b.get("reasoning") or b.get("text") or "").strip()
                       for b in blocks):
            return "assistant", text
        return "skip", ""
    return "reset", ""


@dataclass
class ArchiveIndex:
    path: Path
    size: int
    mtime: int
    entries: list  # [byte offset, timestamp, role, preview] per valid line

    @classmethod
    def open(cls, path: Path, previous: ArchiveIndex | None = None) -> ArchiveIndex:
        from .session import _write_atomic
        st = path.stat()
        size, mtime = st.st_size, st.st_mtime_ns
        cache = path.with_suffix(".idx")
        if previous is None:
            try:
                data = json.loads(cache.read_bytes())
                if (data["version"] == 2 and data["size"] == size and data["mtime"] == mtime
                        and all(isinstance(pos, int) and 0 <= pos < size and isinstance(ts, (int, float))
                                and isinstance(role, str) and isinstance(text, str)
                                for pos, ts, role, text in data["entries"])):
                    return cls(path, size, mtime, data["entries"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        entries = list(previous.entries) if previous else []
        with path.open("rb") as source:
            if previous:
                source.seek(previous.size)
            while source.tell() < size:
                pos = source.tell()
                line = source.readline()
                if not line:
                    raise OSError("archive changed while indexing")
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and isinstance(row.get("msg"), dict):
                        entries.append([pos, float(row.get("ts") or 0), *describe(row["msg"])])
                except (ValueError, TypeError):
                    continue
        try:
            _write_atomic(cache, dict(version=2, size=size, mtime=mtime, entries=entries))
        except OSError:
            pass  # a read-only archive can still be paged
        return cls(path, size, mtime, entries)

    def read(self, start: int, end: int) -> tuple[list, list, list]:
        messages, times, costs = [], [], []
        if start < end:
            with self.path.open("rb") as source:
                for pos, ts, _, _ in self.entries[start:end]:
                    if source.tell() != pos:
                        source.seek(pos)
                    row = json.loads(source.readline())
                    messages.append(row["msg"])
                    times.append(ts)
                    costs.append(float(row.get("cost") or 0))
        return messages, times, costs
