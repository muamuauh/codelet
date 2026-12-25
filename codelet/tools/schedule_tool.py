"""Built-in `schedule_task` tool for creating and managing user Cron / reminder tasks."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any

from .. import workspace as _ws
from ..scheduler import UserScheduler
from .base import Tool, ToolResult


class ScheduleTaskTool(Tool):
    name = "schedule_task"
    deferred = True
    description = (
        "Create, list, toggle, delete, or immediately run persistent user scheduled tasks "
        "(5-field cron like '0 9 * * 1-5', fixed interval in seconds, or one-shot reminder). "
        "Tasks run automatically in a managed session even across restarts."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "toggle", "delete", "run_now"],
                "description": "Operation to perform.",
            },
            "job_id": {
                "type": "string",
                "description": "Target schedule id (required for toggle, delete, run_now).",
            },
            "name": {
                "type": "string",
                "description": "Short human-readable name for the task.",
            },
            "kind": {
                "type": "string",
                "enum": ["cron", "interval", "once"],
                "description": "Schedule type: 'cron' (5-field), 'interval' (seconds >= 60), or 'once' (ISO datetime or relative via delay_minutes).",
            },
            "expr": {
                "type": "string",
                "description": "Cron expression (e.g. '0 9 * * 1-5'), interval seconds (e.g. '1800'), or local ISO datetime ('2026-12-04 09:00').",
            },
            "delay_minutes": {
                "type": "number",
                "description": "Shortcut for kind='once': fire N minutes from now.",
            },
            "prompt": {
                "type": "string",
                "description": "Instruction sent to the agent when the schedule triggers.",
            },
            "mode": {
                "type": "string",
                "enum": ["auto", "plan", "normal", "ask"],
                "description": "Permission mode when running (default 'auto').",
            },
            "enabled": {
                "type": "boolean",
                "description": "Enable or disable the task (for create or toggle).",
            },
            "missed_grace_minutes": {
                "type": "integer",
                "description": "Catch-up window in minutes if the machine was asleep/closed (default 60).",
            },
        },
        "required": ["action"],
    }

    def __init__(self, scheduler: UserScheduler | None = None) -> None:
        self._scheduler = scheduler

    def _sched(self) -> UserScheduler:
        if self._scheduler is not None:
            return self._scheduler
        return UserScheduler()

    def is_read_only(self, params: dict[str, Any]) -> bool:
        return str((params or {}).get("action") or "").lower() == "list"

    def execute(self, params: dict[str, Any]) -> ToolResult:
        action = str((params or {}).get("action") or "").strip().lower()
        sched = self._sched()

        if action == "list":
            jobs = sched.list_jobs()
            if not jobs:
                return ToolResult(output="No scheduled tasks configured yet.")
            return ToolResult(output=json.dumps(jobs, ensure_ascii=False, indent=2))

        if action == "create":
            kind = str(params.get("kind") or "cron").strip().lower()
            expr = str(params.get("expr") or "").strip()
            if kind == "once" and not expr and params.get("delay_minutes") is not None:
                try:
                    mins = max(1.0, float(params["delay_minutes"]))
                    expr = (datetime.now() + timedelta(minutes=mins)).strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    return ToolResult(output="Invalid delay_minutes", is_error=True)
            try:
                job = sched.create_job(
                    name=str(params.get("name") or ""),
                    kind=kind,
                    expr=expr,
                    prompt=str(params.get("prompt") or ""),
                    workspace=str(_ws.current()),
                    mode=str(params.get("mode") or "auto"),
                    enabled=bool(params.get("enabled", True)),
                    missed_grace_minutes=int(params.get("missed_grace_minutes", 60)),
                )
            except ValueError as exc:
                return ToolResult(output=f"Failed to create schedule: {exc}", is_error=True)
            nxt = datetime.fromtimestamp(job.next_run_at).strftime("%Y-%m-%d %H:%M") if job.next_run_at else "n/a"
            return ToolResult(
                output=f"Created schedule '{job.name}' (id={job.id}, {job.kind}={job.expr}, next={nxt})."
            )

        jid = str(params.get("job_id") or "").strip()
        if not jid:
            return ToolResult(output="job_id is required for this action.", is_error=True)

        if action == "toggle":
            cur = sched.get_job(jid)
            if cur is None:
                return ToolResult(output=f"Schedule not found: {jid}", is_error=True)
            want = bool(params["enabled"]) if "enabled" in params else (not cur.enabled)
            job = sched.update_job(jid, {"enabled": want})
            return ToolResult(output=f"Schedule '{job.name}' ({jid}) is now {'enabled' if job.enabled else 'paused'}.")

        if action == "delete":
            ok = sched.delete_job(jid)
            if not ok:
                return ToolResult(output=f"Schedule not found: {jid}", is_error=True)
            return ToolResult(output=f"Deleted schedule {jid}.")

        if action == "run_now":
            job = sched.run_now(jid)
            if job is None:
                return ToolResult(output=f"Schedule not found: {jid}", is_error=True)
            return ToolResult(output=f"Triggered schedule '{job.name}' ({jid}) immediately.")

        return ToolResult(output=f"Unknown action: {action}", is_error=True)
