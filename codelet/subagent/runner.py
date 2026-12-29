"""SubAgent runner.

A subagent is a fresh AgentLoop with:
  - a separate ConversationContext (parent's history does NOT leak in)
  - a stripped system prompt (subagent guidance + skill index, no parent CLAUDE.md)
  - shared tools / LLM client / skill index from the parent
  - depth = parent.depth + 1, hard-capped at MAX_SUBAGENT_DEPTH

Result protocol:
  The final assistant text is returned as a single summary string, truncated
  to MAX_SUMMARY_CHARS. Per-subagent turn cap is half the parent's max_turns
  (or PER_SUBAGENT_TURN_CAP, whichever is smaller) -- the spawning side can
  override.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.console import Console

from ..config import Config
from ..context import ConversationContext
from ..events import NullSink
from ..hooks.runner import HookRunner
from ..llm.base import LLMClient
from ..skills.loader import SkillIndex
from ..telemetry import Telemetry
from ..tools.base import ToolRegistry

if TYPE_CHECKING:  # avoid circular at runtime
    from ..agent_loop import AgentLoop


MAX_SUBAGENT_DEPTH = 2          # default cap: parent (0) -> subagent (1) -> sub-subagent (2).
PER_SUBAGENT_TURN_CAP = 35      # default worker max turns per subagent (configurable via Config.subagent_max_turns)
EXPLORE_DEFAULT_TURN_CAP = 20   # default explore max turns when effort='standard' and max_turns not overridden
MAX_SUMMARY_CHARS = 8_000       # default summary char cap back to parent (configurable via Config.subagent_max_summary_chars)
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 180.0  # wall-clock soft cap per subagent (0 = unlimited)
MAX_SAVED_SUBAGENTS = 10        # per-parent LRU cache size for resumable subagents
MAX_TRACE_STEPS = 40            # max tool steps retained per subagent for UI trace view

EXPLORE_TOOLS: tuple[str, ...] = ("read_file", "glob", "grep", "web_search", "web_fetch")
_EXPLORE_ALIASES = frozenset({
    "explore", "explorer", "research", "researcher", "search",
    "read", "readonly", "read-only", "read_only", "audit", "review", "inspector",
})

_READ_ONLY_INTENT_RE = re.compile(
    r"(?:\b(?:read[- ]?only|explore|audit|research|investigate|analy[sz]e|inspect|"
    r"summari[sz]e|survey|review|locate|explain|check|triage|diagnose)\b|"
    r"只读|调研|审计|排查|分析|探索|梳理|查阅|检索|总结|检查|诊断)",
    re.IGNORECASE,
)
_WRITE_INTENT_RE = re.compile(
    r"(?:\b(?:edit|write|modify|implement|refactor|create|delete|remove|fix|patch|"
    r"update|rename|run|execute|pytest|unittest|build|install|commit|push|deploy|"
    r"migrate|rewrite|apply|generate\s+(?:file|code|patch))\b|"
    r"修改|编辑|编写|实现|重构|创建|新增|删除|移除|修复|更新|运行|执行|测试|提交|安装|构建|改动|改写|落盘)",
    re.IGNORECASE,
)
_TRANSIENT_ERR_RE = re.compile(
    r"(?:apiconnectionerror|apitimeouterror|remoteprotocolerror|connecterror|"
    r"readerror|readtimeout|connection\s+reset|eof\s+occurred|broken\s+pipe|"
    r"temporarily\s+unavailable|\b50[234]\b)",
    re.IGNORECASE,
)


def normalize_agent_type(raw: str | None) -> str:
    """Normalize free-form `agent_type` strings into two stable presets (`explore` | `worker`).

    Keeping a fixed 2-role enum prevents prompt/cache-key fragmentation across
    consecutive subagent spawns and lets `explore` run as a slim read-only preset.
    """
    val = str(raw or "").strip().lower().replace(" ", "_")
    if val in _EXPLORE_ALIASES:
        return "explore"
    return "worker"


def normalize_effort(raw: str | None) -> str:
    """Normalize task difficulty / budget tier into `quick` | `standard` | `thorough`."""
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if val in ("quick", "fast", "low", "brief", "shallow"):
        return "quick"
    if val in ("thorough", "very_thorough", "deep", "high", "exhaustive"):
        return "thorough"
    return "standard"


def resolve_subagent_budget(
    agent_type: str,
    effort: str | None,
    *,
    cfg_turns: int,
    cfg_timeout: float,
    max_turns_override: int | None = None,
    timeout_override: float | None = None,
) -> tuple[int, float, str]:
    """Compute `(max_turns, timeout_seconds, normalized_effort)` for a subagent.

    Role-aware defaults:
      - `quick`:    12 (explore) / 18 (worker), bounded by `cfg_turns`
      - `standard`: min(cfg_turns, 20) (explore) / cfg_turns (worker, default 35)
      - `thorough`: max(cfg_turns, 35) (explore) / max(cfg_turns, 60) (worker)
    An explicit `max_turns_override` always wins (1..100). When the resolved step
    budget is high (>25) and `cfg_timeout` is a real interactive timeout (>=30s),
    soft wall-clock timeout scales proportionally (up to 600s) so large budgets
    don't get cut short prematurely at 180s.
    """
    is_explore = normalize_agent_type(agent_type) == "explore"
    norm_effort = normalize_effort(effort)
    base_turns = max(1, min(100, int(cfg_turns)))
    base_timeout = max(0.0, float(cfg_timeout))

    if max_turns_override is not None:
        turns = max(1, min(100, int(max_turns_override)))
    elif norm_effort == "quick":
        turns = min(base_turns, 12 if is_explore else 18)
    elif norm_effort == "thorough":
        turns = min(100, max(base_turns, 35 if is_explore else 60))
    else:
        turns = min(base_turns, EXPLORE_DEFAULT_TURN_CAP) if is_explore else base_turns

    if timeout_override is not None:
        timeout_s = max(0.0, float(timeout_override))
    elif base_timeout <= 0.0:
        timeout_s = 0.0
    elif norm_effort == "quick":
        timeout_s = min(base_timeout, 120.0)
    elif norm_effort == "thorough":
        timeout_s = max(base_timeout, 360.0 if is_explore else 480.0) if base_timeout >= 30.0 else base_timeout
    else:
        timeout_s = base_timeout
        if base_timeout >= 30.0 and turns > 25:
            timeout_s = max(base_timeout, min(600.0, float(turns) * 8.0))

    if timeout_override is None and base_timeout >= 30.0 and max_turns_override is not None and turns > 25:
        timeout_s = max(timeout_s, min(600.0, float(turns) * 8.0))

    return turns, timeout_s, norm_effort


def infer_agent_type(
    raw: str | None,
    *,
    description: str = "",
    prompt: str = "",
    allowed_tools: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Resolve effective role (`explore` | `worker`).

    Explicit `agent_type` always wins. When omitted, infer `explore` if
    `allowed_tools` is strictly a subset of `EXPLORE_TOOLS` OR if the task
    description/prompt clearly signals read-only exploration/audit/research
    without write/edit/shell/test intent. Empty/ambiguous specs stay `worker`.
    """
    if raw is not None and str(raw).strip():
        return normalize_agent_type(raw)
    if allowed_tools:
        norm_allowed = {str(t).strip() for t in allowed_tools if str(t).strip()}
        if norm_allowed and norm_allowed.issubset(set(EXPLORE_TOOLS)):
            return "explore"
    combined = f"{description}\n{prompt}".strip()
    if not combined:
        return "worker"
    if _READ_ONLY_INTENT_RE.search(combined) and not _WRITE_INTENT_RE.search(combined):
        return "explore"
    return "worker"


