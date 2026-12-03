"""Tests for user-level scheduled tasks (Cron / Interval / One-shot) and startup_view settings."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codelet.scheduler import (
    UserScheduler,
    cron_matches,
    next_cron_time,
    parse_cron,
    prev_cron_time,
)
from codelet.tools.schedule_tool import ScheduleTaskTool


# ---------------------------------------------------------------------------
# Cron parser & matcher
# ---------------------------------------------------------------------------

def test_parse_and_match_cron_weekday_morning():
    mins, hours, doms, months, dows = parse_cron("30 9 * * 1-5")
    assert mins == {30}
    assert hours == {9}
    assert dows == {1, 2, 3, 4, 5}

    # 2026-12-07 is Monday
    mon = datetime(2026, 12, 7, 9, 30)
    sat = datetime(2026, 12, 5, 9, 30)
    assert cron_matches("30 9 * * 1-5", mon) is True
    assert cron_matches("30 9 * * 1-5", sat) is False

    nxt = next_cron_time("30 9 * * 1-5", datetime(2026, 12, 5, 10, 0))
    assert nxt == datetime(2026, 12, 7, 9, 30)

    prv = prev_cron_time("30 9 * * 1-5", datetime(2026, 12, 7, 10, 0))
    assert prv == datetime(2026, 12, 7, 9, 30)


def test_parse_cron_step_and_sunday_7():
    # 2026-12-06 is Sunday (weekday() == 6 -> cron dow 0/7)
    assert cron_matches("*/15 8-10 * * 7", datetime(2026, 12, 6, 8, 15)) is True
    assert cron_matches("*/15 8-10 * * 7", datetime(2026, 12, 6, 8, 16)) is False
    assert cron_matches("*/15 8-10 * * 7", datetime(2026, 12, 7, 8, 15)) is False


def test_parse_cron_invalid():
    with pytest.raises(ValueError):
        parse_cron("* * *")
    with pytest.raises(ValueError):
        parse_cron("60 9 * * *")
    with pytest.raises(ValueError):
        parse_cron("*/0 9 * * *")


# ---------------------------------------------------------------------------
# UserScheduler persistence, tick, missed-run catch-up, one-shot auto-disable
# ---------------------------------------------------------------------------

def test_scheduler_crud_and_persistence(tmp_path: Path):
    store_path = tmp_path / "schedules.json"
    sched = UserScheduler(path=store_path)

    job = sched.create_job(
        name="Morning Digest",
        kind="cron",
        expr="0 9 * * 1-5",
        prompt="Summarize yesterday's git commits.",
        workspace=str(tmp_path),
        mode="plan",
    )
    assert job.id
    assert job.enabled is True
    assert job.next_run_at > 0

    # Reload from disk
    sched2 = UserScheduler(path=store_path)
    jobs = sched2.list_jobs()
    assert len(jobs) == 1
    assert jobs[0]["name"] == "Morning Digest"
    assert jobs[0]["mode"] == "plan"

    # Toggle disable / enable
    updated = sched2.update_job(job.id, {"enabled": False})
    assert updated is not None
    assert updated.enabled is False
    assert updated.next_run_at == 0.0

    # Delete
    assert sched2.delete_job(job.id) is True
    assert sched2.list_jobs() == []


def test_scheduler_tick_interval_and_once(tmp_path: Path):
    fired: list[str] = []
    sched = UserScheduler(path=tmp_path / "schedules.json", on_fire=lambda j: fired.append(j.id))

    now = datetime(2026, 12, 3, 10, 0, 0)
    # Interval job created 1 hour before `now`
    j_int = sched.create_job(
        name="Hourly Ping",
        kind="interval",
        expr="3600",
        prompt="Check status",
        workspace=str(tmp_path),
    )
    j_int.created_at = (now - timedelta(hours=1)).timestamp()
    sched.save()

    # One-shot job due at 10:00
    j_once = sched.create_job(
        name="One-shot Reminder",
        kind="once",
        expr="2026-12-03 10:00",
        prompt="Remind me",
        workspace=str(tmp_path),
    )
    j_once.created_at = (now - timedelta(hours=1)).timestamp()
    sched.save()

    triggered = sched.tick(now=now + timedelta(seconds=5))
    assert len(triggered) == 2
    assert set(fired) == {j_int.id, j_once.id}

    # One-shot auto-disabled; interval advanced
    reloaded = {j["id"]: j for j in sched.list_jobs()}
    assert reloaded[j_once.id]["enabled"] is False
    assert reloaded[j_once.id]["next_run_at"] == 0.0
    assert reloaded[j_int.id]["enabled"] is True
    assert reloaded[j_int.id]["last_run_at"] == (now + timedelta(seconds=5)).timestamp()


def test_scheduler_missed_grace_window(tmp_path: Path):
    fired: list[str] = []
    sched = UserScheduler(path=tmp_path / "schedules.json", on_fire=lambda j: fired.append(j.id))

    job = sched.create_job(
        name="Wake Catchup",
        kind="cron",
        expr="0 9 * * *",
        prompt="Morning report",
        workspace=str(tmp_path),
        missed_grace_minutes=60,
    )
    # Created the day before; missed 09:00, machine wakes up at 09:30 -> within 60 min grace -> fires!
    job.created_at = datetime(2026, 12, 2, 8, 0).timestamp()
    sched.save()
    res1 = sched.tick(now=datetime(2026, 12, 3, 9, 30))
    assert len(res1) == 1
    assert fired == [job.id]

    # Missed 09:00, machine wakes up at 11:30 -> past 60 min grace -> does not fire!
    job2 = sched.create_job(
        name="Too Late",
        kind="cron",
        expr="0 9 * * *",
        prompt="Too late report",
        workspace=str(tmp_path),
        missed_grace_minutes=60,
    )
    job2.created_at = datetime(2026, 12, 2, 8, 0).timestamp()
    sched.save()
    res2 = sched.tick(now=datetime(2026, 12, 3, 11, 30))
    assert len(res2) == 0
    assert fired == [job.id]


def test_scheduler_run_now(tmp_path: Path):
    fired: list[str] = []
    sched = UserScheduler(path=tmp_path / "schedules.json", on_fire=lambda j: fired.append(j.id))
    job = sched.create_job(
        name="Manual Run",
        kind="cron",
        expr="0 9 * * *",
        prompt="Run now",
        workspace=str(tmp_path),
    )
    ran = sched.run_now(job.id)
    assert ran is not None
    assert fired == [job.id]
    assert ran.last_status == "running"


# ---------------------------------------------------------------------------
# ScheduleTaskTool
# ---------------------------------------------------------------------------

def test_schedule_task_tool_actions(tmp_path: Path):
    fired: list[str] = []
    sched = UserScheduler(path=tmp_path / "schedules.json", on_fire=lambda j: fired.append(j.id))
    tool = ScheduleTaskTool(scheduler=sched)

    assert tool.is_read_only({"action": "list"}) is True
    assert tool.is_read_only({"action": "create"}) is False

    r_empty = tool.execute({"action": "list"})
    assert not r_empty.is_error
    assert "No scheduled tasks" in r_empty.output

    r_create = tool.execute({
        "action": "create",
        "name": "Drink Water",
        "kind": "once",
        "delay_minutes": 15,
        "prompt": "Remind me to drink water",
    })
    assert not r_create.is_error
    jobs = sched.list_jobs()
    assert len(jobs) == 1
    jid = jobs[0]["id"]

    r_list = tool.execute({"action": "list"})
    assert "Drink Water" in r_list.output

    r_toggle = tool.execute({"action": "toggle", "job_id": jid, "enabled": False})
    assert not r_toggle.is_error
    assert sched.get_job(jid).enabled is False

    r_run = tool.execute({"action": "run_now", "job_id": jid})
    assert not r_run.is_error
    assert fired == [jid]

    r_del = tool.execute({"action": "delete", "job_id": jid})
    assert not r_del.is_error
    assert sched.list_jobs() == []


# ---------------------------------------------------------------------------
# Web REST API: /api/schedules + startup_view in /api/settings/general & /api/sessions
# ---------------------------------------------------------------------------

def test_web_api_schedules_and_startup_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from codelet import scheduler as sched_mod
    from codelet.web import server as srv_mod

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)
    monkeypatch.setattr(sched_mod, "DEFAULT_SCHEDULES_PATH", tmp_path / "schedules.json")

    app = srv_mod.create_app()
    client = TestClient(app)

    # 1. Default startup_view is last_session
    r_sess = client.get("/api/sessions")
    assert r_sess.status_code == 200
    assert r_sess.json()["startup_view"] == "last_session"

    # 2. Switch startup_view to home
    r_gen = client.post("/api/settings/general", json={"startup_view": "home"})
    assert r_gen.status_code == 200
    assert r_gen.json()["ok"] is True
    assert r_gen.json()["general"]["startup_view"] == "home"

    r_sess2 = client.get("/api/sessions")
    assert r_sess2.json()["startup_view"] == "home"

    # 3. Schedules REST CRUD
    r_list0 = client.get("/api/schedules")
    assert r_list0.status_code == 200
    assert r_list0.json()["jobs"] == []
    assert r_list0.json()["plugin_jobs"] == []

    from codelet.plugins.app import AppContext

    host = srv_mod.get_app_host()
    ctx = AppContext(host, "demo", tmp_path, {})
    assert ctx.has("app_schedule_view")

    def broken():
        raise RuntimeError("provider failure")

    ctx.register_schedule_view(broken)
    ctx.register_schedule_view(lambda: {"not": "a list"})
    row = {
        "id": "nightly", "name": " Nightly\x00 ", "expr": "nightly", "enabled": True,
        "next_run_at": float("nan"), "last_status": "ok", "last_run_at": 1700000000,
        "owner": "spoofed", "read_only": False, "prompt": "do not expose",
    }
    ctx.register_schedule_view(lambda: [None, {}, dict(row, enabled="false"), row, row])
    host.running["demo"] = {"ctx": ctx}
    data = client.get("/api/schedules").json()
    assert data["jobs"] == []
    assert data["plugin_jobs"] == [{
        "id": "plugin:demo:nightly", "name": "Nightly", "expr": "nightly", "enabled": True,
        "next_run_at": None, "last_status": "ok", "last_run_at": 1700000000,
        "owner": "demo", "read_only": True,
    }]
    url = "/api/schedules/plugin:demo:nightly"
    assert client.patch(url, json={"enabled": False}).status_code == 404
    assert client.post(url + "/run").status_code == 404
    assert client.delete(url).status_code == 404
    assert not (tmp_path / "schedules.json").exists()
    host.stop("demo", forget=False)
    assert client.get("/api/schedules").json()["plugin_jobs"] == []

    r_create = client.post("/api/schedules", json={
        "name": "API Cron Job",
        "kind": "cron",
        "expr": "0 8 * * *",
        "prompt": "Daily standup summary",
        "mode": "plan",
    })
    assert r_create.status_code == 200
    body = r_create.json()
    assert body["ok"] is True
    jid = body["job"]["id"]
    assert len(body["jobs"]) == 1

    r_patch = client.patch(f"/api/schedules/{jid}", json={"enabled": False})
    assert r_patch.status_code == 200
    assert r_patch.json()["job"]["enabled"] is False

    r_del = client.delete(f"/api/schedules/{jid}")
    assert r_del.status_code == 200
    assert r_del.json()["jobs"] == []
