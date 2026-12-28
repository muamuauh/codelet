"""Conversation context.

P1-P3: in-memory message list with naive truncation + CLAUDE.md loading.
P4 adds token-budget compaction; it is now layered, cheapest layer first:

  L0  A single tool output longer than `max_output_chars` is capped at write
      time (head + tail kept, full text spilled to a temp file). Lives in
      agent_loop, where results are produced.
  L1  Past `compact_clear_ratio * context_window`, old tool outputs longer than
      `compact_clear_min_chars` are replaced by a one-line placeholder. No LLM
      call; the tool_use / tool_result pairing is untouched. The model already
      acted on those outputs, and can re-run the tool if it needs one again.
  L2  Past `compact_threshold_ratio * context_window` (or the message-count
      trigger below), the middle of the conversation is summarized by
      `compact_model` into a structured `<conversation_summary>`. The summary
      is rolling: an earlier summary in the middle is merged, not re-summarized
      as prose. State the caller pins (the todo list) is re-attached verbatim.
  L3  `max_context_messages` is the hard ceiling (`_truncate_if_needed`).

Token budget: the estimate is anchored on the `input_tokens` the provider
reported for the last call (system prompt + tools + messages, counted by the
real tokenizer), plus a local heuristic for messages appended since. Without an
anchor it falls back to the heuristic alone. No count_tokens round-trip.

Compaction safety rules:
  - The first message (the seed user prompt) is always preserved verbatim.
  - The last `compact_keep_recent` messages are always preserved verbatim,
    so any in-flight assistant tool_use / user tool_result pairing stays
    intact. (Anthropic API requires a tool_use to be followed by its
    matching tool_result before the next assistant turn.) If that slice
    would open on a tool_result, it is widened by one to take its tool_use.
  - The middle slice is replaced with a single user message containing a
    summary block. If the slice is empty, nothing happens.
  - L2 also fires on message count (`compact_threshold_ratio *
    max_context_messages`), so a long run of small tool calls is summarized
    before the hard `max_context_messages` ceiling drops the middle unread.

The hard ceiling obeys the same pairing rule: a kept tail never opens on a
tool_result whose tool_use was cut off (the API rejects that with a 400).

Stores Anthropic-shaped messages: list of dicts where content is either str or
a list of content blocks (text / tool_use / tool_result).
"""
from __future__ import annotations

from . import workspace as _ws

import copy
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .config import Config

if TYPE_CHECKING:
    from .llm.base import LLMClient

SUMMARY_OPEN, SUMMARY_CLOSE = "<conversation_summary>", "</conversation_summary>"
CLEARED_PREFIX = "[cleared to save context:"
# Written by agent_loop's L0 cap; L1 reuses that file instead of writing another.
SPILL_RE = re.compile(r"full output saved to (.+?) \.\.\.\]")
# Where L0 and L1 put tool outputs they take out of the context. Outside the
# workspace on purpose: a file under the repo would show up in `git status`
# and in SWE-bench patches.
SPILL_DIR = Path(tempfile.gettempdir()) / "codelet-tool-outputs"
_CJK_RE = re.compile(r"[　-鿿가-힯＀-￯]")


_LAST_SPILL_CLEANUP: float = 0.0


def cleanup_old_spills(*, max_age_hours: float = 24.0, max_files: int = 200) -> int:
    """Remove expired or excess temp files from SPILL_DIR."""
    if not SPILL_DIR.is_dir():
        return 0
    cutoff = time.time() - max(1.0, max_age_hours) * 3600.0
    removed = 0
    try:
        files: list[tuple[float, Path]] = []
        for p in SPILL_DIR.iterdir():
            if not p.is_file():
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt < cutoff:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
            else:
                files.append((mt, p))
        if len(files) > max_files:
            files.sort(key=lambda x: x[0])
            for _, old_p in files[: len(files) - max_files]:
                try:
                    old_p.unlink()
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def spill(tool_use_id: str, text: str) -> Path | None:
    """Save a tool output the context is dropping, so the agent can read it back
    with read_file instead of re-running the tool. None if it could not be saved."""
    global _LAST_SPILL_CLEANUP
    path = SPILL_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tool_use_id) + ".txt")
    try:
        SPILL_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        now_ts = time.time()
        if now_ts - _LAST_SPILL_CLEANUP > 1800.0:
            _LAST_SPILL_CLEANUP = now_ts
            cleanup_old_spills()
    except OSError:
        return None
    return path


