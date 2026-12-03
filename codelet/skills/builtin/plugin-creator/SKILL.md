---
name: plugin-creator
description: Author and hot-mount a codelet plugin — complete PluginContext API reference (v2)
category: meta
triggers: [create plugin, plugin pack, creator mode, new plugin, plugin api, 创建插件, 插件包, 插件开发]
allowed_tools: [create_plugin_pack, create_tool, read_file, write_file, skill]
---

# codelet Plugin Creator — API reference (plugin API v2)

**This skill is the source of truth for the plugin API.** The desktop build ships only
compiled code (no `.py` files under `_internal`), so do NOT search the install folder for
codelet's source — everything you need is below. For anything about the **running**
codelet (API version, capabilities, plugin dirs, secret storage, a plugin's effective
config / registered tools / skip reason), call the read-only **`plugin_info`** tool —
**do not write throwaway "probe" plugins** to find out. Inside plugin code, feature-detect
with `ctx.has("<capability>")`. `create_plugin_pack` already reports what it mounted.

## 1. Pick the right abstraction

| Need | Use |
| :--- | :--- |
| Pure workflow / checklist, no Python | `skill-creator` → a standalone Skill |
| One small helper tool | `create_tool` |
| Anything else (several tools, panels, background jobs, notifications, waking the agent, settings form, branding/theme) | a **plugin pack** via `create_plugin_pack` |

`create_plugin_pack` takes either `tools` specs (simple generated tools) **or**
`plugin_source` (a complete hand-written `plugin.py` — use this for every v2 feature).
It validates, writes `.codelet/plugins/<name>/plugin.py` (+ optional `skills/<s>/SKILL.md`)
and hot-mounts it. Re-create with `overwrite: true` to iterate.

## 2. Plugin shape

```python
from __future__ import annotations
from typing import Any
from codelet.plugins.base import PluginContext, TurnPolicy   # TurnPolicy only if you use on_turn
from codelet.tools.base import Tool, ToolResult


class MyPlugin:
    name = "my-plugin"                 # MUST equal the pack/directory name
    description = "One-line summary shown in the sidebar."
    requires: tuple[str, ...] = ()     # other plugins that must be enabled first (e.g. ("memory",))
    conflicts: tuple[str, ...] = ()    # plugins that cannot be active at the same time
    min_api_version = 4                # optional: refuse older codelet builds (3 = secrets, 4 = setup_app / sessions)
    settings_schema = [                # optional: auto-rendered form in Settings → Plugins
        {"key": "interval", "label": "Refresh (s)", "type": "number", "default": 60, "min": 5},
        {"key": "symbols", "label": "Symbols", "type": "string", "default": "AAPL,MSFT"},
        {"key": "smtp_password", "label": "SMTP password", "type": "secret"},
        # type: boolean | string | number (+ min/max/step) | json | secret
        #       select (+ "options": ["a", "b"] or [{"value": "a", "label": "A"}])
        # optional per field: "description", "placeholder"
    ]

    def setup(self, ctx: PluginContext) -> None:
        ...                            # register everything here; raise to abort mounting


PLUGIN = MyPlugin()                    # module-level PLUGIN is required
```

`setup()` runs every time the plugin is mounted: at session start, when toggled on, when its
settings are saved (unmount → remount) and when a new conversation / workspace starts.
Everything registered through `ctx` is undone automatically on unmount.

**How `ctx.config` is loaded:** the `default` of every `settings_schema` field, overlaid
with the values the user saved in Settings → Plugins (`settings.json` →
`plugins.config.<name>`). So declared fields are always present; `ctx.config.get(key)` is
only needed for undeclared keys. `"type": "secret"` fields are never in `ctx.config` — use
`ctx.secret(key)`. Saving settings re-runs `setup()` with the new config.

## 3. PluginContext API

### Capabilities for the model
| Call | Effect |
| :--- | :--- |
| `ctx.register_tool(tool)` | Add a `Tool` (overriding a same-named tool restores it on unmount) |
| `ctx.register_skill(name=, description=, body=, category=)` | Bundle a skill |
| `ctx.register_skills_dir(path)` | Load `*.md` / `<dir>/SKILL.md` skills from a folder |
| `ctx.add_system_prompt_section(text)` | Append text to the system prompt |
| `ctx.register_command(name, fn)` | Slash command `/name args`; `fn(args: str) -> str` status text |