def _is_trivial_summary(text: str) -> bool:
    """Return True when a subagent's final text is empty, placeholder, divider-only
    (e.g. '---'), or a dangling interim narration fragment ('Now let me ...:')."""
    stripped = (text or "").strip()
    if not stripped or stripped == "(max turns reached without a final response)":
        return True
    cleaned = re.sub(r"[\s\-_*=#`>]+", "", stripped)
    if len(cleaned) < 20:
        return True
    if len(stripped) < 120 and stripped.endswith((":", "：")):
        return True
    return False


def _is_transient_api_error(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    label = f"{type(exc).__name__}: {exc}"
    return bool(_TRANSIENT_ERR_RE.search(label))


def _compact_tool_arg_preview(name: str, tool_input: dict[str, Any]) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("path", "file_path", "pattern", "query", "command", "url", "description"):
        val = tool_input.get(key)
        if val:
            s = " ".join(str(val).split())
            return s[:64] + ("…" if len(s) > 64 else "")
    return ""


class SubAgentProgressSink(NullSink):
    """Lightweight sink for subagents: suppresses raw text/console spam while
    forwarding throttled 1-line step progress and a structured step trace to
    the parent's UI sink and enabling abortable silent streaming."""

    def __init__(
        self,
        *,
        parent_sink: Any = None,
        tool_use_id: str = "",
        agent_id: str = "",
        description: str = "",
        agent_type: str = "worker",
        max_turns: int = PER_SUBAGENT_TURN_CAP,
        allow_stream: bool = False,
        resumed: bool = False,
        isolation: str = "shared",
    ) -> None:
        self._parent_sink = parent_sink
        self._tool_use_id = tool_use_id
        self._agent_id = agent_id
        self._description = description
        self._agent_type = agent_type
        self._max_turns = max_turns
        self._resumed = bool(resumed)
        self._isolation = isolation or "shared"
        self.wants_stream = bool(allow_stream)
        self._step = 0
        self._last_emit = 0.0
        self._steps: list[dict[str, Any]] = []

    def public_steps(self) -> list[dict[str, Any]]:
        return [
            {
                "step": int(s["step"]),
                "tool": str(s["tool"]),
                "preview": str(s["preview"]),
                "status": str(s["status"]),
                "duration_ms": s["duration_ms"],
            }
            for s in self._steps
        ]

    def _emit_frame(self, payload: dict[str, Any], *, force: bool = False) -> None:
        emit_fn = getattr(self._parent_sink, "_emit", None)
        if not callable(emit_fn) or not self._tool_use_id:
            return
        now = time.monotonic()
        if not force and self._step > 1 and (now - self._last_emit) < 0.25:
            return
        self._last_emit = now
        try:
            emit_fn(payload)
        except Exception:
            pass

    def tool_start(self, name: str, tool_input: dict[str, Any], *, tool_use_id: str = "") -> None:
        self._step += 1
        preview = _compact_tool_arg_preview(name, tool_input)
        entry: dict[str, Any] = {
            "step": self._step,
            "tool": name,
            "preview": preview,
            "status": "running",
            "duration_ms": None,
            "_started": time.monotonic(),
            "_tid": tool_use_id,
        }
        if len(self._steps) < MAX_TRACE_STEPS:
            self._steps.append(entry)
        self._emit_frame({
            "type": "subagent_progress",
            "tool_use_id": self._tool_use_id,
            "agent_id": self._agent_id,
            "description": self._description,
            "agent_type": self._agent_type,
            "resumed": self._resumed,
            "isolation": self._isolation,
            "step": self._step,
            "max_turns": self._max_turns,
            "tool": name,
            "preview": preview,
            "status": "running",
            "phase": "step_start",
        })

    def tool_result(self, name: str, output: str, is_error: bool = False, *, tool_use_id: str = "") -> None:
        now = time.monotonic()
        matched: dict[str, Any] | None = None
        if tool_use_id:
            for item in reversed(self._steps):
                if item.get("_tid") == tool_use_id:
                    matched = item
                    break
        if matched is None:
            for item in reversed(self._steps):
                if item.get("tool") == name and item.get("status") == "running":
                    matched = item
                    break
        dur_ms: float | None = None
        if matched is not None:
            started = matched.get("_started")
            if isinstance(started, (int, float)):
                dur_ms = round(max(0.0, (now - started) * 1000.0), 1)
            matched["duration_ms"] = dur_ms
            matched["status"] = "error" if is_error else "ok"
        self._emit_frame({
            "type": "subagent_progress",
            "tool_use_id": self._tool_use_id,
            "agent_id": self._agent_id,
            "description": self._description,
            "agent_type": self._agent_type,
            "resumed": self._resumed,
            "isolation": self._isolation,
            "step": matched["step"] if matched is not None else self._step,
            "max_turns": self._max_turns,
            "tool": name,
            "preview": matched["preview"] if matched is not None else "",
            "status": "error" if is_error else "ok",
            "duration_ms": dur_ms,
            "phase": "step_done",
        })

    def emit_final(
        self,
        *,
        turns: int,
        timed_out: bool = False,
        max_turns_hit: bool = False,
        error: str | None = None,
        worktree_path: str | None = None,
    ) -> None:
        self._emit_frame({
            "type": "subagent_progress",
            "tool_use_id": self._tool_use_id,
            "agent_id": self._agent_id,
            "description": self._description,
            "agent_type": self._agent_type,
            "resumed": self._resumed,
            "isolation": self._isolation,
            "final": True,
            "turns": turns,
            "total_steps": self._step,
            "truncated_steps": self._step > len(self._steps),
            "steps": self.public_steps(),
            "timed_out": timed_out,
            "max_turns_hit": max_turns_hit,
            "has_error": bool(error),
            "worktree_path": worktree_path or "",
        }, force=True)


def _resolve_subagent_context_window(parent_config: Config, sub_model: str) -> int:
    """Recalculate `context_window` when the subagent uses a different model than
    the parent so a smaller subagent model never inherits a 1M window and hits 400."""
    if not sub_model or sub_model == parent_config.model:
        return parent_config.context_window
    try:
        from ..llm.models import ModelCatalog
        snap = ModelCatalog().get_cached(
            getattr(parent_config, "base_url", None),
            provider=getattr(getattr(parent_config, "provider", None), "value", "openai"),
        )
        if snap and getattr(snap, "models", None):
            for info in snap.models:
                if getattr(info, "id", None) == sub_model and getattr(info, "context_length", None):
                    return max(8192, int(info.context_length))
    except Exception:
        pass
    # Safe heuristic fallback if the model isn't in cache yet: avoid carrying a
    # 1M+ parent context window onto a smaller/unknown model.
    ml = sub_model.lower()
    if parent_config.context_window > 200_000 and not any(tok in ml for tok in ("gemini", "1m", "million")):
        return 128_000
    return parent_config.context_window


@dataclass(frozen=True)
class SubAgentSpec:
    """Inputs the parent gives the runner to spawn or resume a child."""

    description: str
    prompt: str
    agent_type: str = "worker"
    allowed_tools: tuple[str, ...] | None = None  # None = preset / inherit parent registry
    max_turns: int | None = None
    timeout_seconds: float | None = None
    tool_use_id: str = ""
    resume: str | None = None
    isolation: str = "shared"  # "shared" | "worktree"
    effort: str | None = None  # "quick" | "standard" | "thorough"


@dataclass
class SubAgentResult:
    summary: str
    turns: int
    tools_used: list[str] = field(default_factory=list)
    truncated: bool = False
    depth_capped: bool = False
    timed_out: bool = False
    max_turns_hit: bool = False
    cost_limit_hit: bool = False
    error: str | None = None
    agent_id: str = ""
    resumed: bool = False
    worktree_path: str | None = None
    worktree_dirty: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _SavedSubAgent:
    """Warm subagent state kept in parent's LRU cache for `resume`."""

    agent_id: str
    child: "AgentLoop"
    agent_type: str
    description: str
    workspace: Path | None
    worktree_path: Path | None = None
    worktree_repo_root: Path | None = None
    last_used_at: float = 0.0


def _run_git(cwd: Path, args: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _find_git_repo_root(workspace: Path | None) -> Path | None:
    if workspace is None or not workspace.exists():
        return None
    try:
        cp = _run_git(workspace, ["rev-parse", "--show-toplevel"], timeout=10.0)
        if cp.returncode == 0 and cp.stdout.strip():
            return Path(cp.stdout.strip()).resolve()
    except Exception:
        pass
    return None


def _create_temp_worktree(repo_root: Path, agent_id: str) -> tuple[Path | None, str | None]:
    wt_root = Path(tempfile.gettempdir()) / "codelet-worktrees"
    try:
        wt_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, str(exc)
    wt_path = (wt_root / f"wt-{agent_id}").resolve()
    try:
        cp = _run_git(repo_root, ["worktree", "add", "--detach", str(wt_path), "HEAD"], timeout=30.0)
        if cp.returncode == 0 and wt_path.exists():
            return wt_path, None
        return None, (cp.stderr or cp.stdout or "git worktree add failed").strip()
    except Exception as exc:
        return None, str(exc)


def _inspect_worktree(wt_path: Path) -> tuple[bool, str, str]:
    """Return `(has_changes, status_short, diff_stat)` for an isolated worktree."""
    try:
        st = _run_git(wt_path, ["status", "--porcelain"], timeout=15.0)
        status_text = (st.stdout or "").strip() if st.returncode == 0 else ""
        df = _run_git(wt_path, ["diff", "--stat"], timeout=15.0)
        diff_stat = (df.stdout or "").strip() if df.returncode == 0 else ""
        return bool(status_text or diff_stat), status_text, diff_stat
    except Exception:
        return False, "", ""


def _remove_worktree(repo_root: Path | None, wt_path: Path | None) -> bool:
    if wt_path is None:
        return False
    removed = False
    if repo_root is not None:
        try:
            cp = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], timeout=20.0)
            removed = cp.returncode == 0
        except Exception:
            removed = False
    if wt_path.exists():
        try:
            shutil.rmtree(wt_path, ignore_errors=True)
            removed = not wt_path.exists()
        except Exception:
            pass
    return removed


