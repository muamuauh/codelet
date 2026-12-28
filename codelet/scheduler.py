"""User-level Cron / Interval / One-shot scheduler for codelet.

Zero external dependencies: implements standard 5-field cron parsing, persistent
JSON storage (`~/.codelet/schedules.json`), missed-run grace window recovery,
and optional Windows Task Scheduler wake sync (current-user, no admin needed).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid
from xml.sax.saxutils import escape as _xml_escape


DEFAULT_SCHEDULES_PATH = Path.home() / ".codelet" / "schedules.json"
DEFAULT_WAKE_STATE_PATH = Path.home() / ".codelet" / "wake_state.json"
WINDOWS_WAKE_TASK_NAME = "CodeletAutoWake"
DEFAULT_WAKE_LEAD_SECONDS = 60
DEFAULT_PLUGIN_GRACE_SECONDS = 1800

_CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def _parse_cron_field(expr: str, lo: int, hi: int, *, is_dow: bool = False) -> set[int]:
    """Parse one cron field supporting `*`, `*/n`, `a-b`, `a-b/n`, `a,b,c`."""
    out: set[int] = set()
    raw = (expr or "").strip()
    if not raw:
        raise ValueError("empty cron field")
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"invalid step: {step_s}")
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            start, end = int(a_s), int(b_s)
        else:
            val = int(base)
            start, end = val, val
        if is_dow:
            if start == 7 and end == 7:
                start, end = 0, 0
            elif start == 7:
                start = 0
        if start < lo or end > (7 if is_dow else hi) or start > end:
            raise ValueError(f"out of range '{part}' for [{lo}, {hi}]")
        for v in range(start, end + 1, step):
            out.add(0 if (is_dow and v == 7) else v)
    if not out:
        raise ValueError(f"no values in cron field '{expr}'")
    return out


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Parse a 5-field cron expression `(min, hour, dom, month, dow)`."""
    s = (expr or "").strip()
    s = _CRON_ALIASES.get(s.lower(), s)
    parts = s.split()
    if len(parts) != 5:
        raise ValueError(f"cron must have 5 fields (min hour dom month dow), got: {expr!r}")
    mins = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    dows = _parse_cron_field(parts[4], 0, 6, is_dow=True)
    return mins, hours, doms, months, dows


def cron_matches(expr: str, dt: datetime) -> bool:
    mins, hours, doms, months, dows = parse_cron(expr)
    # Python weekday(): Monday=0..Sunday=6 -> cron dow: Sunday=0..Saturday=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        dt.minute in mins
        and dt.hour in hours
        and dt.day in doms
        and dt.month in months
        and cron_dow in dows
    )


