"""Interactive Plan Mode transition tools (`enter_plan_mode`, `exit_plan_mode`).

Aligned with Claude Code's `EnterPlanMode` / `ExitPlanMode` workflow:
- `enter_plan_mode`: lets the model voluntarily switch the session into read-only
  PLAN mode before making complex/ambiguous changes, recording the previous mode
  so approval restores it seamlessly without invalidating the cached prompt prefix.
- `exit_plan_mode`: publishes the concrete Markdown implementation plan to the UI
  and suspends for an interactive approval card. Approving unlocks writes and
  restores the execution mode *within the same turn*, so the model starts editing
  immediately without forcing the user to type "execute" / "继续".
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import Tool, ToolResult

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


def format_plan_approval_result(
    decision: str,
    *,
    target_mode: str = "auto",
    feedback: str = "",
) -> str:
    """Format the user's decision on `exit_plan_mode` into a crisp tool_result."""
    dec = (decision or "reject").strip().lower()
    note = (feedback or "").strip()
    if dec == "approve":
        mode_lbl = (target_mode or "auto").strip().upper()
        extra = f"\n\nAdditional user guidance to incorporate:\n{note}" if note else ""
        return (
            f"[Plan approved — switched to {mode_lbl} mode] "
            "Write and shell tools are now enabled in this turn (superseding any earlier "
            "PLAN or read-only restriction). Begin implementing the approved plan immediately "
            "without asking for further confirmation."
            f"{extra}"
        )
    if dec == "revise":
        extra = note or "Please refine the plan based on the user's feedback."
        return (
            "[Plan revision requested — still in PLAN mode (read-only)] "
            f"The user requested changes to your plan:\n{extra}\n\n"
            "Inspect any additional files if needed, update the plan accordingly, and call "
            "`exit_plan_mode` again with the revised plan."
        )
    extra = f"\nUser note: {note}" if note else ""
    return (
        "[Plan not approved — staying in PLAN mode (read-only)] "
        "Do not modify files yet. Acknowledge briefly and wait for the user's next instruction."
        f"{extra}"
    )


class EnterPlanModeTool(Tool):
    read_only = True

    def __init__(self, parent: "AgentLoop") -> None:
        self._parent = parent

    @property
    def name(self) -> str:
        return "enter_plan_mode"

    @property
    def description(self) -> str:
        return (
            "Voluntarily enter read-only PLAN mode before making complex, multi-file, "
            "or architecturally ambiguous changes. Inspect the codebase, optionally ask "
            "clarifying questions via `ask_user_question`, and call `exit_plan_mode` "
            "with your final plan so the user can approve and unlock execution in one click."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Concise 1-sentence reason for planning before editing.",
                },
            },
            "required": [],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        reason = str(params.get("reason") or "").strip()
        msg = self._parent.enter_plan_mode(reason=reason)
        return ToolResult(output=msg)


class ExitPlanModeTool(Tool):
    read_only = True  # Must be callable in PLAN mode and read-only planning turns.

    def __init__(self, parent: "AgentLoop") -> None:
        self._parent = parent

    @property
    def name(self) -> str:
        return "exit_plan_mode"

    @property
    def description(self) -> str:
        return (
            "Submit a finalized, structured Markdown implementation plan for interactive "
            "user approval and exit PLAN mode. When the user clicks Approve, write tools "
            "unlock immediately in the same turn so you can begin executing right away. "
            "If the user requests revisions, stay in PLAN mode, refine the plan, and call "
            "`exit_plan_mode` again."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short descriptive title for the plan.",
                },
                "plan": {
                    "type": "string",
                    "description": (
                        "Complete, concrete Markdown implementation plan (target files, "
                        "ordered steps, risks/trade-offs, and verification steps)."
                    ),
                },
                "summary": {
                    "type": "string",
                    "description": "Optional 1-2 sentence executive summary shown on the approval card.",
                },
            },
            "required": ["title", "plan"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        title = str(params.get("title") or "").strip()
        plan = str(params.get("plan") or "").strip()
        if not plan:
            return ToolResult(output="Error: 'plan' must be a non-empty Markdown plan.", is_error=True)
        summary = str(params.get("summary") or "").strip()
        res = self._parent.exit_plan_mode_sync(title=title or "Implementation Plan", plan=plan, summary=summary)
        return ToolResult(output=res)

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        title = str(params.get("title") or "").strip()
        plan = str(params.get("plan") or "").strip()
        if not plan:
            return ToolResult(output="Error: 'plan' must be a non-empty Markdown plan.", is_error=True)
        summary = str(params.get("summary") or "").strip()
        res = await self._parent.exit_plan_mode(title=title or "Implementation Plan", plan=plan, summary=summary)
        return ToolResult(output=res)
