"""Plugin interface + reversible `PluginContext` / `PluginHandle` lifecycle.

A plugin is any object with a `name` and a `setup(ctx)` method (plus optional
`requires: tuple[str, ...]` and `conflicts: tuple[str, ...]` declarations).
In `setup` it calls methods on `PluginContext` to contribute:

  - `register_tool(tool)`          -- add a Tool (or override a core one by name;
                                      automatically restored on dispose)
  - `register_skill(...)`          -- bundle a Skill that hot-plugs with the plugin
  - `register_skills_dir(dir)`     -- load all `*.md` / `<dir>/SKILL.md` in a dir
  - `register_command(name, fn)`   -- `/name args` -> status string
  - `register_panel(id, title, fn)`-- dynamic UI panel rendered in the Web Inspector
  - `provide(name, obj)` / `service(name)` -- share & consume cross-plugin services
  - `add_system_prompt_section(s)` -- extra text appended to the system prompt
  - `on_user_prompt(fn)`           -- fn(text) -> text, transforms each prompt
  - `wrap_tool(fn)`                -- async middleware around tool execution
  - `on_turn(fn)`                  -- fn(text) -> TurnPolicy | None
  - `on_dispose(fn)` / `effect(fn)`-- reversible cleanup hooks run on unmount
  - `ctx.config` / `ctx.host`      -- plugin config dict and live AgentLoop

Plugin API v2 (feature-detect with `ctx.has("<capability>")`):

  - `notify(msg, level)`           -- show a notice line in the chat (thread-safe)
  - `background(fn, interval=..)`  -- managed daemon thread, stopped on unmount
  - `submit_prompt(text)`          -- start an agent turn without user input
                                      (Web/Desktop; queued while a turn runs)
  - `refresh_panel(panel_id)`      -- push fresh panel data to the open Inspector
  - `set_branding(...)`            -- rename the app / logo / assistant label
  - `set_theme(tokens, mode=..)`   -- override CSS design tokens (colors, fonts)
  - `add_css(css)`                 -- inject a stylesheet into the Web UI
  - `data_dir` / `file_data_uri()` -- per-plugin storage folder, inline logo files

Plugin API v3:

  - settings_schema `{"type": "secret"}` -- stored encrypted (DPAPI / keychain), never
                                      in settings.json, masked in the Settings UI
  - `secret(key)` / `secret_env(map)` -- read a secret, or build env vars for a subprocess
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable

from ..skills.loader import Skill, iter_skill_files, parse_skill_file
from ..tools.base import Tool, ToolRegistry, ToolResult
from . import runtime as _rt
from .runtime import CAPABILITIES, PLUGIN_API_VERSION, BackgroundTask


@dataclass
class TurnPolicy:
    """How one user turn should run. `read_only`: only tools whose
    `is_read_only(params)` is true may run this turn. `note` is appended to the
    user message so the model knows why."""
    label: str
    read_only: bool = False
    note: str = ""


VALID_PANEL_PLACEMENTS = frozenset({"inspector", "main", "both"})
VALID_PANEL_LAYOUTS = frozenset({"auto", "single", "grid", "master-detail"})


@dataclass
class PluginPanel:
    """Dynamic UI panel or full-page sandboxed App registered by a plugin.

    Declarative panels return a JSON-serializable dict from `render()` and can
    display in the right Inspector (`placement="inspector"`), take over the
    center Main Stage (`placement="main"`), or switch freely (`placement="both"`).
    Custom HTML/JS micro-frontends registered via `ctx.register_app(...)` set
    `app_html` and optional `on_rpc(method, params)` and run inside a sandboxed
    iframe with host theme tokens + JSON-RPC `postMessage` bridge.
    """
    id: str
    title: str
    render: Callable[[], dict[str, Any]]
    plugin: str = ""
    description: str = ""
    auto_refresh_seconds: int | None = None
    placement: str = "inspector"
    nav_entry: bool = False
    icon: str = ""
    layout: str = "auto"
    app_html: str | Callable[[], str] | None = None
    on_rpc: Callable[[str, dict[str, Any]], Any] | None = None


PromptMiddleware = Callable[[str], str]
TurnPolicyFn = Callable[[str], "TurnPolicy | None | Awaitable[TurnPolicy | None]"]
ToolMiddleware = Callable[[str, dict, "Callable[[], Awaitable[ToolResult]]"], Awaitable[ToolResult]]
Disposer = Callable[[], Any]


@runtime_checkable
class Plugin(Protocol):
    name: str

    def setup(self, ctx: "PluginContext") -> None: ...


class PluginContext:
    """Handed to each plugin's `setup`; tracks every contribution for clean disposal."""

    def __init__(
        self,
        registry: ToolRegistry,
        config: dict[str, Any] | None = None,
        host: Any = None,
        *,
        plugin_name: str = "",
        services: dict[str, Any] | None = None,
    ) -> None:
        self._registry = registry
        self.plugin_name = plugin_name
        self.config: dict[str, Any] = config or {}
        self.host: Any = host
        self._services: dict[str, Any] = services if services is not None else {}

        self.added_tools: list[str] = []
        self.overridden_tools: dict[str, Tool] = {}
        self.provided_services: list[str] = []
        self.prompt_sections: list[str] = []
        self.prompt_middleware: list[PromptMiddleware] = []
        self.tool_middleware: list[ToolMiddleware] = []
        self.commands: dict[str, Callable[[str], str]] = {}
        self.turn_policies: list[TurnPolicyFn] = []
        self.skills: list[Skill] = []
        self.panels: list[PluginPanel] = []
        self.disposers: list[Disposer] = []
        self.ui: dict[str, Any] = _rt.empty_ui()
        self.background_tasks: list[BackgroundTask] = []

    # ------------------------------------------------------------------ v2: introspection

    api_version: int = PLUGIN_API_VERSION
    capabilities: frozenset[str] = CAPABILITIES

    def has(self, capability: str) -> bool:
        """Feature-detect an API capability, e.g. `ctx.has("background")`."""
        return capability in self.capabilities

    @property
    def live(self) -> bool:
        """True when mounted into a real session (False for throwaway listings,
        e.g. the Settings page enumerating plugins). Background work only runs live."""
        return self.host is not None

    @property
    def data_dir(self) -> Path:
        """Persistent per-plugin folder `~/.codelet/plugin-data/<name>/` (created on access)."""
        safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in (self.plugin_name or "plugin"))
        d = Path.home() / ".codelet" / "plugin-data" / safe
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ------------------------------------------------------------------ v2: runtime

    def notify(self, message: str, *, level: str = "info") -> None:
        """Show a notice in the chat (`info|warn|error|dim`). Safe from any thread."""
        fn = getattr(self.host, "plugin_notify", None)
        if callable(fn):
            fn(self.plugin_name, str(message), level=level)
        else:
            print(f"[{self.plugin_name}] {message}", file=sys.stderr)

    def background(
        self,
        fn: Callable[..., Any],
        interval: float | None = None,
        *,
        delay: float = 0.0,
        name: str = "",
    ) -> BackgroundTask | None:
        """Run `fn` on a managed daemon thread: once, or every `interval` seconds.

        Stopped automatically on unmount. Returns None (and does nothing) when the
        plugin is not mounted into a live session. `fn` may be `async def` and may
        accept the task as its single argument to poll `task.stopped`/`task.wait(s)`.
        """
        if not self.live:
            return None
        label = f"{self.plugin_name}:{name or getattr(fn, '__name__', 'task')}"
        task = BackgroundTask(
            fn, interval=interval, delay=delay, name=label,
            on_error=lambda msg: self.notify(f"background task '{label}' failed: {msg}", level="warn"),
        )
        self.background_tasks.append(task)
        self.disposers.append(task.stop)
        return task.start()

    def submit_prompt(self, text: str) -> bool:
        """Start an agent turn with `text` as if the user sent it (tagged with this
        plugin's name). Queued if a turn is running. Returns False when the host
        UI cannot accept automated prompts (CLI / no session)."""
        fn = getattr(self.host, "submit_plugin_prompt", None)
        if not callable(fn) or not str(text or "").strip():
            return False
        return bool(fn(self.plugin_name, str(text)))

    def refresh_panel(self, panel_id: str) -> None:
        """Re-render one of this plugin's panels and push it to the open Inspector."""
        fn = getattr(self.host, "plugin_refresh_panel", None)
        if callable(fn):
            fn(panel_id)

    async def confirm(
        self,
        title: str,
        preview: str,
        *,
        allow_automated: bool = False,
    ) -> bool:
        """Ask the user for explicit one-shot approval via the host's confirmation
        UI (Web/Desktop approval modal or CLI prompt).

        Fail-closed: returns False when no interactive confirmation callback is
        attached, or during automated/background turns unless `allow_automated=True`.
        """
        fn = getattr(self.host, "plugin_confirm", None)
        if not callable(fn):
            return False
        try:
            return bool(await fn(
                self.plugin_name,
                str(title or ""),
                str(preview or ""),
                allow_automated=bool(allow_automated),
            ))
        except Exception:
            return False

    # ------------------------------------------------------------------ v2: UI customization

    def set_branding(self, **fields: Any) -> None:
        """Rebrand the Web/Desktop UI while this plugin is enabled. Fields:
        app_name, assistant_name, logo_text, logo_url, tagline, composer_placeholder,
        window_title. Unknown fields raise ValueError (setup then fails visibly)."""
        self.ui["branding"].update(_rt.validate_branding(fields))

    def set_theme(self, tokens: dict[str, str], *, mode: str = "both") -> None:
        """Override CSS design tokens, e.g. `{"accent": "#7c3aed", "sans": "Inter"}`.
        Names map to `--<name>` variables (see codelet/web/static/style.css :root)."""
        mode, clean = _rt.validate_theme(tokens, mode)
        for scheme in (("light", "dark") if mode == "both" else (mode,)):
            self.ui["theme"][scheme].update(clean)

    def add_css(self, css: str) -> None:
        """Inject a raw stylesheet into the Web UI (removed again on unmount)."""
        text = _rt.validate_css(css)
        if text.strip():
            self.ui["css"].append(text)

    # ------------------------------------------------------------------ v3: secrets

    def _secret_store(self) -> Any:
        store = getattr(self.host, "secret_store", None)
        if store is None:
            from ..secret_store import default_store
            store = default_store()
        return store

    def secret(self, key: str) -> str | None:
        """Value of this plugin's `"type": "secret"` setting `key` (None if unset).
        Decrypted on demand; also registered for redaction so it never shows up
        in tool outputs / notices that reach the model or the transcript."""
        from ..secret_store import register_redaction, secret_key
        value = self._secret_store().get(secret_key(self.plugin_name, key))
        register_redaction(value)
        return value

    def secret_env(self, mapping: dict[str, str]) -> dict[str, str]:
        """Build env vars for a subprocess from secrets: `{"SMTP_PASSWORD": "smtp_password"}`
        -> `{"SMTP_PASSWORD": "<decrypted>"}` (unset secrets are omitted). Merge with
        `os.environ` yourself: `subprocess.run(..., env={**os.environ, **ctx.secret_env(...)})`."""
        env: dict[str, str] = {}
        for var, key in (mapping or {}).items():
            value = self.secret(key)
            if value is not None:
                env[str(var)] = value
        return env

    @staticmethod
    def file_data_uri(path: str | Path) -> str:
        """Inline a small local image (png/svg/ico/…) as a `data:` URI for `logo_url`."""
        return _rt.file_data_uri(path)

    def register_tool(self, tool: Tool) -> None:
        """Add a tool (or override an existing one; original is restored on dispose)."""
        prev = self._registry.get(tool.name)
        if prev is not None and tool.name not in self.overridden_tools and tool.name not in self.added_tools:
            self.overridden_tools[tool.name] = prev
        self._registry.unregister(tool.name)
        self._registry.register(tool)
        if tool.name not in self.added_tools:
            self.added_tools.append(tool.name)

    def register_skill(
        self,
        skill: Skill | None = None,
        *,
        name: str = "",
        description: str = "",
        body: str = "",
        category: str = "",
        triggers: tuple[str, ...] = (),
        allowed_tools: tuple[str, ...] | None = None,
    ) -> None:
        """Bundle a Skill with this plugin so it hot-plugs in/out with the plugin."""
        if skill is None:
            if not name or not description:
                raise ValueError("register_skill requires a Skill instance or name + description")
            skill = Skill(
                name=name.strip(),
                description=description.strip(),
                body=body.strip(),
                triggers=triggers,
                allowed_tools=allowed_tools,
                category=category.strip(),
                scope="plugin",
            )
        self.skills.append(skill)

    def register_skills_dir(self, directory: str | Path, *, plugin_name: str | None = None) -> list[str]:
        """Load every flat `*.md` and `<dir>/SKILL.md` inside `directory`."""
        d = Path(directory)
        added: list[str] = []
        for md in iter_skill_files(d):
            sk = parse_skill_file(md, scope="plugin", plugin=plugin_name or self.plugin_name or None)
            if sk is not None:
                self.skills.append(sk)
                added.append(sk.name)
        return added

    def register_panel(
        self,
        panel_id: str,
        title: str,
        render: Callable[[], dict[str, Any]],
        *,
        description: str = "",
        auto_refresh_seconds: int | None = None,
        placement: str = "inspector",
        nav_entry: bool = False,
        icon: str = "",
        layout: str = "auto",
    ) -> None:
        """Register a dynamic UI panel for the Web workbench (Inspector and/or Main Stage).

        `placement`: `"inspector"` (default right drawer), `"main"` (full-width
        center Main Stage), or `"both"` (supports one-click pop-out/dock toggle).
        `nav_entry=True` adds a first-class shortcut in the left sidebar.
        """
        if auto_refresh_seconds is not None and (
            type(auto_refresh_seconds) is not int or auto_refresh_seconds < 1
        ):
            raise ValueError("auto_refresh_seconds must be a positive integer")
        pid = panel_id.strip()
        if not pid:
            raise ValueError("panel_id must not be empty")
        norm_place = str(placement or "inspector").strip().lower()
        if norm_place not in VALID_PANEL_PLACEMENTS:
            raise ValueError(f"placement must be one of {sorted(VALID_PANEL_PLACEMENTS)}")
        norm_layout = str(layout or "auto").strip().lower()
        if norm_layout not in VALID_PANEL_LAYOUTS:
            norm_layout = "auto"
        self.panels.append(
            PluginPanel(
                id=pid,
                title=title.strip() or pid,
                render=render,
                plugin=self.plugin_name,
                description=description.strip(),
                auto_refresh_seconds=auto_refresh_seconds,
                placement=norm_place,
                nav_entry=bool(nav_entry or norm_place == "main"),
                icon=str(icon or "").strip()[:16],
                layout=norm_layout,
            )
        )

    def register_app(
        self,
        app_id: str,
        title: str,
        html: str | Callable[[], str],
        *,
        on_rpc: Callable[[str, dict[str, Any]], Any] | None = None,
        placement: str = "main",
        nav_entry: bool = True,
        icon: str = "",
        description: str = "",
    ) -> None:
        """Register a sandboxed custom HTML/JS micro-frontend plugin view.

        Rendered inside `<iframe sandbox="allow-scripts">` with host CSS theme
        variables auto-injected and a `window.codeletApp.rpc(method, params)`
        JSON-RPC bridge backed by `on_rpc`.
        """
        pid = app_id.strip()
        if not pid:
            raise ValueError("app_id must not be empty")
        if not (isinstance(html, str) or callable(html)):
            raise ValueError("html must be a string or zero-arg callable returning HTML")
        norm_place = str(placement or "main").strip().lower()
        if norm_place not in VALID_PANEL_PLACEMENTS:
            raise ValueError(f"placement must be one of {sorted(VALID_PANEL_PLACEMENTS)}")
        clean_title = title.strip() or pid
        self.panels.append(
            PluginPanel(
                id=pid,
                title=clean_title,
                render=lambda: {"kind": "app", "title": clean_title, "description": description.strip()},
                plugin=self.plugin_name,
                description=description.strip(),
                placement=norm_place,
                nav_entry=bool(nav_entry),
                icon=str(icon or "").strip()[:16],
                layout="single",
                app_html=html,
                on_rpc=on_rpc,
            )
        )

    def provide(self, name: str, obj: Any) -> None:
        """Expose a service object to downstream plugins (removed on dispose)."""
        self._services[name] = obj
        if name not in self.provided_services:
            self.provided_services.append(name)

    def service(self, name: str, default: Any = None) -> Any:
        """Retrieve a service provided by an upstream plugin."""
        return self._services.get(name, default)

    def add_system_prompt_section(self, text: str) -> None:
        if text and text.strip():
            self.prompt_sections.append(text.strip())

    def on_user_prompt(self, fn: PromptMiddleware) -> None:
        self.prompt_middleware.append(fn)

    def wrap_tool(self, fn: ToolMiddleware) -> None:
        self.tool_middleware.append(fn)

    def on_turn(self, fn: TurnPolicyFn) -> None:
        """Decide how each user turn runs (e.g. the intent router's read-only turns)."""
        self.turn_policies.append(fn)

    def register_command(self, name: str, fn: "Callable[[str], str]") -> None:
        """A slash command `/name args` -> a status string shown to the user."""
        self.commands[name.lstrip("/")] = fn

    def on_dispose(self, fn: Disposer) -> None:
        """Register a cleanup callback invoked automatically when this plugin unmounts."""
        self.disposers.append(fn)

    def effect(self, setup_fn: Callable[[], Disposer | None]) -> None:
        """Cordis-style reversible effect: run `setup_fn()` now and record its
        returned cleanup callable (if any) to run on dispose."""
        cleanup = setup_fn()
        if callable(cleanup):
            self.disposers.append(cleanup)


