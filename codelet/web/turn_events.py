"""Shared wire events and replay boundaries for foreground and managed turns."""
from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


class _TurnExtras(TypedDict, total=False):
    report: dict[str, Any]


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
    if getattr(agent, "reports", None):
        frame["report"] = agent.reports[-1]
    return frame


def delta_metadata(frame: dict[str, Any]) -> dict[str, Any] | None:
    """Two adjacent text fragments may merge only when all other fields match."""
    if frame.get("type") in ("text_delta", "reasoning_delta") and isinstance(frame.get("text"), str):
        return {k: v for k, v in frame.items() if k != "text"}
    return None


class _Status:
    def update(self, text: str) -> None:
        pass


class TurnEventSink:
    """Map AgentSink calls to frames. Subclasses own routing and delivery."""

    wants_stream = True
    handles_max_turns_ui = True

    def __init__(self) -> None:
        self.recording = False
        self._events: list[dict[str, Any]] = []
        self._meta: dict[str, Any] | None = None
        self._chunks: list[str] = []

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
