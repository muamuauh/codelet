"""Runtime helpers behind the plugin API v2 surface of `PluginContext`.

Kept separate from `base.py` so the context class stays a readable catalogue of
what a plugin may do, while the mechanics live here:

  - `BackgroundTask`   -- daemon-thread runner for `ctx.background(...)`
  - `validate_branding` / `validate_theme` / `validate_css` -- sanitize the UI
    contributions behind `ctx.set_branding / set_theme / add_css`
  - `merge_ui`         -- fold every active plugin's UI contribution (mount order,
    later plugins win) into the single `ui_overrides` payload the Web UI applies
  - `file_data_uri`    -- turn a small local image into a `data:` URI for logos
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
from contextvars import ContextVar
import inspect
import mimetypes
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

# Bumped whenever the PluginContext surface grows. Plugins can feature-detect
# with `ctx.api_version >= 2` or, more precisely, `ctx.has("background")`.
PLUGIN_API_VERSION = 6

CAPABILITIES: frozenset[str] = frozenset({
    # v1
    "tools", "skills", "commands", "panels", "services", "prompt_sections",
    "prompt_middleware", "tool_middleware", "turn_policy", "dispose", "settings_schema",
    # v2
    "notify",          # ctx.notify(msg, level)            -> notice line in the chat
    "background",      # ctx.background(fn, interval=...)  -> managed daemon thread
    "submit_prompt",   # ctx.submit_prompt(text)           -> start an agent turn (Web/Desktop)
    "refresh_panel",   # ctx.refresh_panel(panel_id)       -> push fresh panel data to the UI
    "branding",        # ctx.set_branding(app_name=..., logo_text=...)
    "theme",           # ctx.set_theme({"accent": "#..."}, mode="both|light|dark")
    "css",             # ctx.add_css("...")
    "data_dir",        # ctx.data_dir                      -> per-plugin persistent folder
    # v3
    "secrets",         # settings_schema type "secret" + ctx.secret(key) / ctx.secret_env({...})
    # v4
    "app_scope",       # setup_app(app): one instance per backend (schedulers, watchers)
    "app_schedule_view",  # app.register_schedule_view(): read-only schedule metadata
    "panel_auto_refresh",  # ctx.register_panel(..., auto_refresh_seconds=...)
    "sessions",        # app.session(key, workspace=...): a plugin-owned managed conversation
    "turn_context",    # current_turn_context(): turn source, origin & active permission_mode
    "confirm",         # await ctx.confirm(title, preview) -> bool (interactive approval modal)
    # v5
    "gateway",         # app.open_ws_channel / proxy_http / subscribe_events / start_session_prompt
    # v6
    "main_stage_panels",  # register_panel(..., placement="inspector|main|both", nav_entry=..., layout=...)
    "plugin_apps",        # ctx.register_app(id, title, html, on_rpc=...) -> sandboxed HTML/JS micro-frontend
})


# --------------------------------------------------------------------------- turn context

_TURN_CTX: ContextVar[dict[str, Any]] = ContextVar(
    "codelet_turn_ctx",
    default={"source": "user", "permission_mode": "ask"},
)
_TURN_ORIGIN: ContextVar[str] = ContextVar("codelet_turn_origin", default="local")


def current_turn_context() -> dict[str, Any]:
    """Return a copy of the active turn metadata (`source`, `permission_mode`,
    plus `origin` when non-local)."""
    return dict(_TURN_CTX.get())


def current_turn_origin() -> str:
    """Return the active turn origin (`'local'` or e.g. `'remote_mobile'`)."""
    return _TURN_ORIGIN.get()


@contextlib.contextmanager
def use_turn_context(
    source: str = "user",
    permission_mode: str = "ask",
    *,
    origin: str = "local",
):
    """Bind per-turn metadata for plugin turn policies, tool middleware, and remote guards."""
    eff_origin = str(origin or "local").strip().lower() or "local"
    payload: dict[str, Any] = {
        "source": str(source or "user"),
        "permission_mode": str(permission_mode or "ask").lower(),
    }
    if eff_origin != "local":
        payload["origin"] = eff_origin
    tok = _TURN_CTX.set(payload)
    otok = _TURN_ORIGIN.set(eff_origin)
    try:
        yield
    finally:
        _TURN_ORIGIN.reset(otok)
        _TURN_CTX.reset(tok)


# --------------------------------------------------------------------------- background

class BackgroundTask:
    """A plugin-owned daemon thread, stopped automatically when the plugin unmounts.

    `fn` may be sync or `async def`, and may take zero args or one arg (this task,
    so long-running bodies can poll `task.stopped` / `task.wait(seconds)`).
    With `interval=None` it runs once; otherwise it repeats every `interval`
    seconds (measured from the end of the previous run) until `stop()`.
    """

    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        interval: float | None,
        delay: float,
        name: str,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        if interval is not None and interval <= 0:
            raise ValueError("background interval must be > 0 seconds")
        self.fn = fn
        self.interval = interval
        self.delay = max(0.0, float(delay or 0.0))
        self.name = name
        self.runs = 0
        self.last_error: str = ""
        self._on_error = on_error
        self._stop = threading.Event()
        self._pass_self = _accepts_positional_arg(fn)
        self._is_async = inspect.iscoroutinefunction(fn)
        self._last_error_report = 0.0
        self._thread = threading.Thread(target=self._main, name=f"plugin-bg:{name}", daemon=True)

    # public ---------------------------------------------------------------
    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; returns True if the task was stopped meanwhile."""
        return self._stop.wait(max(0.0, float(seconds)))

    def start(self) -> "BackgroundTask":
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    # internals ------------------------------------------------------------
    def _call_once(self) -> None:
        args = (self,) if self._pass_self else ()
        if self._is_async:
            asyncio.run(self.fn(*args))
        else:
            res = self.fn(*args)
            if inspect.isawaitable(res):  # a sync wrapper that returned a coroutine
                asyncio.run(_await(res))

    def _main(self) -> None:
        if self.delay and self._stop.wait(self.delay):
            return
        while not self._stop.is_set():
            try:
                self._call_once()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._report(self.last_error)
            self.runs += 1
            if self.interval is None or self._stop.wait(self.interval):
                return

    def _report(self, message: str) -> None:
        # At most one report per minute so a failing 1s ticker can't flood the chat.
        now = time.monotonic()
        if now - self._last_error_report < 60 and self._last_error_report:
            return
        self._last_error_report = now
        print(f"[plugin] background task '{self.name}' failed: {message}", file=sys.stderr)
        if self._on_error is not None:
            try:
                self._on_error(message)
            except Exception:
                pass


