"""Task tool -- spawns a SubAgent.

The model invokes this to delegate a focused job to a subagent that runs in
an isolated context. Multiple Task calls in one assistant turn fan out
through the parent's existing parallel dispatcher (see agent_loop._dispatch_parallel).

Bound at agent-loop construction time because it needs the parent's config,
registry, client, depth, and skill index.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..subagent.runner import MAX_SUBAGENT_DEPTH, SubAgentSession, SubAgentSpec
from .base import Tool, ToolResult

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


class TaskTool(Tool):
    def is_read_only(self, params: dict[str, Any]) -> bool:
        # A subagent inherits the parent's config, so under PLAN it is read-only
        # too. A read-only *turn* is the parent loop's state and does not reach
        # the child, so outside PLAN a subagent counts as writing.
        from ..config import PermissionMode
        return self._parent.config.permission_mode == PermissionMode.PLAN

    def __init__(self, parent: "AgentLoop") -> None:
        # Store the parent reference; we read its current depth + registry
        # at execute time so depth is always fresh.
        self._parent = parent

    @property
    def name(self) -> str:
        return "task"

    @property
    def description(self) -> str:
        max_depth = int(getattr(self._parent.config, "subagent_max_depth", MAX_SUBAGENT_DEPTH))
        max_turns = int(getattr(self._parent.config, "subagent_max_turns", 20))
        return (
            "Spawn a SubAgent to handle a focused task in an isolated context. "
            "Multiple Task calls in one turn run in parallel. The subagent "
            "returns a single concise summary string. Use this for: research "
            "across many files, repetitive analysis you'd otherwise loop, or "
            "any subtask whose intermediate state would clutter the main "
            f"context. Defaults: up to {max_turns} tool steps per subagent, "
            f"recursion capped at depth {max_depth}."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "Short label for this subagent (3-7 words).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained task description; the subagent has no parent context.",
                },
                "agent_type": {
                    "type": "string",
                    "description": "Optional role hint (e.g. 'researcher', 'reviewer'). Default: general.",
                },
                "allowed_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional whitelist of tool names; defaults to all parent tools.",
                },
                "max_turns": {
                    "type": "integer",
                    "description": "Optional per-subagent step cap override (defaults to settings.subagent_max_turns).",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Optional soft wall-clock timeout in seconds (defaults to 180s; 0 = unlimited).",
                },
            },
            "required": ["description", "prompt"],
        }

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        description = (params.get("description") or "").strip() or "subagent"
        prompt = (params.get("prompt") or "").strip()
        if not prompt:
            return ToolResult(output="Error: 'prompt' is required.", is_error=True)

        agent_type = (params.get("agent_type") or "general").strip() or "general"
        allowed_tools_raw = params.get("allowed_tools")
        allowed_tools = (
            tuple(str(t) for t in allowed_tools_raw) if isinstance(allowed_tools_raw, list) else None
        )
        max_turns_override: int | None = None
        if params.get("max_turns") is not None:
            try:
                max_turns_override = max(1, min(100, int(params["max_turns"])))
            except (TypeError, ValueError):
                max_turns_override = None

        timeout_override: float | None = None
        if params.get("timeout_seconds") is not None:
            try:
                timeout_override = max(0.0, min(1800.0, float(params["timeout_seconds"])))
            except (TypeError, ValueError):
                timeout_override = None

        session = SubAgentSession(
            parent_config=self._parent.config,
            parent_registry=self._parent.registry,
            client=self._parent.client,
            parent_depth=self._parent.context.depth,
            skill_index=self._parent.skill_index,
            console=self._parent.console,
            hook_runner=self._parent.hooks,
            telemetry=self._parent.telemetry,
            parent_loop=self._parent,
        )
        spec = SubAgentSpec(
            description=description,
            prompt=prompt,
            agent_type=agent_type,
            allowed_tools=allowed_tools,
            max_turns=max_turns_override,
            timeout_seconds=timeout_override,
        )
        result = await session.run(spec)

        if result.depth_capped:
            return ToolResult(output=result.summary, is_error=True)

        extra_meta = ""
        if result.timed_out:
            extra_meta += " timed_out=True"
        if result.error:
            extra_meta += f" partial_error={result.error!r}"
        meta = (
            f"\n\n---\n[subagent metadata] description={description!r} "
            f"agent_type={agent_type} turns={result.turns} "
            f"tools_used={result.tools_used} truncated={result.truncated}{extra_meta}"
        )
        # Only mark as error when the subagent failed with zero recovered work.
        failed_empty = bool(result.error and result.turns == 0 and not result.tools_used)
        return ToolResult(output=result.summary + meta, is_error=failed_empty)
