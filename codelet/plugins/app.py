"""App-scope plugins: one instance per backend process (plugin API v4).

`setup(ctx)` runs once per *session* (tools, panels, prompt hooks). A plugin that
also defines `setup_app(app)` gets that called once per *backend*: long-lived
schedulers and watchers belong there, so opening several conversations or browser
tabs never duplicates them. `app.session(...)` gives the plugin its own managed
conversation (see codelet.web.managed) that runs whether or not anyone is viewing.

Lifecycle: started the first time the plugin mounts anywhere in the web app;
restarted when its source file or settings change; stopped when the user disables
it; restored automatically when the backend starts (if still enabled where it was
started). The CLI has no app host, so `setup_app` is simply not called there.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable
from urllib.parse import quote

from .. import workspace as _ws
from .runtime import CAPABILITIES, PLUGIN_API_VERSION, BackgroundTask


@runtime_checkable
class WebSocketTransport(Protocol):
    """Minimal transport accepted by `app.open_ws_channel(...)` (Plugin API v5)."""

    async def send_text(self, data: str) -> None: ...
    async def receive_json(self) -> dict[str, Any]: ...
    async def close(self, code: int = 1000, reason: str = "") -> None: ...

_HOST: "AppPluginHost | None" = None


def get_host() -> "AppPluginHost | None":
    return _HOST


def set_host(host: "AppPluginHost | None") -> None:
    global _HOST
    _HOST = host


def _registry_path() -> Path:
    return Path.home() / ".codelet" / "app_plugins.json"


class SessionHandle:
    """A plugin's view of its managed session. All methods are thread-safe."""

    def __init__(self, ms: Any) -> None:
        self._ms = ms

    @property
    def id(self) -> str:
        return self._ms.id

    @property
    def busy(self) -> bool:
        return bool(self._ms.busy)

    def note(self, text: str, *, level: str = "info") -> None:
        """Append a progress line to the session (shown to the user, never sent to the model)."""
        self._ms.note(text, level=level)

    def submit_prompt(self, text: str) -> bool:
        """Start an agent turn in this session (queued if one is running)."""
        if not str(text or "").strip():
            return False
        self._ms.submit(str(text), source=self._ms.owner)
        return True


