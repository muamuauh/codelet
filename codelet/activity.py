"""Bounded per-turn history for the workbench. Never persist prompts or tool arguments here."""
from __future__ import annotations

import time
import uuid
from typing import Any

from .telemetry import cost_basis

TURN_LIMIT = 24
EVENT_LIMIT = 120


class TurnReport:
    def __init__(self, agent: Any):
        self.start = time.monotonic()
        self.first = len(agent.telemetry.turns)
        self.first_aux = len(agent.telemetry.aux)
        self.data: dict[str, Any] = {
            "id": uuid.uuid4().hex, "session_id": agent._cache_key, "ts": time.time(),
            "model": agent.config.model, "events": [], "files": {}, "checks": [],
            "status": "running", "omitted": 0,
        }

    def elapsed(self) -> int:
        return round(1000 * (time.monotonic() - self.start))

    def event(self, kind: str, **fields: Any) -> None:
        events = self.data["events"]
        if len(events) >= EVENT_LIMIT:
            self.data["omitted"] += 1
            return
        events.append({"kind": kind, "ms": self.elapsed(), **fields})

    def edit(self, path: str, lines: tuple[int, int] | None) -> None:
        norm = str(path or "").replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm or str(path or "")
        files = self.data["files"]
        for check in self.data["checks"]:
            check["before_edit"] = True
        counts = files.setdefault(norm, [0, 0])
        if counts is None or lines is None:
            files[norm] = None
        else:
            counts[0] += lines[0]
            counts[1] += lines[1]

    def verify(self, name: str, ok: bool, log: str, ms: float = 0) -> None:
        self.event("verify", ok=ok, duration=ms)
        checks = self.data["checks"]
        checks.append({"name": name[:100], "ok": ok, "log": log[-1200:], "ms": ms})
        del checks[:-4]

    def finish(self, agent: Any, status: str) -> None:
        rows = agent.telemetry.turns[self.first:] + agent.telemetry.aux[self.first_aux:]
        costs = [r.cost_usd for r in rows if r.cost_usd is not None]
        cp = agent.last_checkpoint or {}
        self.data.update(status=status, duration=self.elapsed(), cost_basis=cost_basis(rows),
                         cost_usd=sum(costs) if costs else None, checkpoint=cp.get("id"))
