"""Map UI ranges to raw live/archive messages, keeping tool steps together."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Callable, Iterator

from ..persistence.history import INTERNAL_DIRECTIVE_RE as _INTERNAL_DIRECTIVE_RE
from ..persistence.history import describe, strip_internal_notes as _strip_internal_notes


def _stringify_tool_result_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(p for p in parts if p)
    return str(content)


_SUMMARY_TAG_RE = re.compile(r"</?conversation_summary>")
_PREVIEW_PREFIX_TAG_RE = re.compile(r"^(?:\[[^\]\n]{1,64}\](?!\()\s*)+")
_PREVIEW_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_PREVIEW_MD_WRAP_RE = re.compile(r"(\*\*|__|~~|`+)")
_PREVIEW_HEADING_RE = re.compile(r"^\s{0,3}(?:#{1,6}|>+)\s*")


def _merge_notes(entries: list[dict[str, Any]], notes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Interleave display-only plugin notes into a transcript by timestamp in O(N + M)."""
    if not notes:
        return entries
    rows = [
        {
            "role": "plugin_note",
            "text": str(n.get("text") or ""),
            "level": n.get("level") or "info",
            "source": n.get("source") or "",
            "tools": [],
            "steps": [],
            "ts": float(n.get("ts") or 0),
        }
        for n in notes
        if isinstance(n, dict)
    ]
    if not rows:
        return entries
    rows.sort(key=lambda r: r["ts"])
    if not entries:
        return rows
    # Precompute a non-decreasing suffix-min merge key so a single out-of-order
    # entry (e.g. a later compaction timestamp sitting before older archived
    # turns) can never trap earlier plugin notes ahead of the entire transcript.
    n_entries = len(entries)
    eff_ts = [0.0] * n_entries
    running_min = float("inf")
    for idx in range(n_entries - 1, -1, -1):
        ts = float(entries[idx].get("ts") or 0)
        if ts > 0:
            if ts < running_min:
                running_min = ts
            eff_ts[idx] = running_min
        else:
            eff_ts[idx] = 0.0
    merged: list[dict[str, Any]] = []
    i = 0
    for row in rows:
        rts = row["ts"]
        while i < n_entries and eff_ts[i] <= rts:
            merged.append(entries[i])
            i += 1
        merged.append(row)
    if i < n_entries:
        merged.extend(entries[i:])
    return merged


def _transcript_is_multi_day(messages: list[dict[str, Any]]) -> bool:
    """Return True if the transcript spans 2+ distinct local calendar days."""
    seen: set[tuple[int, int, int]] = set()
    for m in messages:
        ts = float(m.get("ts") or 0)
        if ts <= 0:
            continue
        dt = datetime.fromtimestamp(ts)
        seen.add((dt.year, dt.month, dt.day))
        if len(seen) >= 2:
            return True
    return False


def _transcript_has_past_day(
    messages: list[dict[str, Any]],
    *,
    today: tuple[int, int, int] | None = None,
) -> bool:
    """Return True if any timestamped message falls on a local calendar day before today."""
    if today is None:
        now = datetime.now()
        today = (now.year, now.month, now.day)
    for m in messages:
        ts = float(m.get("ts") or 0)
        if ts <= 0:
            continue
        dt = datetime.fromtimestamp(ts)
        if (dt.year, dt.month, dt.day) < today:
            return True
    return False