class AppContext:
    """What `setup_app(app)` receives."""

    api_version: int = PLUGIN_API_VERSION
    capabilities: frozenset[str] = CAPABILITIES

    def __init__(self, host: "AppPluginHost", plugin_name: str, workspace: Path, config: dict[str, Any]) -> None:
        self._host = host
        self.plugin_name = plugin_name
        self.workspace = workspace
        self.config = dict(config)
        self.disposers: list[Callable[[], Any]] = []
        self.background_tasks: list[BackgroundTask] = []
        self._schedule_views: list[Callable[[], list[dict[str, Any]]]] = []

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def data_dir(self) -> Path:
        safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in self.plugin_name)
        d = Path.home() / ".codelet" / "plugin-data" / safe
        d.mkdir(parents=True, exist_ok=True)
        return d

    def secret(self, key: str) -> str | None:
        from ..secret_store import default_store, register_redaction, secret_key
        value = default_store().get(secret_key(self.plugin_name, key))
        register_redaction(value)
        return value

    def set_secret(self, key: str, value: str) -> None:
        """Persist a secret scoped to this plugin in DPAPI / OS keychain (never settings.json)."""
        from ..secret_store import default_store, register_redaction, secret_key
        default_store().set(secret_key(self.plugin_name, key), str(value or ""))
        if value:
            register_redaction(str(value))

    def delete_secret(self, key: str) -> None:
        from ..secret_store import default_store, secret_key
        default_store().delete(secret_key(self.plugin_name, key))

    def secret_env(self, mapping: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for var, key in (mapping or {}).items():
            v = self.secret(key)
            if v is not None:
                out[str(var)] = v
        return out

    def notify(self, message: str, *, level: str = "info") -> None:
        """A notice in every open codelet window."""
        from ..secret_store import redact
        self._host.broadcast({"type": "notice", "level": level if level in ("info", "warn", "error", "dim") else "info",
                              "message": redact(f"[{self.plugin_name}] {message}")})

    def refresh_panel(self, panel_id: str) -> None:
        """Ask open UI tabs currently viewing `panel_id` to re-fetch it (keeping selected params)."""
        pid = str(panel_id or "").strip()
        if pid:
            self._host.broadcast({"type": "panel_refresh", "id": pid})

    def background(self, fn: Callable[..., Any], interval: float | None = None, *,
                   delay: float = 0.0, name: str = "") -> BackgroundTask:
        label = f"{self.plugin_name}:{name or getattr(fn, '__name__', 'task')}"
        task = BackgroundTask(fn, interval=interval, delay=delay, name=label,
                              on_error=lambda msg: self.notify(f"background task '{label}' failed: {msg}", level="warn"))
        self.background_tasks.append(task)
        self.disposers.append(task.stop)
        return task.start()

    def register_schedule_view(self, fn: Callable[[], list[dict[str, Any]]]) -> None:
        """Register a synchronous, read-only provider for the Schedules UI."""
        if not callable(fn):
            raise TypeError("schedule view must be callable")
        self._schedule_views.append(fn)

    def on_dispose(self, fn: Callable[[], Any]) -> None:
        self.disposers.append(fn)

    def session(self, key: str = "main", *, workspace: str | os.PathLike[str] | None = None,
                title: str | None = None, mode: str = "auto") -> SessionHandle:
        """This plugin's managed conversation `key` (created once, reused across restarts).
        `workspace` defaults to the workspace the plugin was enabled in; `mode` is the
        permission mode for a NEW session (the user can change it in the session)."""
        ms = self._host.ensure_session(self.plugin_name, key, workspace=Path(workspace) if workspace else self.workspace,
                                       title=title, mode=mode)
        return SessionHandle(ms)

    # ---- Plugin API v5: gateway capability ----

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Backend asyncio event loop (available when running inside the Web backend)."""
        return getattr(self._host.managed, "loop", None)

    def open_ws_channel(
        self,
        transport: WebSocketTransport,
        *,
        origin: str = "remote_mobile",
        device_id: str = "",
    ) -> asyncio.Task[None]:
        """Attach a virtual WebSocket client into the live Web backend.

        The channel is tracked and automatically cancelled/closed when this plugin
        is disabled or reloaded (physical kill switch).
        """
        opener = self._host._gateway_open_ws
        if opener is None:
            raise RuntimeError("gateway capability is not bound on this host")
        eff_origin = str(origin or "remote_mobile").strip().lower() or "remote_mobile"
        task = opener(transport, origin=eff_origin, device_id=str(device_id or ""))

        def _cleanup() -> None:
            if not task.done():
                loop = self.loop
                if loop is not None and not loop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()

        self.disposers.append(_cleanup)
        return task

    async def proxy_http(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        origin: str = "remote_mobile",
    ) -> tuple[int, dict[str, str], bytes]:
        """Execute an in-process HTTP request against the FastAPI app through the
        kernel-enforced remote route allowlist."""
        proxier = self._host._gateway_proxy_http
        if proxier is None:
            raise RuntimeError("gateway capability is not bound on this host")
        eff_origin = str(origin or "remote_mobile").strip().lower() or "remote_mobile"
        return await proxier(
            method,
            path,
            query=query,
            headers=dict(headers or {}),
            body=body,
            origin=eff_origin,
        )

    def subscribe_events(self, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Subscribe to backend NotificationBus events (`critical_hitl`, `alert`, `turn_done`)."""
        sub = self._host._gateway_subscribe_events
        if sub is None:
            return lambda: None
        unsub = sub(callback)
        self.disposers.append(unsub)
        return unsub

    def start_session_prompt(
        self,
        workspace: str | os.PathLike[str],
        prompt: str,
        *,
        title: str | None = None,
        mode: str = "normal",
        origin: str = "local",
    ) -> str:
        """Create and launch a managed session for a manually-triggered task (e.g.
        an offline task queued from mobile) and return its `session_id`."""
        starter = self._host._gateway_start_prompt
        if starter is None:
            raise RuntimeError("gateway capability is not bound on this host")
        return starter(
            Path(workspace) if workspace else self.workspace,
            str(prompt or ""),
            title=title,
            mode=mode,
            origin=origin,
        )


class AppPluginHost:
    """Runs `setup_app` for enabled plugins. Created once by the web app."""

    def __init__(self, managed: Any, *, broadcast: Callable[[dict[str, Any]], None],
                 is_enabled: Callable[[str, Path], bool], config_for: Callable[[str, Any], dict[str, Any]]) -> None:
        self.managed = managed
        self.broadcast = broadcast
        self._is_enabled = is_enabled
        self._config_for = config_for
        self.running: dict[str, dict[str, Any]] = {}   # name -> {ctx, source, mtime, config, instance}
        # setup_app -> app.session() builds the session's agent, which mounts this same
        # plugin and would call ensure() again before setup_app returned: ignore re-entry.
        self._starting: set[str] = set()
        # Plugin API v5 gateway hooks (bound by `codelet.web.server.create_app`).
        self._gateway_open_ws: Callable[..., asyncio.Task[None]] | None = None
        self._gateway_proxy_http: Callable[..., Awaitable[tuple[int, dict[str, str], bytes]]] | None = None
        self._gateway_subscribe_events: Callable[[Callable[[dict[str, Any]], None]], Callable[[], None]] | None = None
        self._gateway_start_prompt: Callable[..., str] | None = None

    def bind_gateway(
        self,
        *,
        open_ws_channel: Callable[..., asyncio.Task[None]],
        proxy_http: Callable[..., Awaitable[tuple[int, dict[str, str], bytes]]],
        subscribe_events: Callable[[Callable[[dict[str, Any]], None]], Callable[[], None]],
        start_session_prompt: Callable[..., str],
    ) -> None:
        """Bind Web backend gateway primitives for Plugin API v5 app-scope plugins."""
        self._gateway_open_ws = open_ws_channel
        self._gateway_proxy_http = proxy_http
        self._gateway_subscribe_events = subscribe_events
        self._gateway_start_prompt = start_session_prompt

    # ---- registry ----
    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(_registry_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict[str, Any]) -> None:
        path = _registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        from ..persistence.session import _replace_with_retry
        _replace_with_retry(str(tmp), path)

    # ---- lifecycle ----
    def ensure(self, name: str, plugin: Any, *, workspace: Path, config: dict[str, Any]) -> None:
        """Called whenever a plugin with `setup_app` mounts. Starts it, or restarts it
        if its source file or settings changed; otherwise a no-op."""
        if name in self._starting:
            return
        source = _source_file(plugin)
        mtime = _mtime(source)
        cur = self.running.get(name)
        if cur is not None and cur["source"] == source and cur["mtime"] == mtime and cur["config"] == config:
            return
        if cur is not None:
            # Hot-restarting on config/source change must keep existing managed
            # sessions alive so viewers are not left attached to a disposed agent.
            self.stop(name, forget=False, stop_sessions=False)
        fresh = _fresh_instance(name, plugin, workspace)
        ctx = AppContext(self, name, workspace, config)
        self._starting.add(name)
        try:
            with _ws.use(workspace):
                fresh.setup_app(ctx)
        except Exception as exc:
            _dispose(ctx)
            print(f"[plugin] setup_app for '{name}' failed: {exc}", file=sys.stderr)
            self.broadcast({"type": "notice", "level": "warn", "message": f"[{name}] setup_app failed: {exc}"})
            return
        finally:
            self._starting.discard(name)
        self.running[name] = {"ctx": ctx, "source": source, "mtime": mtime, "config": dict(config), "instance": fresh}
        reg = self._read()
        reg[name] = {"workspace": str(workspace), "source": source}
        self._write(reg)

    def stop(self, name: str, *, forget: bool = True, stop_sessions: bool = True) -> None:
        cur = self.running.pop(name, None)
        if cur is not None:
            _dispose(cur["ctx"])
        if stop_sessions:
            with contextlib.suppress(Exception):
                self.managed.stop_owner(name)
        if forget:
            reg = self._read()
            if reg.pop(name, None) is not None:
                self._write(reg)

    def restore(self) -> list[str]:
        """Backend start: bring back app plugins that are still enabled where they ran."""
        from .loader import resolve_plugin
        started: list[str] = []
        for name, entry in self._read().items():
            ws_path = Path(str((entry or {}).get("workspace") or ""))
            if not ws_path.is_dir():
                # Global app plugins (e.g. external remote bridge) should still restore
                # even if the workspace where they were first enabled was later removed.
                ws_path = Path.home()
            if not self._is_enabled(name, ws_path):
                continue
            with _ws.use(ws_path):
                plugin = resolve_plugin(name)
            if plugin is None or not hasattr(plugin, "setup_app"):
                continue
            self.ensure(name, plugin, workspace=ws_path, config=self._config_for(name, plugin))
            if name in self.running:
                started.append(name)
        return started

    def collect_schedule_views(self) -> list[dict[str, Any]]:
        """Collect display rows from currently running app plugins only."""
        jobs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for owner, entry in self.running.copy().items():
            ctx = entry["ctx"]
            rows = []
            for fn in tuple(ctx._schedule_views):
                try:
                    with _ws.use(ctx.workspace):
                        result = fn()
                    if type(result) is not list:
                        continue
                    for raw in result:
                        row = _schedule_view_row(owner, raw)
                        if row is not None:
                            rows.append(row)
                except Exception:
                    # Do not log provider exception details, which may contain secrets.
                    print(f"[plugin] schedule view for '{owner}' failed", file=sys.stderr)
            if self.running.get(owner) is not entry:
                continue
            for row in rows:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    jobs.append(row)
        return jobs

    def ensure_session(self, owner: str, key: str, *, workspace: Path, title: str | None, mode: str) -> Any:
        return self.managed.ensure(owner, key, workspace=workspace, title=title, mode=mode)

    def shutdown(self) -> None:
        for name in list(self.running):
            self.stop(name, forget=False)


def _schedule_view_row(owner: str, raw: Any) -> dict[str, Any] | None:
    from ..secret_store import redact

    if type(raw) is not dict:
        return None

    def text(key: str, limit: int) -> str:
        value = raw.get(key)
        if type(value) is not str:
            return ""
        return redact("".join(c for c in value if c.isprintable()).strip())[:limit]

    def timestamp(key: str) -> int | float | None:
        value = raw.get(key)
        # JavaScript Date's range, in epoch seconds; reject bool and non-finite values.
        return value if type(value) in (int, float) and -8.64e12 <= value <= 8.64e12 and math.isfinite(value) else None

    local_id = text("id", 160)
    name = text("name", 200)
    expr = text("expr", 300)
    enabled = raw.get("enabled")
    if not local_id or not name or not expr or type(enabled) is not bool:
        return None
    return {
        "id": f"plugin:{quote(owner, safe='')}:{quote(local_id, safe='')}",
        "name": name,
        "enabled": enabled,
        "expr": expr,
        "next_run_at": timestamp("next_run_at"),
        "last_status": text("last_status", 100) or None,
        "last_run_at": timestamp("last_run_at"),
        "owner": owner,
        "read_only": True,
    }


def _dispose(ctx: AppContext) -> None:
    for fn in reversed(ctx.disposers):
        try:
            fn()
        except Exception as exc:
            print(f"[plugin] app dispose hook for '{ctx.plugin_name}' failed: {exc}", file=sys.stderr)
    ctx.disposers.clear()


def _source_file(plugin: Any) -> str:
    import inspect
    target = getattr(plugin, "_inner", None) or plugin
    try:
        return str(inspect.getsourcefile(type(target)) or "")
    except (TypeError, OSError):
        return ""


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path) if path else 0.0
    except OSError:
        return 0.0


def _fresh_instance(name: str, plugin: Any, workspace: Path) -> Any:
    """A separate instance for app scope, so app state never aliases a session's
    instance. Re-resolve from disk; fall back to the given object."""
    from .loader import resolve_plugin
    with _ws.use(workspace):
        fresh = resolve_plugin(name)
    if fresh is None or not hasattr(fresh, "setup_app"):
        return plugin
    return getattr(fresh, "_inner", None) or fresh
