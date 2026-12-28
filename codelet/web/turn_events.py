"""Shared wire events and replay boundaries for foreground and managed turns."""
from __future__ import annotations

from collections import deque
import contextlib
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


class _TurnExtras(TypedDict, total=False):
    report: dict[str, Any]
    turn_duration_ms: float


class TurnDone(_TurnExtras):
    type: Literal["turn_done"]
    cancelled: bool
    failed: bool
    mode: str
    max_turns_hit: bool
    max_turns: int
    stop_reason: str
    open_todos: int
    auto_continues: int
    auto_continue_max: int
    turn_cost_usd: float
    cost_limit_hit: bool
    cost_limit_usd: float


def turn_done(agent: AgentLoop, *, cancelled: bool, failed: bool) -> TurnDone:
    frame: TurnDone = {
        "type": "turn_done",
        "cancelled": cancelled,
        "failed": failed,
        "mode": agent.config.permission_mode.value,
        "max_turns_hit": bool(getattr(agent, "last_max_turns_hit", False)),
        "max_turns": int(agent.config.max_turns),
        "stop_reason": str(getattr(agent, "last_stop_reason", "done")),
        "open_todos": int(getattr(agent, "last_open_todos", 0)),
        "auto_continues": int(getattr(agent, "last_auto_continues", 0)),
        "auto_continue_max": int(getattr(agent.config, "auto_continue_max", 5)),
        "turn_cost_usd": float(getattr(agent, "last_turn_cost_usd", 0.0) or 0.0),
        "cost_limit_hit": bool(getattr(agent, "last_cost_limit_hit", False)),
        "cost_limit_usd": float(getattr(agent.config, "turn_cost_limit_usd", 0.0) or 0.0),
    }
    dur_ms = float(getattr(agent, "last_turn_duration_ms", 0.0) or 0.0)
    if dur_ms > 0:
        frame["turn_duration_ms"] = dur_ms
    if getattr(agent, "reports", None):
        frame["report"] = agent.reports[-1]
    return frame


def delta_metadata(frame: dict[str, Any]) -> dict[str, Any] | None:
    """Two adjacent text fragments may merge only when all non-seq fields match."""
    if frame.get("type") in ("text_delta", "reasoning_delta") and isinstance(frame.get("text"), str):
        return {k: v for k, v in frame.items() if k not in ("text", "seq", "_first_seq")}
    return None


class _Status:
    def update(self, text: str) -> None:
        pass


class TurnEventSink:
    """Map AgentSink calls to frames. Subclasses own routing and delivery."""

    wants_stream = True
    handles_max_turns_ui = True

    def __init__(self, *, seq_buffer_size: int = 500) -> None:
        self.recording = False
        self._events: list[dict[str, Any]] = []
        self._meta: dict[str, Any] | None = None
        self._chunks: list[str] = []
        self._seq: int = 0
        self._seq_ring: deque[dict[str, Any]] = deque(maxlen=max(32, int(seq_buffer_size or 500)))

    @property
    def latest_seq(self) -> int:
        return self._seq

    def stamp_seq(self, frame: dict[str, Any]) -> dict[str, Any]:
        """Assign a monotonically increasing per-sink sequence number and retain
        a bounded copy for weak-network incremental reconnect (`resume_from`)."""
        self._seq += 1
        stamped = {**frame, "seq": self._seq}
        meta = delta_metadata(stamped)
        if meta is not None and self._seq_ring:
            tail = self._seq_ring[-1]
            if delta_metadata(tail) == meta and len(tail.get("text", "")) + len(stamped["text"]) <= 8192:
                tail["text"] = tail["text"] + stamped["text"]
                tail["seq"] = self._seq
                return stamped
        entry = dict(stamped)
        entry["_first_seq"] = self._seq
        self._seq_ring.append(entry)
        return stamped

    def events_since(self, last_seq: int) -> tuple[list[dict[str, Any]], bool]:
        """Return `(events, gap)` after `last_seq`.
        `gap=True` means `last_seq` fell out of the ring buffer or landed inside a
        coalesced text chunk (caller should send full `resumed` to avoid duplicate text)."""
        try:
            since = int(last_seq)
        except (TypeError, ValueError):
            return [], True
        if since < 0 or since > self._seq:
            return [], True
        if since == self._seq:
            return [], False
        if not self._seq_ring:
            return [], True
        oldest_first = int(self._seq_ring[0].get("_first_seq", self._seq_ring[0].get("seq", 0)))
        if since + 1 < oldest_first:
            return [], True
        out: list[dict[str, Any]] = []
        for ev in self._seq_ring:
            ev_seq = int(ev.get("seq", 0))
            if ev_seq <= since:
                continue
            ev_first = int(ev.get("_first_seq", ev_seq))
            if ev_first <= since < ev_seq:
                # Reconnect landed mid-coalesced delta; force clean full resume to avoid duplicate text.
                return [], True
            clean = {k: v for k, v in ev.items() if k != "_first_seq"}
            out.append(clean)
        return out, False

    def start_turn(self) -> None:
        self.end_turn()
        self.recording = True

    def end_turn(self) -> None:
        self.recording = False
        self._events.clear()
        self._meta = None
        self._chunks.clear()

    @property
    def turn_events(self) -> list[dict[str, Any]]:
        # A reconnect can read the tail while it is still growing.
        events = self._events.copy()
        if self._meta is not None:
            events.append({**self._meta, "text": "".join(self._chunks)})
        return events

    def _record(self, frame: dict[str, Any]) -> None:
        if not self.recording:
            return
        meta = delta_metadata(frame)
        if self._meta is not None and meta != self._meta:
            self._events.append({**self._meta, "text": "".join(self._chunks)})
            self._chunks.clear()
        self._meta = meta
        if meta is None:
            self._events.append(dict(frame))
        else:
            self._chunks.append(frame["text"])

    def _emit(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    def text_delta(self, text: str) -> None:
        self._emit({"type": "text_delta", "text": text})

    def text_block(self, text: str) -> None:
        # Non-streamed path (rare here): render identically to a delta.
        self._emit({"type": "text_delta", "text": text})

    def stream_end(self) -> None:
        self._emit({"type": "stream_end"})

    def phase(self, name: str) -> None:
        self._emit({"type": "phase", "name": name})

    def tool_start(self, name: str, tool_input: dict[str, Any], *, tool_use_id: str = "") -> None:
        self._emit({
            "type": "tool_start", "tool_use_id": tool_use_id, "name": name,
            "input": tool_input, "ts": time.time(),
        })

    def tool_result(self, name: str, output: str, is_error: bool, *, tool_use_id: str = "") -> None:
        self._emit({
            "type": "tool_result", "tool_use_id": tool_use_id, "name": name,
            "output": output, "is_error": is_error, "ts": time.time(),
        })

    def notice(self, message: str, *, level: str = "info") -> None:
        self._emit({"type": "notice", "message": message, "level": level, "ts": time.time()})

    @contextlib.contextmanager
    def thinking(self):
        self._emit({"type": "thinking", "on": True})
        try:
            yield _Status()
        finally:
            self._emit({"type": "thinking", "on": False})

    def reasoning_delta(self, text: str) -> None:
        self._emit({"type": "reasoning_delta", "text": text})

    def todos_updated(self, todos: list[dict[str, Any]]) -> None:
        self._emit({"type": "todos", "todos": todos})
