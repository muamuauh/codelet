"""Agent Loop -- async dispatch, hooks, compaction, telemetry.

Flow per user turn:
  1. UserPromptSubmit hooks fire (may rewrite or block the prompt)
  2. Append user message
  3. Loop:
       a. await LLM (sync client wrapped in to_thread); record telemetry
       b. Render text + tool_use blocks
       c. For each tool_use, in parallel:
            - PreToolUse hooks fire (may rewrite input or block)
            - permission gate
            - tool.aexecute
            - PostToolUse hooks fire (best-effort, never block)
       d. Append assistant message + tool_results
       e. Compact context if past token threshold
       f. Stop when response carries no tool_use OR max_turns reached

Public API:
  - `run(user_message)` is the sync entry point used by the REPL; it wraps
    `run_async` via asyncio.run, so callers don't need to be async-aware.
  - `run_async(user_message)` is the canonical async coroutine.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
import contextvars
import hashlib
import inspect
import json
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Union

_CURRENT_TOOL_USE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "codelet_current_tool_use_id", default=""
)


def current_tool_use_id() -> str:
    """Return the active `tool_use_id` inside the current tool execution task."""
    return _CURRENT_TOOL_USE_ID.get()

from rich.console import Console
from rich.syntax import Syntax

from .activity import TURN_LIMIT, TurnReport
from .autonomy import (
    AISupervisor,
    ApprovalMemory,
    AutonomyAuditLog,
    CheckpointManager,
    StuckDetector,
    detect_verify_command,
    run_verification,
)
from .btw import run_btw
from .config import Config, PermissionMode
from .context import ConversationContext, spill
from .events import AgentSink, NullSink, Status
from .llm.failures import ModelFailure
from .llm.invocation import StreamItem, StreamQueue, invoke_model, wait_for_first
from .tool_scheduler import dispatch_tools
from .turn_state import TurnState
from .hooks.runner import HookRunner
from .llm.base import LLMClient, LLMResponse, ToolCall
from .llm.factory import build_client
from .permissions import PermissionGate
from .secret_store import redact
from . import workspace as _ws
from .plugins.base import TurnPolicy
from .plugins.loader import AppliedPlugins, apply_plugins, list_available_plugins
from .skills.loader import SkillIndex, load_skills
from .system_prompt import build_system_prompt
from .telemetry import Telemetry
from .tools.base import ToolRegistry, ToolResult
from .tools.skill_tool import SkillTool
from .tools.task_tool import TaskTool
from .tools.todo_write import TodoStore, TodoWriteTool
from .trajectory import OUTPUT_CAP, TEXT_CAP, Trajectory, clip, record_tool_failure

# Tools that should pop a diff preview + y/n confirm in ASK mode. `create_tool`
# (self-evolution) previews the *generated tool source* so the user vets any
# self-authored code before it is written and hot-loaded.
_DIFF_CONFIRM_TOOLS = {"write_file", "edit_file", "create_tool"}

# A diff-confirm callback may be sync (CLI y/N prompt) or async (web round-trip).
ConfirmCallback = Callable[[str, str], Union[bool, Awaitable[bool]]]


class RichSink:
    """Default sink: writes the loop's progress to a Rich console, reproducing
    the terminal output the REPL has always produced."""

    def __init__(self, console: Console) -> None:
        self.console = console

    @property
    def wants_stream(self) -> bool:
        # Stream token-by-token only into a real terminal; piped/captured output
        # takes the single blocking call (keeps logs clean, matches old behavior).
        return self.console.is_terminal

    def text_delta(self, text: str) -> None:
        # Model text is data, not Rich markup -- never let a stray "[" be parsed
        # as a tag, and don't auto-highlight numbers/paths.
        self.console.print(text, end="", markup=False, highlight=False, soft_wrap=True)

    def text_block(self, text: str) -> None:
        self.console.print(text, end="")

    def stream_end(self) -> None:
        self.console.print()  # terminate the streamed line

    def tool_start(self, name: str, tool_input: dict[str, Any], *, tool_use_id: str = "") -> None:
        preview = str(tool_input)
        if len(preview) > 120:
            preview = preview[:120] + "..."
        self.console.print(f"\n[dim cyan][tool: {name}][/dim cyan] {preview}")

    def tool_result(self, name: str, output: str, is_error: bool, *, tool_use_id: str = "") -> None:
        preview = output if len(output) <= 300 else output[:300] + "..."
        status = "ERR" if is_error else "OK"
        color = "red" if is_error else "green"
        self.console.print(f"  [{color}]-> [{status}][/{color}] {preview}")

    def notice(self, message: str, *, level: str = "info") -> None:
        if level == "error":
            self.console.print(f"  [red]-> {message}[/red]")
        elif level == "warn":
            self.console.print(f"  [yellow]-> {message}[/yellow]")
        elif level == "dim":
            self.console.print(f"[dim yellow][{message}][/dim yellow]")
        else:
            self.console.print(message)

    @contextmanager
    def thinking(self) -> Iterator[Status]:
        with self.console.status("[dim]…[/dim]", spinner="dots") as status:
            yield status

    def reasoning_delta(self, text: str) -> None:
        pass

    def todos_updated(self, todos: list[dict[str, Any]]) -> None:
        pass


def _fmt_duration_ms(ms: float | int | None) -> str:
    """Format a millisecond duration into human-readable ms / s / m s / h m / d h."""
    if ms is None:
        return "—"
    v = max(0.0, float(ms))
    if round(v) < 1000:
        return f"{round(v)}ms"
    sec = v / 1000.0
    if sec < 59.95:
        return f"{sec:.1f}s"
    total_sec = round(sec)
    if total_sec < 3600:
        return f"{total_sec // 60}m {total_sec % 60:02d}s"
    total_min = round(total_sec / 60.0)
    if total_min < 1440:
        return f"{total_min // 60}h {total_min % 60:02d}m"
    total_hours = round(total_min / 60.0)
    return f"{total_hours // 24}d {total_hours % 24:02d}h"


class PromptBlocked(RuntimeError):
    """Raised when a UserPromptSubmit hook rejects the input."""


def _in_workspace(fn):
    """Run an AgentLoop method with the agent's own workspace active (sync or async)."""
    import functools

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _aw(self, *a, **kw):
            token = _ws.set(self.workspace)
            try:
                return await fn(self, *a, **kw)
            finally:
                _ws.reset(token)
        return _aw

    @functools.wraps(fn)
    def _w(self, *a, **kw):
        token = _ws.set(self.workspace)
        try:
            return fn(self, *a, **kw)
        finally:
            _ws.reset(token)
    return _w


_VERIFY_TOOL_RE = re.compile(
    r"(?:^|[_-])(?:pytest|unittest|vitest|jest|tests?|verify|lint|typecheck|ruff|mypy|flake8|eslint)(?:$|[_-])",
    re.IGNORECASE,
)
_VERIFY_BASH_TOKENS = (
    "pytest", "unittest", "node --test", "node --check", "npm test", "pnpm test",
    "yarn test", "vitest", "jest", "cargo test", "go test", "ruff ", "flake8",
    "mypy ", "pyright", "tsc ", "eslint", "git diff --check", "--check",
)


def _verification_check_label(tool_name: str, tool_input: dict[str, Any] | None) -> str | None:
    """Return a concise check label if a tool call runs tests/lint/verification, else None."""
    name = str(tool_name or "").strip()
    if not name:
        return None
    if name == "bash":
        cmd = str((tool_input or {}).get("command") or "").strip()
        cmd_low = cmd.lower()
        if any(tok in cmd_low for tok in _VERIFY_BASH_TOKENS):
            first = cmd.splitlines()[0].strip() if cmd else "bash"
            return (first[:77] + "...") if len(first) > 80 else first
        return None
    # Skip built-in file/search/meta tools that might incidentally match substrings.
    if name in ("read_file", "write_file", "edit_file", "glob", "grep", "task", "skill", "todo_write",
                "web_fetch", "web_search", "memory", "session_search", "ask_user_question",
                "enter_plan_mode", "exit_plan_mode", "create_tool", "skill_manage"):
        return None
    if _VERIFY_TOOL_RE.search(name):
        return name
    return None


def _turn_prop(attr: str) -> property:
    """Delegate a legacy turn-scoped attribute on `AgentLoop` to `self._turn_state`."""
    return property(
        lambda self: getattr(self._turn_state, attr),
        lambda self, val: setattr(self._turn_state, attr, val),
    )


