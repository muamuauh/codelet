"""Phase 4: Event-Driven Watchers & Silent Triage.

Polls user-configured local event rules (`log_pattern`, `git_branch`) when
`AutonomyConfig.watchers_enabled` is True, runs optional read-only silent triage
with `aux_model`, and broadcasts actionable alert cards to connected UI tabs.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable
import uuid


_TRIAGE_SYSTEM = """\
You are a read-only incident triage assistant.
Given a local watcher event (e.g. log error snippet or git branch change), output a concise JSON object:
{"diagnosis": "<1-2 sentence root-cause guess in Simplified Chinese>", "suggested_prompt": "<actionable prompt the user can click to inspect/fix it>"}
Reply with ONLY JSON, no markdown fences.
"""


def normalize_watcher_rule(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    wid = str(raw.get("id") or "").strip() or f"w-{uuid.uuid4().hex[:8]}"
    name = str(raw.get("name") or "").strip()[:80]
    kind = str(raw.get("kind") or "log_pattern").strip().lower()
    if kind not in ("log_pattern", "git_branch"):
        kind = "log_pattern"
    path = str(raw.get("path") or "").strip()
    pattern = str(raw.get("pattern") or "ERROR|Traceback|CRITICAL|FAILED").strip()
    workspace = str(raw.get("workspace") or "").strip()
    if not name:
        name = path or f"{kind}-{wid[-4:]}"
    if kind == "log_pattern" and not path:
        return None
    return {
        "id": wid,
        "name": name,
        "kind": kind,
        "workspace": workspace,
        "path": path,
        "pattern": pattern,
        "enabled": bool(raw.get("enabled", True)),
    }


def _git_branch(ws: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


class WatcherManager:
    """Lightweight poll-based local event watcher + silent triage dispatcher."""

    def __init__(
        self,
        *,
        broadcast: Callable[[dict[str, Any]], None],
        get_config: Callable[[], Any],
        get_workspace: Callable[[], str],
        get_client: Callable[[], Any] | None = None,
        on_usage: Callable[[str, dict[str, Any]], None] | None = None,
        cooldown_seconds: float = 120.0,
        max_triage_per_hour: int = 20,
    ) -> None:
        self._broadcast = broadcast
        self._get_config = get_config
        self._get_workspace = get_workspace
        self._get_client = get_client
        self._on_usage = on_usage
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._max_triage_per_hour = max(1, int(max_triage_per_hour))
        self._file_offsets: dict[str, int] = {}
        self._last_branch: dict[str, str] = {}
        self._last_fired_ts: dict[str, float] = {}
        self._last_event_fp: dict[str, str] = {}
        self._triage_timestamps: list[float] = []
        self.alerts: list[dict[str, Any]] = []
        self._task: asyncio.Task[Any] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _loop(self) -> None:
        while True:
            interval = 15.0
            try:
                cfg = self._get_config()
                auto = cfg.autonomy.normalized() if cfg is not None else None
                if auto is not None:
                    interval = max(5.0, float(auto.watcher_poll_seconds or 15.0))
                    if auto.watchers_enabled and auto.watchers:
                        await self.tick_once()
            except asyncio.CancelledError:
                return
            except Exception:
                pass
            await asyncio.sleep(interval)

    async def tick_once(self) -> list[dict[str, Any]]:
        """Evaluate all enabled watchers once; return newly generated alerts."""
        cfg = self._get_config()
        if cfg is None:
            return []
        auto = cfg.autonomy.normalized()
        if not auto.watchers_enabled:
            return []

        default_ws = Path(self._get_workspace()).expanduser().resolve()
        new_alerts: list[dict[str, Any]] = []

        for raw_rule in auto.watchers:
            rule = normalize_watcher_rule(raw_rule)
            if rule is None or not rule.get("enabled", True):
                continue
            ws = Path(rule["workspace"]).expanduser().resolve() if rule["workspace"] else default_ws
            event = await asyncio.to_thread(self._check_rule, rule, ws)
            if event is None:
                continue
            now_ts = time.time()
            wid = rule["id"]
            fp = f"{event.get('summary', '')}|{event.get('excerpt', '')[:200]}"
            last_ts = self._last_fired_ts.get(wid, 0.0)
            if self._cooldown_seconds > 0 and (now_ts - last_ts) < self._cooldown_seconds and self._last_event_fp.get(wid) == fp:
                continue
            self._last_fired_ts[wid] = now_ts
            self._last_event_fp[wid] = fp
            triage = await self._silent_triage(cfg, rule, event)
            alert = {
                "id": f"alt-{uuid.uuid4().hex[:8]}",
                "ts": time.time(),
                "watcher_id": rule["id"],
                "watcher_name": rule["name"],
                "kind": rule["kind"],
                "workspace": str(ws),
                "summary": event["summary"],
                "excerpt": event.get("excerpt", ""),
                "diagnosis": triage["diagnosis"],
                "suggested_prompt": triage["suggested_prompt"],
            }
            self.alerts.append(alert)
            if len(self.alerts) > 30:
                self.alerts = self.alerts[-30:]
            new_alerts.append(alert)
            with contextlib.suppress(Exception):
                self._broadcast({"type": "watcher_alert", "alert": alert})
        return new_alerts

    def _check_rule(self, rule: dict[str, Any], ws: Path) -> dict[str, str] | None:
        wid = rule["id"]
        if rule["kind"] == "git_branch":
            cur = _git_branch(ws)
            if not cur:
                return None
            prev = self._last_branch.get(wid)
            self._last_branch[wid] = cur
            if prev is not None and prev != cur:
                return {
                    "summary": f"Git 分支已从 `{prev}` 切换为 `{cur}`",
                    "excerpt": f"workspace={ws}, prev={prev}, current={cur}",
                }
            return None

        # log_pattern
        raw_p = Path(rule["path"])
        target = raw_p if raw_p.is_absolute() else (ws / raw_p)
        if not target.is_file():
            return None
        try:
            size = target.stat().st_size
        except OSError:
            return None
        key = f"{wid}:{target.resolve()}"
        prev_off = self._file_offsets.get(key)
        if prev_off is None:
            # First observation: start watching from EOF so historical logs don't storm.
            self._file_offsets[key] = size
            return None
        if size < prev_off:
            prev_off = 0  # file truncated / rotated
        if size == prev_off:
            return None
        try:
            with target.open("rb") as fh:
                fh.seek(prev_off)
                chunk = fh.read(min(65536, size - prev_off)).decode("utf-8", errors="replace")
            self._file_offsets[key] = size
        except OSError:
            return None

        try:
            rx = re.compile(rule["pattern"] or "ERROR|Traceback|FAILED", re.IGNORECASE)
        except re.error:
            rx = re.compile(r"ERROR|Traceback|FAILED", re.IGNORECASE)

        matched_lines = [ln.strip() for ln in chunk.splitlines() if ln.strip() and rx.search(ln)]
        if not matched_lines:
            return None
        excerpt = "\n".join(matched_lines[:8])[:1000]
        return {
            "summary": f"在 {target.name} 中检测到 {len(matched_lines)} 行匹配异常（{rule['name']}）",
            "excerpt": excerpt,
        }

    async def _silent_triage(self, cfg: Any, rule: dict[str, Any], event: dict[str, str]) -> dict[str, str]:
        fallback = {
            "diagnosis": event["summary"],
            "suggested_prompt": (
                f"观察器「{rule['name']}」捕获到事件：{event['summary']}。\n"
                f"摘要：\n{event.get('excerpt', '')[:600]}\n"
                "请先只读排查根因并给出修复建议。"
            ),
        }
        client = self._get_client() if self._get_client is not None else None
        if client is None:
            return fallback
        if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_triage", False):
            return fallback

        now_ts = time.time()
        self._triage_timestamps = [t for t in self._triage_timestamps if now_ts - t < 3600.0]
        if len(self._triage_timestamps) >= self._max_triage_per_hour:
            return fallback

        model = cfg.aux_model or cfg.model
        kwargs: dict[str, Any] = {
            "messages": [{"role": "user", "content": f"Event: {event['summary']}\nExcerpt:\n{event.get('excerpt', '')[:1200]}"}],
            "system": _TRIAGE_SYSTEM,
            "tools": [],
            "model": model,
            "max_tokens": 220,
        }
        try:
            sig = inspect.signature(client.chat)
            if "reasoning_effort" in sig.parameters:
                kwargs["reasoning_effort"] = "off"
        except (TypeError, ValueError):
            pass
        try:
            self._triage_timestamps.append(now_ts)
            resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=12.0)
            if self._on_usage is not None and getattr(resp, "usage", None):
                with contextlib.suppress(Exception):
                    self._on_usage(model, resp.usage)
            raw = " ".join(getattr(resp, "text_blocks", None) or []).strip()
            i, j = raw.find("{"), raw.rfind("}")
            if i != -1 and j > i:
                parsed = json.loads(raw[i : j + 1])
                diag = str(parsed.get("diagnosis") or "").strip()
                prm = str(parsed.get("suggested_prompt") or "").strip()
                if diag and prm:
                    return {"diagnosis": diag[:300], "suggested_prompt": prm[:500]}
        except Exception:
            pass
        return fallback