async def _await(aw: Any) -> Any:
    return await aw


def _accepts_positional_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL):
            return True
    return False


# --------------------------------------------------------------------------- UI contributions

# Field -> max length. Everything is plain text except the logo image URL.
BRANDING_FIELDS: dict[str, int] = {
    "app_name": 40,             # sidebar brand, window/tab title, About page, "codelet" in UI copy
    "assistant_name": 40,       # name shown above assistant messages
    "logo_text": 4,             # glyph/emoji used as the logo (default "◆")
    "logo_url": 600_000,        # http(s) URL or data:image/... URI (see ctx.file_data_uri)
    "tagline": 200,             # empty-state subtitle under the app name
    "composer_placeholder": 160,
    "window_title": 80,         # overrides "<app_name> — <workspace>" in the desktop title bar
}

_TOKEN_RE = re.compile(r"^-{0,2}[a-zA-Z][a-zA-Z0-9-]{0,63}$")
_BAD_CSS_VALUE = re.compile(r"[;{}<>]|/\*|\*/")
MAX_CSS_CHARS = 64_000
MAX_LOGO_BYTES = 400_000


def validate_branding(fields: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, raw in fields.items():
        if key not in BRANDING_FIELDS:
            allowed = ", ".join(sorted(BRANDING_FIELDS))
            raise ValueError(f"unknown branding field '{key}' (allowed: {allowed})")
        if raw is None:
            continue
        val = str(raw).strip()
        if len(val) > BRANDING_FIELDS[key]:
            raise ValueError(f"branding field '{key}' is too long (max {BRANDING_FIELDS[key]} chars)")
        if key == "logo_url" and val and not (
            val.startswith(("https://", "http://")) or val.startswith("data:image/")
        ):
            raise ValueError("logo_url must be an http(s) URL or a data:image/... URI "
                             "(use ctx.file_data_uri(path) for a local file)")
        out[key] = val
    return out


def validate_theme(tokens: dict[str, Any], mode: str) -> tuple[str, dict[str, str]]:
    mode = (mode or "both").strip().lower()
    if mode not in ("both", "light", "dark"):
        raise ValueError("theme mode must be 'both', 'light' or 'dark'")
    out: dict[str, str] = {}
    for name, raw in (tokens or {}).items():
        key = str(name).strip()
        if not _TOKEN_RE.match(key):
            raise ValueError(f"invalid theme token name '{key}'")
        key = "--" + key.lstrip("-")
        val = str(raw).strip()
        if not val or len(val) > 200 or _BAD_CSS_VALUE.search(val):
            raise ValueError(f"invalid value for theme token '{key}': {val!r}")
        out[key] = val
    return mode, out


def validate_css(css: str) -> str:
    text = str(css or "")
    if len(text) > MAX_CSS_CHARS:
        raise ValueError(f"css is too large (max {MAX_CSS_CHARS} chars)")
    if re.search(r"</\s*style", text, re.IGNORECASE):
        raise ValueError("css must not contain a closing </style> tag")
    return text


def empty_ui() -> dict[str, Any]:
    return {"branding": {}, "theme": {"light": {}, "dark": {}}, "css": []}


def merge_ui(contribs: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Fold `[(plugin_name, ui), ...]` (mount order) into one payload; later wins."""
    merged = empty_ui()
    sources: dict[str, str] = {}
    for plugin, ui in contribs:
        if not ui:
            continue
        for k, v in (ui.get("branding") or {}).items():
            merged["branding"][k] = v
            sources[f"branding.{k}"] = plugin
        theme = ui.get("theme") or {}
        for scheme in ("light", "dark"):
            for k, v in (theme.get(scheme) or {}).items():
                merged["theme"][scheme][k] = v
        for css in ui.get("css") or []:
            merged["css"].append({"plugin": plugin, "css": css})
    merged["sources"] = sources
    return merged


def ui_is_empty(ui: dict[str, Any] | None) -> bool:
    if not ui:
        return True
    theme = ui.get("theme") or {}
    return not (ui.get("branding") or theme.get("light") or theme.get("dark") or ui.get("css"))


def file_data_uri(path: str | Path, *, max_bytes: int = MAX_LOGO_BYTES) -> str:
    p = Path(path).expanduser()
    data = p.read_bytes()
    if len(data) > max_bytes:
        raise ValueError(f"{p.name} is too large for a data URI ({len(data)} > {max_bytes} bytes)")
    mime = mimetypes.guess_type(p.name)[0] or ""
    if p.suffix.lower() == ".svg":
        mime = "image/svg+xml"
    if not mime.startswith("image/"):
        raise ValueError(f"{p.name} is not an image file")
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
