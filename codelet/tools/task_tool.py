"""Task tool -- spawns a SubAgent.

The model invokes this to delegate a focused job to a subagent that runs in
an isolated context. Multiple Task calls in one assistant turn fan out
through the parent's existing parallel dispatcher (see agent_loop._dispatch_parallel).

Bound at agent-loop construction time because it needs the parent's config,
registry, client, depth, and skill index.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..subagent.runner import (
    EXPLORE_DEFAULT_TURN_CAP,
    MAX_SUBAGENT_DEPTH,
    PER_SUBAGENT_TURN_CAP,
    SubAgentSession,
    SubAgentSpec,
    infer_agent_type,
    normalize_effort,
)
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
        resume_id = str(params.get("resume") or "").strip()
        if resume_id:
            saved_map = getattr(self._parent, "_subagent_sessions", None)
            if isinstance(saved_map, dict) and resume_id in saved_map:
                return getattr(saved_map[resume_id], "agent_type", "worker") == "explore"
        return infer_agent_type(
            params.get("agent_type"),
            description=str(params.get("description") or ""),
            prompt=str(params.get("prompt") or ""),
            allowed_tools=params.get("allowed_tools") if isinstance(params.get("allowed_tools"), list) else None,
        ) == "explore"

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
        worker_turns = int(getattr(self._parent.config, "subagent_max_turns", PER_SUBAGENT_TURN_CAP))
        explore_turns = min(worker_turns, EXPLORE_DEFAULT_TURN_CAP)
        return (
            "Spawn a SubAgent in an isolated context (multiple calls run in parallel) and return a concise summary. "
            f"Use 'effort' (quick/standard/thorough) or 'max_turns' to size the step budget to task difficulty. "
            f"Defaults: explore={explore_turns}, worker={worker_turns} steps, max depth {max_depth}."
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
                    "enum": ["explore", "worker"],
                    "description": (
                        "Role preset: always pick 'explore' for read-only codebase search, audits, log triage, "
                        "or web/doc research (fast, slim prefix, parallel-safe); pick 'worker' for tasks that "
                        "edit files or run shell/tests."
                    ),
                },
                "effort": {
                    "type": "string",
                    "enum": ["quick", "standard", "thorough"],
                    "description": (
                        "Task difficulty / step-budget tier: 'quick' (12 explore / 18 worker steps for targeted lookups), "
                        "'standard' (default: 20 explore / 35 worker steps for routine audits or single-module edits), "
                        "'thorough' (35 explore / 60 worker steps with extended timeout for multi-file refactors or deep audits)."
                    ),
                },
                "allowed_tools": {"type": "array", "items": {"type": "string"}, "description": "Tool name whitelist."},
                "max_turns": {
                    "type": "integer",
                    "description": "Optional exact step cap override (1-100); takes precedence over 'effort' when specified.",
                },
                "timeout_seconds": {"type": "number", "description": "Soft timeout in seconds (0 = unlimited)."},
                "resume": {
                    "type": "string",
                    "description": (
                        "Optional agent_id from a prior task's metadata to continue that subagent's warm "
                        "context and KV cache instead of starting from scratch."
                    ),
                },
                "isolation": {
                    "type": "string",
                    "enum": ["shared", "worktree"],
                    "description": (
                        "Workspace isolation for 'worker' subagents: 'shared' (default) edits the active "
                        "workspace with per-file serialization; 'worktree' runs in a temporary detached git "
                        "worktree so parallel workers never conflict."
                    ),
                },
            },
            "required": ["description", "prompt"],
        }

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        description = (params.get("description") or "").strip() or "subagent"
        prompt = (params.get("prompt") or "").strip()
        if not prompt:
            return ToolResult(output="Error: 'prompt' is required.", is_error=True)

        allowed_tools_raw = params.get("allowed_tools")
        allowed_tools = (
            tuple(str(t) for t in allowed_tools_raw) if isinstance(allowed_tools_raw, list) else None
        )
        agent_type = infer_agent_type(
            params.get("agent_type"),
            description=description,
            prompt=prompt,
            allowed_tools=allowed_tools,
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

        resume_id = str(params.get("resume") or "").strip() or None
        isolation_raw = str(params.get("isolation") or "shared").strip().lower()
        isolation = "worktree" if isolation_raw == "worktree" else "shared"
        effort_raw = str(params.get("effort") or "").strip() or None
        effort = normalize_effort(effort_raw) if effort_raw else None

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
            resume=resume_id,
            isolation=isolation,
            effort=effort,
        )
        result = await session.run(spec)

        if result.depth_capped:
            return ToolResult(output=result.summary, is_error=True)

        extra_meta = ""
        if result.agent_id:
            extra_meta += f" agent_id={result.agent_id}"
        if effort and effort != "standard":
            extra_meta += f" effort={effort}"
        if result.resumed:
            extra_meta += " resumed=True"
        if result.worktree_path:
            extra_meta += f" worktree={result.worktree_path!r}"
        if result.timed_out:
            extra_meta += " timed_out=True"
        if result.max_turns_hit:
            extra_meta += " max_turns_hit=True"
        if result.cost_limit_hit:
            extra_meta += " cost_limit_hit=True"
        if result.error:
            extra_meta += f" partial_error={result.error!r}"
        effective_type = agent_type
        if result.resumed and result.agent_id:
            saved_map = getattr(self._parent, "_subagent_sessions", None)
            if isinstance(saved_map, dict) and result.agent_id in saved_map:
                effective_type = getattr(saved_map[result.agent_id], "agent_type", agent_type)
        meta = (
            f"\n\n---\n[subagent metadata] description={description!r} "
            f"agent_type={effective_type} turns={result.turns} "
            f"tools_used={result.tools_used} truncated={result.truncated}{extra_meta}"
        )
        # Only mark as error when the subagent failed with zero recovered work.
        failed_empty = bool(result.error and result.turns == 0 and not result.tools_used)
        return ToolResult(output=result.summary + meta, is_error=failed_empty)