def _bucket_preview(text: str, limit: int = 72) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    # Clean each line's leading heading/quote markers, collapse whitespace, then
    # strip internal bracketed trigger prefixes (e.g. `[auto · plugin ...]`) and
    # raw Markdown emphasis/code punctuation so folded day rows read cleanly.
    line = " ".join(_PREVIEW_HEADING_RE.sub("", ln).strip() for ln in raw.splitlines() if ln.strip())
    line = _PREVIEW_MD_LINK_RE.sub(r"\1", line)
    stripped = _PREVIEW_PREFIX_TAG_RE.sub("", line).strip()
    if stripped:
        line = stripped
    line = _PREVIEW_MD_WRAP_RE.sub("", line)
    line = " ".join(line.split())
    if not line:
        return ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _group_transcript_buckets(
    messages: list[dict[str, Any]],
    granularity: str = "day",
) -> list[dict[str, Any]]:
    """Group a chronological UI transcript into contiguous day or ISO-week buckets.

    Each bucket holds only lightweight metadata (`start_idx`, `end_idx`, counts,
    preview) so the UI can render hundreds of days collapsed and lazy-load any
    bucket on demand via `GET /api/sessions/{id}/messages?start=S&end=E`.
    """
    from datetime import timedelta

    gran = "week" if str(granularity or "").lower() == "week" else "day"
    buckets: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    prev_role = ""
    prev_ts = 0.0

    for idx, m in enumerate(messages):
        role = str(m.get("role") or "")
        ts = float(m.get("ts") or 0)
        # Keep compaction/auto-continue markers inside the active bucket so a
        # compaction triggered on a later day never splits an earlier day into
        # out-of-order fragments (e.g. Dec-03 -> Dec-04 [1 compaction] -> Dec-03).
        if cur is not None and role in ("compaction", "auto_continue"):
            key = cur["key"]
            label = cur["label"]
        # Keep a cross-midnight assistant reply in the same bucket as its
        # immediately preceding user prompt (within a 1-hour turn window) so a
        # single Q&A turn is never split across two days.
        elif (
            cur is not None
            and role == "assistant"
            and prev_role == "user"
            and ts > 0
            and prev_ts > 0
            and 0 <= (ts - prev_ts) <= 3600
        ):
            key = cur["key"]
            label = cur["label"]
        elif ts > 0:
            dt = datetime.fromtimestamp(ts)
            if gran == "week":
                iso_y, iso_w, iso_wd = dt.isocalendar()
                mon = dt.date() - timedelta(days=iso_wd - 1)
                sun = mon + timedelta(days=6)
                key = f"{iso_y}-W{iso_w:02d}"
                label = f"{mon.strftime('%Y-%m-%d')} ~ {sun.strftime('%m-%d')} (W{iso_w:02d})"
            else:
                key = dt.strftime("%Y-%m-%d")
                label = key
        elif cur is not None:
            # Undated item between timestamped turns stays in the active bucket.
            key = cur["key"]
            label = cur["label"]
        else:
            key = "undated"
            label = "undated"
        prev_role = role
        if ts > 0:
            prev_ts = ts

        if cur is None or cur["key"] != key:
            cur = {
                "key": key,
                "label": label,
                "start_idx": idx,
                "end_idx": idx + 1,
                "count": 0,
                "msg_count": 0,
                "note_count": 0,
                "first_ts": ts,
                "last_ts": ts,
                "preview": "",
            }
            buckets.append(cur)

        cur["end_idx"] = idx + 1
        cur["count"] += 1
        role = m.get("role")
        if role == "plugin_note":
            cur["note_count"] += 1
        elif role in ("user", "assistant"):
            cur["msg_count"] += 1
        if ts > 0:
            if not cur["first_ts"]:
                cur["first_ts"] = ts
            cur["last_ts"] = ts
        if not cur["preview"]:
            if role in ("user", "plugin_note", "assistant"):
                prev = _bucket_preview(m.get("text") or "")
                if prev:
                    cur["preview"] = prev
    return buckets


def _summary_display_text(content: str) -> str:
    """Summary body for the UI marker (without tags / the pinned `<current_state>` block)."""
    body = re.split(r"<(?:current_state|latest_user_request|compaction_note)>", content, maxsplit=1)[0]
    return _SUMMARY_TAG_RE.sub("", body).strip()


RESUME_PAGE_SIZE = 25


def _paginate_messages(
    messages: list[dict[str, Any]] | HistoryView,
    *,
    before: int | None = None,
    limit: int = RESUME_PAGE_SIZE,
) -> dict[str, Any]:
    """Slice a UI transcript into a bounded tail window for fast resume & pagination."""
    total = len(messages)
    end = total if before is None else max(0, min(total, int(before)))
    size = max(1, min(200, int(limit)))
    start = max(0, end - size)
    return {
        "messages": messages[start:end],
        "total_messages": total,
        "loaded_start": start,
        "has_older": start > 0,
    }