def approx_tokens(text: str) -> int:
    """Tokenizer-free estimate: ~1 token per CJK character, ~4 chars per token
    otherwise. `len // 4` alone undercounts Chinese about fourfold, which made
    compaction fire far too late on Chinese sessions."""
    cjk = len(_CJK_RE.findall(text))
    return max(1, cjk + (len(text) - cjk) // 4)


@dataclass
class ConversationContext:
    config: Config
    messages: list[dict[str, Any]] = field(default_factory=list)
    _system_prompt: str = ""
    depth: int = 0  # subagent recursion depth; 0 for the root agent
    compactions: int = 0        # L2 summaries
    cleared_results: int = 0    # L1 tool outputs replaced by a placeholder
    # (input_tokens the provider reported, len(messages) sent on that call)
    _anchor: tuple[int, int] | None = None
    # Metadata + summary of the most recent compaction (persisted so UI can show
    # the compaction result even after switching away and resuming a folded session).
    last_compaction: dict[str, Any] | None = None
    # Epoch seconds of the most recent live LLM call (used by cache-aware L1
    # compaction so we don't shatter a hot <5m prompt cache at 15% of window).
    _last_llm_call_ts: float = 0.0
    # Sidecar UI timestamps (never included in `get_api_messages()`):
    # `message_timestamps[i]` is the epoch seconds when `messages[i]` was added;
    # `tool_timestamps[tool_use_id]` stores `{"started_at": float, "duration_ms": float}`.
    message_timestamps: list[float] = field(default_factory=list)
    message_costs: list[float] = field(default_factory=list)
    message_durations: list[float] = field(default_factory=list)
    tool_timestamps: dict[str, dict[str, float]] = field(default_factory=dict)
    # Display-only history: messages that compaction / the hard ceiling removed
    # from the model's context, in chronological order (they sit between
    # `messages[0]` and `messages[1]`). Never sent to the model; persisted with
    # the session so the user can still scroll the full conversation.
    archived_messages: list[dict[str, Any]] = field(default_factory=list)
    archived_timestamps: list[float] = field(default_factory=list)
    archived_costs: list[float] = field(default_factory=list)
    archived_durations: list[float] = field(default_factory=list)
    _disk_archive: Any = field(default=None, repr=False)  # indexed prefix, Web sessions only
    _page_archive: bool = False
    _has_explicit_cache: bool = False
    # Receives (model, usage) for LLM calls the context makes itself (L2 summaries),
    # so they show up in telemetry / spend. Wired by AgentLoop.
    usage_sink: "Callable[[str, dict[str, Any]], Any] | None" = None

    def _archive(self, start: int, end: int) -> None:
        """Keep `messages[start:end]` (about to leave the model context) for display."""
        if end <= start:
            return
        self._sync_msg_ts_len()
        self.archived_messages.extend(copy.deepcopy(self.messages[start:end]))
        self.archived_timestamps.extend(self.message_timestamps[start:end])
        self.archived_costs.extend(self.message_costs[start:end])
        self.archived_durations.extend(self.message_durations[start:end])

    def display_history(self, limit: int | None = None) -> tuple[list[dict[str, Any]], list[float]]:
        """Full chronological conversation for the UI: first message, everything
        compaction archived, then the live context (whose first entry after
        `messages[0]` is usually the latest `<conversation_summary>`).
        `limit` truncates the *live* part to `messages[:limit]`."""
        self._sync_msg_ts_len()
        live = self.messages if limit is None else self.messages[:limit]
        live_ts = self.message_timestamps[: len(live)]
        if not live:
            return [], []
        prefix, times, _ = self._archive_prefix()
        n = len(self.archived_messages)
        times.extend((self.archived_timestamps + [0.0] * n)[:n])
        return live[:1] + prefix + self.archived_messages + live[1:], live_ts[:1] + times + live_ts[1:]

    def _archive_prefix(self) -> tuple[list, list, list]:
        disk = self._disk_archive
        return disk.read(0, len(disk.entries)) if disk else ([], [], [])

    def display_costs(self, limit: int | None = None) -> list[float]:
        """Per-message turn spend aligned 1:1 with display_history(limit)."""
        self._sync_msg_ts_len()
        live_c = self.message_costs[:limit]
        if not live_c:
            return []
        _, _, costs = self._archive_prefix()
        n = len(self.archived_messages)
        costs.extend((self.archived_costs + [0.0] * n)[:n])
        return live_c[:1] + costs + live_c[1:]

    def display_durations(self, limit: int | None = None) -> list[float]:
        """Per-message turn duration (ms) aligned 1:1 with display_history(limit)."""
        self._sync_msg_ts_len()
        live_d = self.message_durations[:limit]
        if not live_d:
            return []
        disk = self._disk_archive
        if disk is not None and hasattr(disk, "read_with_durations"):
            _, _, _, durs = disk.read_with_durations(0, len(disk.entries))
        else:
            durs = [0.0] * (len(disk.entries) if disk is not None else 0)
        n = len(self.archived_messages)
        durs.extend((self.archived_durations + [0.0] * n)[:n])
        return live_d[:1] + durs + live_d[1:]

    def record_last_assistant_cost(self, cost_usd: float) -> None:
        """Attach a completed turn's spend to the latest assistant message for UI persistence."""
        self._sync_msg_ts_len()
        if cost_usd <= 0:
            return
        for i in range(len(self.messages) - 1, -1, -1):
            if self.messages[i].get("role") == "assistant":
                self.message_costs[i] = round(float(cost_usd), 6)
                return

    def record_last_assistant_duration(self, duration_ms: float) -> None:
        """Attach a completed turn's elapsed time (ms) to the latest assistant message."""
        self._sync_msg_ts_len()
        if duration_ms <= 0:
            return
        for i in range(len(self.messages) - 1, -1, -1):
            if self.messages[i].get("role") == "assistant":
                self.message_durations[i] = round(float(duration_ms), 1)
                return

    def _sync_msg_ts_len(self) -> None:
        n = len(self.messages)
        cur = len(self.message_timestamps)
        if cur < n:
            self.message_timestamps.extend([0.0] * (n - cur))
        elif cur > n:
            self.message_timestamps = self.message_timestamps[:n]
        cur_c = len(self.message_costs)
        if cur_c < n:
            self.message_costs.extend([0.0] * (n - cur_c))
        elif cur_c > n:
            self.message_costs = self.message_costs[:n]
        cur_d = len(self.message_durations)
        if cur_d < n:
            self.message_durations.extend([0.0] * (n - cur_d))
        elif cur_d > n:
            self.message_durations = self.message_durations[:n]

    def record_tool_timing(self, tool_use_id: str, started_at: float, duration_ms: float | None = None) -> None:
        if not tool_use_id:
            return
        entry: dict[str, float] = {"started_at": float(started_at)}
        if duration_ms is not None:
            entry["duration_ms"] = round(float(duration_ms), 1)
        self.tool_timestamps[str(tool_use_id)] = entry

    def set_system_prompt(self, prompt: str) -> None:
        self._system_prompt = prompt

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    def add_user_message(self, content: str) -> None:
        self._sync_msg_ts_len()
        self.messages.append({"role": "user", "content": content})
        self.message_timestamps.append(time.time())
        self._truncate_if_needed()

    def add_assistant_message(self, content: Any) -> None:
        self._sync_msg_ts_len()
        self.messages.append({"role": "assistant", "content": content})
        self.message_timestamps.append(time.time())
        self._truncate_if_needed()

    def add_tool_results(self, results: list[dict[str, Any]]) -> None:
        """Append a single user turn carrying multiple tool_result blocks (Anthropic format)."""
        if not results:
            return
        self._sync_msg_ts_len()
        self.messages.append({"role": "user", "content": results})
        self.message_timestamps.append(time.time())
        self._truncate_if_needed()

    def get_api_messages(self) -> list[dict[str, Any]]:
        return list(self.messages)

    def _truncate_if_needed(self) -> None:
        """Keep first message + last (max-1) messages.

        Acts as a hard ceiling backstop in case compaction never runs (e.g.
        no LLMClient passed in for unit tests). Real production trims happen
        via `compact_if_needed`.

        The cut skips forward past any tool_result turn at the start of the
        kept tail: its tool_use is in the dropped part, and an orphaned
        tool_result makes the next API call fail. So the result can be a
        message or two under the ceiling, never over it.
        """
        max_msgs = self.config.max_context_messages
        if len(self.messages) > max_msgs:
            start = len(self.messages) - (max_msgs - 1)
            while start < len(self.messages) and _is_tool_result_turn(self.messages[start]):
                start += 1
            self._archive(1, start)
            self.messages = self.messages[:1] + self.messages[start:]
            if len(self.message_timestamps) >= start:
                self.message_timestamps = self.message_timestamps[:1] + self.message_timestamps[start:]
            if len(self.message_costs) >= start:
                self.message_costs = self.message_costs[:1] + self.message_costs[start:]
            if len(self.message_durations) >= start:
                self.message_durations = self.message_durations[:1] + self.message_durations[start:]
            self._sync_msg_ts_len()
            self._anchor = None

    # ---------- token budget ----------

    def note_usage(self, usage: dict[str, Any]) -> None:
        """Anchor the estimate on the provider's total input token count (including
        cached prefix tokens for Anthropic/Claude-style exclusive usage payloads).
        Called before that call's reply is appended, so it covers exactly the
        messages that were sent."""
        from .telemetry import resolve_input_tokens

        total_in, _, cache_read, cache_write = resolve_input_tokens(usage)
        if total_in <= 0:
            return
        # Guard against relays/providers that report uncached-only delta tokens
        # (e.g. `prompt_tokens: 4` on prompt-cache hits without `cached_tokens`),
        # which would otherwise collapse the Cockpit context gauge to `4 / 1M`.
        heuristic = approx_tokens(self._system_prompt) + sum(
            approx_tokens(_render_message(m)) for m in self.messages
        )
        if heuristic >= 500 and total_in < int(heuristic * 0.2):
            return
        self._anchor = (total_in, len(self.messages))
        # Record timestamp for every successful LLM call (not only when explicit
        # cache_read/cache_write counters are present) so providers with implicit
        # prefix caching also benefit from cache-hot L1 deferral.
        self._last_llm_call_ts = time.time()
        if cache_read > 0 or cache_write > 0:
            self._has_explicit_cache = True

    def sanitize_tool_pairs(self) -> int:
        """Drop orphaned `tool_result` blocks (whose `tool_use_id` is absent in the
        immediately preceding assistant message) and trailing unpaired `tool_use`
        blocks so API calls can never 400 on malformed tool pairs."""
        removed = 0
        cleaned: list[dict[str, Any]] = []
        for msg in self.messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")
            if role == "user" and isinstance(content, list):
                prev_ids: set[str] = set()
                if cleaned and cleaned[-1].get("role") == "assistant":
                    prev_content = cleaned[-1].get("content")
                    if isinstance(prev_content, list):
                        for b in prev_content:
                            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                                prev_ids.add(str(b["id"]))
                new_blocks = []
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = str(b.get("tool_use_id") or "")
                        if not tid or tid not in prev_ids:
                            removed += 1
                            continue
                    new_blocks.append(b)
                if new_blocks:
                    cleaned.append({**msg, "content": new_blocks})
                else:
                    removed += 1
                continue
            cleaned.append(msg)

        # Strip a dangling assistant `tool_use` turn at the very end if no
        # matching `tool_result` follows (e.g. cancelled mid-tool-execution).
        while cleaned and cleaned[-1].get("role") == "assistant":
            c = cleaned[-1].get("content")
            if not isinstance(c, list):
                break
            has_tu = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in c)
            if not has_tu:
                break
            non_tu = [b for b in c if not (isinstance(b, dict) and b.get("type") == "tool_use")]
            removed += len(c) - len(non_tu)
            if non_tu:
                cleaned[-1] = {**cleaned[-1], "content": non_tu}
            else:
                cleaned.pop()
            break

        if removed:
            self.messages = cleaned
            self._anchor = None
        return removed

    def estimate_tokens(self) -> int:
        """Prompt size the next call will have: the last reported
        `input_tokens` plus a heuristic for whatever was appended since.
        Falls back to the heuristic over everything when there is no anchor
        (first call, or the message list was rewritten)."""
        if self._anchor is not None and self._anchor[1] <= len(self.messages):
            tokens, sent = self._anchor
            return tokens + sum(approx_tokens(_render_message(m)) for m in self.messages[sent:])
        return approx_tokens(self._system_prompt) + sum(
            approx_tokens(_render_message(m)) for m in self.messages)

    def breakdown(self, tool_schemas: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Five-segment context window breakdown aligned to `estimate_tokens()`.

        Segments: system / tools (tool schemas + tool_result payloads) /
        assistant (text + tool_use) / user (user prose) / free.
        """
        import json as _json

        last_len = len(str(self.messages[-1].get("content", ""))) if self.messages else 0
        bkey = (
            len(self.messages),
            last_len,
            self._anchor,
            self.cleared_results,
            self.compactions,
            len(self._system_prompt),
            len(tool_schemas or ()),
            self.config.context_window,
        )
        cached = getattr(self, "_breakdown_cache", None)
        if cached is not None and cached[0] == bkey:
            out_copy = dict(cached[1])
            out_copy["segments"] = dict(cached[1].get("segments") or {})
            return out_copy

        raw_sys = approx_tokens(self._system_prompt) if self._system_prompt else 0
        raw_tools = approx_tokens(_json.dumps(tool_schemas)) if tool_schemas else 0
        raw_asst = 0
        raw_user = 0

        for m in self.messages:
            role = m.get("role", "")
            content = m.get("content", "")
            if isinstance(content, str):
                tok = approx_tokens(content)
                if role == "assistant":
                    raw_asst += tok
                else:
                    raw_user += tok
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "tool_result":
                        inner = b.get("content")
                        if isinstance(inner, list):
                            inner = " ".join(x.get("text", "") for x in inner if isinstance(x, dict))
                        raw_tools += approx_tokens(str(inner or ""))
                    elif btype == "tool_use":
                        raw_asst += approx_tokens(f"{b.get('name', '')} {b.get('input', '')}")
                    elif btype in ("thinking", "reasoning"):
                        t_txt = str(b.get("thinking") or b.get("reasoning") or b.get("text") or "")
                        if t_txt:
                            raw_asst += approx_tokens(t_txt)
                    elif btype == "image":
                        # Vision image blocks typically consume ~800-1600 tokens depending on resolution.
                        raw_user += 1_000
                    elif btype == "text":
                        tok = approx_tokens(str(b.get("text", "")))
                        if role == "assistant":
                            raw_asst += tok
                        else:
                            raw_user += tok

        used = self.estimate_tokens()
        raw_sum = raw_sys + raw_tools + raw_asst + raw_user
        if raw_sum > 0 and used > 0:
            scale = used / raw_sum
            dyn_raw = raw_tools + raw_asst + raw_user
            # In real tool/assistant conversations, prevent provider token
            # discrepancies from over-inflating the fixed system prompt segment
            # (BPE tokenization of prose stays well within ~1.5x of approx_tokens).
            if raw_sys > 0 and (raw_tools > 0 or raw_asst > 0) and scale > 1.5 and dyn_raw > 0:
                s_tok = min(used, int(round(raw_sys * 1.5)))
                rem = max(0, used - s_tok)
                dyn_scale = rem / dyn_raw
                t_tok = int(round(raw_tools * dyn_scale))
                a_tok = int(round(raw_asst * dyn_scale))
                u_tok = max(0, rem - t_tok - a_tok)
            else:
                s_tok = int(round(raw_sys * scale))
                t_tok = int(round(raw_tools * scale))
                a_tok = int(round(raw_asst * scale))
                u_tok = max(0, used - s_tok - t_tok - a_tok)
        else:
            s_tok, t_tok, a_tok, u_tok = raw_sys, raw_tools, raw_asst, raw_user

        limit = max(1, int(self.config.context_window or 200_000))
        free = max(0, limit - used)
        pct = round(min(100.0, (used / limit) * 100.0), 1)
        res = {
            "used": used,
            "limit": limit,
            "free": free,
            "pct": pct,
            "anchored": self._anchor is not None,
            "messages": len(self.messages),
            "compactions": self.compactions,
            "cleared_results": self.cleared_results,
            "segments": {
                "system": s_tok,
                "tools": t_tok,
                "assistant": a_tok,
                "user": u_tok,
                "free": free,
            },
        }
        self._breakdown_cache = (bkey, res)
        out_copy = dict(res)
        out_copy["segments"] = dict(res["segments"])
        return out_copy

    async def force_compact(
        self,
        client: "LLMClient",
        *,
        pinned: str = "",
        focus: str = "",
    ) -> dict[str, Any]:
        """Manual compaction triggered by `/compact` or the Cockpit button."""
        before_tokens = self.estimate_tokens()
        before_msgs = len(self.messages)
        cleared = self._clear_old_tool_results(self._tail_start())
        self.cleared_results += cleared

        keep_recent = max(2, self.config.compact_keep_recent)
        # Manual `/compact` should still work on shorter chats (e.g. 6+ messages)
        # even when the gentle auto-compaction `compact_keep_recent` default is 16.
        effective_keep = keep_recent
        if len(self.messages) <= effective_keep + 1 and len(self.messages) >= 6:
            effective_keep = max(2, min(4, len(self.messages) // 3))
        summarized = False
        summary_text = ""
        if len(self.messages) > effective_keep + 1:
            if effective_keep == keep_recent:
                tail_start = self._tail_start()
            else:
                tail_start = max(1, len(self.messages) - effective_keep)
                if tail_start > 1 and _is_tool_result_turn(self.messages[tail_start]):
                    tail_start -= 1
            head = self.messages[:1]
            middle = self.messages[1:tail_start]
            tail = self.messages[tail_start:]
            if middle:
                previous = "\n\n".join(_summary_body(m) for m in middle if _is_summary(m))
                events = [m for m in middle if not _is_summary(m)]
                summary_text = await _summarize(client, events, self.config, previous=previous, focus=focus,
                                                on_usage=self.usage_sink)
                content = _compose_summary_message(summary_text, pinned, middle, tail)
                self._archive(1, tail_start)
                self.messages = head + [{"role": "user", "content": content}] + tail
                ts_head = self.message_timestamps[:1] if self.message_timestamps else [0.0]
                ts_tail = self.message_timestamps[tail_start:] if len(self.message_timestamps) >= tail_start else [0.0] * len(tail)
                self.message_timestamps = ts_head + [time.time()] + ts_tail
                c_head = self.message_costs[:1] if self.message_costs else [0.0]
                c_tail = self.message_costs[tail_start:] if len(self.message_costs) >= tail_start else [0.0] * len(tail)
                self.message_costs = c_head + [0.0] + c_tail
                d_head = self.message_durations[:1] if self.message_durations else [0.0]
                d_tail = self.message_durations[tail_start:] if len(self.message_durations) >= tail_start else [0.0] * len(tail)
                self.message_durations = d_head + [0.0] + d_tail
                self._sync_msg_ts_len()
                self.compactions += 1
                self._anchor = None
                summarized = True

        after_tokens = self.estimate_tokens()
        compacted = bool(cleared or summarized)
        if compacted:
            self.last_compaction = {
                "ts": time.time(),
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "before_messages": before_msgs,
                "after_messages": len(self.messages),
                "cleared": cleared,
                "summarized": summarized,
                "summary": summary_text,
            }
        return {
            "compacted": compacted,
            "cleared": cleared,
            "summarized": summarized,
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "before_messages": before_msgs,
            "after_messages": len(self.messages),
            "summary": summary_text,
            "ts": self.last_compaction["ts"] if compacted and self.last_compaction else 0.0,
        }

    def should_compact(self) -> bool:
        """Would L2 (summary) fire now."""
        ratio = self.config.compact_threshold_ratio
        # Count first: it is free, and it catches the case the token check
        # misses -- many small tool rounds that reach the message ceiling
        # while still far below the token threshold.
        if len(self.messages) >= int(self.config.max_context_messages * ratio):
            return True
        return self.estimate_tokens() > int(self.config.context_window * ratio)

    # ---------- compaction ----------

    async def compact_if_needed(self, client: "LLMClient", pinned: str = "") -> bool:
        """Run the cheapest layer that brings the context back under budget.

        L1 (clear old tool outputs) runs first and costs nothing; L2 (LLM
        summary) runs only if L1 was not enough, or on the message-count
        trigger, which L1 cannot help with. `pinned` is caller state to
        re-attach after a summary (the todo list), so compaction cannot make
        the agent lose its plan. Returns True if anything was compacted.
        """
        ratio = self.config.compact_threshold_ratio
        count_hit = len(self.messages) >= int(self.config.max_context_messages * ratio)
        clear_by_ratio = int(self.config.context_window * min(self.config.compact_clear_ratio, ratio))
        max_cap = int(getattr(self.config, "compact_clear_max_tokens", 0) or 0)
        clear_at = min(clear_by_ratio, max_cap) if max_cap > 0 else clear_by_ratio

        # Cache-aware L1: mutating old tool_result blocks invalidates the entire
        # downstream prompt cache prefix, triggering a 1.25x cache-write bill on
        # the next call. While the provider's prompt cache is still hot (< TTL),
        # defer L1 until the context reaches `compact_hot_clear_ratio * window`.
        # Once the cache has gone cold (>= TTL), normal `clear_at` runs for free.
        ttl = float(getattr(self.config, "compact_cache_ttl_seconds", 270) or 0)
        hot_ratio = float(getattr(self.config, "compact_hot_clear_ratio", 0.60) or 0.60)
        cache_hot = ttl > 0 and self._last_llm_call_ts > 0 and (time.time() - self._last_llm_call_ts) < ttl
        if cache_hot:
            hot_clear_at = int(self.config.context_window * min(max(hot_ratio, 0.30), ratio))
            # Respect an explicit `compact_clear_max_tokens` cap when the provider
            # has not reported active cache reads/writes; even with explicit cache,
            # cap 1M-window hot deferral at 180K to avoid crossing the 200K 2x surcharge tier.
            if not self._has_explicit_cache and max_cap > 0:
                hot_clear_at = min(hot_clear_at, max_cap)
                effective_clear_at = max(clear_at, hot_clear_at)
            elif self._has_explicit_cache and self.config.context_window > 250_000:
                # Never let hot-cache deferral push a 1M-window model past the 200K 2x tier.
                effective_clear_at = min(max(clear_at, hot_clear_at), 180_000)
            else:
                effective_clear_at = max(clear_at, hot_clear_at)
        else:
            effective_clear_at = clear_at

        did = False
        # Which outputs L1 may clear: everything before the always-kept tail AND
        # before the newest `keep` tokens of tool output (so a clear never wipes what
        # the model is actively working with).
        #
        # When to clear: require a larger worthwhile batch during hot cache (`// 3`)
        # than when cache is cold (`// 4`) so we never pay a huge cache_write penalty
        # just to trim a tiny slice of context.
        if not count_hit and self.estimate_tokens() > effective_clear_at:
            keep = self.config.compact_clear_keep_tokens
            keep = (clear_at * 3) // 10 if keep is None else max(0, int(keep))
            stop = self._recent_budget_start(self._tail_start(use_token_budget=False), keep)
            # Require a larger batch during active explicit hot cache (`// 4`) so we
            # don't pay a big cache_write penalty for a tiny trim; otherwise `// 8`.
            min_batch = max(1, clear_at // (4 if (cache_hot and self._has_explicit_cache) else 8))
            if self._clearable_tokens(stop) >= min_batch:
                n = self._clear_old_tool_results(stop)
                self.cleared_results += n
                did = n > 0

        if not self.should_compact():
            return did

        keep_recent = max(2, self.config.compact_keep_recent)
        if len(self.messages) <= keep_recent + 1:
            # Not enough middle to compact away meaningfully.
            return did

        tail_start = self._tail_start()
        head = self.messages[:1]                        # seed user prompt
        middle = self.messages[1:tail_start]            # to be summarized
        tail = self.messages[tail_start:]               # preserved verbatim

        if not middle:
            return did

        previous = "\n\n".join(_summary_body(m) for m in middle if _is_summary(m))
        events = [m for m in middle if not _is_summary(m)]
        summary_text = await _summarize(client, events, self.config, previous=previous,
                                        on_usage=self.usage_sink)
        content = _compose_summary_message(summary_text, pinned, middle, tail)

        self._archive(1, tail_start)
        self.messages = head + [{"role": "user", "content": content}] + tail
        ts_head = self.message_timestamps[:1] if self.message_timestamps else [0.0]
        ts_tail = self.message_timestamps[tail_start:] if len(self.message_timestamps) >= tail_start else [0.0] * len(tail)
        self.message_timestamps = ts_head + [time.time()] + ts_tail
        c_head = self.message_costs[:1] if self.message_costs else [0.0]
        c_tail = self.message_costs[tail_start:] if len(self.message_costs) >= tail_start else [0.0] * len(tail)
        self.message_costs = c_head + [0.0] + c_tail
        d_head = self.message_durations[:1] if self.message_durations else [0.0]
        d_tail = self.message_durations[tail_start:] if len(self.message_durations) >= tail_start else [0.0] * len(tail)
        self.message_durations = d_head + [0.0] + d_tail
        self._sync_msg_ts_len()
        self.compactions += 1
        self._anchor = None
        return True

    def _tail_start(self, *, use_token_budget: bool = True) -> int:
        """Index where the always-kept tail begins, never on a tool_result.

        Always keeps at least `compact_keep_recent` messages. On real-sized
        context windows (>= 32K) with `compact_keep_recent_tokens > 0`, extends
        the preserved tail further back within `min(budget, 20% of window)`
        while leaving at least the older half of the conversation to summarize,
        so L2 drops context gently (~15-25%) instead of cliff-dropping to ~1-2%.
        """
        n = len(self.messages)
        keep_n = max(2, self.config.compact_keep_recent)
        start = max(1, n - keep_n)
        if start > 1 and _is_tool_result_turn(self.messages[start]):
            start -= 1                                  # keep the tool_use with its result

        token_budget = int(getattr(self.config, "compact_keep_recent_tokens", 0) or 0)
        if use_token_budget and token_budget > 0 and self.config.context_window >= 32_000 and start > 3:
            cap = min(token_budget, int(self.config.context_window * 0.20))
            # Never expand so far back that fewer than 2 middle messages remain.
            min_start = max(3, n // 3)
            used = sum(approx_tokens(_render_message(m)) for m in self.messages[start:])
            cand = start
            while cand > min_start and used < cap:
                prev = cand - 1
                step_from = prev - 1 if (prev > 1 and _is_tool_result_turn(self.messages[prev])) else prev
                if step_from < min_start:
                    break
                chunk_tok = sum(approx_tokens(_render_message(m)) for m in self.messages[step_from:cand])
                if used + chunk_tok > cap:
                    break
                used += chunk_tok
                cand = step_from
            start = cand
        return start

    def _clearable_tokens(self, stop: int) -> int:
        """Heuristic tokens L1 would free by clearing tool outputs before `stop`."""
        total = 0
        for msg in self.messages[:stop]:
            if not _is_tool_result_turn(msg):
                continue
            for b in msg["content"]:
                text = b.get("content") if isinstance(b, dict) else None
                if (isinstance(text, str) and len(text) > self.config.compact_clear_min_chars
                        and not text.startswith(CLEARED_PREFIX)):
                    total += approx_tokens(text)
        return total

    def _recent_budget_start(self, tail_start: int, budget: int) -> int:
        """Walk back from the tail, keeping whole tool-result turns while their output
        fits in `budget` heuristic tokens; return the index L1 may clear up to."""
        stop = tail_start
        used = 0
        i = tail_start - 1
        while i >= 1 and budget > 0:
            msg = self.messages[i]
            if _is_tool_result_turn(msg):
                cost = sum(approx_tokens(b.get("content")) for b in msg["content"]
                           if isinstance(b, dict) and b.get("type") == "tool_result"
                           and isinstance(b.get("content"), str)
                           and not b["content"].startswith(CLEARED_PREFIX))
                if used + cost > budget:
                    break
                used += cost
                stop = i - 1 if i - 1 >= 1 else i      # keep the tool_use with its result
            i -= 1
        return max(1, min(stop, tail_start))

    def _clear_old_tool_results(self, stop: int) -> int:
        """L1: replace long tool outputs before `stop` with a placeholder that
        names the tool, the size, and a spill file holding the full text (L0's
        if it wrote one). Re-running the tool is not always possible: a log
        rotates, a page changes, a command is not idempotent."""
        names: dict[str, str] = {}
        cleared = 0
        for msg in self.messages[:stop]:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for i, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    names[block.get("id", "")] = block.get("name", "tool")
                    continue
                text = block.get("content")
                if (block.get("type") != "tool_result" or not isinstance(text, str)
                        or len(text) <= self.config.compact_clear_min_chars
                        or text.startswith(CLEARED_PREFIX)):
                    continue
                found = SPILL_RE.search(text)
                path = found.group(1) if found else spill(block.get("tool_use_id", "out"), text)
                where = (f"full output: {path}" if path
                         else "re-run the tool if you need it again")
                name = names.get(block.get("tool_use_id", ""), "tool")
                content[i] = {**block, "content": f"{CLEARED_PREFIX} {name} output, "
                                                  f"{len(text)} chars; {where}]"}
                cleared += 1
        if cleared:
            self._anchor = None
        return cleared


def _is_tool_result_turn(msg: dict[str, Any]) -> bool:
    """A user turn carrying tool_result blocks -- only valid right after its tool_use."""
    content = msg.get("content")
    return (msg.get("role") == "user" and isinstance(content, list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content))


def _is_summary(msg: dict[str, Any]) -> bool:
    content = msg.get("content")
    return msg.get("role") == "user" and isinstance(content, str) and content.startswith(SUMMARY_OPEN)


_LATEST_REQUEST_MAX_CHARS = 2_000

# Appended after every L2 summary. After compaction the only verbatim user text the
# model sees is `messages[0]` -- the conversation's ORIGINAL request, often long
# done. Without this note a model resumed on it as if it were the current task and
# replaced a half-finished 8-step todo list with a fresh "read the project docs" one.
_COMPACTION_NOTE = (
    "<compaction_note>\n"
    "Earlier turns were compacted into the summary above. The first message of this "
    "conversation is the user's ORIGINAL request, kept for reference only -- it has already "
    "been handled; do not restart it. Continue from the summary's Progress section, the "
    "latest user request and the todo list in <current_state>. Keep that todo list: update "
    "item statuses rather than replacing it, unless the user asks for a different task.\n"
    "</compaction_note>"
)


def _latest_user_request(messages: list[dict[str, Any]]) -> str:
    """Most recent message the user actually typed (not a tool result or summary)."""
    for m in reversed(messages):
        content = m.get("content")
        if m.get("role") != "user" or _is_summary(m):
            continue
        if isinstance(m.get("content"), str) and m["content"].startswith("<auto_continue>"):
            continue                                     # synthetic, not typed by the user
        if isinstance(content, list):
            content = "".join(b.get("text", "") for b in content
                              if isinstance(b, dict) and b.get("type") == "text")
        text = re.sub(r"\s*<(turn_note|todo_reminder)>.*?</\1>\s*", "", str(content or ""), flags=re.S).strip()
        if text:
            if len(text) > _LATEST_REQUEST_MAX_CHARS:
                text = text[:_LATEST_REQUEST_MAX_CHARS] + " [...truncated]"
            return text
    return ""


def _compose_summary_message(summary_text: str, pinned: str,
                             middle: list[dict[str, Any]], tail: list[dict[str, Any]]) -> str:
    """The user message that replaces the compacted middle: summary, the latest user
    request (only if the summary swallowed it), pinned state, and an orientation note."""
    parts = [f"{SUMMARY_OPEN}\n{summary_text}\n{SUMMARY_CLOSE}"]
    if not _latest_user_request(tail):
        latest = _latest_user_request(middle)
        if latest:
            parts.append(f"<latest_user_request>\n{latest}\n</latest_user_request>")
    if pinned:
        parts.append(f"<current_state>\n{pinned}\n</current_state>")
    parts.append(_COMPACTION_NOTE)
    return "\n\n".join(parts)


def _summary_body(msg: dict[str, Any]) -> str:
    """Just the summary text -- the pinned state after it is re-attached fresh."""
    text = msg["content"][len(SUMMARY_OPEN):]
    return text.split(SUMMARY_CLOSE, 1)[0].strip()


def _render_message(msg: dict[str, Any]) -> str:
    role = msg.get("role", "?")
    content = msg.get("content", "")
    if isinstance(content, str):
        return f"[{role}] {content}"
    parts: list[str] = [f"[{role}]"]
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "tool_use":
            parts.append(f"<tool_use {block.get('name')} {block.get('input')}>")
        elif btype == "tool_result":
            inner = block.get("content")
            if isinstance(inner, list):
                inner = " ".join(b.get("text", "") for b in inner if isinstance(b, dict))
            parts.append(f"<tool_result {inner}>")
    return " ".join(parts)


SUMMARY_SECTIONS = ("Goal", "User instructions", "Decisions", "Facts", "Files", "Progress", "Errors")

# The rules live in the system prompt: written into the user turn next to the
# events, the summarizer copied them into the summary as if the user had said
# them. Instructions and decisions are separate sections because, sharing one,
# the user's instructions crowded out the agent's own choices (a rename was the
# fact most often lost). Facts exists because a value that was only ever in a
# tool output had no section to go in. See evals/compaction/retention.py.
_SUMMARY_SYSTEM = """\
You compress the middle of a coding agent's conversation so the agent can keep
working without it. Output only the summary, in exactly these sections, in this
order, as terse bullet points ("none" if a section is empty):

## Goal -- what the user wants, including any later change of mind
## User instructions -- every explicit instruction or constraint the user gave
## Decisions -- every choice the agent or the user made, with the exact name or value chosen (renames, libraries, approaches)
## Facts -- concrete values seen in tool outputs that a later step may need: ids, versions, config values, owners, test names, error text
## Files -- every path read, created or modified, and its current state
## Progress -- steps done, and the next step
## Errors -- failures and dead ends, so they are not retried

Copy identifiers and values exactly as written: paths, names, numbers, commands.
Never replace a concrete value with a description of it ("a build id", "the
ownership structure"). Skip noise such as timestamps and routine log lines.
These rules are for you; do not repeat them in the summary. Aim for about
{target} tokens."""

_MERGE = ("An earlier summary of even older history comes first. Merge it with the "
          "new events: keep every item from it that is still true, update what "
          "changed, and drop nothing merely because it is old.\n\n")


def _deterministic_fallback_summary(
    middle: list[dict[str, Any]],
    *,
    previous: str = "",
    focus: str = "",
) -> str:
    """Build a non-empty structured fallback summary locally when the LLM returns
    empty text (e.g. a reasoning model spent its entire output budget on thinking).

    Preserves any prior valid summary and extracts user requests, touched files,
    assistant milestones, and errors from `middle` so compaction never silently
    wipes conversation memory with "(empty summary returned)".
    """
    user_notes: list[str] = []
    files: list[str] = []
    seen_files: set[str] = set()
    errors: list[str] = []
    progress: list[str] = []

    def _clip(s: str, n: int) -> str:
        s = " ".join((s or "").split())
        return s if len(s) <= n else s[: n - 1].rstrip() + "…"

    for msg in middle:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            if isinstance(content, str):
                txt = content.strip()
                if txt and not txt.startswith(SUMMARY_OPEN):
                    user_notes.append(_clip(txt, 220))
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        txt = str(blk.get("text") or "").strip()
                        if txt and not txt.startswith(SUMMARY_OPEN):
                            user_notes.append(_clip(txt, 220))
                    elif btype == "tool_result" and blk.get("is_error"):
                        inner = blk.get("content")
                        if isinstance(inner, list):
                            inner = " ".join(str(b.get("text") or "") for b in inner if isinstance(b, dict))
                        err_txt = _clip(str(inner or ""), 180)
                        if err_txt:
                            errors.append(err_txt)
        elif role == "assistant" and isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_use":
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    for k in ("path", "file_path", "target"):
                        p = str(inp.get(k) or "").strip()
                        if p and p not in seen_files:
                            seen_files.add(p)
                            files.append(p)
                elif btype == "text":
                    txt = str(blk.get("text") or "").strip()
                    if txt:
                        progress.append(_clip(txt, 200))

    parts: list[str] = [
        "> [Fallback summary: summarizer returned empty text; preserved prior summary and extracted key events locally]"
    ]
    prev_clean = (previous or "").strip()
    if prev_clean and prev_clean != "(empty summary returned)":
        parts.append(prev_clean)

    sec_lines: list[str] = []
    if focus and focus.strip():
        sec_lines.append(f"## Goal\n- Focus requested: {_clip(focus, 200)}")
    if user_notes:
        sec_lines.append("## User instructions\n" + "\n".join(f"- {u}" for u in user_notes[-6:]))
    if files:
        sec_lines.append("## Files\n" + "\n".join(f"- `{f}`" for f in files[:25]))
    if progress:
        sec_lines.append("## Progress\n" + "\n".join(f"- {p}" for p in progress[-3:]))
    if errors:
        sec_lines.append("## Errors\n" + "\n".join(f"- {e}" for e in errors[-5:]))
    if sec_lines:
        parts.append("\n\n".join(sec_lines))
    return "\n\n".join(parts).strip()


async def _summarize(client: "LLMClient", middle: list[dict[str, Any]], config: Config,
                     previous: str = "", focus: str = "",
                     on_usage: "Callable[[str, dict[str, Any]], Any] | None" = None) -> str:
    """L2: structured, rolling summary of the middle slice.

    Uses `config.compact_model` when explicitly configured, otherwise falls back
    directly to the active main `config.model` (not `aux_model`) so summarization
    preserves full conversation detail and memory. Reserves generous
    output token headroom (8192..16384, aligned with Claude Code / OpenCode)
    so reasoning models never exhaust `max_tokens` on thinking before emitting
    the summary, retries once on empty text, and falls back deterministically
    rather than overwriting history with an empty placeholder.
    """
    import asyncio
    import inspect

    events = "\n\n".join(_render_message(m) for m in middle)
    _max_summary_input = 180_000
    if len(events) > _max_summary_input:
        head_n = _max_summary_input // 3
        tail_n = _max_summary_input - head_n
        events = (
            events[:head_n]
            + f"\n\n[... {len(events) - _max_summary_input} chars omitted for summary window ...]\n\n"
            + events[-tail_n:]
        )
    focus_note = f"<user_focus>\nPay extra attention to preserving: {focus.strip()}\n</user_focus>\n\n" if focus and focus.strip() else ""
    prev_clean = (previous or "").strip()
    if prev_clean == "(empty summary returned)":
        prev_clean = ""
    prompt = focus_note + (f"{_MERGE}<previous_summary>\n{prev_clean}\n</previous_summary>\n\n" if prev_clean else "") \
        + f"<events>\n{events}\n</events>"
    summary_model = (
        (getattr(config, "compact_model", "") or "").strip()
        or config.model
    )
    target_tok = max(256, int(config.compact_summary_target_tokens or 1200))
    summary_max_tokens = min(16384, max(8192, target_tok * 4))
    chat_kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "system": _SUMMARY_SYSTEM.format(target=config.compact_summary_target_tokens),
        "tools": [],
        "model": summary_model,
        "max_tokens": summary_max_tokens,
    }
    try:
        sig = inspect.signature(client.chat)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "reasoning_effort" in sig.parameters or has_varkw:
            chat_kwargs["reasoning_effort"] = "off"
    except (TypeError, ValueError):
        pass

    def _record_usage(mdl: str, resp: Any) -> None:
        if on_usage is not None and getattr(resp, "usage", None):
            try:
                on_usage(mdl, resp.usage)  # billed: keep spend accounting honest
            except Exception:
                pass

    async def _invoke(kw: dict[str, Any]) -> tuple[Any, str]:
        mdl = str(kw.get("model") or summary_model)
        try:
            resp = await asyncio.to_thread(client.chat, **kw)
            _record_usage(mdl, resp)
            return resp, mdl
        except Exception as first_exc:
            # If the provider rejects a large max_tokens ceiling (e.g. 4096-capped
            # legacy models), retry once at 4096 before falling back to main model.
            err_low = str(first_exc).lower()
            if int(kw.get("max_tokens") or 0) > 4096 and ("max_tokens" in err_low or "maximum" in err_low):
                smaller_kw = {**kw, "max_tokens": 4096}
                try:
                    resp = await asyncio.to_thread(client.chat, **smaller_kw)
                    _record_usage(mdl, resp)
                    return resp, mdl
                except Exception:
                    pass
            if mdl != config.model:
                fallback_kw = {**kw, "model": config.model}
                resp = await asyncio.to_thread(client.chat, **fallback_kw)
                _record_usage(config.model, resp)
                return resp, config.model
            raise

    response, summary_model = await _invoke(chat_kwargs)
    text = "\n".join(response.text_blocks).strip()

    # Retry once with higher output ceiling & explicit no-reasoning instruction when
    # a thinking model exhausted `max_tokens` on reasoning and emitted empty text.
    if not text:
        retry_max = min(16384, max(summary_max_tokens * 2, 16384))
        retry_prompt = (
            prompt
            + "\n\nIMPORTANT: Your previous attempt spent the output budget on internal reasoning "
            "and produced no summary text. Output ONLY the concise structured summary sections "
            "directly now with minimal or no thinking."
        )
        retry_kwargs = {
            **chat_kwargs,
            "model": summary_model,
            "max_tokens": retry_max,
            "messages": [{"role": "user", "content": retry_prompt}],
        }
        try:
            retry_resp, _ = await _invoke(retry_kwargs)
            text = "\n".join(retry_resp.text_blocks).strip()
        except Exception:
            text = ""

    if not text:
        return _deterministic_fallback_summary(middle, previous=prev_clean, focus=focus)
    return text


def load_project_instructions(project_dir: str | Path | None = None, *, max_chars: int = 20_000) -> str:
    """Load CLAUDE.md and/or AGENTS.md from the project root (if present), capped to prevent prompt bloat."""
    if project_dir is None:
        project_dir = _ws.current()
    else:
        project_dir = Path(project_dir)

    found: list[tuple[str, Path, str]] = []
    seen_texts: set[str] = set()
    for fname in ("CLAUDE.md", "AGENTS.md"):
        fpath = project_dir / fname
        if fpath.exists() and fpath.is_file():
            content = fpath.read_text(encoding="utf-8", errors="replace").strip()
            if content and content not in seen_texts:
                seen_texts.add(content)
                found.append((fname, fpath, content))

    if not found:
        return ""
    if len(found) == 1:
        fname, fpath, text = found[0]
    else:
        fname = " + ".join(item[0] for item in found)
        fpath = found[0][1]
        text = "\n\n".join(f"### {name}\n\n{body}" for name, _, body in found)

    if max_chars > 0 and len(text) > max_chars:
        omitted = len(text) - max_chars
        return (
            text[:max_chars].rstrip()
            + f"\n\n[... {omitted} chars of {fname} omitted; use read_file on `{fpath}` for full instructions ...]"
        )
    return text