### Hooks
| Call | Effect |
| :--- | :--- |
| `ctx.on_user_prompt(fn)` | `fn(text) -> text`, rewrite each user prompt |
| `ctx.wrap_tool(fn)` | `async fn(name, params, call_next) -> ToolResult` middleware around every tool; call `await call_next()` (no args) to run the tool |
| `ctx.on_turn(fn)` | `fn(text) -> TurnPolicy | None` (`TurnPolicy(label, read_only=True, note=...)`) |
| `ctx.provide(name, obj)` / `ctx.service(name)` | Share objects between plugins (pair with `requires`) |
| `ctx.on_dispose(fn)` | Cleanup callback on unmount |
| `ctx.effect(setup_fn)` | Run `setup_fn()` now; if it returns a callable, that runs on unmount |

### UI panel (right-hand Inspector tab)
```python
ctx.register_panel("my-panel", "My Panel", render, description="tooltip")
# Optional: auto_refresh_seconds=60 makes the host poll only while this is
# the visible active Inspector panel. The user can change the interval or turn
# it off; manual refresh and explicit actions continue to work. Register the
# policy here (not in the render result). The host ignores pushes for opt-in
# panels; all renders without explicit action parameters must be read-only.
# render() -> one of:
#   {"markdown": "## Title\n| a | b |\n|---|---|\n| 1 | 2 |"}
#   {"sections": [{"title": "Prices", "items": [
#       {"label": "AAPL", "value": "231.4", "mono": True, "badge": "ok"}]}]}
ctx.refresh_panel("my-panel")    # push a fresh render() to the open Inspector (any thread)
```
`render()` must be fast and must not raise (errors are shown in the panel). Read cached
state that a background task keeps up to date; don't do network I/O inside `render()`.