def _transcript(
    messages: list[dict[str, Any]],
    *,
    message_timestamps: list[float] | None = None,
    message_costs: list[float] | None = None,
    message_durations: list[float] | None = None,
    tool_timestamps: dict[str, dict[str, float]] | None = None,
    initial_user_ts: float = 0.0,
) -> list[dict[str, Any]]:
    """Group stored context messages into UI turns with chronological `steps`
    (thinking, intermediate notes, tool calls + outputs) and final `text`."""
    mts = message_timestamps or []
    mcs = message_costs or []
    mds = message_durations or []
    tts = tool_timestamps or {}
    tool_results: dict[str, dict[str, Any]] = {}
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = str(block.get("tool_use_id") or "")
                if tid:
                    tool_results[tid] = {
                        "output": _stringify_tool_result_content(block.get("content")),
                        "is_error": bool(block.get("is_error")),
                    }

    out: list[dict[str, Any]] = []
    active_assistant: dict[str, Any] | None = None
    last_user_ts: float = float(initial_user_ts or 0.0)
    asst_bounds: dict[int, tuple[float, float]] = {}  # id(entry) -> (start_ts, last_ts)

    for idx, m in enumerate(messages):
        role = m.get("role")
        content = m.get("content")
        msg_ts = float(mts[idx]) if idx < len(mts) and mts[idx] else 0.0
        msg_cost = float(mcs[idx]) if idx < len(mcs) and mcs[idx] else 0.0
        msg_dur = float(mds[idx]) if idx < len(mds) and mds[idx] else 0.0

        if role == "user":
            if isinstance(content, str):
                if content.lstrip().startswith("<conversation_summary>"):
                    active_assistant = None
                    last_user_ts = 0.0
                    # Compaction summary: a context-management artifact, not something the
                    # user typed -- render it as a collapsible marker, not a "You" bubble.
                    out.append({"role": "compaction", "text": _summary_display_text(content),
                                "tools": [], "steps": [], "ts": msg_ts})
                    continue
                if content.startswith("<auto_continue>"):
                    active_assistant = None
                    last_user_ts = 0.0
                    m_n = re.search(r"Automatic continuation (\d+)/(\d+)", content)
                    out.append({"role": "auto_continue", "text": f"{m_n.group(1)}/{m_n.group(2)}" if m_n else "",
                                "tools": [], "steps": [], "ts": msg_ts})
                    continue
                cleaned = _strip_internal_notes(content)
                if not cleaned and content.strip():
                    # Pure internal directive (e.g. `<mode_change>` or `<max_tokens_recovery>`):
                    # keep the ongoing assistant turn unbroken and never show as a user bubble.
                    continue
                active_assistant = None
                last_user_ts = msg_ts
                out.append({"role": "user", "text": cleaned, "tools": [], "steps": [], "ts": msg_ts})
                continue
            text_parts: list[str] = []
            image_meta: list[dict[str, Any]] = []
            has_tool_result = False
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_result":
                    has_tool_result = True
                elif btype == "text" and block.get("text"):
                    text_parts.append(str(block.get("text")))
                elif btype == "image":
                    src = block.get("source") if isinstance(block.get("source"), dict) else {}
                    b64 = str(src.get("data") or "")
                    image_meta.append({
                        "media_type": str(src.get("media_type") or "image/png"),
                        "size_bytes": (len(b64) * 3) // 4 if b64 else 0,
                    })
            cleaned_text = _strip_internal_notes("".join(text_parts))
            if cleaned_text or image_meta:
                active_assistant = None
                last_user_ts = msg_ts
                entry: dict[str, Any] = {
                    "role": "user",
                    "text": cleaned_text,
                    "tools": [],
                    "steps": [],
                    "ts": msg_ts,
                }
                if image_meta:
                    entry["images"] = image_meta
                out.append(entry)
            elif not has_tool_result and not text_parts:
                active_assistant = None
                last_user_ts = 0.0
            continue

        if role == "assistant":
            if isinstance(content, str):
                if active_assistant is None:
                    active_assistant = {"role": "assistant", "text": content, "tools": [], "steps": [], "ts": msg_ts}
                    out.append(active_assistant)
                else:
                    if active_assistant["text"].strip():
                        active_assistant["steps"].append({"type": "note", "text": active_assistant["text"]})
                    active_assistant["text"] = content
                if msg_cost > 0:
                    active_assistant["cost_usd"] = round(float(active_assistant.get("cost_usd") or 0.0) + msg_cost, 6)
                if msg_dur > 0:
                    active_assistant["duration_ms"] = round(max(float(active_assistant.get("duration_ms") or 0.0), msg_dur), 1)
                if msg_ts > 0:
                    prev_s, prev_e = asst_bounds.get(id(active_assistant), (last_user_ts or msg_ts, msg_ts))
                    asst_bounds[id(active_assistant)] = (prev_s or msg_ts, max(prev_e, msg_ts))
                continue

            think_parts: list[str] = []
            text_parts = []
            tool_calls: list[dict[str, Any]] = []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("thinking", "reasoning"):
                    t = str(block.get("thinking") or block.get("reasoning") or block.get("text") or "")
                    if t.strip():
                        think_parts.append(t)
                elif btype == "text":
                    t = str(block.get("text") or "")
                    if t:
                        text_parts.append(t)
                elif btype == "tool_use":
                    tid = str(block.get("id") or "")
                    name = str(block.get("name") or "?")
                    res = tool_results.get(tid) or {}
                    tinfo = tts.get(tid) if isinstance(tts.get(tid), dict) else {}
                    tool_calls.append({
                        "type": "tool",
                        "tool_use_id": tid,
                        "name": name,
                        "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                        "output": res.get("output", ""),
                        "is_error": bool(res.get("is_error", False)),
                        "started_at": float(tinfo.get("started_at") or 0.0),
                        "duration_ms": tinfo.get("duration_ms"),
                    })

            if not (think_parts or text_parts or tool_calls):
                continue

            if active_assistant is None:
                active_assistant = {"role": "assistant", "text": "", "tools": [], "steps": [], "ts": msg_ts}
                out.append(active_assistant)
            elif active_assistant["text"].strip():
                active_assistant["steps"].append({"type": "note", "text": active_assistant["text"]})
                active_assistant["text"] = ""

            for t in think_parts:
                active_assistant["steps"].append({"type": "thinking", "text": t})

            joined_text = "".join(text_parts)
            if tool_calls:
                if joined_text.strip():
                    active_assistant["steps"].append({"type": "note", "text": joined_text})
                for tc in tool_calls:
                    active_assistant["steps"].append(tc)
                    active_assistant["tools"].append(tc["name"])
            else:
                active_assistant["text"] = joined_text
            if msg_cost > 0:
                active_assistant["cost_usd"] = round(float(active_assistant.get("cost_usd") or 0.0) + msg_cost, 6)
            if msg_dur > 0:
                active_assistant["duration_ms"] = round(max(float(active_assistant.get("duration_ms") or 0.0), msg_dur), 1)
            if msg_ts > 0:
                prev_s, prev_e = asst_bounds.get(id(active_assistant), (last_user_ts or msg_ts, msg_ts))
                asst_bounds[id(active_assistant)] = (prev_s or msg_ts, max(prev_e, msg_ts))
            continue

        # Any other role: preserve text safely
        active_assistant = None
        last_user_ts = 0.0
        if isinstance(content, str):
            out.append({"role": role or "assistant", "text": content, "tools": [], "steps": [], "ts": msg_ts})

    # Fallback duration for legacy turns persisted before `message_durations`:
    # infer elapsed wall time from prompting user ts (or first assistant step ts) to final assistant ts.
    for entry in out:
        if entry.get("role") != "assistant" or float(entry.get("duration_ms") or 0.0) > 0:
            continue
        bounds = asst_bounds.get(id(entry))
        if bounds:
            s_ts, e_ts = bounds
            if s_ts > 0 and e_ts > s_ts:
                span = e_ts - s_ts
                if 0.1 <= span <= 7200.0:
                    entry["duration_ms"] = round(span * 1000.0, 1)

    return out