def cleanup_saved_subagents(sessions: "OrderedDict[str, _SavedSubAgent] | dict[str, _SavedSubAgent]") -> int:
    """Clean up any temporary git worktrees owned by saved subagents and clear the cache."""
    count = 0
    for saved in list(sessions.values()):
        wt = getattr(saved, "worktree_path", None)
        repo = getattr(saved, "worktree_repo_root", None)
        if wt is not None and _remove_worktree(repo, wt):
            count += 1
    sessions.clear()
    return count


def _make_parallel_write_middleware(
    parent_loop: "AgentLoop",
    agent_id: str,
    description: str,
    workspace: Path | None,
):
    """Serialize concurrent `write_file`/`edit_file` calls targeting the exact
    same file across parallel shared-workspace sibling subagents, and warn when
    another sibling already modified that file in the current parent turn."""
    from ..tools.base import ToolResult

    async def _mw(name: str, tool_input: dict[str, Any], call_next):
        if name not in ("write_file", "edit_file"):
            return await call_next()
        raw_path = str((tool_input or {}).get("path") or (tool_input or {}).get("file_path") or "").strip()
        if not raw_path:
            return await call_next()
        base_ws = workspace or getattr(parent_loop, "workspace", None) or Path.cwd()
        try:
            p = Path(raw_path).expanduser()
            resolved = (p if p.is_absolute() else base_ws / p).resolve(strict=False)
            key = os.path.normcase(os.path.normpath(str(resolved)))
        except OSError:
            key = os.path.normcase(raw_path)

        locks: dict[str, asyncio.Lock] = getattr(parent_loop, "_subagent_write_locks", {})
        owners: dict[str, tuple[str, str]] = getattr(parent_loop, "_subagent_file_owners", {})
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock

        async with lock:
            prev_owner = owners.get(key)
            res: ToolResult = await call_next()
            if not res.is_error:
                owners[key] = (agent_id, description)
                if prev_owner is not None and prev_owner[0] != agent_id:
                    other_id, other_desc = prev_owner
                    notice = (
                        f"\n[parallel-write notice: sibling subagent {other_desc!r} ({other_id}) "
                        f"also edited `{raw_path}` in this turn — verify no assumptions went stale]"
                    )
                    res = replace(res, output=(res.output or "") + notice)
            return res

    return _mw