@dataclass
class PluginHandle:
    """Live ownership record for one mounted plugin; `dispose()` unwinds everything."""

    name: str
    requires: tuple[str, ...] = ()
    tools: list[str] = field(default_factory=list)
    overridden_tools: dict[str, Tool] = field(default_factory=dict)
    skills: list[Skill] = field(default_factory=list)
    commands: dict[str, Callable[[str], str]] = field(default_factory=dict)
    prompt_sections: list[str] = field(default_factory=list)
    prompt_middleware: list[PromptMiddleware] = field(default_factory=list)
    tool_middleware: list[ToolMiddleware] = field(default_factory=list)
    turn_policies: list[TurnPolicyFn] = field(default_factory=list)
    panels: list[PluginPanel] = field(default_factory=list)
    provided_services: list[str] = field(default_factory=list)
    disposers: list[Disposer] = field(default_factory=list)
    ui: dict[str, Any] = field(default_factory=_rt.empty_ui)
    background_tasks: list[BackgroundTask] = field(default_factory=list)
    active: bool = True

    def dispose(self, registry: ToolRegistry, services: dict[str, Any] | None = None) -> None:
        """Unwind all tools, services, and custom disposers cleanly (idempotent)."""
        if not self.active:
            return
        self.active = False

        # Run custom disposers in reverse (LIFO) order; isolate individual failures.
        for fn in reversed(self.disposers):
            try:
                fn()
            except Exception as exc:
                print(f"[plugin] dispose hook for '{self.name}' failed: {exc}", file=sys.stderr)
        self.disposers.clear()

        # Remove registered tools and restore any overridden core/previous tools.
        for tname in reversed(self.tools):
            registry.unregister(tname)
            prev = self.overridden_tools.get(tname)
            if prev is not None:
                registry.register(prev)

        # Remove shared services provided by this plugin.
        if services is not None:
            for sname in self.provided_services:
                services.pop(sname, None)