class AgentLoop:
    _turn_transient_note = _turn_prop("transient_note")
    _turn_todo_reminder = _turn_prop("todo_reminder")
    _turn_user_idx = _turn_prop("user_idx")
    _turn_user_goal = _turn_prop("user_goal")
    _turn_effort_override = _turn_prop("effort_override")
    _step_effort_override = _turn_prop("step_effort_override")
    _readonly_probe_rounds = _turn_prop("readonly_probe_rounds")
    _turn_checkpoint_created = _turn_prop("checkpoint_created")
    _turn_supervisor_denies = _turn_prop("supervisor_denies")
    _turn_supervisor_consec_denies = _turn_prop("supervisor_consec_denies")
    _turn_supervisor_calls = _turn_prop("supervisor_calls")
    last_checkpoint = _turn_prop("last_checkpoint")
    last_edited_files = _turn_prop("last_edited_files")
    last_ran_tests = _turn_prop("last_ran_tests")
    last_turn_tool_calls = _turn_prop("last_turn_tool_calls")
    last_turn_final_text = _turn_prop("last_turn_final_text")
    last_turn_cost_usd = _turn_prop("last_turn_cost_usd")
    last_turn_duration_ms = _turn_prop("last_turn_duration_ms")
    last_cost_limit_hit = _turn_prop("last_cost_limit_hit")
    last_max_turns_hit = _turn_prop("last_max_turns_hit")
    last_stop_reason = _turn_prop("last_stop_reason")
    last_open_todos = _turn_prop("last_open_todos")
    last_auto_continues = _turn_prop("last_auto_continues")

    def __init__(
        self,
        config: Config | None = None,
        registry: ToolRegistry | None = None,
        client: LLMClient | None = None,
        console: Console | None = None,
        sink: AgentSink | None = None,
        skill_index: SkillIndex | None = None,
        todo_store: TodoStore | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        hook_runner: HookRunner | None = None,
        telemetry: Telemetry | None = None,
        confirm_callback: "ConfirmCallback | None" = None,
        ask_user_callback: "Callable[[list[dict[str, Any]]], Any] | None" = None,
        plan_approval_callback: "Callable[[dict[str, Any]], Any] | None" = None,
        on_mode_change: "Callable[[str, str], None] | None" = None,
        trajectory: Trajectory | None = None,
        workspace: "str | Path | None" = None,
        _is_subagent: bool = False,
        _depth: int = 0,
    ) -> None:
        # The directory this agent works in. Set as the active workspace for every
        # turn (see codelet.workspace), so file tools, shell commands and project
        # lookups never depend on the process cwd -- sessions in different
        # workspaces can run concurrently.
        self.workspace: Path = Path(workspace).resolve() if workspace else _ws.current()
        _ws_token = _ws.set(self.workspace)
        try:
            self._init(config, registry, client, console, sink, skill_index, todo_store, allowed_tools,
                       hook_runner, telemetry, confirm_callback, ask_user_callback,
                       plan_approval_callback, on_mode_change, trajectory, _is_subagent, _depth)
        finally:
            _ws.reset(_ws_token)

    def _init(self, config, registry, client, console, sink, skill_index, todo_store, allowed_tools,  # noqa: PLR0913
              hook_runner, telemetry, confirm_callback, ask_user_callback,
              plan_approval_callback, on_mode_change, trajectory, _is_subagent, _depth=0) -> None:
        self.config = config or Config()
        self._is_subagent: bool = bool(_is_subagent)
        # Per-step record (evals, `--trace`). None = off; every call site is a
        # no-op then. Subagents get a child view from the SubAgent runner.
        self.trajectory: Trajectory | None = trajectory
        self._last_cost: float | None = None
        self.registry = registry or ToolRegistry.default()
        self.permission_gate = PermissionGate(
            self.config,
            workspace=self.workspace,
            non_interactive=bool(_is_subagent),
        )
        # Wire live sandbox config into BashTool so runtime sandbox toggles apply immediately.
        # Only bind on the root loop (or if unbound) so subagents sharing the parent
        # BashTool instance never overwrite the parent's provider closure or pin child memory.
        _bash_tool = self.registry.get("bash")
        if (
            _bash_tool is not None
            and hasattr(_bash_tool, "set_sandbox_provider")
            and (not _is_subagent or getattr(_bash_tool, "_sandbox_provider", None) is None)
        ):
            _bash_tool.set_sandbox_provider(lambda: self.config.sandbox)
        self.recent_sandbox_blocks: list[dict[str, Any]] = []
        self.context = ConversationContext(config=self.config, depth=max(0, int(_depth or 0)))
        self.client = client or build_client(self.config)
        self.console = console or Console()

        # Where progress is shown. Default reproduces the terminal REPL output;
        # the web server injects a sink that serializes events to a WebSocket.
        # Subagents default to NullSink so they never write to a GBK stdout pipe.
        # `wants_stream` (per sink) decides token streaming vs one blocking call.
        if sink is not None:
            self._sink: AgentSink = sink
        elif _is_subagent:
            self._sink = NullSink()
        else:
            self._sink = RichSink(self.console)

        # Stream assistant text live (+ spinner). Governed per-sink by `wants_stream`:
        # NullSink sets `wants_stream=False` (non-streaming), while SubAgentProgressSink
        # sets `wants_stream=True` for abortable silent streaming (no text printed).
        self._stream = getattr(self.config, "stream", True)

        # Skills: project-local + user-global. Loaded once; SubAgentSession
        # passes the same instance into child loops by reference (cheap copy).
        self.skill_index = skill_index if skill_index is not None else load_skills()

        # Todo store: parent owns its own; subagents get a fresh one (so their
        # bookkeeping doesn't pollute the parent's panel).
        self.todo_store = todo_store or TodoStore()
        # Persisted plan document state (updated in PLAN mode / web Plan tab).
        self.plan_state: dict[str, Any] | None = None
        # Persisted session deliverables (Markdown reports, HTML previews, SVG/images/CSV).
        self.artifacts: list[dict[str, Any]] = []
        # Mode remembered when `enter_plan_mode` temporarily switches into PLAN.
        self._pre_plan_mode: PermissionMode | None = None
        self._on_mode_change: Callable[[str, str], None] | None = on_mode_change
        # Consolidated per-turn transient state (exposed via legacy property delegates).
        self._turn_state = TurnState()

        # Hooks: parent reads from Config.hooks; subagents inherit the same
        # runner instance (passed in by the SubAgent runner).
        self.hooks = hook_runner if hook_runner is not None else HookRunner(self.config.hooks)

        # Telemetry: parent owns one; subagents get their own (token cost is
        # tracked separately so the panel can break out subagent share later).
        self.telemetry = telemetry if telemetry is not None else Telemetry()
        self.telemetry.update_pricing(self.config.pricing_overrides)
        self.telemetry.cost_mode = getattr(self.config, "cost_source", "auto") or "auto"
        # L2 summaries are billed LLM calls too: count them as auxiliary usage.
        self.context.usage_sink = lambda model, usage: self.telemetry.record_aux(model, usage, "compaction")

        # Wire Claude Code-style lightweight model extraction into WebFetchTool.
        # Only bind on the root loop (or if unbound) so subagents sharing the parent
        # WebFetchTool instance don't overwrite the parent's telemetry sink.
        _web_fetch_tool = self.registry.get("web_fetch")
        if (
            _web_fetch_tool is not None
            and hasattr(_web_fetch_tool, "set_summarizer")
            and (not _is_subagent or getattr(_web_fetch_tool, "_summarizer", None) is None)
        ):
            _web_fetch_tool.set_summarizer(self._summarize_web_fetch)

        # Destructive-write confirmation. Default uses Console.input; tests
        # inject a deterministic stub. Subagents inherit `confirm_callback=None`
        # which means "auto-approve" -- we never want a subagent to block on
        # interactive input the user can't see.
        self._confirm_callback: Callable[[str, str], bool] | None = (
            confirm_callback if confirm_callback is not None
            else (None if _is_subagent else self._default_confirm)
        )
        self._ask_user_callback: Callable[[list[dict[str, Any]]], Any] | None = (
            ask_user_callback if ask_user_callback is not None
            else (None if _is_subagent else self._default_ask_user)
        )
        self._plan_approval_callback: Callable[[dict[str, Any]], Any] | None = (
            plan_approval_callback if plan_approval_callback is not None
            else (None if _is_subagent else self._default_plan_approval)
        )

        # Honor an explicit `allowed_tools` whitelist by stripping anything
        # outside it BEFORE wiring dynamic tools. Subagents use this to enforce
        # the spawn-time tool subset.
        if allowed_tools is not None:
            allowed = set(allowed_tools)
            for existing in list(self.registry.names()):
                if existing not in allowed:
                    self.registry.unregister(existing)

        # Auto-register Task/Skill/TodoWrite (bound to *this* loop) unless they
        # are absent from the allowed_tools whitelist. Each is bound to per-loop
        # state so subagents get their own TodoStore and TaskTool sees the
        # correct depth.
        self._wire_dynamic_tools(allowed_tools)

        # Plugins (P8): register tools + collect prompt/tool middleware + prompt
        # sections. Applied to the root agent only for now; subagents inherit the
        # plugin-registered tools via the copied registry.
        self._prompt_sections: list[str] = []
        self._prompt_middleware: list[Callable[[str], str]] = []
        self._tool_middleware: list[Callable[..., Any]] = []
        self._plugin_commands: dict[str, Callable[[str], str]] = {}
        self._turn_policies: list[Callable[..., Any]] = []
        self._applied_plugins: AppliedPlugins = AppliedPlugins()
        self._tool_origins: dict[str, str] = {}
        self._skill_origins: dict[str, str] = {}
        self._tool_call_counts: dict[str, int] = {}
        self._cockpit: Any = None
        self._turn: TurnPolicy | None = None     # policy of the turn in progress
        self._prev_turn_read_only: bool = False  # whether the immediately preceding turn was read-only
        # Runtime tool/skill toggles (GUI hot-plug). Disabled tools are hidden
        # from the model and refused if called; disabled skills drop out of the
        # system-prompt index.
        self._disabled_tools: set[str] = set()
        self._disabled_skills: set[str] = set()
        # Deferred tools activated on demand (via `tool_search`, slash commands,
        # or direct invocation) for the lifetime of this session.
        self._activated_deferred_tools: set[str] = set()
        # Stable prompt-cache routing key (bound to session_id when persisted)
        # and the permission mode baked into the current static system prompt.
        self._cache_key: str = uuid.uuid4().hex[:16]
        self._last_cache_shape: tuple[int, int, int, int] | None = None
        self._prompt_mode: str = self.config.permission_mode.value
        # Optional System-1 fast decision client (e.g. TypeSafe Jev).
        self.decision_client: Any = None
        # Duplicate read_file dedup cache: (resolved_path, offset, limit) -> (mtime_ns, size, call ID, digest)
        self._read_file_cache: dict[tuple[str, int, int], tuple[int, int, str, bytes]] = {}
        # SubAgent P1 runtime state: resumable LRU session cache + parallel shared-workspace write guard
        self._subagent_sessions: OrderedDict[str, Any] = OrderedDict()
        self._subagent_write_locks: dict[str, asyncio.Lock] = {}
        self._subagent_file_owners: dict[str, tuple[str, str]] = {}
        # Optional async mid-turn persistence callback (invoked after each tool round on root loop)
        self._on_step_checkpoint: Callable[[int], Any] | None = None
        # Autonomy & Proactivity runtimes (all gated by self.config.autonomy toggles)
        self.autonomy_audit = AutonomyAuditLog()
        self.approval_memory = ApprovalMemory()
        self.ai_supervisor = AISupervisor()
        self.checkpoint_mgr = CheckpointManager()
        self._stuck_detector = StuckDetector(
            threshold=self.config.autonomy.stuck_repeat_threshold,
            nudge_interval=self.config.autonomy.mid_turn_nudge_interval,
        )
        self.reports: list[dict[str, Any]] = []
        self.branch: dict[str, Any] | None = None
        self.report: TurnReport | None = None
        if not _is_subagent:
            self.reload_decision_client()
        # Plugin API v2 host wiring. The UI layer (web Connection) sets
        # `prompt_submitter(text, source)` and `plugin_event_sink(frame)`; the CLI
        # leaves them None, so `ctx.submit_prompt` reports False there. Plugin
        # background threads reach the sink through `_call_in_loop`, which hops
        # onto the bound asyncio loop (sinks enqueue onto non-thread-safe queues).
        self.prompt_submitter: Callable[[str, str], Any] | None = None
        self.plugin_event_sink: Callable[[dict[str, Any]], None] | None = None
        self._event_loop: asyncio.AbstractEventLoop | None = None
        with contextlib.suppress(RuntimeError):
            self._event_loop = asyncio.get_running_loop()
        if not _is_subagent:
            self._apply_plugins()

        # SubAgents skip CLAUDE.md: their instructions come from the spawn prompt.
        # The runner overwrites the system prompt afterwards anyway, but we
        # set a sensible default here for the non-subagent case.
        if not _is_subagent:
            self.rebuild_system_prompt()

    async def _summarize_web_fetch(self, url: str, prompt: str, content: str) -> str | None:
        """Use `aux_model` (or main model) to extract prompt-relevant facts & URLs from a long web page."""
        client = getattr(self, "client", None)
        if client is None or not (prompt.strip() and content.strip()):
            return None
        model = str(getattr(self.config, "aux_model", "") or "").strip() or self.config.model
        max_tok = min(int(getattr(self.config, "max_tokens", 2048) or 2048), 2048)
        system = (
            "You are a concise web content extractor. Given a fetched web page and a user focus prompt, "
            "extract ONLY the facts, numbers, dates, policy details, and exact Markdown links (`[title](url)`) "
            "from the page that answer the focus prompt. Do not invent information not present in the page. "
            "Respond in the same language as the prompt using compact bullet points."
        )
        user_msg = (
            f"URL: {url}\n"
            f"Focus prompt: {prompt}\n\n"
            f"--- PAGE CONTENT ---\n{content}"
        )
        kwargs: dict[str, Any] = {
            "messages": [{"role": "user", "content": user_msg}],
            "system": system,
            "tools": [],
            "model": model,
            "max_tokens": max(256, max_tok),
        }
        try:
            sig = inspect.signature(client.chat)
            if "reasoning_effort" in sig.parameters:
                kwargs["reasoning_effort"] = "off"
        except (TypeError, ValueError):
            pass

        resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=25.0)
        if getattr(resp, "usage", None):
            with contextlib.suppress(Exception):
                self.telemetry.record_aux(model, resp.usage, "web_fetch_extract")
        extracted = "\n".join(getattr(resp, "text_blocks", None) or []).strip()
        return extracted or None

    # ---------- public API ----------

    def run(self, user_message: str) -> str:
        """Synchronous wrapper for REPL use."""
        return asyncio.run(self.run_async(user_message))

    def cleanup_subagent_worktrees(self) -> int:
        """Remove any tracked temporary git worktrees owned by cached subagents."""
        from .subagent.runner import cleanup_saved_subagents
        return cleanup_saved_subagents(self._subagent_sessions)

    async def run_async(
        self,
        user_message: str,
        images: list[dict[str, Any]] | None = None,
        *,
        turn_source: str = "user",
        turn_origin: str = "local",
    ) -> str:
        """Run one user turn inside this agent's workspace (see `_run_turn`)."""
        from .plugins.runtime import use_turn_context
        if not self._is_subagent:
            self._subagent_file_owners.clear()
        report = self.report = TurnReport(self)
        self.last_checkpoint = None
        status = "error"
        token = _ws.set(self.workspace)
        try:
            with use_turn_context(turn_source, self.config.permission_mode.value, origin=turn_origin):
                result = await self._run_turn(user_message, images, turn_source=turn_source)
                status = self.last_stop_reason
                return result
        except asyncio.CancelledError:
            status = "cancelled"
            self.last_stop_reason = "cancelled"
            raise
        except Exception:
            status = "error"
            self.last_stop_reason = "error"
            raise
        finally:
            _ws.reset(token)
            report.finish(self, status)
            dur_ms = round(max(0.0, float(report.data.get("duration") or 0.0) * 1000.0), 1)
            self.last_turn_duration_ms = dur_ms
            if dur_ms > 0 and hasattr(self.context, "record_last_assistant_duration"):
                self.context.record_last_assistant_duration(dur_ms)
            if status in ("cancelled", "error"):
                # Keep `last_turn_cost_usd` / transient fields consistent with TurnReport
                # when a multi-step turn aborts mid-loop.
                if report.data.get("cost_usd") is not None:
                    self.last_turn_cost_usd = round(max(0.0, float(report.data["cost_usd"])), 6)
                    if self.last_turn_cost_usd > 0 and hasattr(self.context, "record_last_assistant_cost"):
                        self.context.record_last_assistant_cost(self.last_turn_cost_usd)
                self._turn_transient_note = ""
                self._turn_todo_reminder = None
                self._turn_user_idx = None
            self.reports.append(report.data)
            del self.reports[:-TURN_LIMIT]
            self.report = None

    async def _run_turn(
        self,
        user_message: str,
        images: list[dict[str, Any]] | None = None,
        *,
        turn_source: str = "user",
    ) -> str:
        """Run one user turn. `images` are Anthropic-shaped image content blocks
        (`{"type":"image","source":{...}}`) attached to the user message for
        vision-capable models."""
        # Mark a fresh user-turn boundary so telemetry can break this turn out
        # from cumulative session totals.
        self.telemetry.begin_user_turn()
        self.bind_event_loop(asyncio.get_running_loop())

        # UserPromptSubmit hooks: can rewrite the prompt or block it outright.
        if self.hooks.has_hooks("UserPromptSubmit"):
            outcome = await self.hooks.fire("UserPromptSubmit", {
                "event": "UserPromptSubmit",
                "prompt": user_message,
            })
            if outcome.blocked:
                raise PromptBlocked(outcome.block_reason or "UserPromptSubmit hook blocked the prompt")
            if "prompt" in outcome.overrides:
                user_message = str(outcome.overrides["prompt"])

        # Plugin prompt middleware (e.g. RAG context injection). Non-fatal.
        for mw in self._prompt_middleware:
            try:
                user_message = str(mw(user_message))
            except Exception as exc:
                self._sink.notice(f"plugin prompt hook failed: {exc}", level="dim")

        # Turn policy (e.g. the intent router): decided once, before the model
        # sees the message, and enforced in _dispatch_one for the whole turn.
        # Keep per-turn notes transient (injected into API requests for this turn
        # only) so a read-only turn never leaves lasting "policy inertia" on later
        # interactive turns in the same session.
        self._turn = await self._decide_turn(user_message)
        if turn_source == "continue_text":
            self._turn = TurnPolicy("continue_text", read_only=True, note="Continue the interrupted answer in text only.")
        self._turn_transient_note = ""
        note_parts: list[str] = []
        if self._turn is not None:
            self._sink.notice(f"turn: {self._turn.label}"
                              + (" (read-only)" if self._turn.read_only else ""), level="dim")
            emit_fn = getattr(self._sink, "_emit", None)
            if callable(emit_fn):
                with contextlib.suppress(Exception):
                    emit_fn({
                        "type": "turn_policy",
                        "label": self._turn.label,
                        "read_only": bool(self._turn.read_only),
                        "source": turn_source,
                    })
            if self._turn.note:
                note_parts.append(f"<turn_note>{self._turn.note}</turn_note>")
        if self._prev_turn_read_only and not (self._turn and self._turn.read_only):
            # Explicitly inform the model that the previous read-only restriction
            # has ended so it does not refuse tools on a fresh interactive turn,
            # including turns explicitly routed to a writable policy ("edit"/"command").
            note_parts.append(
                "<turn_policy_reset>"
                f"The previous read-only turn policy has ended. This turn (source={turn_source}) "
                f"runs under the active session permission mode ({self.config.permission_mode.value}); "
                "you may call available tools normally subject to permission and plugin safety guards."
                "</turn_policy_reset>"
            )
        if note_parts:
            self._turn_transient_note = "\n".join(note_parts)
        self._trace("user_turn", prompt=clip(user_message, TEXT_CAP),
                    turn=self._turn.label if self._turn else None,
                    read_only=bool(self._turn and self._turn.read_only),
                    source=turn_source)

        if images:
            content: list[dict[str, Any]] = []
            if user_message:
                content.append({"type": "text", "text": user_message})
            content.extend(images)
            self.context.add_user_message(content)
        else:
            self.context.add_user_message(user_message)
        self._turn_state.reset_for_turn(
            user_goal=user_message or "",
            user_idx=len(self.context.messages) - 1,
        )
        final_text = ""
        llm_calls = 0
        max_turns_hit = False
        turn_cost_start = float(getattr(self.telemetry.cumulative, "cost_usd", 0.0) or 0.0)
        cost_limit_usd = float(getattr(self.config, "turn_cost_limit_usd", 0.0) or 0.0)
        # Why this turn ended (surfaced to the UI so a pause is never silent):
        # done | needs_input | manual_mode | read_only | auto_continue_off |
        # auto_continue_limit | stalled | max_turns | cost_limit
        stop_reason = "done"
        auto_continues = 0
        truncation_retries = 0
        verify_retries = 0
        verify_passed = False
        tool_rounds_since_nudge = 0
        rounds_since_todo_sync = 0
        had_work_since_todo_sync = False
        todos_at_nudge = self._todo_signature()
        self._stuck_detector.reset(
            threshold=self.config.autonomy.stuck_repeat_threshold,
            nudge_interval=self.config.autonomy.mid_turn_nudge_interval,
        )
        dc = self.decision_client
        from .llm.anthropic_client import AnthropicClient
        _de_model = str(getattr(self.config, "model", "") or "").lower()
        _de_cache_safe = not ("claude" in _de_model or isinstance(self.client, AnthropicClient))
        if (
            dc is not None
            and _de_cache_safe
            and dc.feature_enabled("dynamic_effort")
            and (getattr(self.config, "reasoning_effort", "auto") or "auto").lower() == "auto"
        ):
            try:
                _de_kw: dict[str, Any] = {}
                with contextlib.suppress(TypeError, ValueError):
                    _sig = inspect.signature(dc.choose)
                    if "tag" in _sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                    ):
                        _de_kw["tag"] = "dynamic_effort"
                res = await asyncio.to_thread(
                    dc.choose,
                    f"User task:\n{user_message[:1500]}",
                    "Estimate the reasoning depth required to handle this request well.",
                    {
                        "simple": "Direct Q&A, tiny lookup, typo fix, or one-line explanation",
                        "standard": "Normal single-file edit, routine feature, or standard debugging",
                        "deep": "Multi-file architecture design, complex bug hunt, or large refactor",
                    },
                    **_de_kw,
                )
                if res is not None and res.confidence >= float(getattr(dc, "confidence_threshold", 0.80)):
                    if res.value == "simple":
                        self._turn_effort_override = "low"
                    elif res.value == "deep":
                        self._turn_effort_override = "high"
                    if self._turn_effort_override:
                        self._sink.notice(
                            f"⚡ Jev 动态思考档位 → {self._turn_effort_override} "
                            f"(conf {res.confidence:.2f}, {res.latency_ms:.0f}ms)",
                            level="dim",
                        )
            except Exception:
                pass

        for _turn in range(self.config.max_turns):
            if self.trajectory is not None:
                self.trajectory.next_step()
            started = Trajectory.now_ms()
            try:
                if self.report:
                    self.report.event("model")
                response, streamed = await self._call_llm()
            except Exception as exc:
                if self.report:
                    self.report.event("model_error", category=getattr(exc, "kind", "provider"),
                                      input_tokens=self.context.estimate_tokens())
                cockpit = getattr(self, "_cockpit", None)
                if cockpit and isinstance(exc, ModelFailure):
                    cockpit.store.record({
                        "kind": "model_error", "model": self.config.model, "session_id": self._cache_key,
                        "input_tokens": self.context.estimate_tokens(), "estimated_input": True,
                        "category": getattr(exc, "kind", "provider"),
                    })
                if isinstance(exc, ModelFailure) and exc.partial:
                    self.context.add_assistant_message([{"type": "text", "text": exc.partial}])
                self._trace("error", where="llm_call", error=f"{type(exc).__name__}: {exc}"[:2000])
                raise
            if turn_source == "continue_text" and response.tool_calls:
                # Even a provider ignoring tools=[] must not cause another side effect.
                response.tool_calls = []
                response.raw_content = [b for b in response.raw_content if b.get("type") != "tool_use"]
                self._sink.notice("Text-only continuation skipped tool requests.", level="warn")
            if self.report:
                self.report.event("response", ttft_ms=(response.usage or {}).get("ttft_ms"))
            llm_calls += 1
            self._trace("llm_call",
                        latency_ms=round(Trajectory.now_ms() - started, 1),
                        stop_reason=response.stop_reason,
                        usage=dict(response.usage or {}),
                        cost_usd=self._last_cost,
                        text=clip("\n".join(response.text_blocks), TEXT_CAP),
                        tool_calls=[{"id": c.id, "name": c.name} for c in response.tool_calls])
            self._render_response(response, streamed)

            if response.text_blocks:
                final_text = "\n".join(response.text_blocks)

            if not response.tool_calls:
                # Handle max_tokens truncation explicitly instead of silently ending as "done".
                if response.stop_reason == "max_tokens":
                    out_tok = int((response.usage or {}).get("output_tokens") or 0)
                    if not response.text_blocks:
                        # Thinking/reasoning exhausted the entire output budget before emitting
                        # any text or tool calls. Do NOT pollute conversation history with a
                        # truncated reasoning-only ghost assistant message; recover automatically
                        # once with lower thinking effort so the turn finishes cleanly.
                        if truncation_retries < 1:
                            truncation_retries += 1
                            self._turn_effort_override = "low"
                            self._sink.notice(
                                f"⚠️ 模型思考触及输出上限（{out_tok or self.config.max_tokens} tok），正在自动收束思考并继续完成回复…",
                                level="warn",
                            )
                            self._append_directive_once(
                                "<max_tokens_recovery>",
                                "<max_tokens_recovery>Your previous attempt exhausted the output token limit "
                                "during internal reasoning and emitted no text or tool calls. Keep reasoning "
                                "brief and immediately emit your tool calls or concise final response now."
                                "</max_tokens_recovery>",
                            )
                            continue
                        self._sink.notice(
                            f"⚠️ 模型思考再次触及输出上限（{out_tok or self.config.max_tokens} tok），未能产出正文；请尝试调低思考强度（如 Low）或调大 max_tokens。",
                            level="error",
                        )
                        stop_reason = "max_tokens"
                        break
                    else:
                        self._sink.notice(
                            f"⚠️ 本轮回复触及单次输出上限（{out_tok or self.config.max_tokens} tok）被截断，回复「继续」可接着输出。",
                            level="warn",
                        )
                if response.raw_content:
                    self.context.add_assistant_message(response.raw_content)
                stop_reason = self._auto_continue_decision(
                    final_text, auto_continues,
                    progressed=tool_rounds_since_nudge > 0 or self._todo_signature() != todos_at_nudge,
                )
                if stop_reason != "continue":
                    # Phase 3: optional Verify-Before-Finish self-verification loop
                    auto_cfg = getattr(self.config, "autonomy", None)
                    if (
                        auto_cfg is not None
                        and auto_cfg.verify_before_finish_enabled
                        and not verify_passed
                        and self.last_edited_files
                        and getattr(self.context, "depth", 0) == 0
                        and not (self._turn is not None and self._turn.read_only)
                    ):
                        vcmd = detect_verify_command(
                            self.workspace,
                            auto_cfg.verify_command,
                            python_path=str(getattr(self, "_workspace_python_path", "") or ""),
                        )
                        if vcmd:
                            notify_phase = getattr(self._sink, "phase", None)
                            if notify_phase:
                                notify_phase("verifying")
                            self._sink.notice(f"🔎 正在运行完成前验收：{vcmd}", level="dim")
                            vres = await asyncio.to_thread(run_verification, self.workspace, vcmd)
                            self.last_ran_tests = True
                            if self.report:
                                self.report.verify("verify", vres.ok, redact(vres.output or ""), vres.duration_ms)
                            dur_text = _fmt_duration_ms(vres.duration_ms)
                            self.autonomy_audit.record(
                                kind="verify",
                                tool="verify",
                                decision="passed" if vres.ok else "failed",
                                risk="low",
                                source="verify_before_finish",
                                reason=f"{'通过' if vres.ok else f'失败 (rc={vres.exit_code})'}: {vcmd}",
                                detail=dur_text,
                            )
                            if vres.ok:
                                verify_passed = True
                                self._sink.notice(f"✅ 验收通过（{vcmd} · {dur_text}）", level="dim")
                                break
                            if verify_retries < auto_cfg.verify_max_retries:
                                cur_turn_cost = max(0.0, float(getattr(self.telemetry.cumulative, "cost_usd", 0.0) or 0.0) - turn_cost_start)
                                if cost_limit_usd > 0 and cur_turn_cost >= cost_limit_usd:
                                    self.last_cost_limit_hit = True
                                    stop_reason = "cost_limit"
                                    break
                                verify_retries += 1
                                self._sink.notice(
                                    f"❌ 验收失败（第 {verify_retries}/{auto_cfg.verify_max_retries} 次），自动进入自修循环…",
                                    level="warn",
                                )
                                self.context.add_user_message(
                                    f"<verify_failed attempt=\"{verify_retries}/{auto_cfg.verify_max_retries}\" command=\"{vcmd}\" exit_code=\"{vres.exit_code}\">\n"
                                    f"{vres.output}\n"
                                    "</verify_failed>\n"
                                    "The pre-finish verification command failed. Diagnose the failure, fix the root cause, "
                                    "and make sure verification passes before concluding."
                                )
                                tool_rounds_since_nudge = 0
                                continue
                            stop_reason = "verify_failed"
                            self._sink.notice(
                                f"⚠ 验收仍未通过（已达最大自修次数 {auto_cfg.verify_max_retries}），交回人工查看",
                                level="warn",
                            )
                    break
                cur_turn_cost = max(0.0, float(getattr(self.telemetry.cumulative, "cost_usd", 0.0) or 0.0) - turn_cost_start)
                if cost_limit_usd > 0 and cur_turn_cost >= cost_limit_usd:
                    self.last_cost_limit_hit = True
                    stop_reason = "cost_limit"
                    break
                auto_continues += 1
                open_items = self._open_todos()
                self._sink.notice(
                    f"auto-continue {auto_continues}/{self.config.auto_continue_max}: "
                    f"{len(open_items)} open todo item(s)", level="dim")
                self._trace("auto_continue", n=auto_continues, open_todos=len(open_items))
                self.context.add_user_message(self._auto_continue_prompt(auto_continues, open_items))
                tool_rounds_since_nudge = 0
                todos_at_nudge = self._todo_signature()
                continue

            self.context.add_assistant_message(response.raw_content)
            tool_rounds_since_nudge += 1
            try:
                tool_results = await self._dispatch_parallel(response.tool_calls)
            except asyncio.CancelledError:
                # Never leave an unpaired assistant `tool_use` dangling at the end
                # of context if the user cancels mid-tool-execution.
                self.context.sanitize_tool_pairs()
                raise
            # Track edited files / test runs & run optional StuckDetector + mid-turn drift nudge.
            stuck_directive: str | None = None
            todo_sync_hint: str | None = None
            called_todo_this_round = False
            did_work_this_round = False
            auto_cfg = getattr(self.config, "autonomy", None)
            enable_stuck = bool(auto_cfg is not None and auto_cfg.stuck_detector_enabled)
            enable_mid_nudge = bool(auto_cfg is not None and auto_cfg.mid_turn_nudge_enabled)
            batch_size = len(response.tool_calls)
            round_had_progress = False
            round_had_error = False
            round_all_probes = batch_size > 0
            _probe_tool_names = frozenset({"read_file", "grep", "glob", "bash", "web_search", "web_fetch"})
            for tc, tr in zip(response.tool_calls, tool_results):
                self.last_turn_tool_calls += 1
                is_err = bool(tr.get("is_error"))
                if is_err:
                    round_had_error = True
                if tc.name not in _probe_tool_names:
                    round_all_probes = False
                is_progress = False
                if not is_err and tc.name in ("write_file", "edit_file", "create_tool", "skill_manage"):
                    p = str((tc.input or {}).get("path") or (tc.input or {}).get("name") or "").strip()
                    if p and p not in self.last_edited_files:
                        self.last_edited_files.append(p)
                    if tc.name != "skill_manage" or str((tc.input or {}).get("action") or "").lower() in ("create", "patch"):
                        is_progress = True
                        did_work_this_round = True
                elif not is_err and tc.name == "todo_write":
                    is_progress = True
                    called_todo_this_round = True
                elif not is_err and tc.name in ("bash", "task"):
                    did_work_this_round = True
                if is_progress:
                    round_had_progress = True
                check_label = _verification_check_label(tc.name, tc.input)
                if check_label:
                    self.last_ran_tests = True
                    if self.report:
                        self.report.verify(
                            check_label,
                            not is_err,
                            redact(str(tr.get("content") or "")),
                            0,
                        )

                if (enable_stuck or enable_mid_nudge) and stuck_directive is None:
                    hit = self._stuck_detector.observe(
                        tc.name,
                        tc.input or {},
                        is_error=is_err,
                        is_progress=is_progress,
                        enable_stuck=enable_stuck,
                        enable_periodic_nudge=enable_mid_nudge,
                        output_text=str(tr.get("content") or ""),
                        batch_size=batch_size,
                    )
                    if hit is not None:
                        stuck_directive = hit["directive"]
                        is_drift = hit["kind"] in ("periodic_reflection", "serial_probe_loop")
                        self.autonomy_audit.record(
                            kind="mid_turn_nudge" if is_drift else "stuck",
                            tool=tc.name,
                            decision="intervened",
                            risk="low",
                            source="mid_turn_nudge" if is_drift else "stuck_detector",
                            reason=hit["reason"],
                            detail=hit["kind"],
                        )
                        icon = "🪞" if is_drift else "🧭"
                        self._sink.notice(f"{icon} {hit['reason']}，已自动注入换路反思提示", level="dim")

            # Adaptive mid-turn step effort: during long pure read-only probe chains
            # on non-Anthropic/non-Claude models (where changing reasoning_effort does
            # not invalidate prefix KV cache), step down one notch (high->medium,
            # medium->low) to avoid burning 5-15s of heavy reasoning per tiny probe.
            # Immediately restore full base effort on any write, error, or reflection.
            self._update_adaptive_step_effort(
                auto_cfg=auto_cfg,
                round_all_probes=round_all_probes,
                round_had_progress=round_had_progress,
                round_had_error=round_had_error,
                had_intervention=stuck_directive is not None,
            )

            # Live task-progress sync nudge (append-only on last tool_result -> zero cache cost):
            # if a multi-step todo list has open items and the model ran 3+ tool rounds without
            # updating `todo_write`, remind it to batch `todo_write` in parallel with its next step.
            if called_todo_this_round:
                rounds_since_todo_sync = 0
                had_work_since_todo_sync = False
            elif (
                self.context.depth == 0
                and self.todo_store.todos
                and "todo_write" not in self._disabled_tools
                and self.registry.get("todo_write") is not None
            ):
                open_todos = self._open_todos()
                if open_todos:
                    rounds_since_todo_sync += 1
                    if did_work_this_round:
                        had_work_since_todo_sync = True
                    if (had_work_since_todo_sync and rounds_since_todo_sync >= 3) or rounds_since_todo_sync >= 4:
                        done_cnt = len(self.todo_store.todos) - len(open_todos)
                        total_cnt = len(self.todo_store.todos)
                        cur_item = next((t for t in open_todos if t.status == "in_progress"), open_todos[0])
                        todo_sync_hint = (
                            f"<todo_sync_hint>You have run {rounds_since_todo_sync} tool rounds since the last "
                            f"`todo_write` while {len(open_todos)}/{total_cnt} task(s) remain open "
                            f"({done_cnt}/{total_cnt} completed; active: \"{cur_item.content[:80]}\"). "
                            "In your NEXT tool call batch, include `todo_write` IN PARALLEL to mark any "
                            "completed steps `completed` and advance the next step to `in_progress`.</todo_sync_hint>"
                        )
                        rounds_since_todo_sync = 0
                        had_work_since_todo_sync = False
                else:
                    rounds_since_todo_sync = 0
                    had_work_since_todo_sync = False

            budget_nudge: str | None = None
            if self._is_subagent and self.config.max_turns >= 3:
                remaining_steps = self.config.max_turns - (_turn + 1)
                warn_at = 2 if self.config.max_turns >= 4 else 1
                if remaining_steps == warn_at:
                    budget_nudge = (
                        f"<budget_notice>You have {remaining_steps} step(s) remaining before your subagent "
                        "step limit. Stop expanding scope, run any essential final verification, and return "
                        "your concise final summary without unnecessary tool calls.</budget_notice>"
                    )

            tail_directives = [d for d in (stuck_directive, todo_sync_hint, budget_nudge) if d]
            if tail_directives:
                combined_directive = "\n\n".join(tail_directives)
                # Attach to the last tool_result tail instead of appending a second consecutive
                # user message or mutating the system prompt — preserves Prompt Cache & API validity.
                if tool_results:
                    last_tr = tool_results[-1]
                    cur_content = last_tr.get("content")
                    if isinstance(cur_content, list):
                        last_tr["content"] = [*cur_content, {"type": "text", "text": "\n\n" + combined_directive}]
                    else:
                        base_txt = str(cur_content or "")
                        last_tr["content"] = (base_txt + "\n\n" + combined_directive) if base_txt else combined_directive
                    self.context.add_tool_results(tool_results)
                else:
                    self.context.add_tool_results(tool_results)
                    self.context.add_user_message(combined_directive)
            else:
                self.context.add_tool_results(tool_results)

            # Opportunistic compaction: never mid-tool-execution -- only after
            # a full tool round-trip is appended, so we don't accidentally
            # decapitate an in-flight tool_use/tool_result pair.
            try:
                ctx = self.context
                before = (ctx.cleared_results, ctx.compactions)
                if await ctx.compact_if_needed(self.client, pinned=self._pinned_state()):
                    self._sink.notice(
                        f"context compacted: {ctx.cleared_results - before[0]} old tool outputs "
                        f"cleared, {ctx.compactions - before[1]} summary", level="dim")
                    self._trace("compaction", cleared=ctx.cleared_results - before[0],
                                summaries=ctx.compactions - before[1])
            except Exception as exc:
                # A failing summarizer must NOT kill the agent. Log and move on.
                self._sink.notice(f"compaction skipped: {exc}", level="dim")
                self._trace("error", where="compaction", error=str(exc)[:2000])

            # Mid-turn incremental checkpointing (root agent only): lets the caller
            # atomically persist progress periodically so an abrupt crash/kill never
            # wipes a long multi-step turn's conversation memory.
            ckpt_cb = getattr(self, "_on_step_checkpoint", None)
            if not self._is_subagent and callable(ckpt_cb):
                try:
                    maybe = ckpt_cb(_turn + 1)
                    if inspect.isawaitable(maybe):
                        await maybe
                except Exception:
                    pass

            cur_turn_cost = max(0.0, float(getattr(self.telemetry.cumulative, "cost_usd", 0.0) or 0.0) - turn_cost_start)
            if cost_limit_usd > 0 and cur_turn_cost >= cost_limit_usd:
                self.last_cost_limit_hit = True
                stop_reason = "cost_limit"
                if not final_text:
                    final_text = (
                        f"(paused: turn spend ${cur_turn_cost:.3f} reached budget guard "
                        f"${cost_limit_usd:.2f})"
                    )
                break
        else:
            max_turns_hit = True
            self.last_max_turns_hit = True
            stop_reason = "max_turns"
            if not final_text:
                final_text = "(max turns reached without a final response)"
            if not getattr(self._sink, "handles_max_turns_ui", False):
                self._sink.notice(
                    f"Reached max_turns limit ({self.config.max_turns} steps). "
                    "Send 'continue' to resume or raise max_turns in settings.",
                    level="warn",
                )

        self.last_stop_reason = stop_reason
        self.last_turn_final_text = final_text
        self.last_open_todos = len(self._open_todos())
        self.last_auto_continues = auto_continues
        self.last_turn_cost_usd = round(
            max(0.0, float(getattr(self.telemetry.cumulative, "cost_usd", 0.0) or 0.0) - turn_cost_start),
            6,
        )
        if self.last_turn_cost_usd > 0 and hasattr(self.context, "record_last_assistant_cost"):
            self.context.record_last_assistant_cost(self.last_turn_cost_usd)
        self._prev_turn_read_only = bool(self._turn and self._turn.read_only)
        self._turn_transient_note = ""
        self._turn_todo_reminder = None
        self._turn_user_idx = None
        self._trace("turn_end", final_chars=len(final_text), llm_calls=llm_calls,
                    max_turns_hit=max_turns_hit, stop_reason=stop_reason,
                    auto_continues=auto_continues, turn_cost_usd=self.last_turn_cost_usd,
                    cost_limit_hit=self.last_cost_limit_hit)
        return final_text

    # ---------- auto-continue (AUTO mode) ----------

    AUTO_CONTINUE_TAG = "<auto_continue>"

    def _open_todos(self) -> list[Any]:
        return [t for t in self.todo_store.todos if t.status != "completed"]

    def _todo_signature(self) -> tuple:
        return tuple((t.content, t.status) for t in self.todo_store.todos)

    @staticmethod
    def _asks_user(text: str) -> bool:
        """Does the reply end by asking the user something? (Then wait for them.)"""
        tail = re.sub(r"```.*?```", "", text or "", flags=re.S).strip()[-400:]
        last_lines = [ln for ln in tail.splitlines() if ln.strip()][-3:]
        return any(("?" in ln or "？" in ln) for ln in last_lines)

    def _auto_continue_decision(self, final_text: str, done_so_far: int, *, progressed: bool) -> str:
        """'continue' to keep the turn going, else the stop reason."""
        if not self._open_todos():
            return "done"
        if getattr(self.context, "depth", 0) != 0:
            return "done"                                # subagents report back to their parent
        if self.config.permission_mode != PermissionMode.AUTO:
            return "manual_mode"
        if self._turn is not None and self._turn.read_only:
            return "read_only"                           # e.g. "where are we?" -- just answer
        if not getattr(self.config, "auto_continue", True):
            return "auto_continue_off"
        if self._asks_user(final_text):
            return "needs_input"
        if done_so_far >= max(0, int(getattr(self.config, "auto_continue_max", 5))):
            return "auto_continue_limit"
        if done_so_far > 0 and not progressed:
            return "stalled"                             # replied to the nudge without doing anything
        return "continue"

    def _auto_continue_prompt(self, n: int, open_items: list[Any]) -> str:
        items = "\n".join(f"- [{t.status}] {t.content}" for t in open_items[:12])
        return (
            f"{self.AUTO_CONTINUE_TAG}\n"
            f"Automatic continuation {n}/{self.config.auto_continue_max} (AUTO mode): your todo list "
            f"still has {len(open_items)} open item(s):\n{items}\n"
            "Continue with the next step now. Do not stop to summarize progress or ask whether to "
            "continue. End your turn only when every item is completed, or if you genuinely need "
            "the user's decision -- then ask it as a direct question.\n"
            "</auto_continue>"
        )

    # ---------- internals ----------

    _SUBAGENT_EXCLUDED_TOOLS: frozenset[str] = frozenset({
        "ask_user_question",
        "enter_plan_mode",
        "exit_plan_mode",
        "install_skill",
        "plugin_info",
        "schedule_task",
        "create_tool",
        "create_plugin_pack",
        "skill_manage",
        "evolve_audit",
        "cockpit_status",
    })

    def _wire_dynamic_tools(self, allowed_tools: tuple[str, ...] | None) -> None:
        """Bind Task/Skill/TodoWrite to *this* loop.

        If a Task/TodoWriteTool was inherited from a parent registry, replace
        it -- those instances captured the parent's loop and would report the
        wrong depth / write to the wrong todo store. Skipped entirely if the
        name is excluded by `allowed_tools`.
        """
        allow = set(allowed_tools) if allowed_tools is not None else None

        def maybe(name: str, factory) -> None:
            if allow is not None and name not in allow:
                return
            # Replace any inherited binding so this loop owns the tool.
            self.registry.unregister(name)
            self.registry.register(factory())

        if self._is_subagent or self.context.depth > 0:
            # Never leak parent-bound interactive/host/evolution control tools into subagents.
            for excluded in self._SUBAGENT_EXCLUDED_TOOLS:
                self.registry.unregister(excluded)
            # Rebind tool_search to this child loop if still present (never mutate parent's deferred set).
            if self.registry.get("tool_search") is not None:
                from .tools.tool_search import ToolSearchTool
                self.registry.unregister("tool_search")
                self.registry.register(ToolSearchTool(self))
            # Hide `task` once recursion depth cap is reached (or subagents disabled).
            max_depth = max(0, int(getattr(self.config, "subagent_max_depth", 2) or 0))
            if self.context.depth >= max_depth:
                self.registry.unregister("task")
            else:
                maybe("task", lambda: TaskTool(self))
        else:
            maybe("task", lambda: TaskTool(self))

        if self.skill_index.names():
            # Only expose Skill when at least one skill is loaded -- otherwise
            # we'd advertise an empty capability and waste tokens.
            maybe("skill", lambda: SkillTool(self.skill_index))
        maybe("todo_write", lambda: TodoWriteTool(self.todo_store))
        if self.context.depth == 0:
            from .tools.install_skill import InstallSkillTool
            from .tools.ask_user import AskUserQuestionTool
            from .tools.plan_mode import EnterPlanModeTool, ExitPlanModeTool
            maybe("install_skill", InstallSkillTool)
            maybe("ask_user_question", lambda: AskUserQuestionTool(self))
            maybe("enter_plan_mode", lambda: EnterPlanModeTool(self))
            maybe("exit_plan_mode", lambda: ExitPlanModeTool(self))
            from .tools.plugin_info import PluginInfoTool
            maybe("plugin_info", lambda: PluginInfoTool(self))
            from .tools.schedule_tool import ScheduleTaskTool
            maybe("schedule_task", ScheduleTaskTool)
            from .tools.tool_search import ToolSearchTool
            maybe("tool_search", lambda: ToolSearchTool(self))

    def _apply_plugins(self) -> None:
        """Discover + apply plugins to this loop. Failures are non-fatal."""
        try:
            applied = apply_plugins(self.registry, self.config.plugins, host=self)
        except Exception as exc:  # never let a plugin crash startup
            self._sink.notice(f"plugins skipped: {exc}", level="dim")
            return
        self._applied_plugins = applied
        self._sync_from_applied(reload_disk_skills=False)

    def _sync_from_applied(self, *, reload_disk_skills: bool = False) -> None:
        """Synchronize loop middleware, origins, skills, and system prompt from
        `self._applied_plugins` (used on startup and in-place hot mount/unmount)."""
        applied = self._applied_plugins
        enabled_set = set(applied.names)

        # Preserve evolved origins while updating plugin-owned tool origins.
        evolved_origins = {k: v for k, v in self._tool_origins.items() if v == "evolved"}
        self._tool_origins = {**evolved_origins, **applied.tool_origins}

        if reload_disk_skills:
            self.skill_index = load_skills()

        self._skill_origins = {}
        # Remove stale plugin-bundled skills from previous mount state.
        for sname in list(self.skill_index.names()):
            sk = self.skill_index.get(sname)
            if sk is None:
                continue
            if sk.scope == "plugin" and (sk.plugin not in enabled_set):
                self.skill_index.remove(sname)
            elif sk.plugin:
                if sk.plugin not in enabled_set:
                    self.skill_index.remove(sname)
                else:
                    self._skill_origins[sname] = sk.plugin
                    det = applied.details.setdefault(sk.plugin, {})
                    sk_list = det.setdefault("skills", [])
                    if sname not in sk_list:
                        sk_list.append(sname)

        # Register active plugin-bundled skills (project/user overrides with same name win).
        for sk in applied.skills:
            if sk.name not in self.skill_index.skills:
                self.skill_index.add(sk)
            if sk.plugin:
                self._skill_origins.setdefault(sk.name, sk.plugin)

        if self.skill_index.names():
            self.registry.unregister("skill")
            self.registry.register(SkillTool(self.skill_index))

        self._prompt_sections = list(applied.prompt_sections)
        self._prompt_middleware = list(applied.prompt_middleware)
        self._tool_middleware = list(applied.tool_middleware)
        self._plugin_commands = dict(applied.commands)
        self._turn_policies = list(applied.turn_policies)

    @_in_workspace
    def mount_plugin(
        self,
        name: str,
        config: dict[str, Any] | None = None,
        *,
        plugin_dirs: list[Path] | None = None,
    ) -> tuple[bool, str]:
        """Hot-mount a plugin in place without rebuilding the AgentLoop.

        Returns `(ok, message)`.
        """
        from .plugins.loader import resolve_plugin

        if name in self._applied_plugins.handles and self._applied_plugins.handles[name].active:
            return True, f"plugin '{name}' is already enabled"

        plugin = resolve_plugin(name, plugin_dirs=plugin_dirs)
        if plugin is None:
            return False, f"plugin '{name}' not found"

        per_cfg = (self.config.plugins.get("config") or {}).get(name, {})
        merged_cfg = {**per_cfg, **(config or {})}
        handle = self._applied_plugins.mount_instance(
            name, plugin, self.registry, merged_cfg, host=self
        )
        if handle is None:
            reason = self._applied_plugins.skipped.get(name, "mount failed")
            return False, f"could not enable '{name}': {reason}"

        self._sync_from_applied(reload_disk_skills=True)
        self.rebuild_system_prompt()
        return True, f"enabled plugin '{name}'"

    @_in_workspace
    def unmount_plugin(self, name: str) -> list[str]:
        """Hot-unmount a plugin in place via its reversible `PluginHandle.dispose()`,
        cascade-unmounting any active plugins that depend on it."""
        unmounted = self._applied_plugins.unmount(name, self.registry)
        if unmounted:
            self._sync_from_applied(reload_disk_skills=True)
            self.rebuild_system_prompt()
        return unmounted

    # ---------- plugin API v2 host hooks ----------

    def bind_event_loop(self, loop: "asyncio.AbstractEventLoop | None") -> None:
        """Remember which asyncio loop owns the sink, so plugin threads can post to it."""
        self._event_loop = loop

    def _call_in_loop(self, fn: Callable[[], Any]) -> None:
        """Run `fn` on the bound event loop thread (directly if already there or if
        no loop is running, e.g. the CLI between turns)."""
        loop = self._event_loop
        if loop is None or loop.is_closed() or not loop.is_running():
            fn()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            fn()
        else:
            loop.call_soon_threadsafe(fn)

    def plugin_notify(self, plugin: str, message: str, *, level: str = "info") -> None:
        if level not in ("info", "warn", "error", "dim"):
            level = "info"
        text = redact(f"[{plugin}] {message}" if plugin else message)
        self._call_in_loop(lambda: self._sink.notice(text, level=level))

    def submit_plugin_prompt(self, plugin: str, text: str) -> bool:
        submit = self.prompt_submitter
        if submit is None:
            return False
        self._call_in_loop(lambda: submit(text, plugin))
        return True

    async def plugin_confirm(
        self,
        plugin: str,
        title: str,
        preview: str,
        *,
        allow_automated: bool = False,
    ) -> bool:
        """Route a plugin's one-shot confirmation request to the host's approval UI.

        Fail-closed when non-interactive (no confirm_callback) or during unattended
        automated turns (unless allow_automated=True).
        """
        cb = self._confirm_callback
        if cb is None:
            return False
        if not allow_automated:
            from .plugins.runtime import current_turn_context
            src = str(current_turn_context().get("source") or "user")
            if src != "user":
                return False
        label = (title or "").strip() or f"plugin:{plugin}"
        auto_cfg = getattr(self.config, "autonomy", None)
        allow_sv = bool(auto_cfg and auto_cfg.supervisor_enabled and auto_cfg.supervisor_allow_plugin_confirm)
        approved, _meta = await self._resolve_approval(
            label,
            {"plugin": plugin, "title": label},
            preview or "",
            category="plugin_confirm",
            allow_memory=False,
            allow_supervisor=allow_sv,
        )
        return approved

    async def _resolve_approval(
        self,
        tool_name: str,
        params: dict[str, Any],
        preview: str,
        *,
        category: str = "tool",
        allow_memory: bool = True,
        allow_supervisor: bool = True,
    ) -> tuple[bool, dict[str, Any]]:
        """Run the 3-layer approval funnel:
        1) ApprovalMemory (workspace safe rules)
        2) AI Supervisor (`aux_model` risk-graded, fail-closed, hard-invariant guarded)
        3) Interactive human confirmation callback
        """
        auto_cfg = getattr(self.config, "autonomy", None)
        risk_tier = str(getattr(self.config, "risk_tier", "standard") or "standard").strip().lower()
        if risk_tier == "high-stakes":
            allow_memory = False
            allow_supervisor = False

        # Layer A: workspace Approval Memory (only for normal tool/bash confirmations)
        if allow_memory and auto_cfg is not None and auto_cfg.approval_memory_enabled:
            matched = await asyncio.to_thread(
                self.approval_memory.match,
                self.workspace,
                tool_name,
                params,
                preview,
                risk_tier=risk_tier,
            )
            if matched is not None:
                pat = matched.get("pattern") or tool_name
                self.autonomy_audit.record(
                    kind="approval",
                    tool=tool_name,
                    decision="allow",
                    risk="low",
                    source="approval_memory",
                    reason=matched.get("note") or f"匹配记住规则: {pat}",
                    detail=pat,
                )
                self._sink.notice(f"⚡ 已按工作区记忆规则放行（{tool_name}: {pat}）", level="dim")
                return True, {"allow": True, "source": "approval_memory", "rule": matched}

        effective_preview = preview
        # Layer B: AI Supervisor (fail-closed, reasoning-blind, circuit-broken on consecutive denies)
        if allow_supervisor and auto_cfg is not None and auto_cfg.supervisor_enabled:
            sv_calls = int(getattr(self, "_turn_supervisor_calls", 0) or 0)
            consec_denies = int(getattr(self, "_turn_supervisor_consec_denies", 0) or 0)
            if (
                self._turn_supervisor_denies < auto_cfg.max_supervisor_denies_per_turn
                and consec_denies < 3
                and sv_calls < 12
            ):
                self._turn_supervisor_calls = sv_calls + 1
                sv = await self.ai_supervisor.evaluate(
                    client=self.client,
                    config=self.config,
                    telemetry=self.telemetry,
                    tool_name=tool_name,
                    params=params,
                    preview=preview,
                    user_goal=self._turn_user_goal,
                    workspace=self.workspace,
                    category=category,
                )
                self.autonomy_audit.record(
                    kind="approval",
                    tool=tool_name,
                    decision=sv.decision,
                    risk=sv.risk,
                    source=sv.source,
                    reason=sv.reason,
                    confidence=sv.confidence,
                    detail=sv.model,
                )
                if sv.decision == "allow":
                    self._turn_supervisor_consec_denies = 0
                    self._sink.notice(
                        f"🤖 AI 审批官已放行（{tool_name} · {sv.risk}）：{sv.reason}",
                        level="dim",
                    )
                    return True, {"allow": True, "source": "supervisor", "supervisor": sv.to_dict()}
                if sv.decision == "deny":
                    self._turn_supervisor_denies += 1
                    self._turn_supervisor_consec_denies = consec_denies + 1
                    self._sink.notice(
                        f"🤖 AI 审批官已拦截（{tool_name} · {sv.risk}）：{sv.reason}",
                        level="warn",
                    )
                    emit_ev = getattr(self, "plugin_event_sink", None)
                    if callable(emit_ev):
                        with contextlib.suppress(Exception):
                            emit_ev({
                                "type": "supervisor_denied",
                                "tool": tool_name,
                                "risk": sv.risk,
                                "reason": sv.reason,
                                "confidence": sv.confidence,
                                "preview": str(preview or "")[:600],
                            })
                    return False, {"allow": False, "source": "supervisor_deny", "reason": sv.reason}
                # ask_human -> enrich preview with supervisor note for faster human decision
                effective_preview = f"[AI 审批官建议人工确认 · risk={sv.risk}] {sv.reason}\n{preview}"
            else:
                self._sink.notice(
                    "AI 审批官本轮拦截已达熔断上限，后续审批交回人工确认",
                    level="warn",
                )

        # Layer C: interactive human confirmation
        cb = self._confirm_callback
        if cb is None:
            return False, {"allow": False, "source": "non_interactive"}
        decision = cb(tool_name, effective_preview)
        if inspect.isawaitable(decision):
            decision = await decision
        meta: dict[str, Any] = dict(decision) if isinstance(decision, dict) else {"allow": bool(decision)}
        approved = bool(meta.get("allow"))
        if approved and meta.get("remember") and allow_memory and auto_cfg is not None and auto_cfg.approval_memory_enabled:
            saved = await asyncio.to_thread(
                self.approval_memory.remember_from_approval,
                self.workspace,
                tool_name,
                params,
                preview,
                risk_tier=risk_tier,
            )
            if saved is not None:
                self._sink.notice(
                    f"📌 已记住工作区规则：{saved.get('pattern')}（可在 设置 → 自主与主动 中管理）",
                    level="dim",
                )
        return approved, meta

    async def _maybe_create_turn_checkpoint(self, tool_name: str) -> None:
        if self._is_subagent:
            return
        auto_cfg = getattr(self.config, "autonomy", None)
        if not (auto_cfg and auto_cfg.auto_checkpoint_enabled) or self._turn_checkpoint_created:
            return
        self._turn_checkpoint_created = True
        label = (self._turn_user_goal.strip().splitlines()[0][:64] if self._turn_user_goal.strip() else tool_name)
        cp = await asyncio.to_thread(
            self.checkpoint_mgr.create,
            self.workspace,
            label=label,
            session_id=self._cache_key,
        )
        if cp is not None:
            self.last_checkpoint = cp
            self.autonomy_audit.record(
                kind="checkpoint",
                tool=tool_name,
                decision="created",
                risk="low",
                source="auto_checkpoint",
                reason=f"已创建修改前检查点 {cp['id']}",
                detail=cp.get("label", ""),
            )
            self._sink.notice(
                f"🔖 已创建修改前自动检查点 {cp['id']}（可在 设置 → 自主与主动 一键回滚）",
                level="dim",
            )
            if self.plugin_event_sink is not None:
                with contextlib.suppress(Exception):
                    self._call_in_loop(lambda: self.plugin_event_sink({"type": "checkpoint_created", "checkpoint": cp}))

    def plugin_refresh_panel(self, panel_id: str) -> None:
        sink = self.plugin_event_sink
        if sink is None:
            return

        def _push() -> None:
            panel = self._applied_plugins.panels.get(panel_id)
            if panel is None or panel.auto_refresh_seconds is not None:
                return  # Opt-in panels are pulled by the visible Inspector.
            payload = self.render_panel(panel_id)
            if payload is not None:
                sink({"type": "panel_data", **payload})

        self._call_in_loop(_push)

    def ui_overrides_state(self) -> dict[str, Any]:
        """Merged branding/theme/css contributed by active plugins (for the Web UI)."""
        return self._applied_plugins.ui

    def panels_state(self) -> list[dict[str, Any]]:
        """List dynamic UI panels and sandboxed plugin apps registered by active plugins."""
        return [
            {
                "id": p.id,
                "title": p.title,
                "plugin": p.plugin,
                "description": p.description,
                "placement": getattr(p, "placement", "inspector") or "inspector",
                "nav_entry": bool(getattr(p, "nav_entry", False)),
                "icon": str(getattr(p, "icon", "") or ""),
                "layout": str(getattr(p, "layout", "auto") or "auto"),
                "is_app": getattr(p, "app_html", None) is not None,
                **({"auto_refresh_seconds": p.auto_refresh_seconds}
                   if p.auto_refresh_seconds is not None else {}),
            }
            for p in self._applied_plugins.panels.values()
        ]

    @_in_workspace
    def render_panel(self, panel_id: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Invoke a plugin panel's `render()` callback and return its payload.

        Supports both legacy zero-arg `render()` callbacks and interactive
        `render(params: dict)` callbacks transparently.
        """
        panel = self._applied_plugins.panels.get(panel_id)
        if panel is None:
            return None
        try:
            call_params = dict(params) if isinstance(params, dict) else {}
            accepts_params = False
            try:
                sig = inspect.signature(panel.render)
                for p in sig.parameters.values():
                    if p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.VAR_POSITIONAL,
                        inspect.Parameter.VAR_KEYWORD,
                    ):
                        accepts_params = True
                        break
            except (TypeError, ValueError):
                accepts_params = False
            data = panel.render(call_params) if accepts_params else panel.render()
            if not isinstance(data, dict):
                data = {"markdown": str(data)}
            return {
                "id": panel.id,
                "title": panel.title,
                "plugin": panel.plugin,
                "description": panel.description,
                "placement": getattr(panel, "placement", "inspector") or "inspector",
                "layout": str(getattr(panel, "layout", "auto") or "auto"),
                "is_app": getattr(panel, "app_html", None) is not None,
                **data,
            }
        except Exception as exc:
            return {
                "id": panel.id,
                "title": panel.title,
                "plugin": panel.plugin,
                "error": f"{type(exc).__name__}: {exc}",
            }

    @_in_workspace
    def render_app_html(self, panel_id: str) -> tuple[str | None, str | None]:
        """Return `(html, error)` for a plugin app registered via `ctx.register_app`."""
        panel = self._applied_plugins.panels.get(panel_id)
        if panel is None:
            return None, "panel not found"
        src = getattr(panel, "app_html", None)
        if src is None:
            return None, "panel is not a custom HTML app"
        try:
            html = src() if callable(src) else str(src)
            if not isinstance(html, str):
                html = str(html)
            return html, None
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    async def invoke_panel_rpc(
        self,
        panel_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a whitelisted JSON-RPC call originating from a sandboxed plugin app."""
        panel = self._applied_plugins.panels.get(panel_id)
        if panel is None:
            return {"ok": False, "error": f"panel '{panel_id}' not found"}
        if getattr(panel, "app_html", None) is None:
            return {"ok": False, "error": f"panel '{panel_id}' does not accept app RPC"}
        m = str(method or "").strip()
        if not m:
            return {"ok": False, "error": "missing RPC method"}
        args = dict(params) if isinstance(params, dict) else {}

        # Built-in safe host bridge methods
        if m == "host/ping":
            return {"ok": True, "panel_id": panel.id, "plugin": panel.plugin}
        if m == "host/notify":
            msg = str(args.get("message") or "").strip()
            lvl = str(args.get("level") or "info").strip()
            if msg:
                self.plugin_notify(panel.plugin or panel.id, msg, level=lvl)
            return {"ok": True}
        if m == "host/submit_prompt":
            text = str(args.get("text") or "").strip()
            if not text:
                return {"ok": False, "error": "text is required"}
            accepted = self.submit_plugin_prompt(panel.plugin or panel.id, text)
            return {"ok": bool(accepted), "ui_action": "open_chat" if args.get("open_chat", True) else None}
        if m == "host/open_chat":
            return {"ok": True, "ui_action": "open_chat"}

        handler = getattr(panel, "on_rpc", None)
        if not callable(handler):
            return {"ok": False, "error": f"panel '{panel_id}' has no RPC handler for '{m}'"}

        token = _ws.set(self.workspace)
        try:
            res = handler(m, args)
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, dict) and "ok" in res:
                return res
            return {"ok": True, "result": res}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            _ws.reset(token)

    @_in_workspace
    def reload_skills(self) -> list[str]:
        """Hot-reload disk skills + active plugin skills and refresh system prompt.

        Called automatically after `install_skill` or writing into `.codelet/skills/`
        so newly installed or created skills become usable on the very next turn.
        """
        self._sync_from_applied(reload_disk_skills=True)
        self.rebuild_system_prompt()
        return self.skill_index.names()

    async def _decide_turn(self, text: str) -> TurnPolicy | None:
        """First policy a plugin returns wins. A failing policy is skipped: the
        turn then runs as it would without one."""
        for fn in self._turn_policies:
            try:
                decision = fn(text)
                if inspect.isawaitable(decision):
                    decision = await decision
            except Exception as exc:
                self._sink.notice(f"turn policy skipped: {exc}", level="dim")
                continue
            if decision is not None:
                return decision
        return None

    @_in_workspace
    def run_command(self, name: str, args: str = "") -> str | None:
        """Run a plugin-registered slash command; returns its status string, or
        None if no such command. The result is shown to the user, not the model."""
        fn = self._plugin_commands.get(name.lstrip("/"))
        if fn is None:
            return None
        try:
            return str(fn(args))
        except Exception as exc:
            return f"/{name} failed: {exc}"

    @_in_workspace
    def activate_plugin_file(self, path: "Path") -> list[str]:
        """Load a single plugin file and apply it to this LIVE loop, then rebuild
        the system prompt so the model sees any new tools on its next turn.

        Used by the `evolve` self-evolution plugin: the agent authors a tool, we
        write it to a plugin file, and call this to register it mid-session
        without a restart. Returns the names of tools newly added to the registry.
        Raises on load failure so the caller can report it to the model.
        """
        from .plugins.loader import _load_from_file
        from .plugins.base import PluginContext

        plugin = _load_from_file(path)
        if plugin is None:
            raise RuntimeError(f"could not load a plugin from {path}")
        before = set(self.registry.names())
        ctx = PluginContext(self.registry, {}, host=self)
        plugin.setup(ctx)  # registers tool(s) into self.registry as a side effect
        # Merge this plugin's non-registry contributions into the live loop.
        self._prompt_sections.extend(ctx.prompt_sections)
        self._prompt_middleware.extend(ctx.prompt_middleware)
        self._tool_middleware.extend(ctx.tool_middleware)
        self._plugin_commands.update(ctx.commands)
        self._turn_policies.extend(ctx.turn_policies)
        added = [n for n in self.registry.names() if n not in before]
        for n in added:
            self._tool_origins[n] = "evolved"
        self.rebuild_system_prompt()
        return added

    def inherit_plugins_from(self, parent: "AgentLoop") -> None:
        """Sub-agents call this to inherit the parent's plugin middleware, prompt
        sections, and commands (tools already come via the copied registry)."""
        self._prompt_sections = list(parent._prompt_sections)
        self._prompt_middleware = list(parent._prompt_middleware)
        self._tool_middleware = list(parent._tool_middleware)
        self._plugin_commands = dict(parent._plugin_commands)

    def reload_decision_client(self, settings_data: dict[str, Any] | None = None) -> None:
        """Load or refresh the optional System-1 decision client (Jev)."""
        try:
            from .llm.decision import DecisionClient
            from .settings import load_settings
            data = settings_data if settings_data is not None else load_settings(self.workspace)
            dc = DecisionClient.from_settings(data)
            if dc is not None:
                def _on_decision_usage(ev: dict[str, Any]) -> None:
                    tag = str(ev.get("tag") or "").strip()
                    kind = (f"decision:{tag}" if tag else "decision") if ev.get("ok") else (
                        f"decision_error:{tag}" if tag else "decision_error"
                    )
                    usage: dict[str, Any] = {
                        "input_tokens": int(ev.get("input_tokens") or 0),
                        "output_tokens": int(ev.get("output_tokens") or 0),
                        "latency_ms": float(ev.get("latency_ms") or 0.0),
                    }
                    if ev.get("provider_cost_usd") is not None:
                        usage["provider_cost_usd"] = ev["provider_cost_usd"]
                    self.telemetry.record_aux(str(ev.get("model") or dc.model), usage, kind)

                dc.usage_sink = _on_decision_usage
            self.decision_client = dc
        except Exception:
            self.decision_client = None
        if hasattr(self, "permission_gate") and self.permission_gate is not None:
            self.permission_gate.decision_client = self.decision_client

    def set_cache_key(self, key: str | None) -> None:
        """Bind a stable prompt-cache routing key (typically the session id)."""
        clean = (key or "").strip()
        if clean:
            self._cache_key = clean[:64]

    def set_permission_mode(self, mode: PermissionMode | str) -> None:
        """Switch permission mode while preserving the prompt KV cache.

        When the conversation is still empty, rebuild the static system prompt
        directly. Once turns exist, keep the static system prompt prefix intact
        and rely on `_with_mode_notice()` to deliver the mode change in the
        trailing user message so the cached prefix is not invalidated.
        """
        self.config.permission_mode = mode if isinstance(mode, PermissionMode) else PermissionMode(str(mode).lower())
        if not self.context.messages:
            self.rebuild_system_prompt()

    def _matches_sandbox_excluded_command(
        self,
        command: str,
        tool: Tool,
        params: dict[str, Any],
    ) -> str | None:
        """Return matching `sandbox.excluded_commands` prefix if this command may
        safely bypass the sandbox on a local non-high-stakes workspace."""
        from .autonomy.supervisor import check_hard_invariant
        from .config import normalize_risk_tier
        from .shell_policy import command_matches_remembered_prefix

        if normalize_risk_tier(getattr(self.config, "risk_tier", "standard")) == "high-stakes":
            return None
        sbx = getattr(self.config, "sandbox", None)
        excluded = list(getattr(sbx, "excluded_commands", None) or [])
        if not excluded:
            return None
        if self.permission_gate.needs_forced_human_confirmation(tool, params) is not None:
            return None
        hard, _ = check_hard_invariant("bash", {"command": command}, "")
        if hard:
            return None
        for pat in excluded:
            if command_matches_remembered_prefix(command, pat):
                return pat
        return None

    def _remember_sandbox_excluded_command(self, command: str) -> str | None:
        """Persist a safe normalized prefix into `sandbox.excluded_commands` for
        this workspace (blocked in `high-stakes` and for hard invariants/trampolines)."""
        from .autonomy.supervisor import check_hard_invariant
        from .config import normalize_risk_tier
        from .shell_policy import extract_rememberable_bash_prefix

        if normalize_risk_tier(getattr(self.config, "risk_tier", "standard")) == "high-stakes":
            return None
        hard, _ = check_hard_invariant("bash", {"command": command}, "")
        if hard:
            return None
        prefix = extract_rememberable_bash_prefix(command)
        if not prefix:
            return None
        sbx = getattr(self.config, "sandbox", None)
        if sbx is not None and prefix not in sbx.excluded_commands:
            sbx.excluded_commands.append(prefix)
        persist_cb = getattr(self, "_on_persist_sandbox_excluded", None)
        if callable(persist_cb):
            with contextlib.suppress(Exception):
                persist_cb(self.workspace, [prefix])
        return prefix

    def sandbox_summary(self) -> str:
        """One-line description of the active sandbox for the system prompt & UI."""
        from .sandbox import resolve_backend

        cfg = self.config.sandbox.normalized()
        backend = resolve_backend(cfg)
        if cfg.mode == "off" or backend.name == "host":
            return "Sandbox: off (commands run directly on host)"
        return (
            f"Sandbox: {backend.name} (mode: {cfg.mode}, network: {cfg.network}) — "
            "bash runs sandboxed automatically; pass bypass_sandbox=true only if a command "
            "genuinely requires writing outside the workspace or unrestricted network (user confirmation required)."
        )

    @_in_workspace
    def rebuild_system_prompt(self) -> None:
        """(Re)build the system prompt from the current registry/mode/model, plus
        any plugin-contributed sections. Callers use this after a runtime switch."""
        from .persona import build_persona_section

        self._prompt_mode = self.config.permission_mode.value
        persona_sec = build_persona_section(
            risk_tier=getattr(self.config, "risk_tier", "standard"),
            permission_mode=self.config.permission_mode.value,
        )
        self.context.set_system_prompt(build_system_prompt(
            self.registry,
            permission_mode=self.config.permission_mode.value,
            skill_index=self.skill_index,
            model=self.config.model,
            sections=self._prompt_sections,
            disabled_skills=self._disabled_skills,
            sandbox_summary=self.sandbox_summary(),
            persona_section=persona_sec,
        ))

    # ---------- runtime tool/skill toggles (GUI hot-plug) ----------

    def activate_deferred_tools(self, names: Any) -> list[str]:
        """Activate deferred tool schemas for the remainder of this session."""
        activated: list[str] = []
        for raw in (names or ()):
            name = str(raw or "").strip()
            if not name or name in self._disabled_tools:
                continue
            tool = self.registry.get(name)
            if tool is not None and getattr(tool, "deferred", False):
                self._activated_deferred_tools.add(name)
                activated.append(name)
        return activated

    def tools_state(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "enabled": t.name not in self._disabled_tools,
                "source": self._tool_origins.get(t.name, "core"),
                "read_only": bool(getattr(t, "read_only", False)),
                "deferred": bool(getattr(t, "deferred", False)),
                "activated": (not getattr(t, "deferred", False)) or (t.name in self._activated_deferred_tools),
            }
            for t in self.registry.all_tools()
        ]

    @_in_workspace
    def plugins_state(self) -> list[dict[str, Any]]:
        return list_available_plugins(self.config.plugins, applied=self._applied_plugins)

    def plugin_commands_state(self) -> list[dict[str, str]]:
        return [
            {"name": name, "description": "plugin command", "source": "plugin"}
            for name in sorted(self._plugin_commands.keys())
        ]

    def todos_state(self) -> list[dict[str, str]]:
        return [
            {"content": t.content, "status": t.status, "activeForm": t.active_form}
            for t in self.todo_store.todos
        ]

    def completed_todos_state(self) -> list[dict[str, Any]]:
        return [dict(b) for b in (getattr(self.todo_store, "completed_history", None) or [])[:5]]

    @_in_workspace
    async def compact_now(self, focus: str = "") -> dict[str, Any]:
        """Manually compact conversation context (used by /compact & Cockpit)."""
        return await self.context.force_compact(
            self.client, pinned=self._pinned_state(), focus=focus
        )

    @_in_workspace
    async def ask_btw(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        include_context: bool = True,
        images: list[dict[str, Any]] | None = None,
        on_text: "Callable[[str], None] | None" = None,
    ) -> str:
        """Isolated side-panel Q&A (`/btw`): never mutates `self.context.messages`,
        runs with `tools=[]` so it can even execute concurrently while a main turn
        is in flight."""
        return await run_btw(
            client=self.client,
            config=self.config,
            telemetry=self.telemetry,
            context_messages=self.context.messages,
            question=question,
            history=history,
            include_context=include_context,
            images=images,
            on_text=on_text,
        )

    def export_markdown(self) -> str:
        """Render the current conversation as clean Markdown for `/export`."""
        lines = [
            f"# codelet conversation ({self.config.model})",
            "",
        ]
        for m in self.context.messages:
            role = "You" if m.get("role") == "user" else "codelet"
            content = m.get("content", "")
            if isinstance(content, str):
                if content.strip():
                    lines.extend([f"## {role}", "", content.strip(), ""])
                continue
            if not isinstance(content, list):
                continue
            texts = [str(b.get("text", "")).strip() for b in content if isinstance(b, dict) and b.get("type") == "text"]
            tools = [f"`{b.get('name')}`" for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
            body = "\n\n".join(t for t in texts if t)
            if tools:
                body = (body + "\n\n" if body else "") + "Tools: " + ", ".join(tools)
            if body:
                lines.extend([f"## {role}", "", body, ""])
        return "\n".join(lines).rstrip() + "\n"

    def skills_state(self) -> list[dict[str, Any]]:
        out = []
        for name in self.skill_index.names():
            s = self.skill_index.get(name)
            if s is not None:
                plugin = self._skill_origins.get(name) or s.plugin
                source = f"plugin:{plugin}" if plugin else (s.scope or "standalone")
                out.append({
                    "name": name,
                    "description": s.description,
                    "enabled": name not in self._disabled_skills,
                    "source": source,
                    "plugin": plugin,
                    "scope": s.scope or "standalone",
                    "category": s.category or "",
                })
        return out

    def set_tool_enabled(self, name: str, enabled: bool) -> None:
        if enabled:
            self._disabled_tools.discard(name)
        else:
            self._disabled_tools.add(name)

    def set_skill_enabled(self, name: str, enabled: bool) -> None:
        if enabled:
            self._disabled_skills.discard(name)
        else:
            self._disabled_skills.add(name)
        self.rebuild_system_prompt()  # skills live in the system prompt index

    def _read_cache_key(self, tool_input: dict[str, Any]) -> tuple[str, int, int] | None:
        raw_path = str(tool_input.get("path") or "").strip()
        if not raw_path:
            return None
        try:
            p = Path(raw_path)
            if not p.is_absolute():
                p = (self.workspace / p).resolve()
            else:
                p = p.resolve()
        except OSError:
            return None
        offset = int(tool_input.get("offset") or 1)
        limit = int(tool_input.get("limit") or 0)
        return (str(p), offset, limit)

    def _is_read_still_in_context(self, call_id: str, digest: bytes) -> bool:
        for message in reversed(self.context.messages):
            blocks = message.get("content")
            if message.get("role") != "user" or not isinstance(blocks, list):
                continue
            for block in blocks:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and block.get("tool_use_id") == call_id):
                    content = block.get("content")
                    return isinstance(content, str) and hashlib.sha256(content.encode()).digest() == digest
        return False

    def _invalidate_read_cache(self, path_str: str) -> None:
        if not path_str or not self._read_file_cache:
            return
        try:
            p = Path(path_str)
            resolved = str((self.workspace / p).resolve() if not p.is_absolute() else p.resolve())
        except OSError:
            resolved = path_str
        for k in [k for k in self._read_file_cache if k[0] == resolved]:
            self._read_file_cache.pop(k, None)

    async def _exec_with_middleware(self, name: str, tool: Any, tool_input: dict[str, Any], *, call_id: str = "") -> ToolResult:
        """Run tool.aexecute through the plugin `wrap_tool` middleware chain."""
        async def base() -> ToolResult:
            pre_st = None
            if name == "read_file":
                key = self._read_cache_key(tool_input)
                if key is not None:
                    try:
                        pre_st = Path(key[0]).stat()
                    except OSError:
                        pre_st = None
                if key is not None and key in self._read_file_cache:
                    cached_mtime, cached_size, previous_id, digest = self._read_file_cache[key]
                    if (
                        pre_st is not None
                        and pre_st.st_mtime_ns == cached_mtime
                        and pre_st.st_size == cached_size
                        and self._is_read_still_in_context(previous_id, digest)
                    ):
                        return ToolResult(
                            output=(
                                f"[unchanged since earlier read in this session — "
                                f"content of `{tool_input.get('path')}` (offset={key[1]}, limit={key[2] or 'default'}) "
                                "is already in context above]"
                            )
                        )
                    if pre_st is None:
                        self._read_file_cache.pop(key, None)

            res = await tool.aexecute(tool_input)

            if name == "read_file" and not res.is_error:
                key = self._read_cache_key(tool_input)
                if call_id and key is not None and pre_st is not None and len(res.output or "") >= 200:
                    try:
                        post_st = Path(key[0]).stat()
                        # Only cache when the file did not change during the read (prevents stale cache poisoning).
                        if post_st.st_mtime_ns == pre_st.st_mtime_ns and post_st.st_size == pre_st.st_size:
                            digest = hashlib.sha256(res.output.encode()).digest()
                            self._read_file_cache[key] = (post_st.st_mtime_ns, post_st.st_size, call_id, digest)
                            if len(self._read_file_cache) > 128:
                                oldest = next(iter(self._read_file_cache))
                                self._read_file_cache.pop(oldest, None)
                    except OSError:
                        pass
            elif name in ("write_file", "edit_file") and not res.is_error:
                self._invalidate_read_cache(str(tool_input.get("path") or ""))
            return res

        call_next = base
        for mw in reversed(self._tool_middleware):
            call_next = self._link_mw(mw, name, tool_input, call_next)
        return await call_next()

    @staticmethod
    def _link_mw(mw: Any, name: str, tool_input: dict[str, Any], nxt: Any) -> Any:
        async def _c() -> ToolResult:
            return await mw(name, tool_input, nxt)
        return _c

    async def _call_llm(self) -> tuple[LLMResponse, bool]:
        if "_chat_blocking" in self.__dict__:
            # Preserve test stubs that replace `agent._chat_blocking` on bare instances.
            response, streamed = await invoke_model(
                self._chat_blocking, self._sink, streaming=self._stream, wait_first=self._spin_until_first_token,
            )
            self._record_usage(response)
            return response, streamed

        # Prepare request & mutate loop/context state on the event-loop thread so
        # worker threads only perform pure network I/O.
        req_kwargs, meta = self._prepare_chat_request()

        def _pure_chat(
            on_text: "Callable[[str], None] | None" = None,
            on_reasoning: "Callable[[str], None] | None" = None,
        ) -> LLMResponse:
            kw = dict(req_kwargs)
            kw["on_text"] = on_text
            if on_reasoning is not None and meta["accepts_reasoning"]:
                kw["on_reasoning"] = on_reasoning
            return self.client.chat(**kw)

        response, streamed = await invoke_model(
            _pure_chat, self._sink, streaming=self._stream, wait_first=self._spin_until_first_token,
        )
        self._finalize_chat_response(response, meta)
        self._record_usage(response)
        return response, streamed

    def _append_directive_once(self, tag: str, directive: str) -> None:
        """Persist a lightweight directive onto the trailing user message in
        `self.context.messages` once so history remains strictly append-only and
        never causes step-to-step tail prefix cache mismatches."""
        if not self.context.messages:
            return
        last = self.context.messages[-1]
        if last.get("role") != "user":
            return
        content = last.get("content")
        if isinstance(content, str):
            if tag in content:
                return
            last["content"] = f"{content}\n\n{directive}"
        elif isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "text" and tag in str(b.get("text") or "") for b in content):
                return
            last["content"] = [*content, {"type": "text", "text": directive}]

    @staticmethod
    def _inject_ephemeral_at(
        api_messages: list[dict[str, Any]],
        idx: int,
        directive: str,
    ) -> list[dict[str, Any]]:
        """Return a shallow-copied message list with `directive` appended to
        `api_messages[idx]` without mutating `self.context.messages`."""
        if not api_messages or idx < 0 or idx >= len(api_messages):
            return api_messages
        target = api_messages[idx]
        if target.get("role") != "user":
            return api_messages
        content = target.get("content")
        if isinstance(content, str):
            new_content: Any = f"{content}\n\n{directive}"
        elif isinstance(content, list):
            new_content = [*content, {"type": "text", "text": directive}]
        else:
            return api_messages
        out = list(api_messages)
        out[idx] = {**target, "content": new_content}
        return out

    def _ephemeral_user_idx(self, api_messages: list[dict[str, Any]]) -> int:
        idx = getattr(self, "_turn_user_idx", None)
        if isinstance(idx, int) and 0 <= idx < len(api_messages) and api_messages[idx].get("role") == "user":
            return idx
        return len(api_messages) - 1

    def _with_todo_reminder(self, api_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach an ephemeral `<todo_reminder>` at the current turn's anchor
        user message: stays byte-identical across all tool steps in the same turn
        (preserving prompt cache) while never mutating persisted history."""
        if (
            self.context.depth != 0
            or not self.todo_store.todos
            or "todo_write" in self._disabled_tools
            or self.registry.get("todo_write") is None
            or not api_messages
        ):
            return api_messages
        cached = getattr(self, "_turn_todo_reminder", None)
        if cached is not None:
            if not cached:
                return api_messages
            return self._inject_ephemeral_at(api_messages, self._ephemeral_user_idx(api_messages), cached)

        open_items = [t for t in self.todo_store.todos if t.status != "completed"]
        if not open_items:
            self._turn_todo_reminder = ""
            return api_messages
        # Skip nagging if the model already called todo_write in the last 6 messages.
        for msg in api_messages[-6:]:
            c = msg.get("content")
            if msg.get("role") == "assistant" and isinstance(c, list):
                for block in c:
                    if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "todo_write":
                        self._turn_todo_reminder = ""
                        return api_messages
        idx = self._ephemeral_user_idx(api_messages)
        target = api_messages[idx]
        if target.get("role") != "user":
            return api_messages
        if isinstance(target.get("content"), str) and target["content"].startswith(self.AUTO_CONTINUE_TAG):
            self._turn_todo_reminder = ""
            return api_messages                          # the auto-continue prompt already lists open items

        done = len(self.todo_store.todos) - len(open_items)
        total = len(self.todo_store.todos)
        lines = [
            "<todo_reminder>",
            f"Your active `todo_write` checklist still has {len(open_items)} open item(s) ({done}/{total} completed):",
        ]
        for t in open_items[:8]:
            mark = "[~] in_progress" if t.status == "in_progress" else "[ ] pending"
            lines.append(f"- {mark}: {t.content}")
        lines.append(
            "If any of these are already finished, update them to `completed` via `todo_write` "
            "(or pass `todos=[]` if the old checklist is obsolete)."
        )
        lines.append("</todo_reminder>")
        reminder = "\n".join(lines)
        self._turn_todo_reminder = reminder
        return self._inject_ephemeral_at(api_messages, idx, reminder)

    def _with_mode_notice(self, api_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """When permission_mode changed mid-session without rebuilding the static
        system prompt, persist a single `<mode_change>` directive onto the
        trailing user message and sync `_prompt_mode` so subsequent steps stay
        strictly append-only and preserve KV Cache."""
        current = self.config.permission_mode.value
        if current == self._prompt_mode or not api_messages:
            return api_messages
        last = api_messages[-1]
        if last.get("role") != "user":
            return api_messages
        from .system_prompt import format_mode_notice
        notice = format_mode_notice(current)
        self._append_directive_once("<mode_change", notice)
        self._prompt_mode = current
        return self.context.get_api_messages()

    def _with_turn_note(self, api_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach this turn's ephemeral `<turn_note>` / `<turn_policy_reset>` at
        the turn's anchor user message so multi-step loops keep an immutable
        cached prefix without polluting persisted history."""
        note = self._turn_transient_note
        if not note or not api_messages:
            return api_messages
        return self._inject_ephemeral_at(api_messages, self._ephemeral_user_idx(api_messages), note)

    def _update_adaptive_step_effort(
        self,
        *,
        auto_cfg: Any,
        round_all_probes: bool,
        round_had_progress: bool,
        round_had_error: bool,
        had_intervention: bool,
    ) -> None:
        """Step down reasoning_effort by one notch during extended pure read-only
        probe chains on cache-safe (non-Anthropic/non-Claude) models, and restore
        full base effort immediately on writes, errors, or stuck interventions."""
        if auto_cfg is None or not getattr(auto_cfg, "adaptive_step_effort_enabled", True):
            self._readonly_probe_rounds = 0
            self._step_effort_override = None
            return
        prov_val = str(getattr(getattr(self.config, "provider", None), "value", "") or "").lower()
        model_l = str(getattr(self.config, "model", "") or "").lower()
        # Anthropic/Claude thinking budget changes invalidate prompt cache -> leave untouched.
        if prov_val == "anthropic" or "claude" in model_l:
            self._readonly_probe_rounds = 0
            self._step_effort_override = None
            return
        if round_all_probes and not round_had_progress and not round_had_error and not had_intervention:
            self._readonly_probe_rounds += 1
        else:
            self._readonly_probe_rounds = 0
            self._step_effort_override = None
            return
        if self._readonly_probe_rounds >= 3:
            base = str(self._turn_effort_override or getattr(self.config, "reasoning_effort", "auto") or "auto").strip().lower()
            stepped = {"high": "medium", "medium": "low"}.get(base)
            self._step_effort_override = stepped
        else:
            self._step_effort_override = None

    def active_tool_schemas(self) -> list[dict[str, Any]]:
        """Return deterministically sorted API tool schemas currently visible to the model
        (filtering disabled tools and unactivated deferred tools)."""
        has_any_deferred = any(
            getattr(t, "deferred", False) and t.name not in self._disabled_tools
            for t in self.registry.all_tools()
        )
        visible_tools: list[Tool] = []
        for t in self.registry.all_tools():
            if t.name in self._disabled_tools:
                continue
            if t.name == "tool_search" and not has_any_deferred:
                continue
            if getattr(t, "deferred", False) and t.name not in self._activated_deferred_tools:
                continue
            visible_tools.append(t)
        return sorted(
            (t.to_api_schema() for t in visible_tools),
            key=lambda s: str(s.get("name") or ""),
        )

    def _prepare_chat_request(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build provider kwargs and cache-shape metadata on the event-loop thread."""
        schemas = self.active_tool_schemas()
        if self._turn is not None and self._turn.label == "continue_text":
            schemas = []
        api_msgs = self._with_turn_note(
            self._with_todo_reminder(
                self._with_mode_notice(self.context.get_api_messages())
            )
        )
        kwargs: dict[str, Any] = {
            "messages": api_msgs,
            "system": self.context.system_prompt,
            "tools": schemas,
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "on_text": None,
        }
        accepts_reasoning = False
        # Only pass optional kwargs when the client accepts them (keeps test stubs compatible).
        try:
            sig = inspect.signature(self.client.chat)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            accepts_reasoning = "on_reasoning" in sig.parameters or has_varkw
            effort = (
                self._step_effort_override
                or self._turn_effort_override
                or getattr(self.config, "reasoning_effort", "auto")
            )
            if effort and effort != "auto" and ("reasoning_effort" in sig.parameters or has_varkw):
                kwargs["reasoning_effort"] = effort
            if self._cache_key and ("prompt_cache_key" in sig.parameters or has_varkw):
                kwargs["prompt_cache_key"] = self._cache_key
        except (TypeError, ValueError):
            pass
        # Compare only static prompt material, never hash or store the transcript.
        # Python hashes stay in memory and are used solely for diagnostic hints.
        shape = (self.context.compactions, self.context.cleared_results,
                 hash(kwargs["system"]), hash(json.dumps(schemas, ensure_ascii=False, default=str)))
        prev = self.telemetry.turns[-1] if self.telemetry.turns else None
        meta = {
            "shape": shape,
            "prev": prev,
            "last_shape": self._last_cache_shape,
            "gap": time.time() - prev.ts if prev and prev.ts else 0,
            "model": kwargs["model"],
            "accepts_reasoning": accepts_reasoning,
        }
        return kwargs, meta

    def _finalize_chat_response(self, response: LLMResponse, meta: dict[str, Any]) -> None:
        shape = meta["shape"]
        last_shape = meta["last_shape"]
        prev = meta["prev"]
        gap = meta["gap"]
        self._last_cache_shape = shape
        if response.usage:
            changes = ("history", "results", "system", "tools")
            response.usage["prefix_change"] = (
                ",".join(k for k, a, b in zip(changes, shape, last_shape) if a != b) or "stable"
                if last_shape else "baseline"
            )
        if response.usage and response.usage.get("cache_read_tokens") == 0:
            if prev is None:
                hint = "first_call"
            elif prev.model and prev.model != meta["model"]:
                hint = "model_changed"
            elif last_shape is None:
                hint = "resumed"
            elif shape[:2] != last_shape[:2]:
                hint = "compacted"
            elif shape[2:] != last_shape[2:]:
                hint = "prefix_changed"
            elif 0 < self.config.compact_cache_ttl_seconds <= gap:
                hint = "long_gap"
            elif response.usage.get("cache_write_tokens"):
                hint = "cache_write"
            else:
                hint = "unknown"
            response.usage["cache_hint"] = hint

    def _chat_blocking(
        self,
        on_text: "Callable[[str], None] | None" = None,
        on_reasoning: "Callable[[str], None] | None" = None,
    ) -> LLMResponse:
        kwargs, meta = self._prepare_chat_request()
        kwargs["on_text"] = on_text
        if on_reasoning is not None and meta["accepts_reasoning"]:
            kwargs["on_reasoning"] = on_reasoning
        response = self.client.chat(**kwargs)
        self._finalize_chat_response(response, meta)
        return response

    def _trace(self, kind: str, **fields: Any) -> None:
        if self.trajectory is not None:
            self.trajectory.record(kind, **fields)

    def _record_usage(self, response: LLMResponse) -> None:
        self._last_cost = None
        if response.usage:
            # Anchor context before recording so context_tokens reflects the real call.
            self.context.note_usage(response.usage)
            row = self.telemetry.record_chat(
                self.config.model,
                response.usage,
                context_tokens=self.context.estimate_tokens(),
            )
            self._last_cost = row.cost_usd

    def _pinned_state(self) -> str:
        """State re-attached verbatim after an L2 summary: the plan and checklist
        must not be paraphrased away along with the conversation that produced them."""
        parts: list[str] = []
        plan = getattr(self, "plan_state", None)
        if isinstance(plan, dict) and (plan.get("content") or "").strip():
            status = str(plan.get("status") or "draft")
            ver = int(plan.get("version") or 1)
            title = str(plan.get("title") or "Plan").strip()
            path = str(plan.get("path") or "").strip()
            where = f" ({path})" if path else ""
            parts.append(
                f"Active plan [{status}, v{ver}]: {title}{where}. "
                "Use read_file on the plan path if you need exact steps."
            )
        if self.todo_store.todos:
            parts.append(self.todo_store.render_plain())
        return "\n\n".join(parts)

    def _cap_output(self, tool_use_id: str, output: str, *, tool_name: str = "") -> str:
        """L0: cap one tool output by CJK-aware budget (`max_output_chars`), keeping
        head and tail. For `read_file`, avoid duplicating workspace files into temp spill;
        instead instruct paging with offset/limit."""
        raw_cap = self.config.max_output_chars
        # CJK characters average ~1 token/char vs ~0.25 token/char for ASCII code.
        # Compute an effective cap so Chinese-heavy outputs do not inflate 4x in tokens.
        sample = output[:2000]
        cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f")
        cjk_ratio = cjk / max(1, len(sample))
        cap = int(raw_cap / (1.0 + 1.5 * cjk_ratio))
        cap = max(min(raw_cap, 2000), min(raw_cap, cap))
        if len(output) <= cap:
            return output
        if tool_name == "read_file":
            where = "use read_file(path, offset=..., limit=...) to inspect specific line ranges"
        else:
            path = spill(tool_use_id, output)
            where = f"full output saved to {path}" if path else "full output could not be saved"
        # Shell commands almost always place failures/tracebacks/summaries at the end,
        # so keep 25% head + 75% tail for bash; keep balanced 50/50 for other tools.
        if tool_name == "bash":
            head = max(1, cap // 4)
            tail = max(1, cap - head)
        else:
            head = max(1, cap // 2)
            tail = max(1, cap - head)
        omitted = len(output) - head - tail
        return (f"{output[:head]}\n\n[... {omitted} chars omitted; "
                f"{where} ...]\n\n{output[-tail:]}")

    async def _spin_until_first_token(self, queue: StreamQueue) -> StreamItem:
        return await wait_for_first(self._sink, queue)

    def _emit_tool(self, kind: str, tool_use_id: str, *args: Any) -> None:
        callback = getattr(self._sink, kind)
        if self.report:
            self.report.event(kind, tool_use_id=tool_use_id, name=args[0],
                              failed=bool(args[2]) if kind == "tool_result" else False)
        # Preserve third-party sinks that predate correlated tool events.
        sig_params = inspect.signature(callback).parameters
        if "tool_use_id" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()):
            callback(*args, tool_use_id=tool_use_id)
        else:
            callback(*args)

    def _render_response(self, response: LLMResponse, streamed: bool = False) -> None:
        for block in response.raw_content:
            if block["type"] == "text":
                if streamed:
                    continue  # already emitted live during streaming
                self._sink.text_block(block["text"])
            elif block["type"] == "tool_use":
                self._emit_tool("tool_start", block.get("id", ""), block["name"], block.get("input") or {})

    async def _dispatch_parallel(self, tool_calls: list[ToolCall]) -> list[dict[str, Any]]:
        def on_error(call: ToolCall, exc: Exception) -> dict[str, Any]:
            message = f"Dispatcher error: {exc}"
            self._emit_tool("tool_result", call.id, call.name, message, True)
            return self._error_result(call.id, message)

        return await dispatch_tools(tool_calls, self._dispatch_one, on_error)

    async def _dispatch_one(self, call: ToolCall, batch: int = 1) -> dict[str, Any]:
        started = Trajectory.now_ms()
        tok = _CURRENT_TOOL_USE_ID.set(call.id)
        try:
            result, outcome, raw = await self._dispatch_gated(call)
        finally:
            _CURRENT_TOOL_USE_ID.reset(tok)
        elapsed_ms = round(Trajectory.now_ms() - started, 1)
        if self.trajectory is not None:
            self._trace("tool_call", tool_use_id=call.id, name=call.name,
                        input=self.trajectory.tool_input(dict(call.input or {})),
                        outcome=outcome, is_error=bool(result.get("is_error")),
                        output=clip(raw, OUTPUT_CAP), output_chars=len(raw),
                        latency_ms=elapsed_ms, batch=batch)
        if outcome != "ok":
            agent_label = (
                self.trajectory.agent
                if self.trajectory is not None
                else (f"sub{self.context.depth}" if self.context.depth > 0 else "main")
            )
            record_tool_failure(
                tool=call.name,
                outcome=outcome,
                output=raw,
                tool_input=dict(call.input or {}),
                latency_ms=elapsed_ms,
                model=getattr(self.config, "model", ""),
                workspace=str(self.workspace),
                agent=agent_label,
            )
        return result

    async def _dispatch_gated(self, call: ToolCall) -> tuple[dict[str, Any], str, str]:
        """Run one tool_use through every gate. Returns (tool_result, outcome, raw output).

        `outcome` names which gate stopped it, if one did -- the trajectory
        keeps "not allowed" apart from "tool failed".
        """
        tool = self.registry.get(call.name)
        if tool is None:
            msg = f"Unknown tool '{call.name}'"
            self._emit_tool("tool_result", call.id, call.name, msg, True)
            return self._error_result(call.id, msg), "unknown_tool", msg
        if getattr(tool, "deferred", False) and call.name not in self._activated_deferred_tools:
            self._activated_deferred_tools.add(call.name)
        if call.name in self._disabled_tools:
            msg = f"Tool '{call.name}' is disabled."
            self._emit_tool("tool_result", call.id, call.name, msg, True)
            return self._error_result(call.id, msg), "disabled", msg

        # PreToolUse hooks: may rewrite tool input or block execution.
        tool_input: dict[str, Any] = dict(call.input or {})
        if self.hooks.has_hooks("PreToolUse"):
            outcome = await self.hooks.fire("PreToolUse", {
                "event": "PreToolUse",
                "tool_name": call.name,
                "tool_input": tool_input,
            })
            if outcome.blocked:
                msg = outcome.block_reason or "PreToolUse hook blocked execution"
                self._sink.notice(f"[hook block] {msg}", level="error")
                msg = f"PreToolUse blocked: {msg}"
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "hook_blocked", msg
            if "tool_input" in outcome.overrides and isinstance(outcome.overrides["tool_input"], dict):
                tool_input = outcome.overrides["tool_input"]

        denial = self.permission_gate.check(
            tool, tool_input, defer_confirm=(self._confirm_callback is not None)
        )
        if denial is not None:
            # Keep denial details inside the collapsible tool-result card (which
            # auto-expands on error) instead of also spamming a duplicate red
            # chat banner at the bottom of the turn.
            self._emit_tool("tool_result", call.id, call.name, denial.output, True)
            return self._error_result(call.id, denial.output), "permission_denied", denial.output

        if self._turn is not None and self._turn.read_only and not tool.is_read_only(tool_input):
            # Model-facing instruction stays in tool_result (never leaked as a
            # chat notice banner); UI records a concise blocked tool outcome
            # inside the collapsible execution trace.
            msg = (f"Blocked: this turn was routed as '{self._turn.label}', so tools that change "
                   "files are off. Tell the user what you would change and ask them to confirm; "
                   "their reply turns changes back on.")
            ui_msg = f"Blocked ({self._turn.label} turn is read-only): write tool '{call.name}' skipped."
            self._emit_tool("tool_result", call.id, call.name, ui_msg, True)
            return self._error_result(call.id, msg), "readonly_blocked", msg

        # Strip any untrusted internal bypass flag from model input.
        exec_input = dict(tool_input)
        exec_input.pop("_sandbox_bypass_approved", None)
        sbx_active = (
            call.name == "bash"
            and getattr(self.config, "sandbox", None) is not None
            and self.config.sandbox.normalized().mode != "off"
        )
        proactive_bypass = sbx_active and bool(exec_input.get("bypass_sandbox"))

        # Kernel-enforced remote redline guard (cannot be bypassed by plugins or AUTO mode).
        from .plugins.runtime import current_turn_origin
        turn_origin = current_turn_origin()
        remote_force_confirm_reason = ""
        if turn_origin != "local":
            from .web.remote_guard import evaluate_remote_tool
            verdict = evaluate_remote_tool(
                call.name,
                exec_input,
                workspace=self.workspace,
                proactive_bypass=proactive_bypass,
            )
            if verdict.action == "deny":
                msg = f"Remote redline blocked: {verdict.reason}"
                self._sink.notice(msg, level="error")
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "remote_redline_blocked", msg
            if verdict.action == "confirm":
                remote_force_confirm_reason = verdict.reason

        # Proactive sandbox bypass ALWAYS requires explicit user confirmation unless
        # the command matches a workspace-remembered safe `sandbox.excluded_commands` prefix
        # on a non-high-stakes local workspace (e.g. `gh pr`, `pip install`, `conda install`).
        if sbx_active and turn_origin == "local":
            cmd_for_excl = str(exec_input.get("command") or "").strip()
            if cmd_for_excl and (proactive_bypass or self.config.permission_mode == PermissionMode.AUTO):
                matched_excl = self._matches_sandbox_excluded_command(cmd_for_excl, tool, exec_input)
                if matched_excl:
                    exec_input["_sandbox_bypass_approved"] = True
                    proactive_bypass = False
                    self._sink.notice(
                        f"⚡ 已按工作区免沙盒规则直通（{matched_excl}）",
                        level="dim",
                    )

        if proactive_bypass:
            if self._confirm_callback is None:
                msg = "Sandbox bypass denied: non-interactive sessions cannot bypass the sandbox."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "sandbox_bypass_denied", msg
            cmd = str(exec_input.get("command", "")).strip()
            reason = str(exec_input.get("bypass_reason", "")).strip() or "Model requested unsandboxed host execution"
            preview = f"[SANDBOX BYPASS]\nReason: {reason}\n$ {cmd}"
            decision = self._confirm_callback("bash_sandbox_bypass", preview)
            if inspect.isawaitable(decision):
                decision = await decision
            meta_bp: dict[str, Any] = dict(decision) if isinstance(decision, dict) else {"allow": bool(decision)}
            approved = bool(meta_bp.get("allow"))
            if not approved:
                self._sink.notice("sandbox bypass rejected by user", level="warn")
                msg = "User rejected sandbox bypass request."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "user_rejected", msg
            exec_input["_sandbox_bypass_approved"] = True
            if meta_bp.get("remember"):
                saved_excl = self._remember_sandbox_excluded_command(cmd)
                if saved_excl:
                    self._sink.notice(
                        f"📌 已记住工作区免沙盒命令：{saved_excl}（后续 AUTO 模式将自动宿主机直通）",
                        level="dim",
                    )

        # Remote side-effect confirmation (even in AUTO mode, never skipped by memory/supervisor).
        if remote_force_confirm_reason:
            if self._confirm_callback is None:
                msg = f"{remote_force_confirm_reason} (non-interactive remote session denied)."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "remote_confirm_denied", msg
            cmd_preview = str(exec_input.get("command") or "").strip()
            preview = f"[REMOTE CONFIRM · {remote_force_confirm_reason}]\n" + (
                f"$ {cmd_preview}" if cmd_preview else str(exec_input)
            )
            if self.report:
                self.report.event("approval", tool_use_id=call.id)
            approved, _meta = await self._resolve_approval(
                call.name,
                exec_input,
                preview,
                category="remote_side_effect",
                allow_memory=False,
                allow_supervisor=False,
            )
            if self.report:
                self.report.event("decision", tool_use_id=call.id, approved=approved)
            if not approved:
                self._sink.notice("remote side-effect rejected by user", level="warn")
                msg = "User rejected the remote side-effect operation."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "user_rejected", msg

        # Fail-closed guard for non-interactive subagents in ASK/NORMAL mode:
        # never silently bypass confirmation for write/mutating tools when no
        # interactive confirm_callback is wired.
        if (
            self._is_subagent
            and self._confirm_callback is None
            and not proactive_bypass
            and not remote_force_confirm_reason
            and self.config.permission_mode in (PermissionMode.ASK, PermissionMode.NORMAL)
            and (call.name in _DIFF_CONFIRM_TOOLS or tool.confirm_in_ask)
        ):
            msg = (
                f"Permission denied: non-interactive subagent cannot execute '{call.name}' "
                f"in {self.config.permission_mode.value.upper()} mode without user confirmation. "
                "Return the proposed change to the parent agent so the user can approve."
            )
            self._emit_tool("tool_result", call.id, call.name, msg, True)
            return self._error_result(call.id, msg), "permission_denied", msg

        # Workspace/tier forced human confirmation (enforced EVEN in AUTO mode and
        # fail-closed when non-interactive, e.g. scheduled/headless runs).
        forced_confirm_reason = self.permission_gate.needs_forced_human_confirmation(tool, exec_input)
        if forced_confirm_reason and not remote_force_confirm_reason:
            if self._confirm_callback is None:
                msg = f"Permission denied: non-interactive execution blocked ({forced_confirm_reason})."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "forced_confirm_denied", msg
            cmd_preview = str(exec_input.get("command") or "").strip()
            path_preview = str(exec_input.get("path") or "").strip()
            detail = f"$ {cmd_preview}" if cmd_preview else (path_preview or str(exec_input))
            forced_preview = f"[CONFIRM REQUIRED · {forced_confirm_reason}]\n{detail}"
            if self.report:
                self.report.event("approval", tool_use_id=call.id)
            approved, _meta = await self._resolve_approval(
                call.name,
                exec_input,
                forced_preview,
                category="forced_redline",
                allow_memory=False,
                allow_supervisor=False,
            )
            if self.report:
                self.report.event("decision", tool_use_id=call.id, approved=approved)
            if not approved:
                self._sink.notice(f"rejected by user ({forced_confirm_reason})", level="warn")
                msg = f"User rejected high-risk operation ({forced_confirm_reason})."
                self._emit_tool("tool_result", call.id, call.name, msg, True)
                return self._error_result(call.id, msg), "user_rejected", msg

        # Diff preview + confirmation for destructive writes (ASK / NORMAL) and
        # non-whitelisted bash commands. Routed through the sync/async callback
        # so the Web GUI never blocks on terminal `input()`.
        if self._confirm_callback is not None and not proactive_bypass and not remote_force_confirm_reason and not forced_confirm_reason:
            preview: str | None = None
            if (
                self.config.permission_mode in (PermissionMode.ASK, PermissionMode.NORMAL)
                and (call.name in _DIFF_CONFIRM_TOOLS or tool.confirm_in_ask)
            ):
                if not self.permission_gate.can_auto_allow_workspace_edit(call.name, exec_input):
                    preview = await asyncio.to_thread(tool.preview_diff, exec_input)
            elif call.name == "bash" and await asyncio.to_thread(self.permission_gate.needs_bash_confirmation, tool, exec_input):
                cmd = str(exec_input.get("command", "")).strip()
                preview = f"$ {cmd}" if cmd else None

            if preview:
                if self.report:
                    self.report.event("approval", tool_use_id=call.id)
                approved, meta = await self._resolve_approval(
                    call.name,
                    exec_input,
                    preview,
                    category="tool",
                    allow_memory=True,
                    allow_supervisor=True,
                )
                if self.report:
                    self.report.event("decision", tool_use_id=call.id, approved=approved)
                if not approved:
                    if meta.get("source") == "supervisor_deny":
                        reason = str(meta.get("reason") or "Blocked by AI Supervisor")
                        msg = f"AI Supervisor blocked the proposed change: {reason}"
                        self._emit_tool("tool_result", call.id, call.name, msg, True)
                        return self._error_result(call.id, msg), "supervisor_denied", msg
                    self._sink.notice("rejected by user", level="warn")
                    msg = "User rejected the proposed change."
                    self._emit_tool("tool_result", call.id, call.name, msg, True)
                    return self._error_result(call.id, msg), "user_rejected", msg

        if not tool.is_read_only(exec_input):
            await self._maybe_create_turn_checkpoint(call.name)

        import time as _time
        started_wall = _time.time()
        started_mono = _time.perf_counter()
        self.context.record_tool_timing(call.id, started_wall)
        try:
            result: ToolResult = await self._exec_with_middleware(call.name, tool, exec_input, call_id=call.id)
        except Exception as exc:
            result = ToolResult(output=f"Tool raised: {exc}", is_error=True)

        # Reactive sandbox escalation: if a sandboxed bash command was blocked by NTFS
        # or the outbound domain allowlist, offer the user a one-shot retry (either
        # adding the blocked domain(s) to the allowlist or retrying on host once).
        if (
            sbx_active
            and result.sandbox_blocked
            and not exec_input.get("_sandbox_bypass_approved")
        ):
            cmd = str(exec_input.get("command", "")).strip()
            self.recent_sandbox_blocks.append({
                "ts": _time.time(),
                "command": cmd[:200],
                "backend": result.sandbox_backend,
                "reason": result.sandbox_reason,
                "blocked_hosts": list(result.sandbox_blocked_hosts),
            })
            if len(self.recent_sandbox_blocks) > 20:
                self.recent_sandbox_blocks = self.recent_sandbox_blocks[-20:]

            if self._confirm_callback is not None:
                hosts_line = (
                    f"Blocked domains: {', '.join(result.sandbox_blocked_hosts)}\n"
                    if result.sandbox_blocked_hosts else ""
                )
                esc_preview = (
                    f"[SANDBOX BLOCKED — Retry outside sandbox once?]\n"
                    f"Backend: {result.sandbox_backend} ({self.config.sandbox.mode})\n"
                    f"Reason: {result.sandbox_reason}\n"
                    f"{hosts_line}"
                    f"$ {cmd}"
                )
                auto_cfg = getattr(self.config, "autonomy", None)
                allow_sv_retry = bool(auto_cfg and auto_cfg.supervisor_enabled and auto_cfg.supervisor_allow_sandbox_retry)
                approved, meta = await self._resolve_approval(
                    "bash_sandbox_retry",
                    exec_input,
                    esc_preview,
                    category="sandbox_retry",
                    allow_memory=False,
                    allow_supervisor=allow_sv_retry,
                )
                allow_domains: list[str] = [
                    str(d).strip().lower() for d in (meta.get("allow_domains") or []) if str(d).strip()
                ]

                if approved:
                    retry_input = dict(exec_input)
                    short_cmd = cmd.splitlines()[0][:72] + ("…" if len(cmd.splitlines()[0]) > 72 else "")
                    if allow_domains:
                        for dom in allow_domains:
                            if dom not in self.config.sandbox.allowed_domains:
                                self.config.sandbox.allowed_domains.append(dom)
                        if meta.get("persist_domain"):
                            persist_cb = getattr(self, "_on_persist_sandbox_domains", None)
                            if callable(persist_cb):
                                with contextlib.suppress(Exception):
                                    persist_cb(allow_domains)
                        persisted_tag = "（已永久加入白名单）" if meta.get("persist_domain") else "（仅本次会话生效）"
                        self._sink.notice(
                            f"Sandbox allowed domain(s) {', '.join(allow_domains)}{persisted_tag} — retrying: {short_cmd}",
                            level="dim",
                        )
                    else:
                        retry_input["_sandbox_bypass_approved"] = True
                        if meta.get("remember"):
                            saved_excl = self._remember_sandbox_excluded_command(cmd)
                            if saved_excl:
                                self._sink.notice(
                                    f"📌 已记住工作区免沙盒命令：{saved_excl}（后续 AUTO 模式将自动宿主机直通）",
                                    level="dim",
                                )
                        self._sink.notice(
                            f"Retrying on host (one-shot sandbox bypass approved): {short_cmd}",
                            level="dim",
                        )
                    try:
                        result = await self._exec_with_middleware(call.name, tool, retry_input, call_id=call.id)
                    except Exception as exc:
                        result = ToolResult(output=f"Tool raised: {exc}", is_error=True)
        if self.report and not result.is_error and call.name in ("write_file", "edit_file"):
            self.report.edit(str(exec_input.get("path", "")), getattr(result, "line_changes", None))
        # Mask plugin secrets (e.g. a bash `env` dump) before the output reaches the UI,
        # hooks, the model context or an L0 spill file.
        masked = redact(result.output) if isinstance(result.output, str) else result.output
        if masked is not result.output:
            result = ToolResult(output=masked, is_error=result.is_error)
        duration_ms = round((_time.perf_counter() - started_mono) * 1000.0, 1)
        self.context.record_tool_timing(call.id, started_wall, duration_ms)
        if self.report and call.name == "bash" and re.match(
            r"^\s*(?:python(?:3)?\s+-m\s+)?(?:pytest|unittest|node\s+--test|npm\s+test|pnpm\s+test|vitest|jest|cargo\s+test|go\s+test)\b",
            str(exec_input.get("command") or ""), re.I,
        ):
            self.report.verify("bash", not result.is_error, result.output, duration_ms)

        self._tool_call_counts[call.name] = self._tool_call_counts.get(call.name, 0) + 1
        ui_output = result.output
        if isinstance(ui_output, str) and len(ui_output) > 32_768:
            omitted = len(ui_output) - 32_768
            ui_output = (
                ui_output[:8_192]
                + f"\n\n[... {omitted:,} chars omitted in UI preview ...]\n\n"
                + ui_output[-24_576:]
            )
        self._emit_tool("tool_result", call.id, call.name, ui_output, result.is_error)
        if not result.is_error:
            if call.name == "todo_write":
                emit_todos = getattr(self._sink, "todos_updated", None)
                if callable(emit_todos):
                    emit_todos(self.todos_state())
            elif self.context.depth == 0 and (
                call.name == "install_skill"
                or (
                    call.name in ("write_file", "edit_file")
                    and (
                        ".codelet/skills" in str(tool_input.get("path", "")).replace("\\", "/").lower()
                        or str(tool_input.get("path", "")).replace("\\", "/").lower().endswith("/skill.md")
                    )
                )
            ):
                self.reload_skills()

        # PostToolUse: best-effort logging, never blocks the result.
        if self.hooks.has_hooks("PostToolUse"):
            await self.hooks.fire("PostToolUse", {
                "event": "PostToolUse",
                "tool_name": call.name,
                "tool_input": tool_input,
                "tool_output": result.output,
                "is_error": result.is_error,
            })

        return {
            "type": "tool_result",
            "tool_use_id": call.id,
            "content": self._cap_output(call.id, result.output, tool_name=call.name),  # hooks saw it uncapped
            "is_error": result.is_error,
        }, ("error" if result.is_error else "ok"), result.output

    @staticmethod
    def _error_result(tool_use_id: str, message: str) -> dict[str, Any]:
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": message,
            "is_error": True,
        }

    async def ask_user_questions(self, questions: list[dict[str, Any]]) -> dict[str, Any]:
        """Prompt the user with structured clarifying questions (used by `ask_user_question`)."""
        if self._ask_user_callback is None:
            result: dict[str, Any] = {"skipped": True, "answers": {}}
        else:
            res = self._ask_user_callback(questions)
            if inspect.isawaitable(res):
                res = await res
            result = dict(res) if isinstance(res, dict) else {"skipped": True, "answers": {}}

        # If a custom turn policy temporarily locked the turn as "unclear" (read-only),
        # completing clarifying Q&A resolves the ambiguity and unlocks writes in-turn.
        if (
            self._turn is not None
            and self._turn.read_only
            and self._turn.label == "unclear"
            and self.config.permission_mode != PermissionMode.PLAN
        ):
            self._turn = TurnPolicy("edit", read_only=False, note="")
            result["_turn_unlocked"] = True
            self._sink.notice("turn: edit (unlocked after clarification)", level="dim")
            emit_fn = getattr(self._sink, "_emit", None)
            if callable(emit_fn):
                with contextlib.suppress(Exception):
                    emit_fn({
                        "type": "turn_policy",
                        "label": "edit",
                        "read_only": False,
                        "source": "clarification",
                    })
        return result

    def _default_ask_user(self, questions: list[dict[str, Any]]) -> dict[str, Any]:
        """Interactive terminal fallback for `ask_user_question` in CLI REPL mode."""
        answers: dict[str, Any] = {}
        for q in questions:
            self.console.print(f"\n[bold cyan][{q.get('header', 'Question')}][/bold cyan] [bold]{q.get('question', '')}[/bold]")
            opts = q.get("options") or []
            for idx, opt in enumerate(opts, 1):
                rec = " [green](Recommended)[/green]" if opt.get("recommended") else ""
                desc = f" — [dim]{opt['description']}[/dim]" if opt.get("description") else ""
                self.console.print(f"  {idx}. {opt['label']}{rec}{desc}")
            hint = "number(s) comma-separated, custom text, or Enter for #1" if q.get("multiSelect") else "number, custom text, or Enter for #1"
            try:
                raw = self.console.input(f"[bold]Choice[/bold] ({hint}): ").strip()
            except (EOFError, KeyboardInterrupt):
                return {"skipped": True, "answers": {}}
            if not raw:
                answers[q["id"]] = {"selected": [opts[0]["label"]] if opts else [], "custom": ""}
                continue
            selected: list[str] = []
            custom_parts: list[str] = []
            tokens = [p.strip() for p in raw.split(",")] if q.get("multiSelect") else [raw]
            for tok in tokens:
                if tok.isdigit() and 1 <= int(tok) <= len(opts):
                    selected.append(opts[int(tok) - 1]["label"])
                elif tok:
                    custom_parts.append(tok)
            answers[q["id"]] = {"selected": selected, "custom": ", ".join(custom_parts)}
        return {"skipped": False, "answers": answers}

    def _emit_mode_changed(self, new_mode: str, prev_mode: str, source: str, reason: str = "") -> None:
        if self._on_mode_change is not None:
            with contextlib.suppress(Exception):
                self._on_mode_change(new_mode, source)
        emit_fn = getattr(self._sink, "_emit", None)
        if callable(emit_fn):
            with contextlib.suppress(Exception):
                emit_fn({
                    "type": "mode_changed",
                    "mode": new_mode,
                    "previous_mode": prev_mode,
                    "source": source,
                    "reason": reason,
                })

    def enter_plan_mode(self, reason: str = "") -> str:
        """Voluntarily switch into read-only PLAN mode (Claude Code EnterPlanMode)."""
        cur = self.config.permission_mode
        if cur == PermissionMode.PLAN:
            return (
                "Already in PLAN mode (read-only). Inspect files, call `ask_user_question` "
                "if requirements are ambiguous, and call `exit_plan_mode` when your plan is ready."
            )
        self._pre_plan_mode = cur
        self.set_permission_mode(PermissionMode.PLAN)
        self._sink.notice(
            f"mode: plan (entered by agent{f' — {reason}' if reason else ''})",
            level="dim",
        )
        self._emit_mode_changed("plan", cur.value, "enter_plan_mode", reason=reason)
        why = f" Reason: {reason}." if reason else ""
        return (
            f"[Entered PLAN mode (read-only); previous mode '{cur.value}' saved]{why} "
            "Write and mutating shell tools are now blocked. Inspect the codebase with read-only "
            "tools, call `ask_user_question` if key choices are ambiguous, and then call "
            "`exit_plan_mode(title, plan, summary)` to present your concrete plan for approval."
        )

    def _update_plan_state_for_approval(self, title: str, plan: str, status: str) -> dict[str, Any]:
        prev = self.plan_state if isinstance(self.plan_state, dict) else {}
        prev_ver = int(prev.get("version") or 0)
        prev_content = str(prev.get("content") or "")
        version = prev_ver if (prev_ver > 0 and prev_content == plan) else (prev_ver + 1)
        state = {
            **prev,
            "title": title,
            "content": plan,
            "status": status,
            "version": version,
            "updated_at": time.time(),
        }
        self.plan_state = state
        emit_fn = getattr(self._sink, "_emit", None)
        if callable(emit_fn):
            with contextlib.suppress(Exception):
                emit_fn({"type": "plan", "plan": state})
        return state

    def _apply_plan_decision(self, title: str, plan: str, res: dict[str, Any], default_target: PermissionMode) -> str:
        from .tools.plan_mode import format_plan_approval_result

        decision = str(res.get("decision") or "reject").strip().lower()
        feedback = str(res.get("feedback") or "").strip()
        if decision == "approve":
            raw_target = str(res.get("target_mode") or "").strip().lower()
            if raw_target in ("auto", "normal", "ask"):
                target = PermissionMode(raw_target)
            else:
                target = default_target
            prev_val = self.config.permission_mode.value
            self.set_permission_mode(target)
            self._pre_plan_mode = None
            if self._turn is not None and (self._turn.read_only or self._turn.label == "plan"):
                self._turn = TurnPolicy("edit", read_only=False, note="")
                emit_fn = getattr(self._sink, "_emit", None)
                if callable(emit_fn):
                    with contextlib.suppress(Exception):
                        emit_fn({
                            "type": "turn_policy",
                            "label": "edit",
                            "read_only": False,
                            "source": "plan_approved",
                        })
            self._update_plan_state_for_approval(title, plan, "approved")
            self._sink.notice(f"plan approved -> switched to {target.value} mode", level="dim")
            self._emit_mode_changed(target.value, prev_val, "exit_plan_mode")
            return format_plan_approval_result("approve", target_mode=target.value, feedback=feedback)

        status = "draft"
        self._update_plan_state_for_approval(title, plan, status)
        if decision == "revise":
            return format_plan_approval_result("revise", feedback=feedback)
        return format_plan_approval_result("reject", feedback=feedback)

    async def exit_plan_mode(self, *, title: str, plan: str, summary: str = "") -> str:
        """Present a finalized plan for interactive approval and unlock writes on approve."""
        default_target = (
            self._pre_plan_mode
            if (self._pre_plan_mode is not None and self._pre_plan_mode != PermissionMode.PLAN)
            else PermissionMode.AUTO
        )
        state = self._update_plan_state_for_approval(title, plan, "pending_approval")
        payload = {
            "title": title,
            "plan": plan,
            "summary": summary,
            "version": state.get("version", 1),
            "target_mode": default_target.value,
        }
        if self._plan_approval_callback is None:
            res: dict[str, Any] = {"decision": "reject", "feedback": ""}
        else:
            raw = self._plan_approval_callback(payload)
            if inspect.isawaitable(raw):
                raw = await raw
            res = dict(raw) if isinstance(raw, dict) else {"decision": "reject", "feedback": ""}
        return self._apply_plan_decision(title, plan, res, default_target)

    def exit_plan_mode_sync(self, *, title: str, plan: str, summary: str = "") -> str:
        """Synchronous fallback for `ExitPlanModeTool.execute`."""
        default_target = (
            self._pre_plan_mode
            if (self._pre_plan_mode is not None and self._pre_plan_mode != PermissionMode.PLAN)
            else PermissionMode.AUTO
        )
        state = self._update_plan_state_for_approval(title, plan, "pending_approval")
        payload = {
            "title": title,
            "plan": plan,
            "summary": summary,
            "version": state.get("version", 1),
            "target_mode": default_target.value,
        }
        if self._plan_approval_callback is None:
            res: dict[str, Any] = {"decision": "reject", "feedback": ""}
        else:
            raw = self._plan_approval_callback(payload)
            res = dict(raw) if isinstance(raw, dict) else {"decision": "reject", "feedback": ""}
        return self._apply_plan_decision(title, plan, res, default_target)

    def _default_plan_approval(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Interactive terminal fallback for `exit_plan_mode` in CLI REPL mode."""
        title = str(payload.get("title") or "Implementation Plan")
        plan = str(payload.get("plan") or "")
        target = str(payload.get("target_mode") or "auto")
        self.console.print(f"\n[bold cyan]Plan ready for approval:[/bold cyan] [bold]{title}[/bold]")
        self.console.print(plan)
        try:
            raw = self.console.input(
                f"[bold]Approve plan & switch to {target}?[/bold] [y=approve / r=revise / n=cancel]: "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            return {"decision": "reject", "feedback": ""}
        low = raw.lower()
        if low in ("y", "yes", ""):
            return {"decision": "approve", "target_mode": target, "feedback": ""}
        if low in ("r", "revise"):
            try:
                fb = self.console.input("[bold]Revision feedback:[/bold] ").strip()
            except (EOFError, KeyboardInterrupt):
                fb = ""
            return {"decision": "revise", "feedback": fb}
        if low in ("n", "no"):
            return {"decision": "reject", "feedback": ""}
        return {"decision": "revise", "feedback": raw}

    def _default_confirm(self, tool_name: str, diff: str) -> bool:
        """Render a colored diff via Rich and prompt for y/n.

        Used only when the loop is interactive (no `confirm_callback` override).
        """
        self.console.print(f"\n[bold]proposed change via [cyan]{tool_name}[/cyan]:[/bold]")
        self.console.print(Syntax(diff, "diff", theme="ansi_dark", line_numbers=False))
        try:
            answer = self.console.input("[bold]apply this change?[/bold] [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes")
