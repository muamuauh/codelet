"""Task tool -- spawns a SubAgent.

The model invokes this to delegate a focused job to a subagent that runs in
an isolated context. Multiple Task calls in one assistant turn fan out
through the parent's existing parallel dispatcher (see agent_loop._dispatch_parallel).

Bound at agent-loop construction time because it needs the parent's config,
registry, client, depth, and skill index.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..subagent.runner import MAX_SUBAGENT_DEPTH, SubAgentSession, SubAgentSpec, normalize_agent_type
from .base import Tool, ToolResult

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


class TaskTool(Tool):
    def is_read_only(self, params: dict[str, Any]) -> bool:
        # `explore` subagents are strictly read-only presets, so they are safe
        # in PLAN mode and read-only turns. Under PLAN mode all subagents inherit
        # read-only config too.
        from ..config import PermissionMode
        if self._parent.config.permission_mode == PermissionMode.PLAN:
            return True
        return normalize_agent_type(params.get("agent_type")) == "explore"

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
            "Spawn a SubAgent in an isolated context (multiple calls run in parallel) and return a concise summary. "
            f"Use for broad exploration or heavy log/file analysis. Defaults: {max_turns} steps, max depth {max_depth}."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "Short task label (3-7 words)."},
                "prompt": {"type": "string", "description": "Self-contained task prompt (no parent context)."},
                "agent_type": {
                    "type": "string",
                    "description": "Preset role: 'explore' (read-only search/read, fast slim prefix) or 'worker' (read-write + shell, default).",
                },
                "allowed_tools": {"type": "array", "items": {"type": "string"}, "description": "Tool name whitelist."},
                "max_turns": {"type": "integer", "description": "Step cap override."},
                "timeout_seconds": {"type": "number", "description": "Soft timeout in seconds (0 = unlimited)."},
            },
            "required": ["description", "prompt"],
        }

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        description = (params.get("description") or "").strip() or "subagent"
        prompt = (params.get("prompt") or "").strip()
        if not prompt:
            return ToolResult(output="Error: 'prompt' is required.", is_error=True)

        agent_type = normalize_agent_type(params.get("agent_type"))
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

        from ..agent_loop import current_tool_use_id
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
            tool_use_id=current_tool_use_id(),
        )
        result = await session.run(spec)

        if result.depth_capped:
            return ToolResult(output=result.summary, is_error=True)

        extra_meta = ""
        if result.timed_out:
            extra_meta += " timed_out=True"
        if result.max_turns_hit:
            extra_meta += " max_turns_hit=True"
        if result.cost_limit_hit:
            extra_meta += " cost_limit_hit=True"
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