SUBAGENT_PROMPT_TEMPLATE = """\
You are a SubAgent ({agent_type}) inside codelet.

You were spawned for a focused task and operate in an isolated context: you
cannot see the parent's conversation history or other subagents' work. Your
job is to complete the task and return a concise summary as your FINAL text
response (no tool_use). Be brief but complete.

You have access to the following tools:
{tool_list}

## Operating Rules

1. Stay focused on the task you were given; do not range beyond it.
2. Do not call the Task tool to spawn further subagents unless absolutely
   necessary -- the depth limit is {max_depth} and exceeding it is wasteful.
3. For web research, use `web_search` instead of scraping search engines with `web_fetch` or `bash`.
4. Batch independent tool calls in parallel and end with a plain text summary (no final tool_use).

{environment_section}
{skill_section}"""


def _shallow_copy_registry(src: ToolRegistry) -> ToolRegistry:
    """Copy parent's tool dict into a fresh registry.

    The child loop will overwrite Task/TodoWrite bindings to reference itself,
    and may unregister entries outside `allowed_tools`. We don't want those
    mutations to leak back into the parent's registry, so we hand the child a
    fresh container that points at the same Tool instances for everything else.
    """
    sub = ToolRegistry()
    for tool in src.all_tools():
        sub.register(tool)
    return sub


def _build_subagent_prompt(
    *,
    agent_type: str,
    registry: ToolRegistry,
    skill_index: SkillIndex | None,
    max_depth: int = MAX_SUBAGENT_DEPTH,
    disabled_skills: "set[str] | None" = None,
    disabled_tools: "set[str] | None" = None,
) -> str:
    from ..system_prompt import _compact_tool_summary, environment_section
    disabled = disabled_tools or set()
    all_visible = [
        t for t in sorted(registry.all_tools(), key=lambda t: t.name)
        if t.name not in disabled
    ]
    active_tools = [t for t in all_visible if not getattr(t, "deferred", False)]
    deferred_tools = [t for t in all_visible if getattr(t, "deferred", False)]
    tool_lines = [
        f"- **{t.name}**: {_compact_tool_summary(t.description)}"
        for t in active_tools
    ]
    if deferred_tools:
        tool_lines.append(
            "- *Deferred (call `tool_search` to load schema on demand)*: "
            + ", ".join(t.name for t in deferred_tools)
        )
    tool_list = "\n".join(tool_lines) or "(no tools)"

    skill_section = ""
    if skill_index is not None:
        summary = skill_index.index_summary(exclude=disabled_skills)
        if summary:
            skill_section = (
                "## Skills available (fetch on demand via the `skill` tool)\n\n"
                f"{summary}"
            )

    return SUBAGENT_PROMPT_TEMPLATE.format(
        agent_type=agent_type,
        tool_list=tool_list,
        max_depth=max_depth,
        environment_section=environment_section().strip(),
        skill_section=skill_section,
    ).strip()


def _extract_partial_findings(
    messages: list[dict],
    *,
    edited_files: list[str] | None = None,
    max_chars: int = 4500,
) -> str:
    """Deterministically recover useful notes, edited files, and successful tool
    snippets from an interrupted/timed-out/terse subagent without another LLM call."""
    notes: list[str] = []
    tool_snippets: list[str] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            if isinstance(content, str) and content.strip():
                txt = content.strip()
                if not _is_trivial_summary(txt) or len(txt) >= 20:
                    notes.append(txt)
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text":
                        txt = str(b.get("text") or "").strip()
                        if txt and (not _is_trivial_summary(txt) or len(txt) >= 20):
                            notes.append(txt)
        elif role == "user" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result" or b.get("is_error"):
                    continue
                txt = str(b.get("content") or "").strip()
                if txt and len(txt) > 20:
                    tool_snippets.append(txt[:600])

    parts: list[str] = []
    if edited_files:
        uniq_edits = list(dict.fromkeys(str(f) for f in edited_files if f))
        if uniq_edits:
            parts.append("### Files Edited by SubAgent\n" + "\n".join(f"- {f}" for f in uniq_edits))
    if notes:
        parts.append("### SubAgent Notes Before Interruption\n" + "\n\n".join(notes[-4:]))
    if tool_snippets:
        parts.append("### Recovered Tool Findings (latest)\n" + "\n---\n".join(tool_snippets[-6:]))
    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        combined = combined[:max_chars] + "\n... (partial findings truncated)"
    return combined


