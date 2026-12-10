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
        path = _goals_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows[-self.MAX_HISTORY :], ensure_ascii=False, indent=2), encoding="utf-8")
        _replace_with_retry(str(tmp), path)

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
                if item.get("status") == "running" and not ms.busy and ms._queue.empty():
                    item["status"] = "completed"
                    item["finished_at"] = item.get("finished_at") or time.time()
                    r["status"] = "completed"
                    r["finished_at"] = item["finished_at"]
                    dirty = True
            else:
                item["busy"] = False
                item["attention"] = False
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