class HistoryView:
    def __init__(self, ctx: Any, render: Callable = _transcript, merge: Callable = _merge_notes,
                 notes: list | None = None,
                 limit: int | None = None):
        live = ctx.messages[:limit]
        self.disk = getattr(ctx, "_disk_archive", None) if live else None
        self.count = len(self.disk.entries) if self.disk else 0
        pending = getattr(ctx, "archived_messages", []) if live else []
        self.render = render
        self.tools = getattr(ctx, "tool_timestamps", {})

        def aligned(name: str, count: int) -> list:
            v = getattr(ctx, name, []) or []
            return v[:count] + [0.0] * max(0, count - len(v))

        live_times = aligned("message_timestamps", len(live))
        pending_times = aligned("archived_timestamps", len(pending))
        first_arch_ts = 0.0
        if self.count > 0:
            first_arch_ts = float(self.disk.entries[0][1] or 0.0)
        elif pending_times:
            first_arch_ts = float(pending_times[0] or 0.0)
        # Normal sessions keep the original prompt at live[0] before archived
        # turns; if compaction replaced live[0] with a later summary/anchor,
        # place archived turns before live[0] so history stays chronological.
        self._archive_first = bool(
            live
            and (self.count > 0 or pending)
            and (
                describe(live[0])[0] == "compaction"
                or (first_arch_ts > 0 and float(live_times[0] or 0.0) > first_arch_ts)
            )
        )

        if self._archive_first:
            self.messages = list(pending) + list(live)
            self.times = pending_times + live_times
            self.costs = aligned("archived_costs", len(pending)) + aligned("message_costs", len(live))
            self.durations = aligned("archived_durations", len(pending)) + aligned("message_durations", len(live))
        else:
            self.messages = live[:1] + list(pending) + live[1:]
            self.times = live_times[:1] + pending_times + live_times[1:]
            live_costs = aligned("message_costs", len(live))
            self.costs = live_costs[:1] + aligned("archived_costs", len(pending)) + live_costs[1:]
            live_durs = aligned("message_durations", len(live))
            self.durations = live_durs[:1] + aligned("archived_durations", len(pending)) + live_durs[1:]

        rows: list[dict] = []
        prompt_ts_by_start: dict[int, float] = {}
        assistant = False
        last_user_ts = 0.0
        for i in range(len(self.messages) + self.count):
            if self._archive_first:
                if i < self.count:
                    _, ts, role, preview = self.disk.entries[i]
                else:
                    j = i - self.count
                    ts = self.times[j]
                    role, preview = describe(self.messages[j])
            else:
                if 1 <= i <= self.count:
                    _, ts, role, preview = self.disk.entries[i - 1]
                else:
                    j = i - self.count if i else 0
                    ts = self.times[j]
                    role, preview = describe(self.messages[j])
            if role == "skip":
                continue
            if role == "reset":
                assistant = False
                last_user_ts = 0.0
                continue
            if assistant and role == "assistant":
                rows[-1]["text"] = preview
                continue
            assistant = role == "assistant"
            # A user row can carry both the preceding tool's result and
            # the next prompt. Include it at a page boundary for result lookup.
            if rows:
                rows[-1]["end"] = i + int(role == "user_result")
            if role == "user_result":
                role = "user"
            if role == "user":
                last_user_ts = float(ts or 0.0)
            elif role == "assistant":
                if last_user_ts > 0:
                    prompt_ts_by_start[i] = last_user_ts
            else:
                last_user_ts = 0.0
            rows.append({"role": role, "text": preview, "ts": ts, "start": i})
        if rows:
            rows[-1]["end"] = len(self.messages) + self.count
        self._prompt_ts = prompt_ts_by_start
        self.headers = merge(rows, notes)

    def __len__(self) -> int:
        return len(self.headers)

    def __iter__(self) -> Iterator[dict]:
        # Full-text search stops as soon as the match limit is reached.
        for start in range(0, len(self), 32):
            yield from self[start:start + 32]

    def __getitem__(self, window: slice) -> list[dict]:
        selected = self.headers[window]
        turns = [h for h in selected if "start" in h]
        if not turns:
            return selected
        lo, hi = turns[0]["start"], turns[-1]["end"]
        def read_disk(s: int, e: int) -> tuple[list, list, list, list]:
            if not self.disk:
                return [], [], [], []
            if hasattr(self.disk, "read_with_durations"):
                return self.disk.read_with_durations(s, e)
            m, t, c = self.disk.read(s, e)
            return m, t, c, [0.0] * len(m)

        if self._archive_first:
            disk = read_disk(max(0, lo), min(hi, self.count))

            def take(values: list, middle: list) -> list:
                if not self.disk:
                    return values[lo:hi]
                return middle + values[max(0, lo - self.count):max(0, hi - self.count)]
        else:
            disk = read_disk(max(0, lo - 1), min(hi - 1, self.count))

            def take(values: list, middle: list) -> list:
                if not self.disk:
                    return values[lo:hi]
                return values[lo:1] + middle + values[max(1, lo - self.count):max(1, hi - self.count)]

        render_kwargs: dict[str, Any] = {
            "message_timestamps": take(self.times, disk[1]),
            "message_costs": take(self.costs, disk[2]),
            "tool_timestamps": self.tools,
        }
        if self.render is _transcript:
            render_kwargs["message_durations"] = take(self.durations, disk[3])
            # Preserve page-boundary invariance for legacy duration fallback: if this slice
            # begins on an assistant turn, carry over its prompting user turn's timestamp.
            if turns[0].get("role") == "assistant":
                pts = self._prompt_ts.get(turns[0]["start"], 0.0)
                if pts > 0:
                    render_kwargs["initial_user_ts"] = pts
        rendered = iter(self.render(take(self.messages, disk[0]), **render_kwargs))
        out: list[dict] = []
        for row in selected:
            if "start" in row:
                item = next(rendered, None)
                if item is not None:
                    out.append(item)
            else:
                out.append(row)
        out.extend(rendered)
        return out