class SubAgentSession:
    """Runs one isolated AgentLoop for a Task call.

    Construction stays cheap: shared registry/client/skills are passed by
    reference; only the Context and system prompt are fresh.
    """

    def __init__(
        self,
        *,
        parent_config: Config,
        parent_registry: ToolRegistry,
        client: LLMClient,
        parent_depth: int,
        skill_index: SkillIndex | None = None,
        console: Console | None = None,
        hook_runner: HookRunner | None = None,
        telemetry: Telemetry | None = None,
        parent_loop: "AgentLoop | None" = None,
    ) -> None:
        self._parent_config = parent_config
        self._parent_registry = parent_registry
        self._client = client
        self._parent_depth = parent_depth
        self._skill_index = skill_index
        self._console = console or Console()
        # Hooks are session-global; subagents inherit. Telemetry is shared so
        # subagent token spend rolls into the parent's panel.
        self._hook_runner = hook_runner
        self._telemetry = telemetry
        # Parent loop (if any) -- used to inherit plugin middleware/commands.
        self._parent_loop = parent_loop

    @property
    def parent_depth(self) -> int:
        return self._parent_depth

    @property
    def max_depth(self) -> int:
        raw = getattr(self._parent_config, "subagent_max_depth", MAX_SUBAGENT_DEPTH)
        return max(0, int(raw if raw is not None else MAX_SUBAGENT_DEPTH))

    @property
    def at_depth_cap(self) -> bool:
        return self._parent_depth + 1 > self.max_depth

    async def run(self, spec: SubAgentSpec) -> SubAgentResult:
        if self.at_depth_cap:
            return SubAgentResult(
                summary=(
                    f"SubAgent rejected: depth cap reached "
                    f"(parent depth={self._parent_depth}, max={self.max_depth})."
                ),
                turns=0,
                depth_capped=True,
            )

        # Imported here to avoid the agent_loop -> subagent -> agent_loop cycle.
        from ..agent_loop import AgentLoop

        cfg_turns = getattr(self._parent_config, "subagent_max_turns", PER_SUBAGENT_TURN_CAP)
        default_turns = max(1, int(cfg_turns if cfg_turns is not None else PER_SUBAGENT_TURN_CAP))
        cfg_timeout = getattr(self._parent_config, "subagent_timeout_seconds", DEFAULT_SUBAGENT_TIMEOUT_SECONDS)
        default_timeout = max(0.0, float(DEFAULT_SUBAGENT_TIMEOUT_SECONDS if cfg_timeout is None else cfg_timeout))

        # Enable silent streaming whenever the LLM client declares an explicit `on_text`
        # streaming hook so timeout/Stop immediately closes the live HTTP stream via
        # StreamControl (eliminating ghost billing) while keeping test stubs compatible.
        client_supports_stream = False
        try:
            chat_sig = inspect.signature(self._client.chat)
            client_supports_stream = "on_text" in chat_sig.parameters
        except (TypeError, ValueError):
            client_supports_stream = False

        parent_sink = getattr(self._parent_loop, "_sink", None) if self._parent_loop is not None else None
        allow_stream = client_supports_stream and bool(getattr(self._parent_config, "stream", True))

        resume_id = str(spec.resume or "").strip()
        resumed = False
        worktree_path: Path | None = None
        worktree_repo_root: Path | None = None
        isolation_note = ""

        if resume_id:
            saved_map = getattr(self._parent_loop, "_subagent_sessions", None) if self._parent_loop is not None else None
            saved: _SavedSubAgent | None = saved_map.get(resume_id) if isinstance(saved_map, dict) else None
            if saved is None:
                return SubAgentResult(
                    summary=(
                        f"SubAgent '{resume_id}' was not found in the active session cache "
                        "(it may have been evicted or belong to another session). "
                        "Spawn a fresh `task` without `resume`."
                    ),
                    turns=0,
                    error="unknown_agent_id",
                )
            if isinstance(saved_map, OrderedDict):
                saved_map.move_to_end(resume_id)
            resumed = True
            agent_id = saved.agent_id
            norm_type = saved.agent_type
            max_turns, timeout_s, _norm_effort = resolve_subagent_budget(
                norm_type,
                spec.effort,
                cfg_turns=default_turns,
                cfg_timeout=default_timeout,
                max_turns_override=spec.max_turns,
                timeout_override=spec.timeout_seconds,
            )
            child = saved.child
            worktree_path = saved.worktree_path
            worktree_repo_root = saved.worktree_repo_root
            effective_isolation = "worktree" if worktree_path is not None else "shared"
            if spec.max_turns or spec.effort:
                child_config = replace(child.config, max_turns=max_turns)
                child.config = child_config
            else:
                child_config = child.config
                max_turns = child_config.max_turns
            progress_sink = SubAgentProgressSink(
                parent_sink=parent_sink,
                tool_use_id=spec.tool_use_id,
                agent_id=agent_id,
                description=spec.description or saved.description,
                agent_type=norm_type,
                max_turns=max_turns,
                allow_stream=allow_stream,
                resumed=True,
                isolation=effective_isolation,
            )
            child._sink = progress_sink
            child._stream = bool(child.config.stream and getattr(progress_sink, "wants_stream", True))
            child.context.sanitize_tool_pairs()
        else:
            agent_id = f"sub_{uuid.uuid4().hex[:8]}"
            norm_type = normalize_agent_type(spec.agent_type)
            is_explore = norm_type == "explore"
            max_turns, timeout_s, _norm_effort = resolve_subagent_budget(
                norm_type,
                spec.effort,
                cfg_turns=default_turns,
                cfg_timeout=default_timeout,
                max_turns_override=spec.max_turns,
                timeout_override=spec.timeout_seconds,
            )
            req_isolation = str(spec.isolation or "shared").strip().lower()
            effective_isolation = "worktree" if (req_isolation == "worktree" and not is_explore) else "shared"

            # Hand the child a copy so unregister/replace inside the child can't
            # mutate the parent's registry.
            registry = _shallow_copy_registry(self._parent_registry)

            # Resolve effective tool whitelist: explicit caller whitelist always wins;
            # otherwise the `explore` preset restricts strictly to read-only exploration
            # tools present in the parent registry (~80% smaller prefix).
            effective_allowed = spec.allowed_tools
            if effective_allowed is None and is_explore:
                present = tuple(t for t in EXPLORE_TOOLS if registry.get(t) is not None)
                if present:
                    effective_allowed = present

            sub_model_cfg = str(getattr(self._parent_config, "subagent_model", "") or "").strip()
            aux_model_cfg = str(getattr(self._parent_config, "aux_model", "") or "").strip()
            if is_explore:
                sub_model = sub_model_cfg or aux_model_cfg or self._parent_config.model
            else:
                sub_model = sub_model_cfg or self._parent_config.model

            sub_effort_raw = str(getattr(self._parent_config, "subagent_reasoning_effort", "") or "").strip().lower()
            if sub_effort_raw in ("auto", "off", "low", "medium", "high"):
                sub_effort = sub_effort_raw
            elif is_explore:
                sub_effort = "low"
            else:
                sub_effort = self._parent_config.reasoning_effort

            child_ctx_window = _resolve_subagent_context_window(self._parent_config, sub_model)
            child_config = replace(
                self._parent_config,
                max_turns=max_turns,
                model=sub_model,
                context_window=child_ctx_window,
                reasoning_effort=sub_effort,
            )

            # Give each subagent an isolated Telemetry instance so its `begin_user_turn()`
            # and cold-start calls never clobber the parent's per-turn ledger or cache/perf
            # metrics; forward every recorded row to parent `telemetry.record_aux(..., "subagent")`
            # so total spend and Cockpit logs stay exact in real time.
            child_telemetry = Telemetry()
            if self._telemetry is not None:
                def _forward_sub_usage(row: Any) -> None:
                    raw_usage: dict[str, Any] = {
                        "input_tokens": row.effective_uncached_input,
                        "total_input_tokens": row.input_tokens,
                        "cache_read_tokens": row.cache_read_tokens,
                        "cache_write_tokens": row.cache_write_tokens,
                        "output_tokens": row.output_tokens,
                        "latency_ms": row.latency_ms,
                    }
                    if row.cost_source == "provider" and row.cost_usd is not None:
                        raw_usage["cost_usd"] = row.cost_usd
                    kind = "subagent" if row.kind == "chat" else f"subagent_{row.kind}"
                    self._telemetry.record_aux(row.model, raw_usage, kind)

                child_telemetry.on_record.append(_forward_sub_usage)

            # Forward async parent confirm_callback (Web UI queue) with a `[SubAgent]` label;
            # leave None for headless/CLI parents so non-interactive subagents fail closed
            # instead of blocking on `input()` or silently auto-approving writes.
            child_confirm_cb = None
            if self._parent_loop is not None:
                parent_cb = getattr(self._parent_loop, "_confirm_callback", None)
                if parent_cb is not None and inspect.iscoroutinefunction(parent_cb):
                    _sub_label = f"[SubAgent: {spec.description}]"

                    async def _wrapped_confirm(tool_name: str, preview: str) -> Any:
                        tagged = f"{_sub_label}\n{preview}" if preview else _sub_label
                        return await parent_cb(tool_name, tagged)

                    child_confirm_cb = _wrapped_confirm

            # Optional git worktree isolation for parallel write-capable workers.
            parent_workspace = getattr(self._parent_loop, "workspace", None) if self._parent_loop is not None else None
            child_workspace = parent_workspace
            if effective_isolation == "worktree":
                base_for_git = parent_workspace or Path.cwd()
                repo_root = await asyncio.to_thread(_find_git_repo_root, base_for_git)
                if repo_root is not None:
                    wt_created, wt_err = await asyncio.to_thread(_create_temp_worktree, repo_root, agent_id)
                    if wt_created is not None:
                        worktree_path = wt_created
                        worktree_repo_root = repo_root
                        child_workspace = wt_created
                        isolation_note = (
                            f"\n\n## Isolated Worktree\n"
                            f"You are running inside an isolated detached git worktree at `{wt_created}` "
                            f"(branched from HEAD of `{repo_root}`). Make your edits inside this directory."
                        )
                    else:
                        effective_isolation = "shared"
                        isolation_note = f"[worktree fallback to shared: {wt_err}]"
                else:
                    effective_isolation = "shared"
                    isolation_note = "[worktree fallback to shared: workspace is not a git repository]"

            progress_sink = SubAgentProgressSink(
                parent_sink=parent_sink,
                tool_use_id=spec.tool_use_id,
                agent_id=agent_id,
                description=spec.description,
                agent_type=norm_type,
                max_turns=max_turns,
                allow_stream=allow_stream,
                resumed=False,
                isolation=effective_isolation,
            )

            # AgentLoop applies `allowed_tools` itself (strip + rebind). We pass it
            # through so dynamic tools (Task/TodoWrite/Skill) bind to the child and
            # honor the spawn-time whitelist.
            child_skill_index = None if is_explore else self._skill_index
            child = AgentLoop(
                config=child_config,
                registry=registry,
                client=self._client,
                console=self._console,
                sink=progress_sink,
                skill_index=child_skill_index,
                allowed_tools=effective_allowed,
                hook_runner=self._hook_runner,
                telemetry=child_telemetry,
                confirm_callback=child_confirm_cb,
                workspace=child_workspace,
                _is_subagent=True,
                _depth=self._parent_depth + 1,
            )
            # Inherit the parent's plugin middleware/commands and disabled tools/skills.
            disabled_skills: set[str] | None = None
            disabled_tools: set[str] | None = None
            if self._parent_loop is not None:
                child.inherit_plugins_from(self._parent_loop)
                if not is_explore and worktree_path is None:
                    child._tool_middleware.append(
                        _make_parallel_write_middleware(
                            self._parent_loop, agent_id, spec.description, child_workspace,
                        )
                    )
                child._disabled_tools = set(getattr(self._parent_loop, "_disabled_tools", set()))
                child._disabled_skills = set(getattr(self._parent_loop, "_disabled_skills", set()))
                disabled_skills = child._disabled_skills
                disabled_tools = child._disabled_tools
                parent_key = getattr(self._parent_loop, "_cache_key", None)
                if parent_key:
                    child.set_cache_key(f"{parent_key}:sub:{norm_type}")
                parent_trace = getattr(self._parent_loop, "trajectory", None)
                if parent_trace is not None:
                    child.trajectory = parent_trace.child(
                        f"sub{self._parent_depth + 1}:{norm_type}")

            child.context.depth = self._parent_depth + 1
            sys_prompt = _build_subagent_prompt(
                agent_type=norm_type,
                registry=child.registry,
                skill_index=child_skill_index,
                max_depth=self.max_depth,
                disabled_skills=disabled_skills,
                disabled_tools=disabled_tools,
            )
            if worktree_path is not None and isolation_note:
                sys_prompt = sys_prompt + isolation_note
            child.context.set_system_prompt(sys_prompt)

        # Preserve parent turn origin & source so RemoteGuard and scheduled-run
        # boundaries cannot be bypassed via `task`.
        from ..plugins.runtime import current_turn_context, current_turn_origin
        parent_origin = current_turn_origin()
        parent_source = str(current_turn_context().get("source") or "user")

        prev_msg_count = len(child.context.messages)
        summary_text = ""
        timed_out = False
        run_error: str | None = None
        started_wall = time.monotonic()
        for attempt in range(2):
            try:
                remaining = (
                    max(0.1, timeout_s - (time.monotonic() - started_wall))
                    if timeout_s > 0
                    else 0.0
                )
                coro = child.run_async(spec.prompt, turn_source=parent_source, turn_origin=parent_origin)
                if timeout_s > 0:
                    summary_text = await asyncio.wait_for(coro, timeout=remaining)
                else:
                    summary_text = await coro
                run_error = None
                break
            except asyncio.TimeoutError:
                timed_out = True
                child.context.sanitize_tool_pairs()
                break
            except asyncio.CancelledError:
                child.context.sanitize_tool_pairs()
                raise
            except Exception as exc:
                child.context.sanitize_tool_pairs()
                new_turns = sum(
                    1 for m in child.context.messages[prev_msg_count:] if m.get("role") == "assistant"
                )
                elapsed = time.monotonic() - started_wall
                can_retry = (
                    attempt == 0
                    and new_turns == 0
                    and _is_transient_api_error(exc)
                    and (timeout_s <= 0 or (timeout_s - elapsed) > 3.0)
                )
                if can_retry:
                    # Roll back only the failed attempt's trailing prompt so resumed history stays intact.
                    del child.context.messages[prev_msg_count:]
                    await asyncio.sleep(min(1.0, max(0.05, (timeout_s - elapsed) / 6.0) if timeout_s > 0 else 1.0))
                    continue
                run_error = f"{type(exc).__name__}: {exc}"
                break

        max_turns_hit = bool(getattr(child, "last_max_turns_hit", False))
        cost_limit_hit = bool(getattr(child, "last_cost_limit_hit", False))
        child_edits = list(getattr(child, "last_edited_files", None) or [])

        # If the subagent exhausted its turn cap, hit the cost guard, or timed out
        # before emitting a proper final answer, run one bounded synthesis pass (25s)
        # reusing the child's OWN model + tool schemas + prompt_cache_key FIRST so we
        # hit ~85%+ warm KV cache instead of cold-starting `aux_model`. Fall back to
        # `aux_model` only if the primary pass fails.
        needs_synthesis = (timed_out or max_turns_hit or cost_limit_hit) and not run_error
        synth_succeeded = False
        if needs_synthesis:
            if timed_out:
                reason_line = f"You reached the wall-clock time limit ({timeout_s:g}s)."
                tag = f"timeout={timeout_s:g}s"
            elif cost_limit_hit:
                reason_line = "You reached the cost limit."
                tag = "cost_limit"
            else:
                reason_line = "You reached the step limit."
                tag = f"max_turns={max_turns}"
            synth_msgs = list(child.context.get_api_messages()) + [{
                "role": "user",
                "content": (
                    f"{reason_line} Do NOT call any tools. "
                    "Provide a concise final summary of everything you found or edited so far "
                    "and note anything still incomplete."
                ),
            }]
            aux_fallback = str(getattr(self._parent_config, "aux_model", "") or "").strip()
            synth_candidates: list[str] = [child_config.model]
            if aux_fallback and aux_fallback != child_config.model:
                synth_candidates.append(aux_fallback)

            for synth_model in synth_candidates:
                try:
                    same_model = synth_model == child_config.model
                    synth_tools = child.active_tool_schemas() if same_model else []
                    synth_kwargs: dict[str, Any] = {
                        "messages": synth_msgs,
                        "system": child.context.system_prompt,
                        "tools": synth_tools,
                        "model": synth_model,
                        "max_tokens": min(child_config.max_tokens, 2048),
                    }
                    try:
                        sig = inspect.signature(self._client.chat)
                        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                        prov_val = str(getattr(getattr(child_config, "provider", None), "value", "") or "").lower()
                        is_claude = prov_val == "anthropic" or "claude" in str(synth_model or "").lower()
                        if (not (same_model and is_claude)) and ("reasoning_effort" in sig.parameters or has_varkw):
                            synth_kwargs["reasoning_effort"] = "off"
                        if same_model and ("prompt_cache_key" in sig.parameters or has_varkw):
                            ck = getattr(child, "_cache_key", None)
                            if ck:
                                synth_kwargs["prompt_cache_key"] = ck
                    except (TypeError, ValueError):
                        pass
                    resp = await asyncio.wait_for(asyncio.to_thread(self._client.chat, **synth_kwargs), timeout=25.0)
                    if self._telemetry is not None and getattr(resp, "usage", None):
                        self._telemetry.record_aux(synth_model, resp.usage, "subagent_synthesis")
                    synth_text = "\n".join(resp.text_blocks).strip()
                    if synth_text and not _is_trivial_summary(synth_text):
                        summary_text = synth_text + f"\n\n[note: reached subagent {tag}; synthesized from partial progress]"
                        synth_succeeded = True
                        break
                except Exception:
                    continue

        # Approximate turns and tools used for this invocation (delta when resumed)
        # before deterministic recovery so we know whether real work happened.
        new_messages = child.context.messages[prev_msg_count:]
        turns = sum(1 for m in new_messages if m["role"] == "assistant")
        tools_used = sorted({
            block["name"]
            for m in new_messages
            if m["role"] == "assistant" and isinstance(m["content"], list)
            for block in m["content"]
            if isinstance(block, dict) and block.get("type") == "tool_use"
        })

        # Deterministic fallback recovery:
        # 1) Whenever the subagent stopped early (timeout, max_turns, cost guard, or
        #    API error) and synthesis did not succeed, ALWAYS recover partial findings
        #    (even if `summary_text` held a short interim narration fragment).
        # 2) Even on a normal end_turn, if the subagent executed tools or edited files
        #    but emitted an empty/divider-only/dangling final reply (e.g. '---'),
        #    deterministically append edited files + extracted findings so work is
        #    never silently lost.
        _placeholder = "(max turns reached without a final response)"
        stopped_early = timed_out or max_turns_hit or cost_limit_hit or bool(run_error)
        if stopped_early and not synth_succeeded:
            recovered = _extract_partial_findings(new_messages or child.context.messages, edited_files=child_edits)
            if timed_out:
                reason = f"timeout after {timeout_s:g}s"
            elif run_error:
                reason = run_error
            elif cost_limit_hit:
                reason = "cost limit reached"
            else:
                reason = f"max_turns={max_turns} reached"
            if recovered:
                summary_text = (
                    f"[SubAgent stopped early ({reason}); partial progress recovered below]\n\n"
                    f"{recovered}"
                )
            elif not summary_text.strip() or summary_text.strip() == _placeholder:
                summary_text = f"SubAgent failed before producing findings ({reason})."
        elif (tools_used or child_edits) and _is_trivial_summary(summary_text):
            recovered = _extract_partial_findings(new_messages or child.context.messages, edited_files=child_edits)
            if recovered:
                lead = summary_text.strip()
                prefix = f"{lead}\n\n" if lead and not re.fullmatch(r"[\s\-_*=#`>]+", lead) else ""
                summary_text = (
                    f"{prefix}[SubAgent returned a terse final message after executing tools; "
                    f"recovered summary below]\n\n{recovered}"
                )

        # Inspect isolated worktree state: clean worktrees are removed immediately;
        # dirty worktrees (or stopped-early worktrees) remain on disk for inspection/resume.
        worktree_dirty = False
        final_worktree_str: str | None = None
        if worktree_path is not None and worktree_path.exists():
            wt_dirty, wt_status, wt_diff = await asyncio.to_thread(_inspect_worktree, worktree_path)
            worktree_dirty = wt_dirty
            if not wt_dirty and not stopped_early:
                await asyncio.to_thread(_remove_worktree, worktree_repo_root, worktree_path)
                worktree_path = None
            else:
                final_worktree_str = str(worktree_path)
                wt_lines = [f"[worktree isolation] path={final_worktree_str}"]
                if wt_status:
                    wt_lines.append("status:\n" + wt_status)
                if wt_diff:
                    wt_lines.append("diff --stat:\n" + wt_diff)
                summary_text = (summary_text.rstrip() + "\n\n" + "\n".join(wt_lines)).strip()
        elif isolation_note and worktree_path is None and not resumed:
            summary_text = (summary_text.rstrip() + f"\n\n{isolation_note}").strip()

        cfg_summary_cap = getattr(self._parent_config, "subagent_max_summary_chars", MAX_SUMMARY_CHARS)
        summary_cap = max(500, int(cfg_summary_cap if cfg_summary_cap is not None else MAX_SUMMARY_CHARS))
        truncated = False
        if len(summary_text) > summary_cap:
            summary_text = summary_text[:summary_cap] + "\n... (summary truncated)"
            truncated = True

        # Propagate edited files (shared workspace only) and test runs back to the parent
        # loop so verify_before_finish and UI Changes panel reflect subagent writes.
        if self._parent_loop is not None:
            if child_edits and worktree_path is None:
                parent_edits = getattr(self._parent_loop, "last_edited_files", None)
                if isinstance(parent_edits, list):
                    for f in child_edits:
                        if f not in parent_edits:
                            parent_edits.append(f)
            if getattr(child, "last_ran_tests", False):
                self._parent_loop.last_ran_tests = True

            # Persist warm subagent state into parent LRU cache so follow-ups can `resume`.
            saved_map = getattr(self._parent_loop, "_subagent_sessions", None)
            if isinstance(saved_map, OrderedDict):
                saved_map[agent_id] = _SavedSubAgent(
                    agent_id=agent_id,
                    child=child,
                    agent_type=norm_type,
                    description=spec.description,
                    workspace=child.workspace,
                    worktree_path=worktree_path,
                    worktree_repo_root=worktree_repo_root,
                    last_used_at=time.time(),
                )
                saved_map.move_to_end(agent_id)
                while len(saved_map) > MAX_SAVED_SUBAGENTS:
                    _, evicted = saved_map.popitem(last=False)
                    if evicted.worktree_path is not None and evicted.worktree_path.exists():
                        ev_dirty, _, _ = await asyncio.to_thread(_inspect_worktree, evicted.worktree_path)
                        if not ev_dirty:
                            await asyncio.to_thread(_remove_worktree, evicted.worktree_repo_root, evicted.worktree_path)

        progress_sink.emit_final(
            turns=turns,
            timed_out=timed_out,
            max_turns_hit=max_turns_hit,
            error=run_error,
            worktree_path=final_worktree_str,
        )

        return SubAgentResult(
            summary=summary_text,
            turns=turns,
            tools_used=tools_used,
            truncated=truncated,
            timed_out=timed_out,
            max_turns_hit=max_turns_hit,
            cost_limit_hit=cost_limit_hit,
            error=run_error,
            agent_id=agent_id,
            resumed=resumed,
            worktree_path=final_worktree_str,
            worktree_dirty=worktree_dirty,
            steps=progress_sink.public_steps(),
        )