def next_cron_time(expr: str, after: datetime | None = None) -> datetime | None:
    """Compute the next local datetime strictly after `after` matching `expr`."""
    mins, hours, doms, months, dows = parse_cron(expr)
    cur = (after or datetime.now()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Search up to 366 days ahead (fast-forwarding months/days/hours).
    limit = cur + timedelta(days=366)
    while cur <= limit:
        if cur.month not in months:
            if cur.month == 12:
                cur = cur.replace(year=cur.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cur = cur.replace(month=cur.month + 1, day=1, hour=0, minute=0)
            continue
        cron_dow = (cur.weekday() + 1) % 7
        if cur.day not in doms or cron_dow not in dows:
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in hours:
            cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        if cur.minute not in mins:
            cur = cur + timedelta(minutes=1)
            continue
        return cur
    return None


def prev_cron_time(expr: str, before: datetime, *, max_lookback_minutes: int = 120) -> datetime | None:
    """Return the most recent matching minute <= `before` within `max_lookback_minutes`."""
    mins, hours, doms, months, dows = parse_cron(expr)
    cur = before.replace(second=0, microsecond=0)
    steps = max(0, int(max_lookback_minutes))
    for _ in range(steps + 1):
        cron_dow = (cur.weekday() + 1) % 7
        if (
            cur.minute in mins
            and cur.hour in hours
            and cur.day in doms
            and cur.month in months
            and cron_dow in dows
        ):
            return cur
        cur -= timedelta(minutes=1)
    return None


def _parse_iso_local(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        # Support "YYYY-MM-DD HH:MM" and ISO-8601
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


@dataclass
class ScheduleJob:
    id: str
    name: str
    kind: str                       # "cron" | "interval" | "once"
    expr: str                       # cron expr | seconds | ISO datetime
    prompt: str
    workspace: str = ""
    mode: str = "auto"              # "auto" | "plan" | "normal" | "ask"
    enabled: bool = True
    missed_grace_minutes: int = 60
    created_at: float = field(default_factory=time.time)
    last_run_at: float = 0.0
    next_run_at: float = 0.0
    last_status: str = ""           # queued / running / waiting / ok / error / cancelled
    last_error: str = ""
    run_count: int = 0

    def compute_next_run(self, now: datetime | None = None) -> float:
        ref = now or datetime.now()
        if not self.enabled:
            return 0.0
        if self.kind == "cron":
            nxt = next_cron_time(self.expr, ref)
            return nxt.timestamp() if nxt else 0.0
        if self.kind == "interval":
            try:
                sec = max(60.0, float(self.expr))
            except (TypeError, ValueError):
                return 0.0
            base = self.last_run_at if self.last_run_at > 0 else ref.timestamp()
            nxt_ts = base + sec
            if nxt_ts <= ref.timestamp():
                nxt_ts = ref.timestamp() + sec
            return nxt_ts
        if self.kind == "once":
            dt = _parse_iso_local(self.expr)
            if dt is None:
                return 0.0
            ts = dt.timestamp()
            return ts if (self.last_run_at <= 0 and ts > ref.timestamp() - self.missed_grace_minutes * 60) else 0.0
        return 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ScheduleJob | None":
        if not isinstance(d, dict):
            return None
        jid = str(d.get("id") or "").strip()
        kind = str(d.get("kind") or "cron").strip().lower()
        expr = str(d.get("expr") or "").strip()
        prompt = str(d.get("prompt") or "").strip()
        if not jid or kind not in ("cron", "interval", "once") or not expr or not prompt:
            return None
        return cls(
            id=jid,
            name=str(d.get("name") or prompt[:36]).strip(),
            kind=kind,
            expr=expr,
            prompt=prompt,
            workspace=str(d.get("workspace") or "").strip(),
            mode=str(d.get("mode") or "auto").strip().lower(),
            enabled=bool(d.get("enabled", True)),
            missed_grace_minutes=max(0, min(1440, int(d.get("missed_grace_minutes", 60)))),
            created_at=float(d.get("created_at") or time.time()),
            last_run_at=float(d.get("last_run_at") or 0.0),
            next_run_at=float(d.get("next_run_at") or 0.0),
            last_status=str(d.get("last_status") or ""),
            last_error=str(d.get("last_error") or ""),
            run_count=int(d.get("run_count") or 0),
        )


def validate_schedule_spec(kind: str, expr: str) -> str | None:
    """Return error string if invalid, else None."""
    k = (kind or "").strip().lower()
    e = (expr or "").strip()
    if k == "cron":
        try:
            parse_cron(e)
            return None
        except ValueError as exc:
            return str(exc)
    if k == "interval":
        try:
            sec = float(e)
            if sec < 60:
                return "interval must be at least 60 seconds"
            return None
        except ValueError:
            return "interval must be a number of seconds (e.g. 1800)"
    if k == "once":
        if _parse_iso_local(e) is None:
            return "once time must be ISO format like '2026-12-04 09:00' or '2026-12-04T09:00'"
        return None
    return f"invalid kind: {kind!r} (expected cron | interval | once)"


class UserScheduler:
    """Persistent user schedule manager + lightweight ticker."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        on_fire: Callable[[ScheduleJob], None] | None = None,
    ) -> None:
        self.path = path or DEFAULT_SCHEDULES_PATH
        self._lock = threading.RLock()
        self._on_fire = on_fire
        self._jobs: dict[str, ScheduleJob] = {}
        self.load()

    def set_on_fire(self, cb: Callable[[ScheduleJob], None] | None) -> None:
        self._on_fire = cb

    def load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self._jobs.clear()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                # Preserve existing in-memory jobs on transient read/parse failure.
                return
            items = raw.get("jobs") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            now = datetime.now()
            loaded: dict[str, ScheduleJob] = {}
            for entry in items or []:
                job = ScheduleJob.from_dict(entry)
                if job is not None:
                    job.next_run_at = job.compute_next_run(now)
                    loaded[job.id] = job
            self._jobs = loaded

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "jobs": [j.to_dict() for j in self._jobs.values()]}
            fd, tmp = tempfile.mkstemp(prefix="schedules-", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                from .persistence.session import replace_with_retry
                replace_with_retry(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            now = datetime.now()
            out = []
            for j in sorted(self._jobs.values(), key=lambda x: x.created_at, reverse=True):
                j.next_run_at = j.compute_next_run(now)
                out.append(j.to_dict())
            return out

    def get_job(self, job_id: str) -> ScheduleJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def create_job(
        self,
        *,
        name: str,
        kind: str,
        expr: str,
        prompt: str,
        workspace: str = "",
        mode: str = "auto",
        enabled: bool = True,
        missed_grace_minutes: int = 60,
    ) -> ScheduleJob:
        err = validate_schedule_spec(kind, expr)
        if err:
            raise ValueError(err)
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise ValueError("prompt cannot be empty")
        clean_mode = (mode or "auto").strip().lower()
        if clean_mode not in ("auto", "plan", "normal", "ask"):
            clean_mode = "auto"
        now = datetime.now()
        job = ScheduleJob(
            id=f"sch-{uuid.uuid4().hex[:8]}",
            name=(name or clean_prompt[:36]).strip(),
            kind=kind.strip().lower(),
            expr=expr.strip(),
            prompt=clean_prompt,
            workspace=(workspace or "").strip(),
            mode=clean_mode,
            enabled=bool(enabled),
            missed_grace_minutes=max(0, min(1440, int(missed_grace_minutes))),
            created_at=now.timestamp(),
        )
        job.next_run_at = job.compute_next_run(now)
        with self._lock:
            self._jobs[job.id] = job
            self.save()
        return job

    def update_job(self, job_id: str, patch: dict[str, Any]) -> ScheduleJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            new_kind = str(patch.get("kind", job.kind)).strip().lower()
            new_expr = str(patch.get("expr", job.expr)).strip()
            if "kind" in patch or "expr" in patch:
                err = validate_schedule_spec(new_kind, new_expr)
                if err:
                    raise ValueError(err)
                job.kind = new_kind
                job.expr = new_expr
            if "name" in patch and str(patch["name"]).strip():
                job.name = str(patch["name"]).strip()
            if "prompt" in patch and str(patch["prompt"]).strip():
                job.prompt = str(patch["prompt"]).strip()
            if "workspace" in patch:
                job.workspace = str(patch["workspace"] or "").strip()
            if "mode" in patch:
                m = str(patch["mode"] or "auto").strip().lower()
                if m in ("auto", "plan", "normal", "ask"):
                    job.mode = m
            if "enabled" in patch:
                job.enabled = bool(patch["enabled"])
            if "missed_grace_minutes" in patch:
                job.missed_grace_minutes = max(0, min(1440, int(patch["missed_grace_minutes"])))
            job.next_run_at = job.compute_next_run(datetime.now())
            self.save()
            return job

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            if job_id not in self._jobs:
                return False
            del self._jobs[job_id]
            self.save()
            return True

    def run_now(self, job_id: str) -> ScheduleJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            now_ts = time.time()
            job.last_run_at = now_ts
            job.run_count += 1
            job.last_status = "running"
            job.last_error = ""
            job.next_run_at = job.compute_next_run(datetime.fromtimestamp(now_ts))
            self.save()
        if self._on_fire is not None:
            try:
                self._on_fire(job)
            except Exception as exc:
                self.mark_result(job.id, ok=False, error=str(exc))
        return job

    def mark_result(self, job_id: str, *, ok: bool, error: str = "") -> None:
        self.mark_status(job_id, "ok" if ok else "error", error=error)

    def mark_status(self, job_id: str, status: str, *, run_count: int | None = None,
                    error: str = "") -> None:
        """A late completion must not overwrite the state of a newer run."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or (run_count is not None and job.run_count != run_count):
                return
            job.last_status = status
            job.last_error = error[:300]
            self.save()

    def _is_due(self, job: ScheduleJob, now: datetime) -> bool:
        if not job.enabled:
            return False
        now_ts = now.timestamp()
        grace_sec = max(0, job.missed_grace_minutes) * 60

        if job.kind == "cron":
            prev_dt = prev_cron_time(job.expr, now, max_lookback_minutes=max(1, job.missed_grace_minutes))
            if prev_dt is None:
                return False
            due_ts = prev_dt.timestamp()
            # Never fire for a slot earlier than the job's creation time, or already run.
            if due_ts < job.created_at - 5:
                return False
            return job.last_run_at < due_ts

        if job.kind == "interval":
            try:
                sec = max(60.0, float(job.expr))
            except (TypeError, ValueError):
                return False
            base = job.last_run_at if job.last_run_at > 0 else job.created_at
            return (now_ts - base) >= sec

        if job.kind == "once":
            if job.last_run_at > 0:
                return False
            dt = _parse_iso_local(job.expr)
            if dt is None:
                return False
            due_ts = dt.timestamp()
            return due_ts <= now_ts <= (due_ts + max(60, grace_sec))

        return False

    def tick(self, now: datetime | None = None) -> list[ScheduleJob]:
        """Evaluate all jobs, mark due ones as triggered, and invoke `on_fire`."""
        cur = now or datetime.now()
        due: list[ScheduleJob] = []
        with self._lock:
            changed = False
            for job in self._jobs.values():
                if self._is_due(job, cur):
                    job.last_run_at = cur.timestamp()
                    job.run_count += 1
                    job.last_status = "running"
                    job.last_error = ""
                    if job.kind == "once":
                        job.enabled = False
                    job.next_run_at = job.compute_next_run(cur)
                    due.append(job)
                    changed = True
            if changed:
                self.save()

        for job in due:
            if self._on_fire is not None:
                try:
                    self._on_fire(job)
                except Exception as exc:
                    self.mark_result(job.id, ok=False, error=str(exc))
        return due


def _finite_timestamp(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _load_user_jobs_from_disk(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or DEFAULT_SCHEDULES_PATH
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw.get("jobs", []) if isinstance(raw, dict) else []
    return [item for item in items if isinstance(item, dict)]


def collect_upcoming_wake_targets(
    user_jobs: list[Any] | None = None,
    plugin_jobs: list[dict[str, Any]] | None = None,
    *,
    now: float | None = None,
    default_plugin_grace_seconds: int = DEFAULT_PLUGIN_GRACE_SECONDS,
) -> list[dict[str, Any]]:
    """Merge enabled user schedules and app-plugin schedules into normalized wake targets."""
    now_ts = float(now if now is not None else time.time())
    now_dt = datetime.fromtimestamp(now_ts)
    targets: list[dict[str, Any]] = []

    for raw in user_jobs or []:
        if isinstance(raw, ScheduleJob):
            enabled = bool(raw.enabled)
            if not enabled:
                continue
            next_ts = _finite_timestamp(raw.next_run_at)
            if next_ts is None:
                next_ts = _finite_timestamp(raw.compute_next_run(now_dt))
            grace_sec = max(60, int(raw.missed_grace_minutes or 60) * 60)
            tid = str(raw.id)
            name = str(raw.name)
        elif isinstance(raw, dict):
            if not raw.get("enabled", False):
                continue
            next_ts = _finite_timestamp(raw.get("next_run_at"))
            if next_ts is None:
                try:
                    job_obj = ScheduleJob.from_dict(raw)
                    next_ts = _finite_timestamp(job_obj.compute_next_run(now_dt))
                except Exception:
                    next_ts = None
            grace_sec = max(60, int(raw.get("missed_grace_minutes") or 60) * 60)
            tid = str(raw.get("id") or "")
            name = str(raw.get("name") or tid)
        else:
            continue
        if next_ts is None or (next_ts + grace_sec) < now_ts:
            continue
        targets.append({
            "id": tid,
            "source": "user",
            "owner": "scheduler",
            "name": name,
            "next_run_at": next_ts,
            "grace_seconds": grace_sec,
        })

    for row in plugin_jobs or []:
        if not isinstance(row, dict) or row.get("enabled") is not True:
            continue
        next_ts = _finite_timestamp(row.get("next_run_at"))
        if next_ts is None:
            continue
        raw_grace = row.get("grace_seconds")
        grace_sec = (
            max(60, int(raw_grace))
            if type(raw_grace) in (int, float) and math.isfinite(raw_grace) and raw_grace > 0
            else max(60, int(default_plugin_grace_seconds))
        )
        if (next_ts + grace_sec) < now_ts:
            continue
        targets.append({
            "id": str(row.get("id") or ""),
            "source": "plugin",
            "owner": str(row.get("owner") or "plugin"),
            "name": str(row.get("name") or row.get("id") or ""),
            "next_run_at": next_ts,
            "grace_seconds": grace_sec,
        })

    targets.sort(key=lambda t: (t["next_run_at"], t["id"]))
    return targets


def compute_next_wake_time(
    targets: list[dict[str, Any]],
    *,
    now: float | None = None,
    lead_seconds: int = DEFAULT_WAKE_LEAD_SECONDS,
) -> float | None:
    """Return the exact epoch second when Windows should wake codelet for the earliest upcoming target."""
    now_ts = float(now if now is not None else time.time())
    lead = max(0, int(lead_seconds))
    upcoming = [t for t in targets if _finite_timestamp(t.get("next_run_at")) is not None and float(t["next_run_at"]) > now_ts]
    if not upcoming:
        return None
    earliest_ts = min(float(t["next_run_at"]) for t in upcoming)
    wake_ts = max(now_ts + 15.0, earliest_ts - lead)
    return float(math.floor(wake_ts))


def write_wake_state(
    targets: list[dict[str, Any]],
    next_wake_at: float | None,
    *,
    enabled: bool,
    lead_seconds: int = DEFAULT_WAKE_LEAD_SECONDS,
    path: Path | None = None,
    now: float | None = None,
) -> Path:
    """Persist upcoming wake targets atomically for Electron's `--wake-check` preflight."""
    dst = path or DEFAULT_WAKE_STATE_PATH
    dst.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "enabled": bool(enabled),
        "updated_at": float(now if now is not None else time.time()),
        "lead_seconds": max(0, int(lead_seconds)),
        "next_wake_at": float(next_wake_at) if next_wake_at is not None else None,
        "targets": targets if enabled else [],
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".wake-state-", suffix=".tmp", dir=str(dst.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dst


def build_windows_wake_task_xml(
    exe_path: str,
    wake_dt: datetime,
    *,
    arguments: str = "--hidden --wake-check",
) -> str:
    """Build a locale-independent Windows Task Scheduler XML definition for one-shot wake."""
    start_boundary = wake_dt.strftime("%Y-%m-%dT%H:%M:%S")
    cmd_xml = _xml_escape(str(exe_path))
    args_xml = _xml_escape(str(arguments))
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Precise one-shot wake trigger for codelet scheduled tasks.</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <TimeTrigger>\n"
        f"      <StartBoundary>{start_boundary}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </TimeTrigger>\n"
        "  </Triggers>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        "  <Actions Context=\"Author\">\n"
        "    <Exec>\n"
        f"      <Command>{cmd_xml}</Command>\n"
        f"      <Arguments>{args_xml}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _delete_windows_wake_task() -> bool:
    res = subprocess.run(
        ["schtasks", "/Delete", "/TN", WINDOWS_WAKE_TASK_NAME, "/F"],
        capture_output=True, text=True, timeout=10,
    )
    return res.returncode == 0


def sync_windows_wake_task(
    enabled: bool,
    exe_path: str | None = None,
    *,
    user_jobs: list[Any] | None = None,
    plugin_jobs: list[dict[str, Any]] | None = None,
    wake_state_path: Path | None = None,
    lead_seconds: int = DEFAULT_WAKE_LEAD_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Optional Windows Task Scheduler registration (current user, no admin required).

    Schedules a single one-shot wake (`codelet.exe --hidden --wake-check`) shortly before
    the earliest upcoming enabled user or plugin schedule, and removes the OS task whenever
    disabled or when no enabled schedules are pending.
    """
    now_ts = float(now if now is not None else time.time())
    effective_user_jobs = _load_user_jobs_from_disk() if (enabled and user_jobs is None) else (user_jobs or [])
    targets = collect_upcoming_wake_targets(
        effective_user_jobs if enabled else [],
        plugin_jobs if enabled else [],
        now=now_ts,
    )
    next_wake_at = compute_next_wake_time(targets, now=now_ts, lead_seconds=lead_seconds) if enabled else None

    try:
        write_wake_state(
            targets,
            next_wake_at,
            enabled=enabled,
            lead_seconds=lead_seconds,
            path=wake_state_path,
            now=now_ts,
        )
    except OSError:
        pass

    if os.name != "nt":
        return {"ok": False, "error": "Windows Task Scheduler is only available on Windows."}
    if not enabled:
        removed = _delete_windows_wake_task()
        return {"ok": True, "scheduled": False, "removed": removed, "next_wake_at": None, "target_count": 0}

    target = (exe_path or "").strip() or os.environ.get("CODELET_DESKTOP_EXE", "").strip()
    if not target:
        # Best-effort detect packaged codelet.exe (including from resources/backend/codelet-backend/codelet-backend.exe)
        cand = Path(sys.executable)
        probes: list[Path] = []
        if cand.name.lower() == "codelet.exe":
            probes.append(cand)
        if len(cand.parents) >= 4:
            probes.append(cand.parents[3] / "codelet.exe")
        probes.append(Path.home() / "AppData" / "Local" / "Programs" / "codelet" / "codelet.exe")
        for probe in probes:
            if probe.is_file():
                target = str(probe)
                break
    if not target or not Path(target).is_file():
        return {"ok": False, "error": "未找到 codelet.exe 安装路径，请先安装桌面版或在桌面端内开启。"}

    if next_wake_at is None:
        removed = _delete_windows_wake_task()
        return {
            "ok": True,
            "scheduled": False,
            "removed": removed,
            "task_name": WINDOWS_WAKE_TASK_NAME,
            "executable": target,
            "next_wake_at": None,
            "target_count": 0,
        }

    wake_dt = datetime.fromtimestamp(next_wake_at)
    xml_body = build_windows_wake_task_xml(target, wake_dt)
    tmp_xml: str | None = None
    try:
        fd, tmp_xml = tempfile.mkstemp(prefix="codelet-wake-", suffix=".xml")
        with os.fdopen(fd, "w", encoding="utf-16") as fh:
            fh.write(xml_body)
        cmd = [
            "schtasks", "/Create",
            "/TN", WINDOWS_WAKE_TASK_NAME,
            "/XML", tmp_xml,
            "/F",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "schtasks failed").strip()
            return {"ok": False, "error": err}
    finally:
        if tmp_xml:
            try:
                os.unlink(tmp_xml)
            except OSError:
                pass
    return {
        "ok": True,
        "scheduled": True,
        "task_name": WINDOWS_WAKE_TASK_NAME,
        "executable": target,
        "next_wake_at": next_wake_at,
        "target_count": len(targets),
    }
