"""Incremental usage log. The atomic session JSON commits a byte boundary."""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import fields
from pathlib import Path
from typing import Any

INLINE_LIMIT = 32


def _path(snapshot: Path, ref: dict[str, Any]) -> Path:
    token = ref["token"]
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{16}", token):
        raise ValueError("invalid usage generation")
    return snapshot.with_suffix(f".usage.{token}.jsonl")


def dump_usage(snapshot: Path, telemetry: Any) -> dict[str, Any]:
    """Write only appended rows. An interrupted append remains invisible to readers."""
    turns, aux = telemetry.turns, telemetry.aux
    if len(turns) + len(aux) <= INLINE_LIMIT:
        return telemetry.to_dict()

    ref = telemetry._usage_journal
    if ref is not None:
        path = _path(snapshot, ref)
        # Never append to a truncated file or to another writer's uncommitted tail.
        if (not path.is_file() or path.stat().st_size != ref["bytes"]
                or ref["turns"] > len(turns) or ref["aux"] > len(aux)):
            ref = None
    if ref is None:
        ref = {"token": secrets.token_hex(8), "bytes": 0, "turns": 0, "aux": 0}
        path = _path(snapshot, ref)
        path.parent.mkdir(parents=True, exist_ok=True)
    if len(turns) != ref["turns"] or len(aux) != ref["aux"]:
        with path.open("ab" if ref["bytes"] else "xb") as stream:
            for key, rows in (("turns", turns), ("aux", aux)):
                for row in rows[ref[key]:]:
                    # Preserve meaningful explicit zeroes (including TTFT) and
                    # fields with legacy inference rules, omit only exact defaults.
                    compact = {f.name: getattr(row, f.name) for f in fields(row)
                               if f.name in ("kind", "cost_source") or getattr(row, f.name) != f.default}
                    line = json.dumps([key, compact], ensure_ascii=False, separators=(",", ":"))
                    stream.write((line + "\n").encode())
            size = stream.tell()
        ref = dict(ref, bytes=size, turns=len(turns), aux=len(aux))
    telemetry._usage_journal = ref
    return {**telemetry.to_dict(include_rows=False), "journal": ref}


def hydrate_usage(snapshot: Path, data: dict[str, Any]) -> None:
    ref = data.get("journal")
    if not isinstance(ref, dict) or "turns" in data:
        return
    rows: dict[str, list] = {"turns": [], "aux": []}
    try:
        with _path(snapshot, ref).open("rb") as stream:
            end = int(ref["bytes"])
            while stream.tell() < end:
                line = stream.readline()
                if not line or stream.tell() > end:
                    raise ValueError("incomplete usage log")
                kind, row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("invalid usage row")
                rows[kind].append(row)
            if any(len(rows[key]) != ref[key] for key in rows):
                raise ValueError("usage counts do not match snapshot")
    except (OSError, ValueError, TypeError, KeyError):
        # Fall back to the committed aggregates, never partially bill a session.
        data.pop("journal", None)
        data["usage_incomplete"] = True
        return
    data.update(rows)
