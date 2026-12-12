"""Read-only workbench views. Do not forward prompts, tool inputs or plugin settings."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ..telemetry import cache_reported

FIELDS = (
    "ts", "session_id", "model", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "cache_hint", "prefix_change", "ttft_ms", "latency_ms",
    "cost_usd", "cost_source", "kind", "category", "estimated_input",
)


def diagnostics(agent: Any, sid: str, *, totals_only: bool = False) -> dict:
    runtime = getattr(agent, "_cockpit", None)
    data = {"today": runtime.store.summary()["today"] if runtime else None,
            "session": agent.telemetry.snapshot()["session"], "id": sid}
    if totals_only:
        return data
    reports = list(reversed(agent.reports))
    current = agent.report
    if current:
        reports.insert(0, current.data)
    calls = runtime.store.recent_calls() if runtime else [
        {"kind": "model_error", "session_id": sid, "ts": report["ts"] + event["ms"] / 1000,
         "model": report["model"], "category": event["category"],
         "estimated_input": True, "input_tokens": event.get("input_tokens", 0)}
        for report in reports for event in report.get("events", []) if event["kind"] == "model_error"
    ]
    # Prefer the session log for the active ID, even when Cockpit is disabled.
    calls = [row for row in calls if row.get("session_id") != sid or row.get("kind") == "model_error"]
    calls.extend(dict(asdict(r), session_id=sid) for r in agent.telemetry.turns[-500:])
    calls.sort(key=lambda row: row.get("ts") or 0, reverse=True)
    data["calls"] = [{**{k: row.get(k) for k in FIELDS}, "cache_reported": cache_reported(row)}
                     for row in calls[:500]]
    data["reports"] = reports
    return data


def task_rows(managed: list, jobs: list, goals: list, watchers: list, alerts: list) -> list[dict]:
    by_id = {m["id"]: m for m in managed}
    schedules = {m["key"]: m for m in managed if m.get("owner") == "scheduler"}
    rows = []
    used = set()

    def add(kind, title, source, state, live=None, note=""):
        live = live or {}
        if live.get("id"):
            used.add(live["id"])
        if live.get("attention"):
            state = "waiting"
        elif live.get("busy"):
            state = "running"
        elif live.get("queued"):
            state = "queued"
        rows.append({"kind": kind, "title": title, "status": state, "detail": note,
                     "workspace": source.get("workspace") or live.get("workspace") or "",
                     "session_id": live.get("id") or source.get("session_id")})

    for goal in goals:
        add("goal", goal.get("title"), goal, goal.get("status"), by_id.get(goal.get("session_id")))
    for job in jobs:
        add("schedule", job.get("name"), job, job.get("last_status") or ("idle" if job.get("enabled") else "off"),
            schedules.get(job.get("id")), job.get("last_error"))
    latest = {a.get("watcher_id"): a for a in alerts}
    for rule in watchers:
        alert = latest.get(rule.get("id"), {})
        add("watcher", rule.get("name"), alert or rule,
            "alert" if alert else "idle" if rule.get("enabled", True) else "off",
            note=alert.get("summary", ""))
    for item in managed:
        if item["id"] not in used:
            add(item.get("owner") or "plugin", item.get("title"), item,
                "unread" if item.get("unread") else "idle", item)
    return rows
