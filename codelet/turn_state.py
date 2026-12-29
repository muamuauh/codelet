"""Per-turn transient state for `AgentLoop`.

Consolidates the 20+ turn-scoped fields that previously lived directly as loose
attributes on `AgentLoop` into one dataclass with an explicit `reset()` lifecycle.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TurnState:
    """Mutable state belonging strictly to a single user turn."""

    transient_note: str = ""
    todo_reminder: str | None = None
    user_idx: int | None = None
    user_goal: str = ""
    effort_override: str | None = None
    step_effort_override: str | None = None
    readonly_probe_rounds: int = 0
    checkpoint_created: bool = False
    supervisor_denies: int = 0
    supervisor_consec_denies: int = 0
    supervisor_calls: int = 0
    last_checkpoint: dict[str, Any] | None = None
    last_edited_files: list[str] = field(default_factory=list)
    last_ran_tests: bool = False
    last_turn_tool_calls: int = 0
    last_turn_final_text: str = ""
    last_turn_cost_usd: float = 0.0
    last_turn_duration_ms: float = 0.0
    last_cost_limit_hit: bool = False
    last_max_turns_hit: bool = False
    last_stop_reason: str = "done"
    last_open_todos: int = 0
    last_auto_continues: int = 0

    def reset_for_turn(self, *, user_goal: str = "", user_idx: int | None = None) -> None:
        """Reset all per-turn counters and flags at the start of a user turn."""
        self.todo_reminder = None
        self.user_idx = user_idx
        self.user_goal = user_goal
        self.effort_override = None
        self.step_effort_override = None
        self.readonly_probe_rounds = 0
        self.checkpoint_created = False
        self.supervisor_denies = 0
        self.supervisor_consec_denies = 0
        self.supervisor_calls = 0
        self.last_checkpoint = None
        self.last_edited_files = []
        self.last_ran_tests = False
        self.last_turn_tool_calls = 0
        self.last_turn_final_text = ""
        self.last_turn_cost_usd = 0.0
        self.last_turn_duration_ms = 0.0
        self.last_cost_limit_hit = False
        self.last_max_turns_hit = False
        self.last_stop_reason = "done"
        self.last_open_todos = 0
        self.last_auto_continues = 0

    def clear_transient(self) -> None:
        """Clear transient prompt-injection buffers once a turn ends."""
        self.transient_note = ""
        self.todo_reminder = None
        self.user_idx = None