### Secrets (v3) — passwords, API keys, tokens
Declare them as `"type": "secret"` in `settings_schema`. The Settings page shows a masked
password field; the value is stored **encrypted** (Windows DPAPI for the current user /
system keychain elsewhere) and is **never** written to `settings.json`, never sent back to
the page, and **not** present in `ctx.config`.
```python
pw = ctx.secret("smtp_password")                    # str | None, decrypted on demand
env = {**os.environ,
       "SMTP_HOST": str(ctx.config.get("smtp_host", "")),          # plain settings
       **ctx.secret_env({"SMTP_PASSWORD": "smtp_password",          # secrets -> env vars
                         "OPENAI_API_KEY": "llm_api_key"})}
subprocess.run([python, "run_daily.py"], env=env, ...)              # replaces a .env file
```
Every declared secret is registered for redaction: if it ever appears in a tool output
(e.g. a subprocess log printed by `bash`) or a `ctx.notify` message, it is replaced with
`[REDACTED]` before it reaches the model, the UI or the session file. Never put secrets in
`string` fields, `ctx.config`, notices, panels or files under the workspace. Migrating
from `.env`: move non-secret values into normal fields and tell the user to enter the
secret ones in Settings → Plugins (or call the plugin's own import command), then delete
the `.env`.

### App scope & plugin-owned sessions (v4) — schedulers, duty officers
`setup(ctx)` runs once **per conversation** (and per browser tab). Anything long-lived —
schedulers, watchers, a "duty" loop — belongs in **`setup_app(app)`**, which runs **once
per backend**: started when the plugin is first mounted, restarted when its source file
or settings change, stopped when the user disables it, and restored automatically when
codelet starts again (even before any window is open). Not called in the CLI.
```python
class QuantOps:
    name = "quant-ops"
    min_api_version = 4

    def setup(self, ctx):                       # per conversation: tools / panels / commands
        ctx.register_command("ops", lambda a: "...")

    def setup_app(self, app):                   # once per backend
        s = app.session("duty", title="Quant Ops 值守", mode="auto")   # created once, then reused
        def tick(task):
            s.note("✅ preflight ok")           # progress line: shown to the user, NOT sent to the model
            if failed:
                s.submit_prompt("Preflight failed: ... investigate and fix")   # wakes the agent there
        app.background(tick, interval=300)
```
- `app.session(key="main", *, workspace=None, title=None, mode="auto")` → a **managed
  conversation** in `workspace` (default: the workspace the plugin was enabled in). It runs
  whether or not anyone is viewing it, appears in the sidebar with a `⚙ <plugin>` badge and
  an unread dot, and the user can open it and chat there. `mode` only applies when the
  session is first created; the user can change it later.
- `SessionHandle`: `.note(text, level="info")`, `.submit_prompt(text)` (queued while busy),
  `.id`, `.busy` — all thread-safe (call them from `app.background` threads).
- In `ask`/`normal` mode a woken turn that needs approval **waits** (no timeout); the
  session is flagged in every sidebar and a toast asks the user to open it.
- `app` also has `config` (same loading rules as `ctx.config`), `secret()`, `secret_env()`,
  `notify(msg)` (a notice in every open window), `background()`, `on_dispose()`,
  `data_dir`, `workspace`, `has()`.
- Keep `setup_app` fast and side-effect free besides starting work; never block it.

### Runtime (v2)
| Call | Effect |
| :--- | :--- |
| `ctx.notify(msg, level="info")` | Notice line in the chat. `level`: `info` / `warn` / `error` / `dim`. Thread-safe |
| `ctx.background(fn, interval=None, delay=0, name="")` | Run `fn` on a managed daemon thread — once, or every `interval` s. Stopped automatically on unmount. `fn` may be `async def`; if it takes one argument it receives the task (`task.stopped`, `task.wait(s)`). Returns `None` when not mounted in a live session |
| `ctx.submit_prompt(text) -> bool` | Start an agent turn without user input (shown as `⚙ <plugin>`, prefixed `[auto · plugin <name>]`). Queued (max 5) while a turn runs. Runs under the current permission mode, so approvals still apply. Returns `False` in the CLI / without a UI |
| `ctx.data_dir` | `~/.codelet/plugin-data/<name>/` (persistent, created on access) |
| `ctx.live` | `True` when mounted into a real session (`False` while Settings just lists plugins) |
| `ctx.has(cap)` / `ctx.api_version` / `ctx.capabilities` | Feature detection |
| `ctx.config` / `ctx.host` | Settings dict / live `AgentLoop` (treat `host` as read-mostly; prefer the APIs above) |

Errors raised inside a background `fn` are caught, logged and reported to the chat at most
once a minute; the task keeps its schedule.

### Branding & appearance (v2, Web UI + desktop, reverted on unmount)
```python
ctx.set_branding(
    app_name="QuantDesk",            # sidebar, window/tab title, About page, "codelet" in UI copy
    assistant_name="Quant",          # label above assistant messages
    logo_text="📈",                  # glyph logo (≤ 4 chars) …
    logo_url=ctx.file_data_uri(ctx.data_dir / "logo.png"),  # … or an image (http(s) / data:image URI)
    tagline="Ask about positions, signals and backtests.",
    composer_placeholder="Ask QuantDesk…",
    window_title="QuantDesk",        # replaces "<app_name> — <workspace>" in the title bar
)
ctx.set_theme({"accent": "#7c3aed", "accent-weak": "#efe7ff"}, mode="light")
ctx.set_theme({"accent": "#a78bfa", "accent-weak": "#2a2140"}, mode="dark")   # mode: both|light|dark
ctx.add_css(".msg.assistant .bubble { border-left: 3px solid var(--accent); }")
```
Theme tokens (`--` optional): `bg sidebar panel panel-2 code-bg code-head border border-strong
text muted faint accent accent-weak info user-bg ok err warn add-bg add-fg del-bg del-fg shadow
mono sans`. Values may not contain `; { } < >`. Unknown branding fields raise `ValueError`.
When several plugins brand the app, the one mounted last wins per field.

## 4. Writing tools

```python
class QuoteTool(Tool):
    read_only = True                   # REQUIRED for plan mode / read-only turns; default False
    # confirm_in_ask = True            # ask the user first in "ask" mode (pair with preview_diff)

    def __init__(self, cache: dict[str, Any]) -> None:
        self._cache = cache

    @property
    def name(self) -> str:             # snake_case, unique; don't shadow core tools by accident
        return "latest_quote"

    @property
    def description(self) -> str:
        return "Latest cached quote for a symbol. Use before answering price questions."

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object",
                "properties": {"symbol": {"type": "string", "description": "e.g. AAPL"}},
                "required": ["symbol"]}

    def execute(self, params: dict[str, Any]) -> ToolResult:   # runs in a worker thread
        sym = str(params.get("symbol", "")).upper()
        q = self._cache.get(sym)
        if q is None:
            return ToolResult(output=f"no quote cached for {sym}", is_error=True)
        return ToolResult(output=f"{sym}: {q}")
    # async alternative: override `async def aexecute(self, params)` instead of execute
```

## 5. Full example — scheduled job + panel + notification + wake-up

```python
from __future__ import annotations
import json, subprocess, time
from typing import Any
from codelet.plugins.base import PluginContext
from codelet.tools.base import Tool, ToolResult


class SignalWatch:
    name = "signal-watch"
    description = "Polls an external signal script, shows a panel, alerts on new signals."
    min_api_version = 2
    settings_schema = [
        {"key": "python", "label": "Python executable", "type": "string", "default": "python"},
        {"key": "script", "label": "Signal script", "type": "string", "default": "signals.py"},
        {"key": "interval", "label": "Poll every (s)", "type": "number", "default": 300, "min": 30},
        {"key": "auto_analyze", "label": "Ask the agent to analyze new signals", "type": "boolean", "default": False},
    ]

    def setup(self, ctx: PluginContext) -> None:
        state: dict[str, Any] = {"signals": [], "updated": None}
        seen: set[str] = set()

        def poll(task) -> None:
            out = subprocess.run(
                [ctx.config.get("python", "python"), ctx.config.get("script", "signals.py")],
                capture_output=True, text=True, timeout=120,
            )
            if out.returncode != 0:
                raise RuntimeError(out.stderr.strip()[:300])
            signals = json.loads(out.stdout or "[]")
            state.update(signals=signals, updated=time.strftime("%H:%M:%S"))
            ctx.refresh_panel("signals")
            new = [s for s in signals if s["id"] not in seen]
            seen.update(s["id"] for s in signals)
            if new:
                ctx.notify(f"{len(new)} new signal(s): " + ", ".join(s["symbol"] for s in new))
                if ctx.config.get("auto_analyze"):
                    ctx.submit_prompt("Analyze these new signals and flag risks:\n" + json.dumps(new))

        def render() -> dict[str, Any]:
            items = [{"label": s["symbol"], "value": s["side"], "mono": True} for s in state["signals"]]
            return {"sections": [{"title": f"Signals (updated {state['updated'] or '—'})", "items": items}]}

        ctx.register_panel("signals", "Signals", render)
        ctx.background(poll, interval=float(ctx.config.get("interval", 300)), name="poll")
        ctx.register_command("signals", lambda args: f"{len(state['signals'])} signal(s) cached")


PLUGIN = SignalWatch()
```

## 6. Constraints & gotchas

- **Dependencies:** the desktop build's embedded Python has only the stdlib plus codelet's own
  deps (`httpx`, `pyyaml`, `rich`, `anthropic`, `openai`). **numpy / pandas / scipy /
  matplotlib are NOT available in-process.** Keep heavy work in a separate process launched
  with the user's own Python (`subprocess` with a configurable interpreter path, as above) or
  behind a small local HTTP service, and exchange JSON.
- **Threads:** background tasks run on their own threads. Only touch codelet through `ctx.*`
  (all thread-safe). Protect shared state you mutate from several threads with a lock.
- **Never block `setup()`** — no network calls or long loops; start them with
  `ctx.background(...)`. A raising `setup()` aborts the mount and the reason is shown in the
  sidebar (all partial registrations are rolled back).
- **Per-session lifecycle:** each conversation tab mounts its own plugin instance; keep
  cross-session state in `ctx.data_dir`, not in module globals.
- `submit_prompt` is for genuinely useful automation; don't loop it on a timer without a
  user-enabled setting (it spends tokens and is visible in the chat).
- Imports: import from `codelet.plugins.base` / `codelet.tools.base` only; other codelet
  modules are internal and may change.

## 7. Verify

1. After `create_plugin_pack`, check the tool result for mount errors (a hint explains common causes).
2. Call one of the new tools / run its `/command`, open its panel, or watch for its notice.
3. Tell the user it is toggleable under **Plugins · Packs** in the left sidebar and
   configurable in **Settings → Plugins** if it declares `settings_schema`.
