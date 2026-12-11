"""Phase 3: Background Autonomous Goal Runs built on ManagedSessionManager.

Each Goal Run spawns (or reuses) a dedicated ManagedSession with explicit cost
budget, turn budget, and optional verify-before-finish command, so complex work
proceeds headlessly and raises `attention` only when human input is needed.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import time
from typing import Any
import uuid

from ..persistence.session import _replace_with_retry


def _goals_path() -> Path:
    return Path.home() / ".codelet" / "goals.json"


class GoalRunManager:
    """Persistent registry + launcher for background autonomous goal runs."""

    MAX_HISTORY = 40
    MAX_CONCURRENT_RUNNING = 3

    def __init__(self, managed: Any) -> None:
        self.managed = managed

    def _read_all(self) -> list[dict[str, Any]]:
        path = _goals_path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _write_all(self, rows: list[dict[str, Any]]) -> None:
        import os as _os
        import tempfile as _tempfile
        path = _goals_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = _tempfile.mkstemp(prefix=".goals.", suffix=".tmp", dir=str(path.parent))
        try:
            with _os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rows[-self.MAX_HISTORY :], ensure_ascii=False, indent=2))
            _replace_with_retry(tmp_name, path)
        except Exception:
            with contextlib.suppress(OSError):
                _os.unlink(tmp_name)
            raise

    def list_goals(self) -> list[dict[str, Any]]:
        rows = self._read_all()
        live_by_id = {m.id: m for m in (self.managed.sessions.values() if self.managed is not None else [])}
        out: list[dict[str, Any]] = []
        dirty = False
        for r in rows:
            item = dict(r)
            ms = live_by_id.get(item.get("session_id"))
            if ms is not None:
                item["busy"] = bool(ms.busy)
                item["attention"] = bool(ms.attention)
                item["unread"] = bool(ms.unread)
                tele = getattr(ms.agent, "telemetry", None)
                if tele is not None:
                    item["cost_usd"] = round(float(getattr(tele, "total_cost_usd", 0.0) or 0.0), 4)
                    item["turns_used"] = len(getattr(tele, "turns", None) or [])
                if item.get("status") == "running" and not ms.busy and ms._queue.empty():
                    final_status = "cancelled" if getattr(ms, "cancelled_last_turn", False) else "completed"
                    item["status"] = final_status
                    item["finished_at"] = item.get("finished_at") or time.time()
                    r["status"] = final_status
                    r["finished_at"] = item["finished_at"]
                    dirty = True
            else:
                item["busy"] = False
                item["attention"] = False
                if item.get("status") == "running":
                    item["status"] = "interrupted"
                    item["finished_at"] = item.get("finished_at") or time.time()
                    r["status"] = "interrupted"
                    r["finished_at"] = item["finished_at"]
                    dirty = True
            out.append(item)
        if dirty:
            with contextlib.suppress(Exception):
                self._write_all(rows)
        return list(reversed(out))

    def start_goal(
        self,
        *,
        title: str,
        prompt: str,
        workspace: str | Path,
        budget_usd: float = 2.0,
        max_turns: int = 40,
        verify_command: str = "",
    ) -> dict[str, Any]:
        if self.managed is None:
            raise RuntimeError("ManagedSessionManager is unavailable")
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("Goal prompt cannot be empty")
        active_cnt = sum(1 for g in self.list_goals() if g.get("status") == "running" and g.get("busy"))
        if active_cnt >= self.MAX_CONCURRENT_RUNNING:
            raise RuntimeError(f"同时运行的后台目标已达上限 ({self.MAX_CONCURRENT_RUNNING})，请等待现有目标完成或取消后再启动")
        gid = f"goal-{uuid.uuid4().hex[:8]}"
        clean_title = (str(title or "").strip() or clean_prompt.splitlines()[0][:48])
        ws_path = Path(workspace).expanduser().resolve()

        ms = self.managed.ensure(
            "goal",
            gid,
            workspace=ws_path,
            title=f"🎯 {clean_title}",
            mode="auto",
        )
        # Apply explicit goal budgets & verification settings to the goal session's agent
        cfg = ms.agent.config
        cfg.turn_cost_limit_usd = max(0.0, float(budget_usd or 0.0))
        cfg.max_turns = max(5, min(200, int(max_turns or 40)))
        if verify_command.strip():
            cfg.autonomy.verify_before_finish_enabled = True
            cfg.autonomy.verify_command = verify_command.strip()

        goal_directive = (
            f"[Autonomous Goal · budget=${cfg.turn_cost_limit_usd:.2f}, max_turns={cfg.max_turns}]\n"
            f"{clean_prompt}\n\n"
            "Work autonomously through todos, verify your changes before finishing, and report a concise summary. "
            "Only stop to ask the user if you hit a high-risk decision or hard blocker."
        )
        ms.note(f"启动后台自主目标（预算 ${cfg.turn_cost_limit_usd:.2f} · 最多 {cfg.max_turns} 轮）", level="info")
        ms.submit(goal_directive, source="goal")

        rec = {
            "id": gid,
            "title": clean_title,
            "prompt": clean_prompt[:1000],
            "workspace": str(ws_path),
            "budget_usd": cfg.turn_cost_limit_usd,
            "max_turns": cfg.max_turns,
            "verify_command": verify_command.strip(),
            "session_id": ms.id,
            "status": "running",
            "created_at": time.time(),
            "finished_at": None,
        }
        rows = self._read_all()
        rows.append(rec)
        self._write_all(rows)
        return rec

    def cancel_goal(self, goal_id: str) -> tuple[bool, str]:
        rows = self._read_all()
        target = next((r for r in rows if r.get("id") == goal_id), None)
        if target is None:
            return False, f"未找到目标任务 {goal_id}"
        sid = target.get("session_id")
        ms = self.managed.get(sid) if (self.managed is not None and sid) else None
        if ms is not None:
            ms.cancel()
            ms.note("用户已取消该后台自主目标任务", level="warn")
        target["status"] = "cancelled"
        target["finished_at"] = time.time()
        self._write_all(rows)
        return True, f"已取消后台目标 {goal_id}"
