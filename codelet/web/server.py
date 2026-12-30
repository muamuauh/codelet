"""FastAPI backend for the codelet web GUI.

One `AgentLoop` per WebSocket connection, wired with a `WebSocketSink` (every UI
event the loop emits becomes a JSON frame) and an async diff-approval callback
(the loop `await`s the browser's Approve/Reject click). REST endpoints expose the
static, read-mostly data the sidebar/panels need. Everything heavy is reused from
the core: config composition, session persistence, telemetry, slash commands.

Frames the server sends: text_delta, stream_end, tool_start, tool_result, notice,
thinking, permission_request, telemetry, turn_done, resumed, profile, workspace,
tools, skills, cleared, sessions_changed, error. The `tools` frame is (re)sent on
connect, on a tool toggle, and after any turn that changed the tool set -- so a
self-authored tool (`create_tool`) appears in the sidebar immediately.
Frames it receives: prompt, approve, reject, set_mode, set_model, set_profile,
new_conversation, set_workspace, resume, slash.
"""
from __future__ import annotations

from collections import OrderedDict
import asyncio
import base64
import contextlib
import getpass
import hashlib
import hmac
import json
import mimetypes
import re
import os
import subprocess
import tempfile
import threading
import time
import urllib.parse
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__, workspace as _ws
from ..agent_loop import AgentLoop
from ..cli import _build_config
from ..config import Config, LLMProvider, PermissionMode
from ..llm.failures import error_frame
from ..llm.factory import build_client, warm_provider_sdk
from ..llm.models import (
    CatalogSnapshot,
    ModelCatalog,
    ModelInfo,
    normalize_base_url,
    resolve_ttl_seconds,
)
from ..persistence.plans import (
    delete_plan_file,
    export_plan_to_workspace,
    set_plan_status as apply_plan_status,
    should_capture_turn_as_plan,
    update_plan_state,
)
from ..persistence.session import (
    SessionStore,
    delete_session,
    list_project_sessions,
    list_sessions,
    list_sessions_by_workspace,
    load_session,
    rename_session,
    restore_into,
)
from ..settings import (
    is_example_profile,
    load_env_files,
    load_settings,
    normalize_cost_source,
    resolve_profile,
)
from ..skills.loader import load_skills
from ..plugins.app import AppPluginHost, get_host as get_app_host, set_host as set_app_host
from .managed import ManagedSession, ManagedSessionManager
from .outbound import FrameSink, Outbox
from .turn_events import TurnEventSink, turn_done
from .history import (
    HistoryView, RESUME_PAGE_SIZE, _paginate_messages, _summary_display_text,
    _transcript_has_past_day, _transcript_is_multi_day,
    # Compatibility for callers importing transcript helpers from server.
    _group_transcript_buckets, _merge_notes, _transcript,
)
from .session_service import SessionService
from . import storage
from ..slash.loader import expand_command, load_commands
from ..system_prompt import build_system_prompt

def _resolve_static_dir() -> Path:
    here = Path(__file__).resolve().parent / "static"
    if here.exists():
        return here
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "codelet" / "web" / "static"
        if cand.exists():
            return cand
    return here


STATIC_DIR = _resolve_static_dir()
DESKTOP_COOKIE = "codelet_desktop_token"


def _env_model_list() -> list[str]:
    """Optional pinned/fallback models from `LLM_MODELS` in .env (comma-separated).

    When the endpoint supports `GET /models` (e.g. ZenMux), live models are
    fetched and cached automatically; any ids still listed in `LLM_MODELS` are
    kept pinned at the top and serve as an offline fallback.
    """
    raw = os.environ.get("LLM_MODELS", "")
    seen, out = set(), []
    for m in raw.split(","):
        m = m.strip()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _normalize_profile_models(raw: Any) -> list[dict[str, str]]:
    """Normalize per-profile custom model directory entries into [{id, display_name}]."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            mid = item.strip()
            dname = mid
        elif isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            dname = str(item.get("display_name") or item.get("name") or "").strip() or mid
        else:
            continue
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append({"id": mid, "display_name": dname})
    return out


def _active_profile_models(settings: dict[str, Any], profile_name: str | None) -> list[dict[str, str]]:
    if not profile_name:
        return []
    profiles = settings.get("profiles") or {}
    entry = profiles.get(profile_name)
    if not isinstance(entry, dict):
        return []
    return _normalize_profile_models(entry.get("models"))


def _strip_html_to_text(raw: str, limit: int = 16000) -> str:
    import html as _html
    import re as _re

    text = _re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw or "")
    text = _re.sub(r"(?is)<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = _re.sub(r"[ \t\r\f\v]+", " ", text)
    text = _re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit]


def _parse_discovered_models(text: str) -> list[dict[str, str]]:
    """Extract [{id, display_name}] robustly from an LLM JSON response."""
    import re as _re

    raw = (text or "").strip()
    if not raw:
        return []
    candidates = [raw]
    for m in _re.finditer(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=_re.IGNORECASE):
        candidates.insert(0, m.group(1).strip())
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = raw.find(opener), raw.rfind(closer)
        if i != -1 and j > i:
            candidates.append(raw[i : j + 1])

    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except Exception:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("models"), list):
            res = _normalize_profile_models(parsed["models"])
            if res:
                return res
        elif isinstance(parsed, list):
            res = _normalize_profile_models(parsed)
            if res:
                return res
    return []


def _compose_models(
    snap: CatalogSnapshot,
    current_model: str | None,
    *,
    ttl_seconds: int,
    profile_models: list[dict[str, str]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    """Merge profile custom directory + pinned env models + cached/remote catalog + active model."""
    by_id: dict[str, ModelInfo] = {m.id: m for m in snap.models}
    custom_list = _normalize_profile_models(profile_models)
    custom_map: dict[str, str] = {m["id"]: m["display_name"] for m in custom_list}
    pinned = _env_model_list()
    pinned_set = set(pinned) | set(custom_map.keys())

    ordered_ids: list[str] = []
    seen: set[str] = set()

    def _add(mid: str) -> None:
        if mid and mid not in seen:
            seen.add(mid)
            ordered_ids.append(mid)

    for cm in custom_list:
        _add(cm["id"])
    if current_model and current_model not in pinned_set and current_model not in by_id:
        _add(current_model)
    for mid in pinned:
        _add(mid)
    for m in snap.models:
        _add(m.id)
    if current_model:
        _add(current_model)

    entries: list[dict[str, Any]] = []
    for mid in ordered_ids:
        info = by_id.get(mid)
        if info is not None:
            row = info.to_dict()
        else:
            owned_by = mid.split("/", 1)[0] if "/" in mid else ""
            row = ModelInfo(id=mid, owned_by=owned_by).to_dict()
        if mid in custom_map:
            row["display_name"] = custom_map[mid]
            row["custom"] = True
        row["pinned"] = mid in pinned_set
        entries.append(row)

    source = snap.source
    if source == "empty":
        source = "profile" if custom_list else ("env" if pinned else "fallback")

    meta = {
        "source": source,
        "fetched_at": snap.fetched_at,
        "count": len(entries),
        "remote_count": len(snap.models),
        "custom_count": len(custom_list),
        "ttl_seconds": ttl_seconds,
        "error": snap.error,
    }
    return ordered_ids, entries, meta


def _can_fetch_models(base_url: str | None, api_key: str | None, provider: str) -> bool:
    if normalize_base_url(base_url, provider=provider):
        if provider == "anthropic" and not base_url and not api_key:
            return False
        return True
    return False


class WebSocketSink(TurnEventSink):
    """Detaching a viewer pauses delivery while recording continues.

    Supports multiple concurrent subscribers (co-viewers) so desktop and remote
    devices can observe the exact same live ordinary conversation without
    creating duplicate AgentLoops.
    """

    def __init__(self, outbound: FrameSink) -> None:
        super().__init__()
        self._out = outbound
        self.subscribers: list[FrameSink] = [outbound]
        self.pending: dict[str, asyncio.Future[bool]] = {}
        self.pending_meta: dict[str, dict[str, Any]] = {}
        self.pending_questions: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.pending_plan_approvals: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.attached: bool = True

    def add_subscriber(self, out: FrameSink) -> None:
        if out not in self.subscribers:
            self.subscribers.append(out)

    def remove_subscriber(self, out: FrameSink) -> None:
        with contextlib.suppress(ValueError):
            self.subscribers.remove(out)
        if self._out is out and self.subscribers:
            self._out = self.subscribers[0]

    def deliver(self, frame: dict[str, Any]) -> None:
        targets: list[FrameSink] = []
        for s in list(self.subscribers):
            if s not in targets:
                targets.append(s)
        if self._out is not None and self._out not in targets:
            targets.append(self._out)
        for q in targets:
            with contextlib.suppress(Exception):
                q.put_nowait(frame)

    def _emit(self, frame: dict[str, Any]) -> None:
        stamped = self.stamp_seq(frame)
        self._record(frame)
        if self.attached:
            self.deliver(stamped)


_BUILTIN_SLASH_COMMANDS: list[dict[str, str]] = [
    {"name": "btw", "description": "Ask a quick side question in the Side panel (isolated context)", "source": "builtin"},
    {"name": "compact", "description": "Manually compact conversation context (optional focus note)", "source": "builtin"},
    {"name": "dream", "description": "Consolidate memory & experience, archive stale zero-hit cards & draft skills (`/dream` | `/dream apply`)", "source": "builtin"},
    {"name": "persona", "description": "Inspect or initialize `~/.codelet/SOUL.md` and `USER.md` (`/persona` | `/persona init`)", "source": "builtin"},
    {"name": "clear", "description": "Clear conversation and start a fresh chat", "source": "builtin"},
    {"name": "plan", "description": "Switch to read-only plan mode (optionally plan a task)", "source": "builtin"},
    {"name": "mode", "description": "Show or switch permission mode (normal|ask|plan|auto)", "source": "builtin"},
    {"name": "effort", "description": "Adjust thinking effort (auto|off|low|medium|high)", "source": "builtin"},
    {"name": "sandbox", "description": "Inspect or switch OS sandbox mode (status|workspace-write|read-only|off|test)", "source": "builtin"},
    {"name": "model", "description": "Open model picker, switch model id, or `/model refresh`", "source": "builtin"},
    {"name": "cockpit", "description": "Open the Cockpit monitoring drawer (`/cockpit refresh`)", "source": "builtin"},
    {"name": "diff", "description": "Open workspace Git Changes & Diff drawer", "source": "builtin"},
    {"name": "todos", "description": "Open the live Tasks checklist drawer", "source": "builtin"},
    {"name": "schedule", "description": "Open the Schedules (Cron / reminders) drawer", "source": "builtin"},
    {"name": "goal", "description": "Launch a background autonomous goal run (`/goal <objective>`)", "source": "builtin"},
    {"name": "cost", "description": "Show session, today & 7-day token and cost usage", "source": "builtin"},
    {"name": "install", "description": "Install a Skill from a GitHub URL (`/install <url> [--global] [--plugin <pack>]`)", "source": "builtin"},
    {"name": "export", "description": "Download the current conversation as Markdown", "source": "builtin"},
    {"name": "help", "description": "List available slash commands", "source": "builtin"},
]


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except Exception:
        return None


def _git_changes(cwd: Path | None = None) -> dict[str, Any]:
    root_dir = cwd or Path.cwd()
    probe = _run_git(["rev-parse", "--is-inside-work-tree"], root_dir)
    if probe is None or probe.returncode != 0 or probe.stdout.strip().lower() != "true":
        return {"is_git": False, "branch": "", "files": []}

    branch_res = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root_dir)
    branch = branch_res.stdout.strip() if (branch_res and branch_res.returncode == 0) else ""

    status_res = _run_git(["status", "--porcelain", "-uall"], root_dir)
    if status_res is None or status_res.returncode != 0:
        return {"is_git": True, "branch": branch, "files": []}

    numstat: dict[str, tuple[int, int]] = {}
    for cmd in (["diff", "--numstat"], ["diff", "--cached", "--numstat"]):
        ns = _run_git(cmd, root_dir)
        if not ns or ns.returncode != 0:
            continue
        for line in ns.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            add_s, del_s, rel = parts[0], parts[1], parts[2].strip()
            a = int(add_s) if add_s.isdigit() else 0
            d = int(del_s) if del_s.isdigit() else 0
            prev_a, prev_d = numstat.get(rel, (0, 0))
            numstat[rel] = (prev_a + a, prev_d + d)

    files: list[dict[str, Any]] = []
    for raw in status_res.stdout.splitlines():
        if len(raw) < 4:
            continue
        code = raw[:2]
        rel = raw[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel.startswith('"') and rel.endswith('"'):
            rel = rel[1:-1]
        kind = "untracked" if code == "??" else ("deleted" if "D" in code else ("added" if "A" in code else "modified"))
        added, deleted = numstat.get(rel, (0, 0))
        if kind == "untracked":
            try:
                p = (root_dir / rel).resolve()
                if p.is_file() and p.stat().st_size < 512_000:
                    added = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
        files.append({"path": rel, "status": kind, "code": code.strip() or "M", "added": added, "deleted": deleted})

    return {"is_git": True, "branch": branch, "files": files[:200]}


def _git_file_diff(rel_path: str, cwd: Path | None = None) -> dict[str, Any]:
    root_dir = (cwd or Path.cwd()).resolve()
    rel = (rel_path or "").strip()
    if not rel:
        return {"path": "", "diff": "", "error": "empty path"}
    target = (root_dir / rel).resolve()
    try:
        target.relative_to(root_dir)
    except ValueError:
        return {"path": rel, "diff": "", "error": "path outside workspace"}

    # Try HEAD diff first (covers both staged + unstaged edits to tracked files).
    res = _run_git(["diff", "HEAD", "--", rel], root_dir)
    diff_text = res.stdout if (res and res.returncode == 0 and res.stdout.strip()) else ""
    if not diff_text:
        res2 = _run_git(["diff", "--", rel], root_dir)
        diff_text = res2.stdout if (res2 and res2.returncode == 0 and res2.stdout.strip()) else ""
    if not diff_text and target.is_file():
        # Untracked new file: synthesize a readable unified diff preview.
        try:
            raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            cap = raw_lines[:400]
            header = f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(cap)} @@\n"
            body = "\n".join("+" + ln for ln in cap)
            if len(raw_lines) > 400:
                body += f"\n+... ({len(raw_lines) - 400} more lines truncated)"
            diff_text = header + body
        except OSError as exc:
            return {"path": rel, "diff": "", "error": str(exc)}
    return {"path": rel, "diff": diff_text or "(no diff)"}


class _BgSession:
    """Detached in-flight session kept alive when the user switches conversations."""

    def __init__(
        self,
        *,
        session_id: str,
        agent: AgentLoop,
        store: SessionStore,
        sink: WebSocketSink,
        workspace: str,
        task: asyncio.Task[Any] | None,
        title_finalized: bool,
        base_msg_count: int,
        pending_user_text: str,
    ) -> None:
        self.session_id = session_id
        self.agent = agent
        self.store = store
        self.sink = sink
        self.workspace = workspace
        self.task = task
        self.title_finalized = title_finalized
        self.base_msg_count = base_msg_count
        self.pending_user_text = pending_user_text


class Connection:
    """Per-WebSocket state: its agent, outbound queue, and pending approvals."""

    def __init__(
        self,
        ws: Any,
        settings: dict[str, Any],
        catalog: ModelCatalog | None = None,
        managed: "ManagedSessionManager | None" = None,
        all_connections: "set[Connection] | None" = None,
        bg_registry: "dict[str, _BgSession] | None" = None,
        on_persist_domains: "Callable[[list[str]], None] | None" = None,
        *,
        origin: str = "local",
        device_id: str = "",
        on_event: "Callable[[dict[str, Any]], None] | None" = None,
    ) -> None:
        self.ws = ws
        self.origin = str(origin or "local").strip().lower() or "local"
        self.device_id = str(device_id or "")
        self._on_event = on_event
        # App-level managed sessions (plugin-owned, run without a viewer) and the one
        # this connection is currently looking at, if any.
        self.managed_mgr = managed
        self._all_connections = all_connections
        self._on_persist_domains = on_persist_domains
        self.managed: "ManagedSession | None" = None
        self.settings = dict(settings)
        raw_plugins = settings.get("plugins") or {}
        self._base_plugins_enabled: list[str] | None = (
            list(raw_plugins["enabled"]) if raw_plugins.get("enabled") is not None else None
        )
        self.settings["plugins"] = {
            **raw_plugins,
            "enabled": list(self._base_plugins_enabled) if self._base_plugins_enabled is not None else None,
            "config": dict(raw_plugins.get("config") or {}),
        }
        self._ws_ui_state: dict[str, Any] = {}
        self.catalog = catalog or ModelCatalog(ttl_seconds=resolve_ttl_seconds(settings))
        self.outbound = Outbox()
        self.sink = WebSocketSink(self.outbound)
        self.busy = False
        self._active_turn_task: asyncio.Task[Any] | None = None
        self._pending_turn_tasks: set[asyncio.Task[Any]] = set()
        # Share background running sessions across reconnects when bg_registry is supplied.
        self._bg_sessions: dict[str, _BgSession] = bg_registry if bg_registry is not None else {}
        self._turn_base_msg_count: int = 0
        self._turn_user_text: str = ""
        self._btw_history: list[dict[str, str]] = []
        self._plugin_prompt_queue: list[tuple[str, str]] = []
        self._aux_tasks: set[asyncio.Task[Any]] = set()
        self._input_pred_seq: int = 0
        # State that survives an agent rebuild (new chat / workspace switch).
        self.model: str | None = None      # None -> restore workspace/default pref or .env/profile default
        self.mode: str | None = None       # None -> restore workspace/default pref or "ask"
        self.effort: str | None = None     # None -> restore workspace/default pref or "auto"
        self._context_window_override: int = 0  # 0 = Auto (model catalog / settings default)
        self.workspace = os.getcwd()
        self.connection_id = uuid.uuid4().hex
        self.receipts: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.store: SessionStore | None = None
        self.agent: AgentLoop = None  # type: ignore[assignment]
        # Idle foreground (workspace, agent, sink) stashed while viewing a
        # plugin-owned managed session, so switching back avoids a full _build().
        self._saved_fg: tuple[str, AgentLoop, WebSocketSink] | None = None
        self._last_catalog_error: str | None = None
        self._build()

    def _running_session_ids(self) -> list[str]:
        ids = list(self._bg_sessions.keys())
        if self.managed_mgr is not None:
            ids.extend(i for i in self.managed_mgr.running_ids() if i not in ids)
        if self.busy and self.store is not None and self.store.id not in ids:
            ids.append(self.store.id)
        return ids

    def _dispose_saved_fg(self) -> None:
        saved = self._saved_fg
        self._saved_fg = None
        if saved is not None:
            with contextlib.suppress(Exception):
                saved[1]._applied_plugins.dispose_all(saved[1].registry)

    def _leave_managed(self, *, target_workspace: str | None = None) -> bool:
        """Stop viewing a managed session. It keeps running; never dispose its agent.

        Returns True only when the caller must run `self._build()` to get a fresh
        foreground agent; when an idle foreground agent for the same workspace was
        stashed in `_saved_fg`, restores it directly in O(1) and returns False.
        """
        ms = self.managed
        if ms is None:
            return False
        ms.detach(self.outbound)
        self.managed = None
        self.busy = False
        self._active_turn_task = None
        saved = self._saved_fg
        self._saved_fg = None
        want_ws = (target_workspace or self.workspace or "").strip()
        if saved is not None and want_ws and os.path.normcase(saved[0]) == os.path.normcase(want_ws):
            self.agent = saved[1]
            self.sink = saved[2]
            return False
        if saved is not None:
            with contextlib.suppress(Exception):
                saved[1]._applied_plugins.dispose_all(saved[1].registry)
        self.sink = WebSocketSink(self.outbound)
        return True

    def _emit_bus_event(self, event: dict[str, Any]) -> None:
        if callable(self._on_event):
            with contextlib.suppress(Exception):
                self._on_event(event)

    def _viewers_of(self, sink: WebSocketSink) -> list["Connection"]:
        peers: list[Connection] = []
        if self._all_connections is not None:
            for c in list(self._all_connections):
                if getattr(c, "sink", None) is sink:
                    peers.append(c)
        if getattr(self, "sink", None) is sink and self not in peers:
            peers.append(self)
        return peers

    def _detach_if_shared(self) -> bool:
        """If other connections are still co-viewing this ordinary session,
        unsubscribe ONLY this connection without disposing the shared agent."""
        if self.managed is not None or self.sink is None:
            return False
        peers = [c for c in self._viewers_of(self.sink) if c is not self]
        if not peers:
            return False
        self.sink.remove_subscriber(self.outbound)
        self.sink = WebSocketSink(self.outbound)
        self.busy = False
        self._active_turn_task = None
        return True

    def _detach_foreground_if_busy(self) -> bool:
        """Move an actively running foreground turn into `_bg_sessions` so switching
        conversations never mutates its live context or interrupts its tools."""
        if self._detach_if_shared():
            return True
        if not self.busy or self.store is None:
            return False
        sid = self.store.id
        self.sink.attached = False
        self._bg_sessions[sid] = _BgSession(
            session_id=sid,
            agent=self.agent,
            store=self.store,
            sink=self.sink,
            workspace=self.workspace,
            task=self._active_turn_task,
            title_finalized=self._title_finalized,
            base_msg_count=self._turn_base_msg_count,
            pending_user_text=self._turn_user_text,
        )
        self.sink = WebSocketSink(self.outbound)
        self.busy = False
        self._active_turn_task = None
        self._turn_base_msg_count = 0
        self._turn_user_text = ""
        return True

    # ---- agent wiring ----

    def _build(self) -> None:
        """(Re)build the agent + session store in the current working directory,
        preserving or restoring per-workspace model/mode/effort/plugin/tool/skill states."""
        ws_state = _load_workspace_state(self.workspace)
        global_defaults = _load_workspace_state("__defaults__")
        self._ws_ui_state = dict(ws_state.get("ui") or {})
        ws_prof = ws_state.get("profile") if isinstance(ws_state.get("profile"), dict) else {}
        from ..settings import merge_project_settings
        effective_settings = merge_project_settings(
            self.settings,
            project_dir=self.workspace,
            trust_project=bool(ws_prof.get("trusted", False)),
        )
        plugins_cfg = effective_settings.setdefault("plugins", {})
        plugins_cfg["enabled"] = _resolve_plugins_enabled(
            ws_state,
            self._base_plugins_enabled,
            global_defaults=global_defaults,
        )

        saved_model = ws_state.get("model")
        if isinstance(saved_model, str) and saved_model.strip():
            resolved_model: str | None = saved_model.strip()
        elif self.model:
            resolved_model = self.model
        elif isinstance(global_defaults.get("model"), str) and global_defaults["model"].strip():
            resolved_model = global_defaults["model"].strip()
        else:
            resolved_model = None

        valid_modes = ("normal", "ask", "plan", "auto")
        saved_mode = str(ws_state.get("mode") or "").strip().lower()
        default_mode = str(global_defaults.get("mode") or "").strip().lower()
        if saved_mode in valid_modes:
            resolved_mode = saved_mode
        elif self.mode in valid_modes:
            resolved_mode = self.mode
        elif default_mode in valid_modes:
            resolved_mode = default_mode
        else:
            resolved_mode = "ask"

        valid_efforts = ("auto", "off", "low", "medium", "high")
        saved_effort = str(ws_state.get("reasoning_effort") or "").strip().lower()
        default_effort = str(global_defaults.get("reasoning_effort") or "").strip().lower()
        if saved_effort in valid_efforts:
            resolved_effort = saved_effort
        elif self.effort in valid_efforts:
            resolved_effort = self.effort
        elif default_effort in valid_efforts:
            resolved_effort = default_effort
        else:
            resolved_effort = "auto"

        ns = SimpleNamespace(profile=None, provider=None, model=resolved_model, base_url=None,
                             api_key=None, mode=resolved_mode, effort=resolved_effort, max_turns=None, no_stream=False)
        config = _build_config(ns, effective_settings)
        # Restore persisted Cockpit context window override (0 = Auto).
        raw_ctx_ov = ws_state.get("context_window_override")
        if raw_ctx_ov is None:
            raw_ctx_ov = global_defaults.get("context_window_override")
        try:
            ctx_ov = int(raw_ctx_ov) if raw_ctx_ov is not None else 0
        except (TypeError, ValueError):
            ctx_ov = 0
        self._context_window_override = max(4096, ctx_ov) if ctx_ov > 0 else 0
        if self._context_window_override > 0:
            config.context_window = self._context_window_override
        # Remember the resolved default so the model dropdown can show it.
        self.model = config.model
        self.mode = config.permission_mode.value
        self.effort = config.reasoning_effort
        import io as _io
        from rich.console import Console
        quiet = Console(file=_io.StringIO())  # sink handles all output; avoids leaking os.devnull fd
        bound_sink = self.sink
        with _ws.use(Path(self.workspace)):
            loaded_skills = load_skills()
        self.agent = AgentLoop(
            config=config,
            console=quiet,
            sink=bound_sink,
            confirm_callback=lambda tn, df, _s=bound_sink: self._confirm(tn, df, _s),
            ask_user_callback=lambda qs, _s=bound_sink: self._ask_user(qs, _s),
            plan_approval_callback=lambda pl, _s=bound_sink: self._approve_plan(pl, _s),
            on_mode_change=self._on_agent_mode_change,
            skill_index=loaded_skills,
            workspace=self.workspace,
        )
        self.agent.context._page_archive = True
        if self._on_persist_domains is not None:
            self.agent._on_persist_sandbox_domains = self._on_persist_domains
        self.agent._on_persist_sandbox_excluded = self._persist_sandbox_excluded_commands
        self._apply_workspace_profile(self.agent, ws_state.get("profile"))
        self.mode = self.agent.config.permission_mode.value
        self._wire_plugin_host(self.agent)
        self._apply_workspace_tool_preset(self.agent, ws_state.get("profile"))
        for tname in ws_state.get("disabled_tools") or []:
            if isinstance(tname, str) and tname:
                self.agent.set_tool_enabled(tname, False)
        for sname in ws_state.get("disabled_skills") or []:
            if isinstance(sname, str) and sname:
                self.agent.set_skill_enabled(sname, False)
        try:
            self.store = SessionStore(project_dir=Path(self.workspace) / ".codelet")
            self.agent.set_cache_key(self.store.id)
        except Exception:
            self.store = None
        self._title_finalized = False
        self._apply_catalog_metadata(self._catalog_snapshot())

    @staticmethod
    def _persist_sandbox_excluded_commands(workspace: str | Path, prefixes: list[str]) -> None:
        ws = str(workspace)
        st = _load_workspace_state(ws)
        prof = dict(st.get("profile") or {}) if isinstance(st.get("profile"), dict) else {}
        cur = [str(x).strip().lower() for x in (prof.get("sandbox_excluded_commands") or []) if str(x).strip()]
        changed = False
        for p in prefixes:
            ps = str(p or "").strip().lower()
            if ps and ps not in cur:
                cur.append(ps)
                changed = True
        if changed:
            prof["sandbox_excluded_commands"] = cur[-40:]
            _save_workspace_state(ws, {"profile": prof})

    @staticmethod
    def _apply_workspace_profile(agent: AgentLoop, raw_prof: Any) -> None:
        """Apply per-workspace safety & runtime profile overrides (Python path,
        verify command, sandbox mode, extra allowed domains, supervisor cap,
        risk tier, permission mode cap, protected paths, and confirm/deny rules)."""
        if not isinstance(raw_prof, dict):
            return
        from ..config import PERMISSION_MODE_ORDER, clamp_permission_mode, normalize_risk_tier

        py_path = str(raw_prof.get("python_path") or "").strip()
        if py_path:
            agent._workspace_python_path = py_path
        vcmd = str(raw_prof.get("verify_command") or "").strip()
        if vcmd and getattr(agent.config, "autonomy", None) is not None:
            agent.config.autonomy.verify_command = vcmd
        sbx_mode = str(raw_prof.get("sandbox_mode") or "").strip().lower()
        if sbx_mode in ("workspace-write", "read-only", "off") and getattr(agent.config, "sandbox", None) is not None:
            agent.config.sandbox.mode = sbx_mode
        extra_doms = raw_prof.get("extra_allowed_domains")
        if isinstance(extra_doms, list) and getattr(agent.config, "sandbox", None) is not None:
            for d in extra_doms:
                ds = str(d or "").strip().lower()
                if ds and ds not in agent.config.sandbox.allowed_domains:
                    agent.config.sandbox.allowed_domains.append(ds)
        excl_cmds = raw_prof.get("sandbox_excluded_commands")
        if isinstance(excl_cmds, list) and getattr(agent.config, "sandbox", None) is not None:
            for c in excl_cmds:
                cs = str(c or "").strip().lower()
                if cs and cs not in agent.config.sandbox.excluded_commands:
                    agent.config.sandbox.excluded_commands.append(cs)
        risk_tier_raw = str(raw_prof.get("risk_tier") or "").strip().lower()
        if risk_tier_raw:
            agent.config.risk_tier = normalize_risk_tier(risk_tier_raw)
        cap_raw = str(raw_prof.get("permission_mode_cap") or "").strip().lower()
        if cap_raw in PERMISSION_MODE_ORDER:
            agent.config.permission_mode_cap = cap_raw
        elif "permission_mode_cap" in raw_prof and not cap_raw:
            agent.config.permission_mode_cap = ""
        for list_field in ("protected_paths", "confirm_patterns", "denied_patterns"):
            raw_list = raw_prof.get(list_field)
            if isinstance(raw_list, list):
                target = getattr(agent.config, list_field, None)
                if isinstance(target, list):
                    for item in raw_list:
                        s = str(item or "").strip()
                        if s and s not in target:
                            target.append(s)
        sv_cap = str(raw_prof.get("supervisor_level_cap") or "").strip().lower()
        if sv_cap == "aggressive":
            sv_cap = "autonomous"
        order = {"off": 0, "conservative": 1, "balanced": 2, "autonomous": 3}
        if sv_cap in order and getattr(agent.config, "autonomy", None) is not None:
            cur_lvl = str(agent.config.autonomy.supervisor_level or "balanced").lower()
            if cur_lvl == "aggressive":
                cur_lvl = "autonomous"
            if sv_cap == "off":
                agent.config.autonomy.supervisor_enabled = False
            elif order.get(cur_lvl, 2) > order[sv_cap]:
                agent.config.autonomy.supervisor_level = sv_cap
        if normalize_risk_tier(agent.config.risk_tier) == "high-stakes" and getattr(agent.config, "autonomy", None) is not None:
            agent.config.autonomy.supervisor_enabled = False
        clamped, _ = clamp_permission_mode(
            agent.config.permission_mode,
            agent.config.risk_tier,
            agent.config.permission_mode_cap,
        )
        if clamped != agent.config.permission_mode:
            agent.set_permission_mode(clamped)

    _CODING_MINIMAL_TOOLS = frozenset({
        "read_file", "write_file", "edit_file", "glob", "grep", "bash",
        "todo_write", "ask_user", "ask_user_question", "enter_plan_mode", "exit_plan_mode",
        "skill", "memory", "session_search",
    })

    @classmethod
    def _apply_workspace_tool_preset(cls, agent: AgentLoop, raw_prof: Any) -> None:
        """Optionally trim registered tool schemas per workspace profile to reduce
        Harness Tax (prefix tokens) while keeping the active toolset stable per session."""
        if not isinstance(raw_prof, dict):
            return
        preset = str(raw_prof.get("tool_preset") or "").strip().lower()
        if preset not in ("full", "coding-minimal", "read-only"):
            return
        for tool in agent.registry.all_tools():
            tname = tool.name
            if preset == "full":
                agent.set_tool_enabled(tname, True)
            elif preset == "coding-minimal":
                agent.set_tool_enabled(tname, tname in cls._CODING_MINIMAL_TOOLS)
            elif preset == "read-only":
                allow = bool(getattr(tool, "read_only", False)) or tname in (
                    "memory", "ask_user", "ask_user_question", "enter_plan_mode", "exit_plan_mode",
                    "skill_manage", "experience",
                )
                agent.set_tool_enabled(tname, allow)

    # ---- plugin API v2: host hooks ----

    _PLUGIN_PROMPT_QUEUE_MAX = 5

    def _wire_plugin_host(self, agent: AgentLoop) -> None:
        """Let `agent`'s plugins reach this UI (submit_prompt / refresh_panel).
        Hooks go quiet once the agent is no longer the foreground one (session
        switched or detached), so a background session can't hijack the view."""
        with contextlib.suppress(RuntimeError):
            agent.bind_event_loop(asyncio.get_running_loop())

        def _submit(text: str, source: str, _a: AgentLoop = agent) -> None:
            if self.agent is _a:
                self._submit_plugin_prompt(text, source)

        def _event(frame: dict[str, Any], _a: AgentLoop = agent) -> None:
            if self.agent is _a:
                self.send(frame)

        agent.prompt_submitter = _submit
        agent.plugin_event_sink = _event

    def _submit_plugin_prompt(self, text: str, source: str) -> None:
        """Start (or queue) an agent turn requested by a plugin. Runs on the loop thread."""
        if self.busy:
            if len(self._plugin_prompt_queue) >= self._PLUGIN_PROMPT_QUEUE_MAX:
                self.send({"type": "notice", "level": "warn",
                           "message": f"[{source}] automated prompt dropped: queue full"})
                return
            self._plugin_prompt_queue.append((text, source))
            return
        self._start_plugin_prompt(text, source)

    def _start_plugin_prompt(self, text: str, source: str) -> None:
        prompt = f"[auto · plugin {source}]\n{text}"
        self.send({"type": "external_prompt", "text": prompt, "source": source, "ts": time.time()})
        task = asyncio.create_task(self._on_prompt(prompt))
        self._aux_tasks.add(task)
        task.add_done_callback(self._aux_tasks.discard)

    def _drain_plugin_prompts(self) -> None:
        if self._plugin_prompt_queue and not self.busy:
            text, source = self._plugin_prompt_queue.pop(0)
            self._start_plugin_prompt(text, source)

    def _catalog_snapshot(self) -> CatalogSnapshot:
        c = self.agent.config
        snap = self.catalog.get_cached(c.base_url, provider=c.provider.value)
        if self._last_catalog_error and not snap.error:
            snap.error = self._last_catalog_error
        return snap

    def _apply_catalog_metadata(self, snap: CatalogSnapshot) -> None:
        """Apply discovered model pricing (without overriding explicit settings)
        and context_length for the active model."""
        if not snap.models or self.agent is None:
            return
        merged = snap.pricing_map()
        merged.update(self.settings.get("pricing") or {})
        self.agent.telemetry.update_pricing(merged)
        info = snap.get(self.agent.config.model)
        if self._context_window_override > 0:
            self.agent.config.context_window = self._context_window_override
        elif info and info.context_length:
            self.agent.config.context_window = info.context_length

    async def refresh_models(self, *, force: bool = False, notify: bool = False) -> CatalogSnapshot:
        c = self.agent.config
        if not _can_fetch_models(c.base_url, c.api_key, c.provider.value):
            snap = CatalogSnapshot(error="No base_url configured for model refresh")
            if notify:
                self.send({"type": "notice", "message": snap.error, "level": "warn"})
            return snap
        snap = await self.catalog.arefresh(
            c.base_url, c.api_key, provider=c.provider.value, force=force
        )
        self._last_catalog_error = snap.error
        self._apply_catalog_metadata(snap)
        if notify or (snap.source == "remote" and snap.models):
            self.send({"type": "profile", **self._profile_data(snap)})
        if notify:
            if snap.error:
                self.send({"type": "notice", "message": f"Model refresh warning: {snap.error}",
                           "level": "warn"})
            else:
                self.send({"type": "notice",
                           "message": f"Updated {len(snap.models)} models from endpoint.",
                           "level": "info"})
        return snap

    async def _confirm(self, tool_name: str, diff: str, sink: WebSocketSink | None = None) -> Any:
        """Async diff approval: ask all active viewers, await the click (tracks source session/workspace)."""
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        target = sink or self.sink
        target.pending[req_id] = fut
        viewer = self._viewer(target)
        is_bg = viewer is None
        bg = next((b for b in self._bg_sessions.values() if b.sink is target), None)
        src_sid = viewer.store.id if viewer and viewer.store else (bg.store.id if bg else "")
        src_ws = viewer.workspace if viewer else (bg.workspace if bg else self.workspace)
        ws_name = Path(src_ws).name if src_ws else ""
        preview_sha256 = hashlib.sha256(str(diff or "").encode("utf-8")).hexdigest()
        frame = {
            "type": "permission_request",
            "id": req_id,
            "tool": tool_name,
            "diff": diff,
            "preview_sha256": preview_sha256,
            "session_id": src_sid,
            "workspace": src_ws,
            "workspace_name": ws_name,
            "background": is_bg,
            "ts": time.time(),
        }
        target.pending_meta[req_id] = frame
        # Push to all active viewers of this sink (or all connections if background).
        if not is_bg:
            target.deliver(frame)
        elif self._all_connections:
            for c in list(self._all_connections):
                with contextlib.suppress(Exception):
                    c.outbound.put_nowait({**frame, "type": "bg_permission_request"})
        else:
            self.outbound.put_nowait(frame)
        self._emit_bus_event({
            "level": "critical_hitl",
            "kind": "permission_request",
            "req_id": req_id,
            "session_id": src_sid,
            "workspace": src_ws,
            "workspace_name": ws_name,
            "tool": tool_name,
            "preview_sha256": preview_sha256,
            "summary": str(diff or "")[:300],
        })
        try:
            return await fut
        finally:
            target.pending.pop(req_id, None)
            target.pending_meta.pop(req_id, None)
            resolved_frame = {
                "type": "permission_resolved",
                "id": req_id,
                "session_id": src_sid,
            }
            target.deliver(resolved_frame)
            if self._all_connections:
                for c in list(self._all_connections):
                    if c.outbound not in target.subscribers and c.outbound is not target._out:
                        with contextlib.suppress(Exception):
                            c.outbound.put_nowait(resolved_frame)

    def _resolve_permission(
        self,
        req_id: str,
        decision: Any,
        *,
        expected_sha256: str = "",
    ) -> str:
        """Resolve a pending tool permission across this connection, background turns,
        sibling connections, or managed sessions.

        Returns `'resolved'`, `'hash_mismatch'`, or `'expired'`.
        """
        if not req_id:
            return "expired"

        def _try_sink(sink_obj: WebSocketSink) -> str | None:
            fut = sink_obj.pending.get(req_id)
            if fut is None or fut.done():
                return None
            if expected_sha256:
                meta = sink_obj.pending_meta.get(req_id) or {}
                actual = str(meta.get("preview_sha256") or "")
                if actual and not hmac.compare_digest(actual, expected_sha256):
                    return "hash_mismatch"
            fut.set_result(decision)
            return "resolved"

        res = _try_sink(self.sink)
        if res is not None:
            return res
        for bg in list(self._bg_sessions.values()):
            res = _try_sink(bg.sink)
            if res is not None:
                return res
        if self._all_connections:
            for peer in list(self._all_connections):
                if peer is self:
                    continue
                res = _try_sink(peer.sink)
                if res is not None:
                    return res
        if self.managed_mgr is not None:
            for ms in list(self.managed_mgr.sessions.values()):
                entry = ms.pending.get(req_id)
                if entry is not None and not entry[0].done():
                    if expected_sha256:
                        diff_txt = str(entry[1].get("diff") or "")
                        actual = hashlib.sha256(diff_txt.encode("utf-8")).hexdigest()
                        if not hmac.compare_digest(actual, expected_sha256):
                            return "hash_mismatch"
                    if ms.resolve(req_id, decision):
                        return "resolved"
        return "expired"

    async def _ask_user(
        self,
        questions: list[dict[str, Any]],
        sink: WebSocketSink | None = None,
    ) -> dict[str, Any]:
        """Async clarifying questions: show interactive option cards in the browser
        and await the user's selections."""
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        target_sink = sink or self.sink
        target_sink.pending_questions[req_id] = fut
        target_sink._emit({
            "type": "user_question",
            "id": req_id,
            "questions": questions,
        })
        result: dict[str, Any] | None = None
        try:
            result = await fut
            return result
        finally:
            target_sink.pending_questions.pop(req_id, None)
            resolved_ev: dict[str, Any] = {
                "type": "user_question_resolved",
                "id": req_id,
            }
            if isinstance(result, dict):
                resolved_ev["skipped"] = bool(result.get("skipped", False))
                if isinstance(result.get("answers"), dict):
                    resolved_ev["answers"] = result["answers"]
            target_sink._emit(resolved_ev)

    def _resolve_question(self, req_id: str, answer: dict[str, Any]) -> bool:
        """Resolve a pending `ask_user_question` across this connection, sibling
        connections, or any app-level managed session."""
        if not req_id:
            return False
        fut = self.pending_questions.get(req_id)
        if fut is None:
            fut = next((b.sink.pending_questions[req_id] for b in self._bg_sessions.values() if req_id in b.sink.pending_questions), None)
        if fut is not None and not fut.done():
            fut.set_result(answer)
            return True
        if self._all_connections is not None:
            for other in list(self._all_connections):
                if other is self:
                    continue
                ofut = other.pending_questions.get(req_id)
                if ofut is not None and not ofut.done():
                    ofut.set_result(answer)
                    return True
        if self.managed_mgr is not None:
            for ms in list(self.managed_mgr.sessions.values()):
                if ms.resolve(req_id, answer):
                    return True
        return False

    async def _approve_plan(
        self,
        payload: dict[str, Any],
        sink: WebSocketSink | None = None,
    ) -> dict[str, Any]:
        """Async plan approval: show an interactive plan review card in the browser
        and await approve / revise / reject within the same turn."""
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        target_sink = sink or self.sink
        target_sink.pending_plan_approvals[req_id] = fut
        target_sink._emit({
            "type": "plan_approval_request",
            "id": req_id,
            "title": str(payload.get("title") or "Implementation Plan"),
            "plan": str(payload.get("plan") or ""),
            "summary": str(payload.get("summary") or ""),
            "version": int(payload.get("version") or 1),
            "target_mode": str(payload.get("target_mode") or "auto"),
        })
        result: dict[str, Any] | None = None
        try:
            result = await fut
            return result
        finally:
            target_sink.pending_plan_approvals.pop(req_id, None)
            resolved_ev: dict[str, Any] = {
                "type": "plan_approval_resolved",
                "id": req_id,
            }
            if isinstance(result, dict):
                if result.get("decision"):
                    resolved_ev["decision"] = str(result["decision"])
                if result.get("target_mode"):
                    resolved_ev["target_mode"] = str(result["target_mode"])
                if result.get("feedback"):
                    resolved_ev["feedback"] = str(result["feedback"])
            target_sink._emit(resolved_ev)

    def _resolve_plan_approval(self, req_id: str, response: dict[str, Any]) -> bool:
        """Resolve a pending `exit_plan_mode` approval across this connection,
        sibling connections, or managed sessions."""
        if not req_id:
            return False
        fut = self.pending_plan_approvals.get(req_id)
        if fut is None:
            fut = next(
                (b.sink.pending_plan_approvals[req_id] for b in self._bg_sessions.values()
                 if req_id in b.sink.pending_plan_approvals),
                None,
            )
        if fut is not None and not fut.done():
            fut.set_result(response)
            return True
        if self._all_connections is not None:
            for other in list(self._all_connections):
                if other is self:
                    continue
                ofut = other.pending_plan_approvals.get(req_id)
                if ofut is not None and not ofut.done():
                    ofut.set_result(response)
                    return True
        if self.managed_mgr is not None:
            for ms in list(self.managed_mgr.sessions.values()):
                if ms.resolve(req_id, response):
                    return True
        return False

    def _on_agent_mode_change(self, new_mode: str, source: str) -> None:
        """Keep Connection & workspace preferences synced when tools switch mode."""
        m = (new_mode or "").strip().lower()
        if m not in ("normal", "ask", "auto", "plan"):
            return
        self.mode = m
        if self.managed is not None:
            self.managed.mode = m
            self.managed.manager.changed()
        if source != "enter_plan_mode":
            _save_workspace_state(self.workspace, {"mode": m})
            _save_workspace_state("__defaults__", {"mode": m})

    # ---- outbound pump ----

    async def sender(self) -> None:
        try:
            while (payload := await self.outbound.get()) is not None:
                await asyncio.wait_for(self.ws.send_text(payload), timeout=15)
                del payload  # release a large snapshot before waiting for the next frame
        except asyncio.TimeoutError:
            self.outbound.close()
        except (WebSocketDisconnect, OSError, RuntimeError):
            self.outbound.close()
            return
        # The viewer is too far behind. Reconnect and replay instead of
        # silently dropping frames or blocking other viewers of this turn.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.ws.close(code=1013, reason="slow consumer"), timeout=2)

    def send(self, frame: dict[str, Any]) -> None:
        self.outbound.put_nowait(frame)

    def _send_panels(self) -> None:
        self.send({"type": "panels", "panels": self.agent.panels_state()})

    @staticmethod
    def _plugins_frame(agent: AgentLoop, plugins: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """`plugins` frame; also carries the merged UI overrides (branding/theme/css)
        since those are derived purely from which plugins are active."""
        return {
            "type": "plugins",
            "plugins": plugins if plugins is not None else agent.plugins_state(),
            "ui_overrides": agent.ui_overrides_state(),
        }

    # ---- inbound handlers ----

    async def handle(self, frame: dict[str, Any]) -> None:
        with _ws.use(Path(self.workspace)):
            await self._handle_frame(frame)

    async def _handle_frame(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        message_id = str(frame.get("client_message_id") or "")

        # Kernel-enforced remote WebSocket frame guard (unbypassable by gateway plugins).
        if self.origin != "local":
            _remote_denied_reason = ""
            if kind in ("set_workspace", "set_plugin_enabled", "set_tool_enabled", "set_skill_enabled", "set_profile"):
                _remote_denied_reason = f"Remote clients cannot invoke '{kind}' (local desktop only)"
            elif kind == "set_mode" and str(frame.get("mode") or "").strip().lower() == "auto":
                _remote_denied_reason = "Switching to AUTO mode is restricted to local desktop only"
            elif kind == "slash":
                _raw_line = str(frame.get("line") or "").strip()
                _parts = _raw_line.split(None, 1)
                _cmd = _parts[0].lower() if _parts else ""
                _arg = _parts[1].strip().lower() if len(_parts) > 1 else ""
                if _cmd in ("/install", "/evolve"):
                    _remote_denied_reason = f"Slash command '{_cmd}' is restricted to local desktop only"
                elif _cmd == "/sandbox" and _arg:
                    _remote_denied_reason = "Modifying sandbox settings via '/sandbox' is restricted to local desktop only"
                elif _cmd == "/mode" and _arg == "auto":
                    _remote_denied_reason = "Switching to AUTO mode via '/mode auto' is restricted to local desktop only"
                elif _cmd == "/plugins" and _arg:
                    _remote_denied_reason = "Modifying plugins via '/plugins' is restricted to local desktop only"
            if _remote_denied_reason:
                if message_id:
                    sid = str(frame.get("session_id") or (self.store.id if self.store else ""))
                    self.send({"type": "message_rejected", "id": message_id, "session_id": sid, "reason": "remote_forbidden"})
                self.send({"type": "error", "message": _remote_denied_reason})
                return
        if kind == "message_status":
            sid = str(frame.get("session_id") or "")
            accepted = (sid, message_id) in self.receipts
            self.send({"type": "message_ack" if accepted else "message_rejected",
                       "session_id": sid, "id": message_id, "reason": "unconfirmed"})
            return
        if kind in ("prompt", "slash", "cancel", "btw_ask") and (message_id or "session_id" in frame):
            sid = str(frame.get("session_id") or "")
            key = (sid, message_id)
            rejection = ""
            if (not self.store or sid != self.store.id
                    or frame.get("workspace", self.workspace) != self.workspace):
                rejection = "session_changed"
            elif message_id and key in self.receipts:
                self.send({"type": "message_ack", "id": message_id, "session_id": sid, "duplicate": True})
                return
            elif kind == "slash":
                line = str(frame.get("line") or "").strip()
                cmd = line.split(None, 1)[0].lower() if line else ""
                # Only `/btw` (side panel) and pure read-only info commands may run while busy;
                # slash commands that launch a prompt turn must reject with `busy` instead of
                # acking and dropping silently.
                if (
                    self.busy
                    and not self.managed
                    and cmd not in ("/btw", "/help", "/status", "/cost", "/usage", "/context", "/model", "/mode", "/effort")
                ):
                    rejection = "busy"
            elif kind == "prompt":
                if self.busy and not self.managed:
                    rejection = "busy"
                elif self.managed and self.managed.queue_full:
                    rejection = "queue_full"
                elif not isinstance(frame.get("attachments", []), list) or not all(
                    isinstance(a, dict) and isinstance(a.get("path"), str)
                    for a in frame.get("attachments", [])
                ):
                    rejection = "invalid_attachments"
                elif not str(frame.get("text") or "").strip() and not any(
                    isinstance(a, dict) and a.get("path") for a in frame.get("attachments") or []
                ):
                    rejection = "empty"
            if not rejection and kind in ("prompt", "btw_ask") and frame.get("attachments"):
                try:
                    if not storage.claim(Path(self.workspace), frame["attachments"]):
                        rejection = "attachment_unavailable"
                except (OSError, ValueError):
                    rejection = "attachment_unavailable"
            if rejection:
                self.send({"type": "message_rejected", "id": message_id, "session_id": sid,
                           "reason": rejection})
                return
            if message_id:
                self.receipts[key] = None
                if len(self.receipts) > 2048:
                    self.receipts.popitem(last=False)
                self.send({"type": "message_ack", "id": message_id, "session_id": sid})

        elif kind in ("prompt", "btw_ask") and frame.get("attachments"):
            atts = frame.get("attachments")
            if not isinstance(atts, list) or not all(
                isinstance(a, dict) and isinstance(a.get("path"), str) for a in atts
            ):
                self.send({"type": "error", "message": "Invalid attachments"})
                return
            try:
                ok = storage.claim(Path(self.workspace), atts)
            except (OSError, ValueError):
                ok = False
            if not ok:
                self.send({"type": "error", "message": "Attachment unavailable"})
                return
        if kind == "prompt":
            await self._on_prompt(str(frame.get("text", "")), frame.get("attachments") or [],
                                  text_only=frame.get("text_only") is True)
        elif kind in ("approve", "reject"):
            decision: Any = kind == "approve"
            if kind == "approve":
                allow_domains = (
                    [str(d).strip().lower() for d in frame["allow_domains"] if str(d).strip()]
                    if isinstance(frame.get("allow_domains"), list) else []
                )
                remember = bool(frame.get("remember"))
                persist_domain = bool(frame.get("persist_domain")) and (self.origin == "local")
                if allow_domains or remember or persist_domain:
                    decision = {"allow": True}
                    if allow_domains:
                        decision["allow_domains"] = allow_domains
                    if persist_domain:
                        decision["persist_domain"] = True
                    if remember:
                        decision["remember"] = True
            req_key = str(frame.get("id") or "")
            self._resolve_permission(
                req_key,
                decision,
                expected_sha256=str(frame.get("preview_sha256") or ""),
            )
        elif kind == "ping":
            self.send({"type": "pong", "ts": frame.get("ts")})
        elif kind == "answer_question":
            req_id = str(frame.get("id") or "")
            raw_ans = frame.get("answers")
            answer = {"skipped": bool(frame.get("skipped", False)),
                      "answers": raw_ans if isinstance(raw_ans, dict) else {}}
            resolved = self._resolve_question(req_id, answer)
            if not resolved:
                # Never silently leave the client stuck in `running` if the turn was
                # already cancelled or the WebSocket reconnected while the user was choosing.
                self.send({"type": "question_expired", "id": req_id})
        elif kind == "plan_approval_response":
            req_id = str(frame.get("id") or "")
            resp = {
                "decision": str(frame.get("decision") or "reject").strip().lower(),
                "target_mode": str(frame.get("target_mode") or "").strip().lower(),
                "feedback": str(frame.get("feedback") or ""),
            }
            resolved = self._resolve_plan_approval(req_id, resp)
            if not resolved:
                self.send({"type": "plan_approval_expired", "id": req_id})
        elif kind == "set_mode":
            self._set_mode(str(frame.get("mode", "")))
        elif kind == "set_effort":
            self._set_effort(str(frame.get("effort", "")))
        elif kind == "set_model":
            self._set_model(str(frame.get("model", "")))
        elif kind == "refresh_models":
            await self.refresh_models(force=True, notify=True)
        elif kind == "set_profile":
            self._set_profile(str(frame.get("name", "")))
        elif kind == "new_conversation":
            self._new_conversation()
        elif kind == "set_workspace":
            self._set_workspace(str(frame.get("path", "")))
        elif kind == "resume":
            sid = str(frame.get("id", ""))
            raw_seq = frame.get("last_seq")
            last_seq = int(raw_seq) if isinstance(raw_seq, int) or (isinstance(raw_seq, str) and raw_seq.isdigit()) else None
            await self._resume(sid, last_seq=last_seq)
            self.send({"type": "resume_finished", "session_id": self.store.id if self.store else "", "target": sid})
        elif kind == "dismiss_interrupted":
            from ..persistence.session import clear_session_in_progress
            sid = str(frame.get("session_id") or (self.store.id if self.store is not None else "")).strip()
            if sid:
                await asyncio.to_thread(clear_session_in_progress, sid)
        elif kind == "set_tool_enabled":
            self.agent.set_tool_enabled(str(frame.get("name", "")), bool(frame.get("enabled")))
            tools_st = self.agent.tools_state()
            _save_workspace_state(
                self.workspace,
                {"disabled_tools": sorted(t["name"] for t in tools_st if not t.get("enabled", True))},
            )
            self.send({"type": "tools", "tools": tools_st})
        elif kind == "set_skill_enabled":
            self.agent.set_skill_enabled(str(frame.get("name", "")), bool(frame.get("enabled")))
            skills_st = self.agent.skills_state()
            _save_workspace_state(
                self.workspace,
                {"disabled_skills": sorted(s["name"] for s in skills_st if not s.get("enabled", True))},
            )
            self.send({"type": "skills", "skills": skills_st})
        elif kind == "set_plugin_enabled":
            self._set_plugin_enabled(str(frame.get("name", "")), bool(frame.get("enabled")))
        elif kind == "set_ui_state":
            ui_patch: dict[str, Any] = {}
            if isinstance(frame.get("nav_open"), dict):
                ui_patch["nav_open"] = {str(k): bool(v) for k, v in frame["nav_open"].items()}
            if isinstance(frame.get("ws_groups_open"), dict):
                ui_patch["ws_groups_open"] = {str(k): bool(v) for k, v in frame["ws_groups_open"].items()}
            if ui_patch:
                saved = _save_workspace_state(self.workspace, {"ui": ui_patch})
                self._ws_ui_state = dict(saved.get("ui") or {})
        elif kind == "rename_session":
            self._rename_session(str(frame.get("id", "")), str(frame.get("title", "")))
        elif kind == "delete_session":
            self._delete_session(str(frame.get("id", "")))
        elif kind == "slash":
            await self._on_slash(str(frame.get("line", "")))
        elif kind == "cancel":
            self._cancel_turn()
        elif kind == "btw_ask":
            await self._on_btw(
                str(frame.get("text", "")),
                include_context=bool(frame.get("include_context", True)),
                attachments=frame.get("attachments") or [],
            )
        elif kind == "btw_clear":
            self._btw_history.clear()
            self.send({"type": "btw_cleared"})
        elif kind == "get_cockpit":
            await self._send_cockpit(force_balance=False)
        elif kind == "render_panel":
            pid = str(frame.get("id", "")).strip()
            raw_params = frame.get("params")
            params = dict(raw_params) if isinstance(raw_params, dict) else None
            if pid:
                payload = self.agent.render_panel(pid, params=params)
                if payload is not None:
                    self.send({"type": "panel_data", **payload})
        elif kind == "refresh_balance":
            await self._send_cockpit(force_balance=True)
        elif kind == "set_context_limit":
            val = frame.get("limit")
            try:
                n = int(val)
                if n > 0:
                    n = max(4096, n)
                    self._context_window_override = n
                    self.agent.config.context_window = n
                else:
                    # 0 = Auto (restore from model catalog or settings default)
                    self._context_window_override = 0
                    info = self._catalog_snapshot().get(self.agent.config.model)
                    self.agent.config.context_window = (
                        info.context_length if (info and info.context_length)
                        else int(self.settings.get("context_window") or 200_000)
                    )
                _save_workspace_state(self.workspace, {"context_window_override": self._context_window_override})
                _save_workspace_state("__defaults__", {"context_window_override": self._context_window_override})
            except (TypeError, ValueError):
                pass
            await self._send_cockpit(force_balance=False)
        elif kind == "compact":
            await self._on_compact(str(frame.get("focus", "")))
        elif kind == "set_todos":
            self._set_todos(frame.get("todos"), clear_history=bool(frame.get("clear_history")))
        elif kind == "set_plan_status":
            self._set_plan_status(str(frame.get("status", "")))
        elif kind == "save_plan":
            self._save_plan(
                str(frame.get("content", "")),
                status=str(frame.get("status", "draft") or "draft"),
                title=frame.get("title"),
            )
        elif kind == "clear_plan":
            self._clear_plan()
        elif kind == "export_plan_workspace":
            self._export_plan_workspace(frame.get("filename"))
        elif kind == "pin_artifact":
            self._pin_artifact(frame.get("path"), title=frame.get("title"))
        elif kind == "remove_artifact":
            self._remove_artifact(str(frame.get("id") or ""))
        elif kind == "clear_artifacts":
            self._clear_artifacts()

    def _todos_frame(self, agent: Any = None, *, just_completed: int = 0) -> dict[str, Any]:
        a = agent or self.agent
        return {
            "type": "todos",
            "todos": a.todos_state(),
            "completed_todos": a.completed_todos_state() if hasattr(a, "completed_todos_state") else [],
            "just_completed": int(just_completed or 0),
        }

    def _set_todos(self, raw_todos: Any, *, clear_history: bool = False) -> None:
        """Apply user-initiated checklist edits (toggle / complete all / clear)."""
        from ..tools.todo_write import VALID_STATUS, Todo

        items: list[Todo] = []
        seen_in_progress = False
        if isinstance(raw_todos, list):
            for entry in raw_todos:
                if not isinstance(entry, dict):
                    continue
                content = str(entry.get("content") or "").strip()
                if not content:
                    continue
                status = str(entry.get("status") or "pending").strip()
                if status not in VALID_STATUS:
                    status = "pending"
                if status == "in_progress":
                    if seen_in_progress:
                        status = "pending"
                    else:
                        seen_in_progress = True
                active_form = str(entry.get("activeForm") or entry.get("active_form") or "").strip()
                items.append(Todo(content=content, status=status, active_form=active_form))
        self.agent.todo_store.replace(items)
        if clear_history:
            self.agent.todo_store.clear_history()
        just_done = self.agent.todo_store.archive_completed()
        if self.store is not None and (self.agent.context.messages or clear_history or just_done):
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send(self._todos_frame(just_completed=just_done))

    def _set_plan_status(self, status: str) -> None:
        updated = apply_plan_status(getattr(self.agent, "plan_state", None), status)
        if updated is None:
            return
        self.agent.plan_state = updated
        if self.store is not None and (self.agent.context.messages or updated):
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send({"type": "plan", "plan": self.agent.plan_state})

    def _save_plan(self, content: str, *, status: str = "draft", title: Any = None) -> None:
        if not content.strip():
            return
        sid = self.store.id if self.store is not None else "session"
        try:
            self.agent.plan_state = update_plan_state(
                getattr(self.agent, "plan_state", None),
                session_id=sid,
                content=content,
                status=status,
                title=str(title) if isinstance(title, str) and title.strip() else None,
            )
        except Exception as exc:
            self.send({"type": "error", "message": f"save plan failed: {exc}"})
            return
        if self.store is not None and self.agent.context.messages:
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send({"type": "plan", "plan": self.agent.plan_state})

    def _clear_plan(self) -> None:
        self.agent.plan_state = None
        if self.store is not None:
            with contextlib.suppress(Exception):
                delete_plan_file(self.store.id)
            if self.agent.context.messages:
                with contextlib.suppress(Exception):
                    self.store.record(self.agent)
        self.send({"type": "plan", "plan": None})

    def _export_plan_workspace(self, filename: Any = None) -> None:
        plan = getattr(self.agent, "plan_state", None)
        if not isinstance(plan, dict) or not (plan.get("content") or "").strip():
            self.send({"type": "notice", "message": "No active plan to export.", "level": "warn"})
            return
        try:
            dest = export_plan_to_workspace(
                plan["content"],
                self.workspace,
                filename=str(filename) if isinstance(filename, str) and filename.strip() else None,
            )
        except Exception as exc:
            self.send({"type": "error", "message": f"export plan failed: {exc}"})
            return
        self.send({"type": "notice", "message": f"Plan exported to {dest}", "level": "info"})

    def _pin_artifact(self, raw_path: Any, *, title: Any = None) -> None:
        from ..persistence.artifacts import upsert_artifact
        path_str = str(raw_path or "").strip()
        if not path_str:
            return
        updated, entry = upsert_artifact(
            getattr(self.agent, "artifacts", None),
            path=path_str,
            workspace=Path(self.workspace),
            title=str(title) if isinstance(title, str) and title.strip() else None,
            source="manual",
        )
        if entry is None:
            return
        self.agent.artifacts = updated
        if self.store is not None and self.agent.context.messages:
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send({"type": "artifacts", "artifacts": self.agent.artifacts, "latest_id": entry["id"], "auto_wake": False})

    def _remove_artifact(self, artifact_id: str) -> None:
        aid = artifact_id.strip()
        if not aid:
            return
        cur = list(getattr(self.agent, "artifacts", None) or [])
        nxt = [a for a in cur if str(a.get("id") or "") != aid]
        if len(nxt) == len(cur):
            return
        self.agent.artifacts = nxt
        if self.store is not None and self.agent.context.messages:
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send({"type": "artifacts", "artifacts": self.agent.artifacts, "auto_wake": False})

    def _clear_artifacts(self) -> None:
        self.agent.artifacts = []
        if self.store is not None and self.agent.context.messages:
            with contextlib.suppress(Exception):
                self.store.record(self.agent)
        self.send({"type": "artifacts", "artifacts": [], "auto_wake": False})

    def _rename_session(self, sid: str, title: str) -> None:
        clean = title.strip()
        if sid and clean:
            if self.store is not None and self.store.id == sid:
                self.store.title = clean
                self._title_finalized = True
            with contextlib.suppress(Exception):
                rename_session(sid, clean, project_dir=Path(self.workspace) / ".codelet")
            self.send({"type": "sessions_changed", "active_session_id": self.store.id if self.store is not None else None})

    def _delete_session(self, sid: str) -> None:
        ms = self.managed_mgr.get(sid) if (sid and self.managed_mgr is not None) else None
        if ms is not None:
            self.send({"type": "notice", "level": "warn",
                       "message": f"「{ms.title}」is managed by the {ms.owner} plugin; disable the plugin "
                                  "first to delete this conversation."})
            return
        if sid:
            with contextlib.suppress(Exception):
                delete_session(sid, project_dir=Path(self.workspace) / ".codelet")
            if _load_last_session_id()[0] == sid:
                _save_last_session_id(None)
            self.send({"type": "sessions_changed"})

    async def _generate_session_title(self, session_id: str, user_text: str, workspace: str) -> None:
        """Background non-blocking LLM title generation for a newly started conversation."""
        import inspect

        client = getattr(self.agent, "client", None)
        cfg = getattr(self.agent, "config", None)
        tele = getattr(self.agent, "telemetry", None)
        if client is None or cfg is None or not user_text.strip():
            return
        # Skip stateful/abstract unit-test stubs unless they opt in, while always
        # running for real LLM providers (`openai`, `anthropic`, etc.).
        if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_title_gen", False):
            return

        system = (
            "Generate a concise conversation title summarizing the user's request "
            "(max 16 Chinese characters or 6 English words, in the same language as the user). "
            "Output ONLY the plain title text — no quotes, no markdown, no prefixes, no trailing period."
        )
        title_model = str(getattr(cfg, "aux_model", "") or "").strip() or cfg.model
        kwargs: dict[str, Any] = {
            "messages": [{"role": "user", "content": user_text.strip()[:800]}],
            "system": system,
            "tools": [],
            "model": title_model,
            "max_tokens": 64,
        }
        try:
            sig = inspect.signature(client.chat)
            if "reasoning_effort" in sig.parameters:
                kwargs["reasoning_effort"] = "off"
        except (TypeError, ValueError):
            pass

        try:
            resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=20.0)
        except Exception:
            return
        if tele is not None and getattr(resp, "usage", None):
            with contextlib.suppress(Exception):
                tele.record_aux(title_model, resp.usage, "title")

        raw = " ".join(getattr(resp, "text_blocks", None) or []).strip()
        title = _clean_generated_title(raw)
        if not title:
            return

        still_active = self.store is not None and self.store.id == session_id
        # Respect manual renames that occurred while title generation was in flight.
        if still_active and self._title_finalized:
            return
        if still_active and self.store is not None:
            self.store.title = title
            self._title_finalized = True
        with contextlib.suppress(Exception):
            rename_session(session_id, title, project_dir=Path(workspace) / ".codelet")
        self.send({
            "type": "sessions_changed",
            "active_session_id": self.store.id if still_active and self.store is not None else None,
        })

    def _session_viewers(self, run_agent: AgentLoop, session_id: str) -> list["Connection"]:
        """All active connections currently viewing `run_agent` / `session_id`."""
        candidates: list[Connection] = []
        if self._all_connections is not None:
            candidates.extend(list(self._all_connections))
        if self not in candidates:
            candidates.append(self)
        return [
            v for v in candidates
            if v.agent is run_agent and (v.store is None or v.store.id == session_id)
        ]

    async def _generate_proactive_suggestions(
        self,
        *,
        run_agent: AgentLoop,
        session_id: str,
        user_text: str,
        assistant_text: str,
        edited_files: list[str],
        ran_tests: bool,
    ) -> None:
        from ..autonomy import generate_next_steps
        items = await generate_next_steps(
            client=run_agent.client,
            config=run_agent.config,
            telemetry=run_agent.telemetry,
            user_text=user_text,
            assistant_text=assistant_text,
            edited_files=edited_files,
            ran_tests=ran_tests,
        )
        if items:
            frame = {"type": "suggestions", "session_id": session_id, "items": items}
            for v in self._session_viewers(run_agent, session_id):
                v.send(frame)

    async def _generate_input_prediction(
        self,
        *,
        run_agent: AgentLoop,
        session_id: str,
        user_text: str,
        assistant_text: str,
        edited_files: list[str],
        ran_tests: bool,
        git_dirty_count: int,
        seq: int,
    ) -> None:
        from ..input_prediction import predict_next_input
        pred_cfg = self.settings.get("input_prediction")
        ctx_tok = 0
        with contextlib.suppress(Exception):
            ctx_tok = int(run_agent.context.estimate_tokens())
        tools_schema: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            tools_schema = list(run_agent.active_tool_schemas())
        text_pred, used_mode = await predict_next_input(
            client=run_agent.client,
            config=run_agent.config,
            telemetry=run_agent.telemetry,
            assistant_text=assistant_text,
            user_text=user_text,
            messages=list(run_agent.context.messages),
            system_prompt=str(getattr(run_agent.context, "system_prompt", "") or ""),
            tools_schema=tools_schema,
            context_tokens=ctx_tok,
            edited_files=edited_files,
            ran_tests=ran_tests,
            git_dirty_count=git_dirty_count,
            pred_cfg=pred_cfg,
        )
        if text_pred and seq == self._input_pred_seq:
            frame = {
                "type": "input_prediction",
                "session_id": session_id,
                "text": text_pred,
                "mode": used_mode,
                "seq": seq,
            }
            for v in self._session_viewers(run_agent, session_id):
                v.send(frame)

    async def _run_auto_reflect(
        self,
        *,
        run_agent: AgentLoop,
        session_id: str,
        user_text: str,
        assistant_text: str,
        edited_files: list[str],
        tool_calls_count: int,
    ) -> None:
        from ..autonomy import propose_experience_card
        audit_obj = getattr(run_agent, "autonomy_audit", None)
        proposal = await propose_experience_card(
            client=run_agent.client,
            config=run_agent.config,
            telemetry=run_agent.telemetry,
            user_text=user_text,
            assistant_text=assistant_text,
            edited_files=edited_files,
            tool_calls_count=tool_calls_count,
            audit_summary=audit_obj.summary() if audit_obj is not None else None,
            workspace=run_agent.workspace,
        )
        if proposal:
            targets = self._session_viewers(run_agent, session_id)
            if not targets:
                return
            pid = f"ref-{uuid.uuid4().hex[:10]}"
            proposal = {
                **proposal,
                "id": pid,
                "session_id": session_id,
                "created_at": time.time(),
            }
            frame = {"type": "reflect_proposal", "session_id": session_id, "proposal": proposal}
            for v in targets:
                store_list = getattr(v, "_pending_reflections", None)
                if isinstance(store_list, list):
                    store_list[:] = [x for x in store_list if x.get("key") != proposal.get("key")][-11:]
                    store_list.append(dict(proposal))
                v.send(frame)

    @property
    def pending(self):
        return self.sink.pending

    @property
    def pending_meta(self):
        return self.sink.pending_meta

    @property
    def pending_questions(self):
        return self.sink.pending_questions

    @property
    def pending_plan_approvals(self):
        return self.sink.pending_plan_approvals

    def _viewer(self, sink: WebSocketSink) -> Connection | None:
        if getattr(self, "sink", None) is sink:
            return self
        return next(
            (peer for peer in (getattr(self, "_all_connections", None) or ()) if getattr(peer, "sink", None) is sink),
            None,
        )

    async def _on_prompt(self, text: str, attachments: list[dict[str, Any]] | None = None,
                         *, text_only: bool = False) -> None:
        attachments = attachments or []
        # Image attachments -> vision content blocks; other files -> a path note the
        # agent can read with its tools.
        images: list[dict[str, Any]] = []
        file_notes: list[str] = []
        for a in attachments:
            path = a.get("path")
            if not path:
                continue
            if self.managed and a.get("is_image"):
                continue  # the managed runner reads the image once, when dequeued
            block = _image_block(path) if a.get("is_image") else None
            if block is not None:
                images.append(block)
            else:
                file_notes.append(path)
        prompt = text
        if file_notes:
            prompt = (text + "\n\n" if text else "") + \
                "[Attached files — read them if relevant:\n" + \
                "\n".join("- " + p for p in file_notes) + "\n]"

        if not prompt.strip() and not images and not (self.managed and attachments):
            return
        if self.managed is not None:
            try:
                self.managed.submit(
                    prompt,
                    source="continue_text" if text_only else "user",
                    attachments=[a for a in attachments if a.get("is_image") and a.get("path")],
                    origin=self.origin,
                )
            except asyncio.QueueFull:
                self.send({"type": "error", "message": "Session queue full"})
            return
        if self.busy or any(v.busy for v in self._viewers_of(self.sink)):
            self.send({"type": "notice", "message": "still working on the previous turn",
                       "level": "warn"})
            return
        cur_task = asyncio.current_task()
        for v in self._viewers_of(self.sink):
            v.busy = True
            v._active_turn_task = cur_task

        # Bind run-scoped references so detaching this session to background while
        # the user views another conversation never cross-contaminates state.
        run_agent = self.agent
        run_store = self.store
        run_sink = self.sink
        run_sid = run_store.id if run_store is not None else ""
        self._turn_base_msg_count = len(run_agent.context.messages)
        self._turn_user_text = text or prompt
        run_sink.start_turn()

        # Snapshot tool, skill & panel sets (O(1) plugin-name check avoids 2x full discover_plugins per turn).
        self._input_pred_seq += 1
        tools_before = set(run_agent.registry.names())
        skills_before = {(s["name"], s["source"], s.get("category", "")) for s in run_agent.skills_state()}
        panels_before = run_agent.panels_state()
        plugins_before = list(run_agent._applied_plugins.names)
        bg_error: str | None = None
        bg_cancelled = False
        try:
            # Immediately persist & announce a brand-new conversation so it appears in the
            # left sidebar right away, then asynchronously generate a concise LLM title.
            is_first_turn = len(run_agent.context.messages) == 0 and not self._title_finalized
            if run_store is not None and is_first_turn:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(run_store.record, run_agent, initial_prompt=text or prompt)
                if (viewer := self._viewer(run_sink)) is not None:
                    _save_last_session_id(run_store.id)
                    viewer.send({
                        "type": "sessions_changed",
                        "active_session_id": run_store.id,
                        "running_sessions": viewer._running_session_ids(),
                    })
                if (text or "").strip():
                    task_title = asyncio.create_task(
                        self._generate_session_title(run_store.id, text.strip(), str(run_agent.workspace))
                    )
                    self._aux_tasks.add(task_title)
                    task_title.add_done_callback(self._aux_tasks.discard)

            options: dict[str, Any] = {"turn_origin": self.origin}
            if text_only:
                options["turn_source"] = "continue_text"

            # Mid-turn incremental checkpointing: persist every 3 tool steps or >=15s
            # with an `in_progress` marker so an abrupt crash/kill never wipes a long
            # multi-step turn's memory; clean completion/cancel/error clears it.
            _ckpt_last_ts = time.monotonic()
            _ckpt_last_step = 0
            _turn_started_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

            async def _mid_turn_checkpoint(step_num: int) -> None:
                nonlocal _ckpt_last_ts, _ckpt_last_step
                if run_store is None:
                    return
                now_mono = time.monotonic()
                if (step_num - _ckpt_last_step) < 3 and (now_mono - _ckpt_last_ts) < 15.0:
                    return
                _ckpt_last_step = step_num
                _ckpt_last_ts = now_mono
                ip_meta = {
                    "started_at": _turn_started_iso,
                    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "step": int(step_num),
                    "prompt": str(text or prompt or "")[:240],
                    "edited_files": list(getattr(run_agent, "last_edited_files", None) or [])[:20],
                }
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(run_store.record, run_agent, in_progress=ip_meta)

            run_agent._on_step_checkpoint = _mid_turn_checkpoint
            try:
                final_text = await run_agent.run_async(prompt, images=images or None, **options)
            finally:
                run_agent._on_step_checkpoint = None
            plan_updated = False
            if should_capture_turn_as_plan(run_agent) and isinstance(final_text, str) and final_text.strip():
                with contextlib.suppress(Exception):
                    run_agent.plan_state = update_plan_state(
                        getattr(run_agent, "plan_state", None),
                        session_id=run_sid or "session",
                        content=final_text,
                        status="draft",
                    )
                    plan_updated = True
            just_completed_todos = run_agent.todo_store.archive_completed()
            # Auto-capture deliverable files (.md reports, .html pages, .svg, images, .csv)
            # created or edited during this turn into the session's Artifacts list.
            artifacts_updated = False
            latest_artifact_id: str | None = None
            from ..persistence.artifacts import is_auto_capturable_artifact, upsert_artifact
            for edited_path in list(getattr(run_agent, "last_edited_files", None) or []):
                if not is_auto_capturable_artifact(edited_path, workspace=run_agent.workspace):
                    continue
                next_arts, entry = upsert_artifact(
                    getattr(run_agent, "artifacts", None),
                    path=edited_path,
                    workspace=run_agent.workspace,
                    source="auto",
                )
                if entry is not None:
                    run_agent.artifacts = next_arts
                    artifacts_updated = True
                    latest_artifact_id = entry["id"]
            if run_store is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(run_store.record, run_agent)
            if (viewers := self._viewers_of(run_sink)):
                for v in viewers:
                    if plan_updated:
                        v.send({"type": "plan", "plan": run_agent.plan_state})
                    if artifacts_updated:
                        v.send({
                            "type": "artifacts",
                            "artifacts": list(getattr(run_agent, "artifacts", None) or []),
                            "latest_id": latest_artifact_id,
                            "auto_wake": True,
                        })
                    if just_completed_todos > 0:
                        v.send(v._todos_frame(run_agent, just_completed=just_completed_todos))
                    v.send({"type": "telemetry", **run_agent.telemetry.snapshot()})
                    if run_store is not None:
                        v.send({
                            "type": "sessions_changed",
                            "active_session_id": run_store.id,
                            "running_sessions": [s for s in v._running_session_ids() if s != run_sid],
                        })
        except asyncio.CancelledError:
            bg_cancelled = True
            if run_store is not None and run_agent.context.messages:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(run_store.record, run_agent)
            for v in self._viewers_of(run_sink):
                if run_store is not None and run_agent.context.messages:
                    v.send({
                        "type": "sessions_changed",
                        "active_session_id": run_store.id,
                        "running_sessions": [s for s in v._running_session_ids() if s != run_sid],
                    })
                v.send({"type": "turn_cancelled"})
                v.send({"type": "notice", "message": "Stopped by user.", "level": "warn"})
        except Exception as exc:  # never kill the socket on a turn error
            bg_error = f"{type(exc).__name__}: {exc}"
            if run_store is not None and run_agent.context.messages:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(run_store.record, run_agent)
            for v in self._viewers_of(run_sink):
                v.send(error_frame(exc))
        finally:
            run_sink.end_turn()
            self._bg_sessions.pop(run_sid, None)
            self._emit_bus_event({
                "level": "alert" if bg_error else "turn_done",
                "kind": "turn_done",
                "session_id": run_sid,
                "workspace": str(run_agent.workspace),
                "workspace_name": Path(run_agent.workspace).name,
                "cancelled": bg_cancelled,
                "failed": bool(bg_error),
                "summary": str(bg_error or getattr(run_agent, "last_turn_final_text", "") or "已完成")[:300],
            })
            viewers = self._viewers_of(run_sink)
            viewer = viewers[0] if viewers else None
            if viewer is not None:
                done_frame = turn_done(run_agent, cancelled=bg_cancelled, failed=bool(bg_error))
                tools_changed = set(run_agent.registry.names()) != tools_before
                skills_after = run_agent.skills_state()
                skills_changed = {(s["name"], s["source"], s.get("category", "")) for s in skills_after} != skills_before
                plugins_changed = list(run_agent._applied_plugins.names) != plugins_before
                plugins_after = run_agent.plugins_state() if plugins_changed else None
                panels_after = run_agent.panels_state()
                panels_changed = panels_after != panels_before
                for v in viewers:
                    v.busy = False
                    v._active_turn_task = None
                    v._turn_base_msg_count = 0
                    v._turn_user_text = ""
                    if tools_changed:
                        v.send({"type": "tools", "tools": run_agent.tools_state()})
                    if skills_changed:
                        v.send({"type": "skills", "skills": skills_after})
                    if plugins_changed and plugins_after is not None:
                        v.send(v._plugins_frame(run_agent, plugins_after))
                        v.send({"type": "commands", "commands": v._commands_data()})
                    if panels_changed:
                        v.send({"type": "panels", "panels": panels_after})
                    v.send({"type": "cockpit", **v._cockpit_snapshot()})
                    v.send(done_frame)
                # Phase 2: optional inline health nudges & async next-step suggestion chips
                auto_cfg = getattr(run_agent.config, "autonomy", None)
                if not bg_cancelled and not bg_error:
                    edited = list(getattr(run_agent, "last_edited_files", None) or [])
                    ran_tests = bool(getattr(run_agent, "last_ran_tests", False))
                    dirty_cnt = 0
                    if edited:
                        with contextlib.suppress(Exception):
                            r_git = await asyncio.to_thread(
                                subprocess.run,
                                ["git", "status", "--porcelain"],
                                cwd=str(run_agent.workspace),
                                capture_output=True,
                                text=True, errors="replace",
                                timeout=2,
                            )
                            if r_git.returncode == 0:
                                dirty_cnt = len([ln for ln in (r_git.stdout or "").splitlines() if ln.strip()])
                    if auto_cfg is not None and auto_cfg.inline_nudges_enabled:
                        from ..autonomy import collect_inline_nudges
                        ctx_win = max(1, int(getattr(run_agent.config, "context_window", 200_000) or 200_000))
                        turns_list = getattr(run_agent.telemetry, "turns", None) or []
                        if turns_list:
                            ctx_tok = int(getattr(turns_list[-1], "input_tokens", 0) or 0)
                        else:
                            ctx_tok = int(run_agent.context.estimate_tokens())
                        nudges = collect_inline_nudges(
                            edited_files=edited,
                            ran_tests=ran_tests,
                            context_ratio=ctx_tok / ctx_win,
                            dirty_files_count=dirty_cnt,
                        )
                        if nudges:
                            nudge_frame = {"type": "inline_nudges", "session_id": run_sid, "items": nudges}
                            for v in viewers:
                                v.send(nudge_frame)
                    if auto_cfg is not None and auto_cfg.proactive_suggestions_enabled:
                        sug_task = asyncio.create_task(viewer._generate_proactive_suggestions(
                            run_agent=run_agent,
                            session_id=run_sid,
                            user_text=text,
                            assistant_text=str(getattr(run_agent, "last_turn_final_text", "") or ""),
                            edited_files=edited,
                            ran_tests=ran_tests,
                        ))
                        viewer._aux_tasks.add(sug_task)
                        sug_task.add_done_callback(viewer._aux_tasks.discard)
                    from ..input_prediction import normalize_input_prediction_config
                    pred_cfg = normalize_input_prediction_config(viewer.settings.get("input_prediction"))
                    if pred_cfg["enabled"]:
                        viewer._input_pred_seq += 1
                        pred_seq = viewer._input_pred_seq
                        pred_task = asyncio.create_task(viewer._generate_input_prediction(
                            run_agent=run_agent,
                            session_id=run_sid,
                            user_text=text,
                            assistant_text=str(getattr(run_agent, "last_turn_final_text", "") or ""),
                            edited_files=edited,
                            ran_tests=ran_tests,
                            git_dirty_count=dirty_cnt,
                            seq=pred_seq,
                        ))
                        viewer._aux_tasks.add(pred_task)
                        pred_task.add_done_callback(viewer._aux_tasks.discard)
                    if auto_cfg is not None and auto_cfg.auto_reflect_enabled:
                        ref_task = asyncio.create_task(viewer._run_auto_reflect(
                            run_agent=run_agent,
                            session_id=run_sid,
                            user_text=text,
                            assistant_text=str(getattr(run_agent, "last_turn_final_text", "") or ""),
                            edited_files=edited,
                            tool_calls_count=int(getattr(run_agent, "last_turn_tool_calls", 0) or 0),
                        ))
                        viewer._aux_tasks.add(ref_task)
                        ref_task.add_done_callback(viewer._aux_tasks.discard)
                # Plugin-requested turns that arrived while this one ran.
                asyncio.get_running_loop().call_soon(viewer._drain_plugin_prompts)
            else:
                with contextlib.suppress(Exception):
                    run_agent._applied_plugins.dispose_all(run_agent.registry)
                targets = list(self._all_connections) if self._all_connections else [self]
                label = (run_store.title if run_store and run_store.title else run_sid) or "background"
                for c in targets:
                    c.send({
                        "type": "sessions_changed",
                        "active_session_id": c.store.id if c.store is not None else None,
                        "running_sessions": c._running_session_ids(),
                    })
                    if bg_error:
                        c.send({"type": "notice", "message": f"后台对话「{label}」出错: {bg_error}", "level": "warn"})
                    elif not bg_cancelled:
                        c.send({"type": "notice", "message": f"后台对话「{label}」已完成", "level": "info"})

    def _recent_compaction_banner(self) -> dict[str, Any] | None:
        """Return latest compaction summary metadata if a compaction occurred AFTER
        the last regular message (so resuming a folded session still surfaces the
        compaction result clearly at the bottom of the transcript)."""
        ctx = self.agent.context
        msgs = getattr(ctx, "messages", None) or []
        mts = getattr(ctx, "message_timestamps", None) or []
        last_regular_ts = 0.0
        latest_summary_ts = 0.0
        latest_summary_text = ""
        for i, m in enumerate(msgs):
            c = m.get("content") if isinstance(m, dict) else ""
            ts = float(mts[i] or 0.0) if i < len(mts) else 0.0
            if isinstance(c, str) and c.lstrip().startswith("<conversation_summary>"):
                if ts >= latest_summary_ts:
                    latest_summary_ts = ts
                    latest_summary_text = _summary_display_text(c)
            elif ts > last_regular_ts:
                last_regular_ts = ts

        lc = getattr(ctx, "last_compaction", None)
        if isinstance(lc, dict) and float(lc.get("ts") or 0.0) >= last_regular_ts and float(lc.get("ts") or 0.0) > 0:
            out = dict(lc)
            if not out.get("summary") and latest_summary_text:
                out["summary"] = latest_summary_text
            return out

        # Fallback for sessions compacted before `last_compaction` was persisted.
        if latest_summary_ts > last_regular_ts and latest_summary_ts > 0:
            return {
                "ts": latest_summary_ts,
                "after_tokens": ctx.estimate_tokens(),
                "after_messages": len(msgs),
                "summary": latest_summary_text,
            }
        return None

    def _history_transcript(self, notes: list[dict[str, Any]] | None = None) -> HistoryView:
        return HistoryView(self.agent.context, notes=notes)

    def _view_managed(self, ms: "ManagedSession") -> None:
        """Show a managed (plugin-owned) session in this connection. Its turns keep
        running in the app-level runner; this connection only subscribes to them."""
        if self.managed is not None:
            self.managed.detach(self.outbound)
            self.managed = None
        elif not self._detach_foreground_if_busy() and self.agent is not None:
            # Stash idle foreground agent so returning to the same workspace is instant.
            self._dispose_saved_fg()
            self._saved_fg = (self.workspace, self.agent, self.sink)
        if os.path.normcase(str(ms.workspace)) != os.path.normcase(self.workspace) and ms.workspace.is_dir():
            with contextlib.suppress(OSError):
                self.workspace = str(ms.workspace.resolve())
        self.agent = ms.agent
        self.store = ms.store
        self.sink = WebSocketSink(self.outbound)      # placeholder; managed frames come via the fan-out
        self.managed = ms
        self.busy = False
        self._title_finalized = True
        self._sync_plugins_setting_for_workspace()
        _save_last_session_id(ms.id)
        from ..persistence.session import load_notes as _load_session_notes
        all_notes = _load_session_notes(ms.id, ms.store.base_dir, legacy_inline=ms.notes)
        if ms.busy and ms._turn_base_msg_count is not None:
            limit_idx = self._effective_turn_limit(ms.agent.context, ms._turn_base_msg_count, ms._turn_user_text)
            all_ui = HistoryView(ms.agent.context, limit=limit_idx, notes=all_notes)
            if ms._turn_user_text:
                ts_list = getattr(ms.agent.context, "message_timestamps", []) or []
                u_ts = ts_list[limit_idx] if limit_idx < len(ts_list) else 0.0
                all_ui.headers.append({"role": "user", "text": ms._turn_user_text, "tools": [], "steps": [], "ts": u_ts})
        else:
            all_ui = self._history_transcript(notes=all_notes)
        page = _paginate_messages(all_ui)
        multi_day = _transcript_is_multi_day(all_ui.headers)
        has_past_day = _transcript_has_past_day(all_ui.headers)
        self.send({
            "type": "resumed",
            "workspace": self.workspace,
            "id": ms.id,
            **page,
            "multi_day": multi_day,
            "has_past_day": has_past_day,
            "day_buckets": _group_transcript_buckets(all_ui.headers, "day"),
            "is_managed": True,
            "busy": ms.busy,
            "live_events": ms.live_events(),
            "latest_seq": ms.sink.latest_seq,
            "running_sessions": self._running_session_ids(),
            "managed": ms.info(),
            "plan": getattr(self.agent, "plan_state", None),
            "artifacts": list(getattr(self.agent, "artifacts", None) or []),
            "last_compaction": self._recent_compaction_banner(),
        })
        ms.attach(self.outbound)                      # re-sends any approval waiting for an answer
        self.send({"type": "workspace", **self._workspace_data()})
        self.send({"type": "profile", **self._profile_data()})
        self.send({"type": "tools", "tools": self.agent.tools_state()})
        self.send({"type": "skills", "skills": self.agent.skills_state()})
        self.send(self._plugins_frame(self.agent))
        self.send({"type": "commands", "commands": self._commands_data()})
        self.send(self._todos_frame())
        self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
        self.send({"type": "cockpit", **self._cockpit_snapshot()})
        self._send_panels()

    @staticmethod
    def _effective_turn_limit(ctx: Any, base_msg_count: int, pending_user_text: str) -> int:
        """Compute a safe HistoryView `limit` even if mid-turn L2 compaction shrank `ctx.messages`."""
        msgs = getattr(ctx, "messages", None) or []
        n = len(msgs)
        if base_msg_count < n:
            return base_msg_count
        # Compaction shrank `ctx.messages` so `base_msg_count >= n`: locate the
        # in-flight turn's trailing user prompt so it is not rendered twice.
        if pending_user_text:
            for idx in range(n - 1, -1, -1):
                m = msgs[idx]
                if not isinstance(m, dict) or m.get("role") != "user":
                    continue
                c = m.get("content")
                if isinstance(c, str) and c == pending_user_text:
                    return idx
                if isinstance(c, list) and any(
                    isinstance(b, dict) and b.get("type") == "text" and b.get("text") == pending_user_text
                    for b in c
                ):
                    return idx
        return n

    def _cancel_turn(self) -> None:
        """Stop an in-flight main turn and reject any pending approval/question prompt."""
        if self.managed is not None:
            self.managed.cancel()
            return
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_result(False)
        for fut in list(self.pending_questions.values()):
            if not fut.done():
                fut.set_result({"skipped": True, "answers": {}})
        for fut in list(self.pending_plan_approvals.values()):
            if not fut.done():
                fut.set_result({"decision": "reject", "feedback": ""})
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        for t in list(self._pending_turn_tasks):
            if not t.done():
                t.cancel()

    def _cockpit_snapshot(self, balance_view: dict[str, Any] | None = None) -> dict[str, Any]:
        rt = getattr(self.agent, "_cockpit", None)
        sid = self.store.id if self.store is not None else ""
        audit_obj = getattr(self.agent, "autonomy_audit", None)
        auto_cfg = getattr(self.agent.config, "autonomy", None)
        autonomy_audit = (
            audit_obj.summary()
            if (audit_obj is not None and (auto_cfg is None or auto_cfg.autonomy_audit_enabled))
            else None
        )
        if rt is None:
            return {
                "enabled": False,
                "session_id": sid,
                "viewing_history": False,
                "session": self.agent.telemetry.snapshot(),
                "autonomy_audit": autonomy_audit,
                "context_window_override": int(self._context_window_override),
            }
        snap = rt.snapshot(balance_view=balance_view)
        snap["session_id"] = sid
        snap["viewing_history"] = False
        snap["outbound"] = {
            "queued_bytes": self.outbound.queued_bytes,
            "peak_bytes": self.outbound.peak_bytes,
            "snapshot_bytes": self.outbound.snapshot_bytes,
            "limit_bytes": self.outbound.max_bytes,
        }
        snap["autonomy_audit"] = autonomy_audit
        snap["context_window_override"] = int(self._context_window_override)
        return snap

    async def _send_cockpit(self, *, force_balance: bool = False) -> None:
        rt = getattr(self.agent, "_cockpit", None)
        if rt is None:
            self.send({"type": "cockpit", **self._cockpit_snapshot()})
            return
        bal = None
        if force_balance:
            bal = await rt.balance.aget(self.agent.config.base_url, force=True)
        self.send({"type": "cockpit", **self._cockpit_snapshot(balance_view=bal)})

    async def _on_install_skill(self, args: str) -> None:
        from ..skills.installer import fetch_remote_skill, install_fetched_skill, parse_install_args

        parsed = parse_install_args(args)
        if not parsed["url"]:
            self.send({
                "type": "notice",
                "message": "Usage: /install <github-url> [--global] [--plugin <pack>] [--category <cat>] [--overwrite]",
                "level": "info",
            })
            self.send({"type": "turn_done"})
            return

        self.send({"type": "notice", "message": f"Installing skill from {parsed['url']}…", "level": "dim"})
        try:
            fetched = await asyncio.to_thread(fetch_remote_skill, parsed["url"])
            res = await asyncio.to_thread(
                install_fetched_skill,
                fetched,
                scope=parsed["scope"],
                plugin=parsed["plugin"],
                category=parsed["category"],
                name=parsed["name"],
                overwrite=parsed["overwrite"],
            )
            self.agent.reload_skills()
            self.send({"type": "skills", "skills": self.agent.skills_state()})
            self.send(self._plugins_frame(self.agent))
            self.send({"type": "tools", "tools": self.agent.tools_state()})
            msg = f"Installed skill `{res.name}` → {res.target_path}"
            if res.warnings:
                msg += "\n" + "\n".join(f"⚠ {w}" for w in res.warnings)
            self.send({"type": "notice", "message": msg, "level": "warn" if res.warnings else "info"})
        except Exception as exc:
            self.send({"type": "error", "message": f"Install failed: {exc}"})
        finally:
            self.send({"type": "turn_done"})

    async def _on_compact(self, focus: str = "") -> None:
        if self.busy or (self.managed is not None and self.managed.busy):
            self.send({"type": "notice", "message": "wait for the current turn before compacting",
                       "level": "warn"})
            return
        run_agent = self.agent
        run_store = self.store
        run_sink = getattr(self, "sink", None)
        run_managed = self.managed
        run_sid = run_store.id if run_store is not None else None
        task = asyncio.current_task()

        def _compact_viewer() -> Connection | None:
            if run_sink is not None:
                return self._viewer(run_sink)
            return self if self.agent is run_agent else None

        def _broadcast_targets() -> list[Connection]:
            conns = getattr(self, "_all_connections", None)
            return list(conns) if conns else [self]

        async def _execute_compact() -> None:
            before_tokens = run_agent.context.estimate_tokens()
            before_messages = len(run_agent.context.messages)
            self.busy = True
            self._active_turn_task = task
            if run_managed is not None:
                run_managed.busy = True
                run_managed._current = task
                run_managed.manager.changed()

            start_frame = {
                "type": "compact_start",
                "session_id": run_sid,
                "focus": focus,
                "before_tokens": before_tokens,
                "before_messages": before_messages,
            }
            if run_managed is not None:
                run_managed.sink.emit(start_frame, record=False)
            else:
                self.send(start_frame)

            cancelled = False
            try:
                res = await run_agent.compact_now(focus=focus)
                if res["compacted"]:
                    if run_managed is not None:
                        await asyncio.to_thread(run_managed._persist)
                    elif run_store is not None and run_agent.context.messages:
                        await asyncio.to_thread(run_store.record, run_agent)

                viewer = _compact_viewer()
                if viewer is None and run_sid:
                    self._bg_sessions.pop(run_sid, None)

                if res["compacted"]:
                    msg = (
                        f"Compacted context: {res['before_tokens']:,} → {res['after_tokens']:,} tok "
                        f"({res['before_messages']} → {res['after_messages']} msgs)"
                    )
                else:
                    msg = "Nothing to compact yet (conversation is short)."

                done_frame = {
                    "type": "compact_done",
                    "session_id": run_sid,
                    "compacted": bool(res["compacted"]),
                    "summarized": bool(res.get("summarized")),
                    "cleared": int(res.get("cleared") or 0),
                    "before_tokens": int(res["before_tokens"]),
                    "after_tokens": int(res["after_tokens"]),
                    "before_messages": int(res["before_messages"]),
                    "after_messages": int(res["after_messages"]),
                    "summary": str(res.get("summary") or ""),
                    "ts": float(res.get("ts") or time.time()),
                    "message": msg,
                    "level": "info" if res["compacted"] else "dim",
                }
                if run_managed is not None:
                    run_managed.sink.emit(done_frame, record=False)
                    run_managed.sink.emit({"type": "telemetry", **run_agent.telemetry.snapshot()}, record=False)
                    if viewer is not None:
                        viewer.send({"type": "cockpit", **viewer._cockpit_snapshot()})
                    if res["compacted"]:
                        for c in _broadcast_targets():
                            c.send({
                                "type": "sessions_changed",
                                "active_session_id": c.store.id if c.store is not None else None,
                                "running_sessions": c._running_session_ids(),
                            })
                        run_managed.manager.changed()
                elif viewer is not None:
                    viewer.send(done_frame)
                    viewer.send({"type": "telemetry", **run_agent.telemetry.snapshot()})
                    viewer.send({"type": "cockpit", **viewer._cockpit_snapshot()})
                    if res["compacted"]:
                        viewer.send({
                            "type": "sessions_changed",
                            "active_session_id": viewer.store.id if viewer.store is not None else None,
                            "running_sessions": viewer._running_session_ids(),
                        })
                else:
                    with contextlib.suppress(Exception):
                        run_agent._applied_plugins.dispose_all(run_agent.registry)
                    label = (run_store.title if run_store and run_store.title else run_sid) or "background"
                    for c in _broadcast_targets():
                        c.send({
                            "type": "sessions_changed",
                            "active_session_id": c.store.id if c.store is not None else None,
                            "running_sessions": c._running_session_ids(),
                        })
                        if res["compacted"]:
                            c.send({"type": "notice", "message": f"后台压缩「{label}」已完成：{msg}", "level": "info"})
            except asyncio.CancelledError:
                cancelled = True
                viewer = _compact_viewer()
                if viewer is None and run_sid:
                    self._bg_sessions.pop(run_sid, None)
                cancel_frame = {"type": "compact_done", "session_id": run_sid, "compacted": False, "cancelled": True}
                if run_managed is not None:
                    run_managed.sink.emit(cancel_frame, record=False)
                elif viewer is not None:
                    viewer.send(cancel_frame)
                else:
                    with contextlib.suppress(Exception):
                        run_agent._applied_plugins.dispose_all(run_agent.registry)
            except Exception as exc:
                viewer = _compact_viewer()
                if viewer is None and run_sid:
                    self._bg_sessions.pop(run_sid, None)
                err_frame = {"type": "compact_done", "session_id": run_sid, "compacted": False, "error": f"Compact failed: {exc}"}
                if run_managed is not None:
                    run_managed.sink.emit(err_frame, record=False)
                elif viewer is not None:
                    viewer.send(err_frame)
                else:
                    with contextlib.suppress(Exception):
                        run_agent._applied_plugins.dispose_all(run_agent.registry)
                    label = (run_store.title if run_store and run_store.title else run_sid) or "background"
                    for c in _broadcast_targets():
                        c.send({"type": "notice", "message": f"后台压缩「{label}」出错: {exc}", "level": "warn"})
            finally:
                if run_managed is not None:
                    run_managed.busy = False
                    if run_managed._current is task:
                        run_managed._current = None
                    run_managed.manager.changed()
                viewer = _compact_viewer()
                if viewer is not None:
                    viewer.busy = False
                    if viewer._active_turn_task is task:
                        viewer._active_turn_task = None
                    if cancelled:
                        viewer.send({"type": "turn_cancelled"})
                        viewer.send({"type": "turn_done", "cancelled": True})
                    else:
                        viewer.send({"type": "turn_done"})
                elif self.agent is run_agent:
                    self.busy = False
                    if self._active_turn_task is task:
                        self._active_turn_task = None

        if run_managed is not None:
            async with run_managed._turn_lock:
                await _execute_compact()
        else:
            await _execute_compact()

    async def _on_btw(
        self,
        question: str,
        *,
        include_context: bool = True,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        """Isolated side-panel Q&A (`/btw`). Runs independently of `self.busy`."""
        q = question.strip()
        self.send({"type": "ui_action", "open_drawer": "btw"})
        images: list[dict[str, Any]] = []
        file_blocks: list[str] = []
        ui_attachments: list[dict[str, Any]] = []
        for a in attachments or []:
            if not isinstance(a, dict):
                continue
            path = str(a.get("path") or "").strip()
            if not path:
                continue
            name = str(a.get("name") or Path(path).name or "file")
            is_img = bool(a.get("is_image"))
            block = _image_block(path) if is_img else None
            if block is not None:
                images.append(block)
                ui_attachments.append({"name": name, "path": path, "is_image": True})
            else:
                excerpt = _btw_file_excerpt(path)
                file_blocks.append(f'<attached_file name="{name}">\n{excerpt}\n</attached_file>')
                ui_attachments.append({"name": name, "path": path, "is_image": False})
        if not q and not images and not file_blocks:
            return
        prompt_text = q or "Please inspect the attached content."
        if file_blocks:
            prompt_text = (
                f"{prompt_text}\n\n"
                "[Attached files — read-only excerpts provided directly because /btw has no tools:\n"
                + "\n\n".join(file_blocks)
                + "\n]"
            )
        req_id = uuid.uuid4().hex[:8]
        self.send({
            "type": "btw_start",
            "id": req_id,
            "question": q,
            "attachments": ui_attachments,
        })
        try:
            ans = await self.agent.ask_btw(
                prompt_text,
                history=self._btw_history,
                include_context=include_context,
                images=images or None,
                on_text=lambda d: self.send({"type": "btw_delta", "id": req_id, "text": d}),
            )
            hist_user = q
            if ui_attachments:
                att_note = "[attached: " + ", ".join(a["name"] for a in ui_attachments) + "]"
                hist_user = f"{hist_user}\n{att_note}".strip()
            self._btw_history.append({"role": "user", "text": hist_user})
            self._btw_history.append({"role": "assistant", "text": ans})
            if len(self._btw_history) > 24:
                self._btw_history = self._btw_history[-24:]
            self.send({"type": "btw_done", "id": req_id, "text": ans})
            self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
            self.send({"type": "cockpit", **self._cockpit_snapshot()})
        except Exception as exc:
            self.send({"type": "btw_error", "id": req_id, "message": f"{type(exc).__name__}: {exc}"})

    async def _on_slash(self, line: str) -> None:
        cmd = line.split(maxsplit=1)
        name = cmd[0].lstrip("/").lower()
        rest = cmd[1].strip() if len(cmd) > 1 else ""

        if name == "btw":
            await self._on_btw(rest, include_context=True)
            self.send({"type": "turn_done"})
            return
        if name == "compact":
            await self._on_compact(rest)
            return
        if name in ("clear", "new"):
            self._new_conversation()
            self.send({"type": "turn_done"})
            return
        if name == "plan":
            self._set_mode("plan")
            if rest:
                await self._on_prompt(rest)
                return
            self.send({"type": "notice", "message": "Switched to plan (read-only) mode.", "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "mode":
            if rest in ("normal", "ask", "auto", "plan"):
                self._set_mode(rest)
                self.send({"type": "notice", "message": f"Mode → {rest}", "level": "info"})
            else:
                self.send({"type": "notice",
                           "message": f"Current mode: {self.agent.config.permission_mode.value} (options: normal | ask | plan | auto)",
                           "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "effort":
            eff = rest.lower()
            if eff in ("auto", "off", "low", "medium", "high"):
                self._set_effort(eff)
                self.send({"type": "notice", "message": f"Thinking effort → {eff}", "level": "info"})
            else:
                self.send({"type": "notice",
                           "message": f"Current thinking effort: {self.agent.config.reasoning_effort} (options: auto | off | low | medium | high)",
                           "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "sandbox":
            from ..sandbox import resolve_backend, run_sandbox_self_test

            arg = rest.lower()
            if arg in ("workspace-write", "read-only", "off"):
                self.agent.config.sandbox.mode = arg
                self.agent.rebuild_system_prompt()
                st = self._sandbox_status_data()
                self.send({"type": "sandbox_status", **st})
                self.send({"type": "notice", "message": f"Sandbox → {arg} (backend: {st['active_backend']})", "level": "info"})
            elif arg == "test":
                rep = await asyncio.to_thread(run_sandbox_self_test, self.agent.config.sandbox)
                lines = [f"Sandbox self-test ({rep['backend']}, mode={rep['mode']}): {'PASS' if rep['ok'] else 'FAIL'}"]
                for chk in rep["checks"]:
                    lines.append(f"  {'✓' if chk['passed'] else '✗'} {chk['name']}: {chk['detail']}")
                self.send({"type": "notice", "message": "\n".join(lines), "level": "info" if rep["ok"] else "warn"})
            else:
                st = self._sandbox_status_data()
                self.send({
                    "type": "notice",
                    "message": (
                        f"Sandbox: {st['mode']} | backend: {st['active_backend']} (configured: {st['backend']}) "
                        f"| network: {st['network']}\n"
                        "Usage: /sandbox [status|workspace-write|read-only|off|test]"
                    ),
                    "level": "info",
                })
            self.send({"type": "turn_done"})
            return
        if name == "model":
            if not rest:
                self.send({"type": "ui_action", "open_modal": "model"})
            elif rest.lower() == "refresh":
                await self.refresh_models(force=True, notify=True)
            else:
                self._set_model(rest)
                self.send({"type": "notice", "message": f"Model → {rest}", "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "diff":
            self.send({"type": "ui_action", "open_drawer": "changes"})
            self.send({"type": "turn_done"})
            return
        if name == "todos":
            self.send(self._todos_frame())
            self.send({"type": "ui_action", "open_drawer": "tasks"})
            self.send({"type": "turn_done"})
            return
        if name == "schedule":
            self.send({"type": "ui_action", "open_drawer": "schedules"})
            self.send({"type": "turn_done"})
            return
        if name == "goal":
            auto_cfg = getattr(self.agent.config, "autonomy", None)
            if not (auto_cfg and auto_cfg.goal_runs_enabled):
                self.send({
                    "type": "notice",
                    "level": "warn",
                    "message": "后台自主目标任务当前未开启，请在「设置 → 自主与主动」中启用后再使用 /goal。",
                })
                self.send({"type": "turn_done"})
                return
            if not rest:
                self.send({
                    "type": "notice",
                    "level": "info",
                    "message": "用法：`/goal <任务目标描述>`（将在后台创建独立托管会话按预算自主推进，并在需拍板时通知你）",
                })
                self.send({"type": "turn_done"})
                return
            from ..autonomy import GoalRunManager
            if self.managed_mgr is None:
                self.send({"type": "notice", "level": "warn", "message": "当前运行模式不支持后台托管目标会话。"})
                self.send({"type": "turn_done"})
                return
            try:
                rec = GoalRunManager(self.managed_mgr).start_goal(
                    title=rest.splitlines()[0][:48],
                    prompt=rest,
                    workspace=self.workspace,
                    budget_usd=auto_cfg.goal_default_budget_usd,
                    max_turns=auto_cfg.goal_default_max_turns,
                    verify_command=auto_cfg.verify_command if auto_cfg.verify_before_finish_enabled else "",
                )
                self.send({
                    "type": "notice",
                    "level": "info",
                    "message": f"🎯 已启动后台自主目标「{rec['title']}」（预算 ${rec['budget_usd']:.2f} · 最多 {rec['max_turns']} 轮），可在左侧会话栏随时查看进度。",
                })
            except Exception as exc:
                self.send({"type": "notice", "level": "warn", "message": f"启动后台目标失败: {exc}"})
            self.send({"type": "turn_done"})
            return
        if name == "cockpit":
            self.send({"type": "ui_action", "open_drawer": "cockpit"})
            await self._send_cockpit(force_balance=("refresh" in rest.lower()))
            plugin_result = self.agent.run_command(name, rest)
            if plugin_result:
                self.send({"type": "notice", "message": plugin_result, "level": "info", "format": "markdown"})
            self.send({"type": "turn_done"})
            return
        if name in ("cost", "usage"):
            snap = self._cockpit_snapshot()
            sess = self.agent.telemetry.snapshot()["session"]
            sc = "n/a" if sess["cost_usd"] is None else f"${sess['cost_usd']:.4f}"
            msg = f"Session: {sess['input_tokens']:,} in · {sess['output_tokens']:,} out · {sc}"
            if snap.get("enabled"):
                u = snap["usage"]
                msg += f" | Today: ${u['today']['cost_usd']:.4f} | 7d: ${u['last_7d']['cost_usd']:.4f}"
                self.send({"type": "ui_action", "open_drawer": "cockpit"})
            self.send({"type": "notice", "message": msg, "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "install":
            await self._on_install_skill(rest)
            return
        if name == "export":
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.send({
                "type": "export_markdown",
                "filename": f"codelet-{stamp}.md",
                "content": self.agent.export_markdown(),
            })
            self.send({"type": "notice", "message": f"Exported codelet-{stamp}.md", "level": "info"})
            self.send({"type": "turn_done"})
            return
        if name == "dream":
            from ..dream import format_dream_markdown, run_dream

            do_apply = rest.strip().lower() in ("apply", "--apply")
            report = await asyncio.to_thread(run_dream, workspace=self.workspace, apply=do_apply)
            self.send({
                "type": "notice",
                "message": format_dream_markdown(report),
                "level": "info",
                "format": "markdown",
            })
            self.send({"type": "turn_done"})
            return
        if name == "persona":
            from ..persona import format_persona_status, init_persona_templates

            sub = rest.strip().lower()
            if sub in ("init", "create"):
                res = init_persona_templates(force=False)
                created_s = "、".join(res["created"]) if res["created"] else "无（均已存在，未覆盖）"
                msg = (
                    f"已初始化人格/档案模板：\n- 新建：{created_s}\n\n"
                    + format_persona_status(
                        risk_tier=getattr(self.agent.config, "risk_tier", "standard"),
                        permission_mode=self.agent.config.permission_mode.value,
                    )
                )
            else:
                msg = format_persona_status(
                    risk_tier=getattr(self.agent.config, "risk_tier", "standard"),
                    permission_mode=self.agent.config.permission_mode.value,
                )
            self.send({"type": "notice", "message": msg, "level": "info", "format": "markdown"})
            self.send({"type": "turn_done"})
            return
        if name == "help":
            lines = [f"/{c['name']} — {c['description']}" for c in self._commands_data()]
            self.send({"type": "notice", "message": "\n".join(lines), "level": "info"})
            self.send({"type": "turn_done"})
            return

        # Plugin-registered commands run in-process and return a status string.
        plugin_result = self.agent.run_command(name, rest)
        if plugin_result is not None:
            if name == "evolve" and rest.strip().lower().startswith("reflect"):
                self.send({
                    "type": "notice",
                    "message": "已汇总近期会话与缓存命中率审计证据，正在让模型提炼 INV / DOM 经验与缓存优化建议…",
                    "level": "dim",
                })
                await self._on_prompt(plugin_result)
                return
            self.send({"type": "notice", "message": plugin_result, "level": "info", "format": "markdown"})
            self.send({"type": "turn_done"})
            return
        user_cmd = load_commands(self.workspace).get(name)
        if user_cmd is None:
            self.send({"type": "notice", "message": f"unknown command: /{name}", "level": "warn"})
            self.send({"type": "turn_done"})
            return
        await self._on_prompt(expand_command(user_cmd, rest))

    def _refresh_system_prompt(self) -> None:
        """Rebuild the system prompt so its mode + model lines (and plugin
        sections) reflect the current config after a runtime mode/profile switch."""
        self.agent.rebuild_system_prompt()

    def _set_mode(self, mode: str) -> None:
        mode = (mode or "").strip().lower()
        if mode in ("normal", "ask", "auto", "plan"):
            from ..config import clamp_permission_mode, effective_permission_cap
            clamped, was_clamped = clamp_permission_mode(
                mode,
                getattr(self.agent.config, "risk_tier", "standard"),
                getattr(self.agent.config, "permission_mode_cap", ""),
            )
            eff_mode = clamped.value
            if was_clamped:
                cap = effective_permission_cap(
                    getattr(self.agent.config, "risk_tier", "standard"),
                    getattr(self.agent.config, "permission_mode_cap", ""),
                )
                self.sink.notice(
                    f"🔒 当前工作区受安全上限保护（risk_tier={self.agent.config.risk_tier}），"
                    f"禁止切换到 {mode.upper()}，已保持 {cap.upper()} 模式",
                    level="warn",
                )
            self.mode = eff_mode
            self.agent.set_permission_mode(clamped)
            if self.managed is not None:
                self.managed.mode = eff_mode
                self.managed.manager.changed()
            _save_workspace_state(self.workspace, {"mode": eff_mode})
            if not was_clamped:
                _save_workspace_state("__defaults__", {"mode": eff_mode})
            self.send({"type": "profile", **self._profile_data()})
            self.send({"type": "cockpit", **self._cockpit_snapshot()})

    def _set_effort(self, effort: str) -> None:
        eff = (effort or "").strip().lower()
        if eff in ("auto", "off", "low", "medium", "high"):
            self.effort = eff
            self.agent.config.reasoning_effort = eff
            _save_workspace_state(self.workspace, {"reasoning_effort": eff})
            _save_workspace_state("__defaults__", {"reasoning_effort": eff})
            self.send({"type": "profile", **self._profile_data()})
            self.send({"type": "cockpit", **self._cockpit_snapshot()})

    def _set_model(self, model: str) -> None:
        """Switch just the model. With a proxy the base_url/api_key are unchanged and
        the model name is passed per request, so no client rebuild is needed."""
        model = (model or "").strip()
        if not model:
            return
        self.model = model
        self.agent.config.model = model
        _save_workspace_state(self.workspace, {"model": model})
        _save_workspace_state("__defaults__", {"model": model})
        snap = self._catalog_snapshot()
        self._apply_catalog_metadata(snap)
        self._refresh_system_prompt()
        self.send({"type": "profile", **self._profile_data(snap)})
        self.send({"type": "cockpit", **self._cockpit_snapshot()})

    def _commands_data(self) -> list[dict[str, str]]:
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for row in _BUILTIN_SLASH_COMMANDS:
            seen.add(row["name"])
            out.append(dict(row))
        for row in self.agent.plugin_commands_state():
            if row["name"] not in seen:
                seen.add(row["name"])
                out.append(row)
        idx = load_commands(self.workspace)
        for name in idx.names():
            if name in seen:
                continue
            c = idx.get(name)
            if c is not None:
                seen.add(name)
                out.append({"name": name, "description": c.description or "user command", "source": "custom"})
        return out

    def _sync_plugins_setting_for_workspace(self) -> None:
        """Keep `self.settings['plugins']['enabled']` aligned with the active workspace/agent."""
        plugins_cfg = self.settings.setdefault("plugins", {})
        ws_state = _load_workspace_state(self.workspace)
        ws_enabled = ws_state.get("plugins_enabled")
        if isinstance(ws_enabled, list):
            plugins_cfg["enabled"] = [str(x) for x in ws_enabled if x]
            return
        agent_enabled = (getattr(self.agent.config, "plugins", None) or {}).get("enabled")
        if isinstance(agent_enabled, list):
            plugins_cfg["enabled"] = [str(x) for x in agent_enabled if x]
        else:
            plugins_cfg["enabled"] = _resolve_plugins_enabled(ws_state, self._base_plugins_enabled)

    def _push_plugin_state(self) -> None:
        self.send(self._plugins_frame(self.agent))
        self.send({"type": "tools", "tools": self.agent.tools_state()})
        self.send({"type": "skills", "skills": self.agent.skills_state()})
        self.send({"type": "commands", "commands": self._commands_data()})
        self._send_panels()
        self.send({"type": "cockpit", **self._cockpit_snapshot()})

    def _demote_managed_session(self, session_id: str, owner: str) -> None:
        """Rebuild this connection as a normal foreground session on `session_id`
        after its owning app-scope plugin was disabled, preserving all remaining
        enabled plugins and the conversation's history/context."""
        self.managed = None
        self.busy = False
        self._active_turn_task = None
        self._dispose_saved_fg()
        self.sink = WebSocketSink(self.outbound)
        self._build()
        if session_id:
            snapshot = None
            with contextlib.suppress(Exception):
                snapshot = load_session(session_id, lazy_archive=True)
            if snapshot is not None:
                restore_into(self.agent, snapshot)
                self.store = SessionStore(
                    session_id=session_id,
                    project_dir=Path(self.workspace) / ".codelet",
                    title=snapshot.get("summary") or None,
                    created_at=snapshot.get("created_at") or None,
                )
                self.agent.set_cache_key(self.store.id)
                self._title_finalized = True
        self.send({
            "type": "notice",
            "level": "info",
            "message": f"[{owner}] plugin stopped; this session is no longer managed.",
        })
        self._push_plugin_state()
        self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})

    def _set_plugin_enabled(self, name: str, enabled: bool) -> None:
        """Hot-mount or hot-unmount a plugin in place via its reversible handle
        without rebuilding `AgentLoop` or losing any live session state."""
        eff_busy = self.busy or (self.managed is not None and self.managed.busy)
        if not name or eff_busy:
            if eff_busy:
                self.send({"type": "notice", "message": "wait for the current turn before toggling plugins",
                           "level": "warn"})
            return

        plugins_cfg = self.settings.setdefault("plugins", {})
        ws_state = _load_workspace_state(self.workspace)
        ws_enabled = ws_state.get("plugins_enabled")
        if isinstance(ws_enabled, list):
            cur = [str(x) for x in ws_enabled if x]
        else:
            cur = [p["name"] for p in self.agent.plugins_state() if p["enabled"]]

        from ..plugins.loader import _BUILTIN as _BUILTIN_PLUGINS

        prev_cur = list(cur)
        prev_ws_enabled = list(ws_enabled) if isinstance(ws_enabled, list) else None
        prev_defaults = _load_workspace_state("__defaults__")
        prev_def_enabled = (
            list(prev_defaults["plugins_enabled"])
            if isinstance(prev_defaults.get("plugins_enabled"), list)
            else None
        )
        prev_cfg_enabled = (
            list(plugins_cfg["enabled"]) if isinstance(plugins_cfg.get("enabled"), list) else plugins_cfg.get("enabled")
        )
        prev_agent_enabled = (
            list(self.agent.config.plugins["enabled"])
            if isinstance(self.agent.config.plugins.get("enabled"), list)
            else self.agent.config.plugins.get("enabled")
        )

        norm_ws = os.path.normcase(self.workspace)
        all_conns = list(self._all_connections) if self._all_connections is not None else [self]
        if self not in all_conns:
            all_conns.append(self)

        demoted_conns: list[tuple["Connection", str, str]] = []
        removed: list[str] = []
        changed = False
        reattached_self = False

        if enabled:
            if name not in cur:
                cur.append(name)
            # Persist BEFORE mount_plugin so any app-scope plugin (`setup_app` ->
            # `app.session(...)`) creating a ManagedSession reads the updated
            # `plugins_enabled` list (including `name` itself).
            plugins_cfg["enabled"] = list(cur)
            self.agent.config.plugins["enabled"] = list(cur)
            _save_workspace_state(self.workspace, {"plugins_enabled": list(cur)})
            if name in _BUILTIN_PLUGINS:
                _save_workspace_state(
                    "__defaults__",
                    {"plugins_enabled": [x for x in cur if x in _BUILTIN_PLUGINS]},
                )

            ok, msg = self.agent.mount_plugin(name)
            if not ok:
                cur = prev_cur
                plugins_cfg["enabled"] = prev_cfg_enabled
                self.agent.config.plugins["enabled"] = prev_agent_enabled
                _save_workspace_state(self.workspace, {"plugins_enabled": prev_ws_enabled})
                if name in _BUILTIN_PLUGINS:
                    _save_workspace_state("__defaults__", {"plugins_enabled": prev_def_enabled})
                self.send({"type": "notice", "message": msg, "level": "warn"})
            else:
                changed = True
                # Invalidate any stashed foreground agent for this workspace so
                # leaving a managed session never restores a stale plugin set.
                if self._saved_fg is not None and os.path.normcase(self._saved_fg[0]) == norm_ws:
                    self._dispose_saved_fg()
                # If we are currently viewing the foreground copy of a conversation
                # that just became a live managed session owned by `name`, re-attach
                # to the managed session so we don't diverge from its live runner.
                if (
                    self.managed is None
                    and self.store is not None
                    and self.managed_mgr is not None
                ):
                    ms_reborn = self.managed_mgr.get(self.store.id)
                    if ms_reborn is not None and ms_reborn.owner == name:
                        old_agent = self.agent
                        self.agent = None  # type: ignore[assignment]
                        with contextlib.suppress(Exception):
                            old_agent._applied_plugins.dispose_all(old_agent.registry)
                        self._view_managed(ms_reborn)
                        reattached_self = True
        else:
            unmounted = self.agent.unmount_plugin(name)
            removed = list(unmounted) if unmounted else [name]
            for u in removed:
                if u in cur:
                    cur.remove(u)
            plugins_cfg["enabled"] = list(cur)
            self.agent.config.plugins["enabled"] = list(cur)
            _save_workspace_state(self.workspace, {"plugins_enabled": list(cur)})
            if any(u in _BUILTIN_PLUGINS for u in removed):
                _save_workspace_state(
                    "__defaults__",
                    {"plugins_enabled": [x for x in cur if x in _BUILTIN_PLUGINS]},
                )
            changed = True

            if self._saved_fg is not None and os.path.normcase(self._saved_fg[0]) == norm_ws:
                self._dispose_saved_fg()

            stopped_owners = set(removed)
            # Detach every connection currently viewing a managed session owned by
            # a disabled plugin BEFORE `app_host.stop()` calls `stop_owner()` (which
            # runs `dispose_all()` on that managed session's agent). Otherwise any
            # viewer attached to it would see 0/N plugins enabled on a dead agent.
            for conn in all_conns:
                ms = conn.managed
                if ms is not None and ms.owner in stopped_owners:
                    with contextlib.suppress(Exception):
                        ms._persist()
                    sid = ms.id
                    owner = ms.owner
                    ms.detach(conn.outbound)
                    conn.managed = None
                    conn.busy = False
                    conn._active_turn_task = None
                    conn._dispose_saved_fg()
                    demoted_conns.append((conn, sid, owner))

            app_host = get_app_host()
            if app_host is not None:
                for u in removed:
                    with contextlib.suppress(Exception):
                        app_host.stop(u)

            for conn, sid, owner in demoted_conns:
                conn._demote_managed_session(sid, owner)

            if len(unmounted) > 1:
                self.send({
                    "type": "notice",
                    "message": f"Disabled {', '.join(unmounted)} (dependent plugins cascaded).",
                    "level": "info",
                })

        if changed:
            # Keep other idle live managed sessions & peer connections in the same
            # workspace aligned with the new plugin set.
            if self.managed_mgr is not None:
                for ms in list(self.managed_mgr.sessions.values()):
                    if ms is self.managed or ms.busy:
                        continue
                    if os.path.normcase(str(ms.workspace)) != norm_ws:
                        continue
                    ms.agent.config.plugins["enabled"] = list(cur)
                    if enabled:
                        ms.agent.mount_plugin(name)
                    else:
                        ms.agent.unmount_plugin(name)

            demoted_set = {c for c, _sid, _owner in demoted_conns}
            for conn in all_conns:
                if conn is self or conn in demoted_set:
                    continue
                if os.path.normcase(conn.workspace) != norm_ws:
                    continue
                if conn._saved_fg is not None and os.path.normcase(conn._saved_fg[0]) == norm_ws:
                    conn._dispose_saved_fg()
                conn.settings.setdefault("plugins", {})["enabled"] = list(cur)
                if conn.managed is None and not conn.busy:
                    conn.agent.config.plugins["enabled"] = list(cur)
                    if enabled:
                        conn.agent.mount_plugin(name)
                    else:
                        conn.agent.unmount_plugin(name)
                if not conn.busy and not (conn.managed is not None and conn.managed.busy):
                    conn._push_plugin_state()

        if not reattached_self and not any(c is self for c, _sid, _owner in demoted_conns):
            self._push_plugin_state()

    def _new_conversation(self) -> None:
        """Fresh agent + new session id in the same workspace, keeping model/mode.
        If the current session is running, detach it cleanly into `_bg_sessions`."""
        detached = self._leave_managed() or self._detach_foreground_if_busy()
        if not detached:
            with contextlib.suppress(Exception):
                self.agent._applied_plugins.dispose_all(self.agent.registry)
        self._build()
        _save_last_session_id(None)
        self.send({"type": "cleared", "running_sessions": self._running_session_ids(), "plan": None})
        self.send({"type": "profile", **self._profile_data()})
        self.send({"type": "workspace", **self._workspace_data()})
        self.send({"type": "tools", "tools": self.agent.tools_state()})
        self.send({"type": "skills", "skills": self.agent.skills_state()})
        self.send(self._plugins_frame(self.agent))
        self.send({"type": "commands", "commands": self._commands_data()})
        self.send(self._todos_frame())
        self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
        self.send({"type": "cockpit", **self._cockpit_snapshot()})
        self._send_panels()

    def _set_workspace(self, path: str) -> None:
        """Point this connection at another project directory and rebuild so its
        file tools, .codelet skills/CLAUDE.md, and sessions all come from there."""
        if not path.strip():   # e.g. "Open" clicked while at the drive list
            self.send({"type": "error", "message": "no workspace selected"})
            return
        p = Path(self.workspace) / Path(path).expanduser()
        if not p.is_dir():
            self.send({"type": "error", "message": f"not a directory: {path}"})
            return
        detached = self._leave_managed() or self._detach_foreground_if_busy()
        if not detached:
            with contextlib.suppress(Exception):
                self.agent._applied_plugins.dispose_all(self.agent.registry)
        self.workspace = str(p.resolve())
        self._build()
        self.send({"type": "cleared", "running_sessions": self._running_session_ids(), "plan": None})
        self.send({"type": "workspace", **self._workspace_data()})
        self.send({"type": "profile", **self._profile_data()})
        self.send({"type": "tools", "tools": self.agent.tools_state()})
        self.send({"type": "skills", "skills": self.agent.skills_state()})
        self.send(self._plugins_frame(self.agent))
        self.send({"type": "commands", "commands": self._commands_data()})
        self.send(self._todos_frame())
        self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
        self.send({"type": "cockpit", **self._cockpit_snapshot()})
        self._send_panels()
        self.send({"type": "sessions_changed", "running_sessions": self._running_session_ids()})

    def _set_profile(self, name: str) -> None:
        # Rebuild the client under the new profile, keep the conversation/context.
        prof = resolve_profile(self.settings, name or None)
        cfg = self.agent.config
        cfg.profile_name = prof.get("name")
        with contextlib.suppress(KeyError, ValueError):
            cfg.provider = LLMProvider(prof["provider"])
        if prof.get("model"):
            cfg.model = prof["model"]
        cfg.compact_model = str(prof.get("compact_model") or self.settings.get("compact_model") or "").strip()
        cfg.base_url = prof.get("base_url") or None
        cfg.api_key = prof.get("api_key") or cfg.api_key
        cfg.cost_source = prof.get("cost_source") or "auto"
        self.agent.telemetry.cost_mode = cfg.cost_source
        try:
            self.agent.client = build_client(cfg)
            snap = self._catalog_snapshot()
            self._apply_catalog_metadata(snap)
            self._refresh_system_prompt()
            self.send({"type": "profile", **self._profile_data(snap)})
        except Exception as exc:
            self.send({"type": "error", "message": f"profile switch failed: {exc}"})

    @staticmethod
    def _append_pending_approvals(
        events: list[dict[str, Any]],
        *,
        sink: WebSocketSink | None = None,
        managed: ManagedSession | None = None,
    ) -> list[dict[str, Any]]:
        """Replay still-pending permission requests on `resumed_delta` reconnects.

        Clients dismiss potentially stale approval modals on reconnect before
        sending `resume`, and `WebSocketSink` delivers `permission_request`
        out-of-band from the seq ring buffer.
        """
        out = list(events)
        seen = {
            (e.get("type"), str(e.get("id")))
            for e in out
            if isinstance(e, dict) and e.get("id") is not None
        }
        pending_frames: list[dict[str, Any]] = []
        if managed is not None:
            for _fut, frame in list(managed.pending.values()):
                if frame.get("type") == "permission_request":
                    pending_frames.append(dict(frame))
        elif sink is not None and hasattr(sink, "pending_meta"):
            for meta in list(sink.pending_meta.values()):
                pending_frames.append({**meta, "background": False})
        for frame in pending_frames:
            key = (frame.get("type"), str(frame.get("id")))
            if key not in seen:
                seen.add(key)
                out.append(frame)
        return out

    async def _resume(self, session_id: str, *, last_seq: int | None = None) -> None:
        # Incremental reconnect on the currently active session when `last_seq` fits inside
        # the monotonic ring buffer (avoids re-sending full transcripts on mobile weak-net).
        if last_seq is not None:
            active_sink: TurnEventSink | None = None
            active_managed: ManagedSession | None = None
            active_busy = False
            if self.managed is not None and self.managed.id == session_id:
                active_sink = self.managed.sink
                active_managed = self.managed
                active_busy = self.managed.busy
            elif self.store is not None and self.store.id == session_id:
                active_sink = self.sink
                active_busy = self.busy
            if active_sink is not None:
                events, gap = active_sink.events_since(last_seq)
                if not gap:
                    events = self._append_pending_approvals(
                        events,
                        sink=None if active_managed is not None else self.sink,
                        managed=active_managed,
                    )
                    self.send({
                        "type": "resumed_delta",
                        "id": session_id,
                        "events": events,
                        "latest_seq": active_sink.latest_seq,
                        "busy": active_busy,
                    })
                    return

        # Clicking the currently active running session is a safe no-op (never
        # overwrite its in-flight live context from a stale disk snapshot!).
        if self.busy and self.store is not None and self.store.id == session_id:
            return
        if self.managed is not None and self.managed.id == session_id:
            return                                         # already viewing it

        ms = self.managed_mgr.get(session_id) if self.managed_mgr is not None else None
        if ms is not None:
            if last_seq is not None:
                events, gap = ms.sink.events_since(last_seq)
                if not gap:
                    self._leave_managed()
                    self._detach_foreground_if_busy()
                    self.agent = ms.agent
                    self.store = ms.store
                    self.managed = ms
                    ms.attach(self.outbound)
                    events = self._append_pending_approvals(events, managed=ms)
                    self.send({
                        "type": "resumed_delta",
                        "id": session_id,
                        "events": events,
                        "latest_seq": ms.sink.latest_seq,
                        "busy": ms.busy,
                    })
                    return
            self._view_managed(ms)
            return

        # Co-view an ordinary session already open on another live connection (e.g. desktop + mobile)
        # instead of loading a duplicate AgentLoop from disk that would fork & overwrite JSON.
        live_peer = next(
            (
                peer for peer in (getattr(self, "_all_connections", None) or ())
                if peer is not self
                and peer.managed is None
                and peer.store is not None
                and peer.store.id == session_id
            ),
            None,
        )
        if live_peer is not None:
            detached = self._leave_managed() or self._detach_foreground_if_busy()
            if not detached:
                with contextlib.suppress(Exception):
                    self.agent._applied_plugins.dispose_all(self.agent.registry)
            ws_changed = os.path.normcase(live_peer.workspace) != os.path.normcase(self.workspace)
            self.workspace = live_peer.workspace
            self.agent = live_peer.agent
            self.store = live_peer.store
            self.sink = live_peer.sink
            self.sink.add_subscriber(self.outbound)
            self.busy = live_peer.busy
            self._active_turn_task = live_peer._active_turn_task
            self._title_finalized = live_peer._title_finalized
            self._turn_base_msg_count = live_peer._turn_base_msg_count
            self._turn_user_text = live_peer._turn_user_text
            if last_seq is not None:
                events, gap = self.sink.events_since(last_seq)
                if not gap:
                    events = self._append_pending_approvals(events, sink=self.sink)
                    self.send({
                        "type": "resumed_delta",
                        "id": session_id,
                        "events": events,
                        "latest_seq": self.sink.latest_seq,
                        "busy": self.busy,
                    })
                    return
            if self.busy:
                limit_idx = self._effective_turn_limit(
                    self.agent.context, self._turn_base_msg_count, self._turn_user_text
                )
                base_msgs = HistoryView(self.agent.context, limit=limit_idx)
                if self._turn_user_text:
                    ts_list = getattr(self.agent.context, "message_timestamps", []) or []
                    u_ts = ts_list[limit_idx] if limit_idx < len(ts_list) else 0.0
                    base_msgs.headers.append({
                        "role": "user", "text": self._turn_user_text, "tools": [], "steps": [], "ts": u_ts,
                    })
                live_events = self.sink.turn_events
                live_events.extend({**f, "background": False} for f in self.sink.pending_meta.values())
            else:
                base_msgs = self._history_transcript()
                live_events = []
            page = _paginate_messages(base_msgs)
            multi_day = _transcript_is_multi_day(base_msgs.headers)
            has_past_day = _transcript_has_past_day(base_msgs.headers)
            self.send({
                "type": "resumed",
                "workspace": self.workspace,
                "id": session_id,
                **page,
                "multi_day": multi_day,
                "has_past_day": has_past_day,
                "day_buckets": _group_transcript_buckets(base_msgs.headers, "day") if (multi_day or has_past_day) else None,
                "is_managed": False,
                "busy": self.busy,
                "live_events": live_events,
                "latest_seq": getattr(self.sink, "latest_seq", 0),
                "running_sessions": self._running_session_ids(),
                "plan": getattr(self.agent, "plan_state", None),
                "artifacts": list(getattr(self.agent, "artifacts", None) or []),
                "last_compaction": self._recent_compaction_banner(),
            })
            if ws_changed:
                self.send({"type": "workspace", **self._workspace_data()})
                self.send({"type": "profile", **self._profile_data()})
                self.send({"type": "tools", "tools": self.agent.tools_state()})
                self.send({"type": "skills", "skills": self.agent.skills_state()})
                self.send(self._plugins_frame(self.agent))
                self.send({"type": "commands", "commands": self._commands_data()})
                self._send_panels()
            self.send(self._todos_frame())
            self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
            self.send({"type": "cockpit", **self._cockpit_snapshot()})
            return

        # Re-attaching to a session that is still actively running in the background.
        if session_id in self._bg_sessions:
            detached = self._leave_managed() or self._detach_foreground_if_busy()
            if not detached:
                with contextlib.suppress(Exception):
                    self.agent._applied_plugins.dispose_all(self.agent.registry)
            bg = self._bg_sessions.pop(session_id)
            ws_changed = False
            if bg.workspace and os.path.normcase(bg.workspace) != os.path.normcase(self.workspace):
                wp = Path(bg.workspace)
                if wp.is_dir():
                    with contextlib.suppress(OSError):
                        self.workspace = str(wp.resolve())
                        ws_changed = True
            self.agent = bg.agent
            self.store = bg.store
            self.sink = bg.sink
            self.sink._out = self.outbound
            if hasattr(self.sink, "add_subscriber"):
                self.sink.add_subscriber(self.outbound)
            self._wire_plugin_host(self.agent)
            self._sync_plugins_setting_for_workspace()
            self._active_turn_task = bg.task
            self.busy = bg.task is not None and not bg.task.done()
            self._title_finalized = bg.title_finalized
            self._turn_base_msg_count = bg.base_msg_count
            self._turn_user_text = bg.pending_user_text
            bg.sink.attached = True
            _save_last_session_id(session_id)

            if last_seq is not None:
                events, gap = bg.sink.events_since(last_seq)
                if not gap:
                    events = self._append_pending_approvals(events, sink=bg.sink)
                    self.send({
                        "type": "resumed_delta",
                        "id": session_id,
                        "events": events,
                        "latest_seq": bg.sink.latest_seq,
                        "busy": self.busy,
                    })
                    return

            limit_idx = self._effective_turn_limit(self.agent.context, bg.base_msg_count, bg.pending_user_text)
            base_msgs = HistoryView(self.agent.context, limit=limit_idx)
            if bg.pending_user_text:
                ts_list = getattr(self.agent.context, "message_timestamps", []) or []
                u_ts = ts_list[limit_idx] if limit_idx < len(ts_list) else 0.0
                base_msgs.headers.append({"role": "user", "text": bg.pending_user_text, "tools": [], "steps": [], "ts": u_ts})
            live_events = bg.sink.turn_events
            self.send({"type": "workspace", **self._workspace_data()})
            live_events.extend({**f, "background": False} for f in bg.sink.pending_meta.values())

            page = _paginate_messages(base_msgs)
            multi_day = _transcript_is_multi_day(base_msgs.headers)
            has_past_day = _transcript_has_past_day(base_msgs.headers)
            self.send({
                "type": "resumed",
                "workspace": self.workspace,
                "id": session_id,
                **page,
                "multi_day": multi_day,
                "has_past_day": has_past_day,
                "day_buckets": _group_transcript_buckets(base_msgs.headers, "day") if (multi_day or has_past_day) else None,
                "is_managed": False,
                "busy": self.busy,
                "live_events": live_events,
                "latest_seq": getattr(self.sink, "latest_seq", 0),
                "running_sessions": self._running_session_ids(),
                "plan": getattr(self.agent, "plan_state", None),
                "artifacts": list(getattr(self.agent, "artifacts", None) or []),
                "last_compaction": self._recent_compaction_banner(),
            })
            if ws_changed:
                self.send({"type": "profile", **self._profile_data()})
                self.send({"type": "tools", "tools": self.agent.tools_state()})
                self.send({"type": "skills", "skills": self.agent.skills_state()})
                self.send(self._plugins_frame(self.agent))
                self.send({"type": "commands", "commands": self._commands_data()})
                self._send_panels()
                self.send({
                    "type": "sessions_changed",
                    "active_session_id": session_id,
                    "running_sessions": self._running_session_ids(),
                })
            self.send(self._todos_frame())
            self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
            self.send({"type": "cockpit", **self._cockpit_snapshot()})
            return

        try:
            snapshot = await asyncio.to_thread(load_session, session_id, lazy_archive=True)
        except FileNotFoundError:
            self.send({"type": "error", "message": f"no session: {session_id}"})
            return
        except Exception as exc:
            self.send({"type": "error", "message": f"resume failed: {exc}"})
            return

        # If the current foreground turn is still running, detach it cleanly and
        # build a fresh foreground agent so `restore_into` never mutates it!
        # (A managed session's agent must never be restored into either.)
        snap_ws = (snapshot.get("workspace") or "").strip()
        target_ws = snap_ws if (snap_ws and Path(snap_ws).is_dir()) else self.workspace
        detached = self._leave_managed(target_workspace=target_ws) or self._detach_foreground_if_busy()
        ws_changed = False
        if snap_ws and os.path.normcase(snap_ws) != os.path.normcase(self.workspace):
            wp = Path(snap_ws)
            if wp.is_dir():
                with contextlib.suppress(OSError):
                    self.workspace = str(wp.resolve())
                    ws_changed = True
        if ws_changed or detached:
            await asyncio.to_thread(self._build)
        restore_into(self.agent, snapshot)
        self.store = SessionStore(
            session_id=session_id,
            project_dir=Path(self.workspace) / ".codelet",
            title=snapshot.get("summary") or None,
            created_at=snapshot.get("created_at") or None,
        )

        self._title_finalized = True
        _save_last_session_id(session_id)
        all_ui = self._history_transcript(notes=snapshot.get("plugin_notes"))
        page = _paginate_messages(all_ui)
        multi_day = _transcript_is_multi_day(all_ui.headers)
        has_past_day = _transcript_has_past_day(all_ui.headers)
        is_managed = bool(snapshot.get("owner"))
        raw_ip = snapshot.get("in_progress")
        interrupted_turn = dict(raw_ip) if isinstance(raw_ip, dict) and raw_ip else None
        # Send `resumed` FIRST (with embedded day_buckets) so the browser renders
        # the conversation immediately without waiting for secondary metadata frames
        # or a second /buckets HTTP round-trip.
        self.send({
            "type": "resumed",
            "workspace": self.workspace,
            "id": session_id,
            **page,
            "multi_day": multi_day,
            "has_past_day": has_past_day,
            "day_buckets": _group_transcript_buckets(all_ui.headers, "day") if (multi_day or has_past_day or is_managed) else None,
            "is_managed": is_managed,
            "busy": False,
            "live_events": [],
            "latest_seq": getattr(self.sink, "latest_seq", 0),
            "running_sessions": self._running_session_ids(),
            "plan": getattr(self.agent, "plan_state", None),
            "artifacts": list(getattr(self.agent, "artifacts", None) or []),
            "last_compaction": self._recent_compaction_banner(),
            "interrupted_turn": interrupted_turn,
        })
        if ws_changed:
            self.send({"type": "workspace", **self._workspace_data()})
            self.send({"type": "profile", **self._profile_data()})
            self.send({"type": "tools", "tools": self.agent.tools_state()})
            self.send({"type": "skills", "skills": self.agent.skills_state()})
            self.send(self._plugins_frame(self.agent))
            self.send({"type": "commands", "commands": self._commands_data()})
            self.send({"type": "sessions_changed", "running_sessions": self._running_session_ids()})
        self.send(self._todos_frame())
        self.send({"type": "telemetry", **self.agent.telemetry.snapshot()})
        self.send({"type": "cockpit", **self._cockpit_snapshot()})
        self._send_panels()

    def reload_settings(self, new_settings: dict[str, Any], *, force_model: str | None = None) -> None:
        """Hot-apply updated profile/API settings without losing current conversation."""
        prev_plugins = self.settings.get("plugins")
        self.settings = dict(new_settings)
        if prev_plugins is not None:
            self.settings["plugins"] = prev_plugins
        prof = resolve_profile(self.settings, None)
        cfg = self.agent.config
        cfg.profile_name = prof.get("name")
        with contextlib.suppress(KeyError, ValueError):
            cfg.provider = LLMProvider(prof["provider"])
        target_model = force_model or prof.get("model")
        if target_model:
            cfg.model = target_model
            self.model = target_model
            _save_workspace_state(self.workspace, {"model": target_model})
            _save_workspace_state("__defaults__", {"model": target_model})
        cfg.base_url = prof.get("base_url") or None
        cfg.api_key = prof.get("api_key") or None
        cfg.cost_source = prof.get("cost_source") or "auto"
        self.agent.telemetry.cost_mode = cfg.cost_source
        if prof.get("context_window"):
            cfg.context_window = int(prof["context_window"])
        with contextlib.suppress(Exception):
            self.agent.client = build_client(cfg)
        snap = self._catalog_snapshot()
        self._apply_catalog_metadata(snap)
        with contextlib.suppress(Exception):
            self._refresh_system_prompt()
        self.send({"type": "profile", **self._profile_data(snap)})

    def apply_general_settings(self, new_settings: dict[str, Any]) -> None:
        """Hot-apply updated general agent settings to this live connection."""
        prev_plugins = self.settings.get("plugins")
        self.settings = dict(new_settings)
        if prev_plugins is not None:
            self.settings["plugins"] = prev_plugins
        cfg = self.agent.config
        if new_settings.get("max_turns") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.max_turns = max(1, int(new_settings["max_turns"]))
        if isinstance(new_settings.get("auto_continue"), bool):
            cfg.auto_continue = new_settings["auto_continue"]
        if new_settings.get("auto_continue_max") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.auto_continue_max = max(0, min(50, int(new_settings["auto_continue_max"])))
        if new_settings.get("max_tokens") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.max_tokens = max(256, int(new_settings["max_tokens"]))
        if new_settings.get("context_window") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.context_window = max(4096, int(new_settings["context_window"]))
        if new_settings.get("compact_threshold_ratio") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.compact_threshold_ratio = max(0.3, min(0.95, float(new_settings["compact_threshold_ratio"])))
        if new_settings.get("compact_keep_recent") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.compact_keep_recent = max(1, min(100, int(new_settings["compact_keep_recent"])))
        if new_settings.get("compact_keep_recent_tokens") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.compact_keep_recent_tokens = max(0, min(500_000, int(new_settings["compact_keep_recent_tokens"])))
        if new_settings.get("compact_clear_max_tokens") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.compact_clear_max_tokens = max(0, min(1_000_000, int(new_settings["compact_clear_max_tokens"])))
        if new_settings.get("max_context_messages") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.max_context_messages = max(40, min(4000, int(new_settings["max_context_messages"])))
        if new_settings.get("subagent_max_turns") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.subagent_max_turns = max(1, min(100, int(new_settings["subagent_max_turns"])))
        if new_settings.get("subagent_max_depth") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.subagent_max_depth = max(0, min(5, int(new_settings["subagent_max_depth"])))
        if new_settings.get("subagent_max_summary_chars") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.subagent_max_summary_chars = max(500, min(32000, int(new_settings["subagent_max_summary_chars"])))
        if new_settings.get("subagent_timeout_seconds") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.subagent_timeout_seconds = max(0.0, min(1800.0, float(new_settings["subagent_timeout_seconds"])))
        prof_cm = ""
        if cfg.profile_name and isinstance(new_settings.get("profiles"), dict):
            prof_obj = new_settings["profiles"].get(cfg.profile_name)
            if isinstance(prof_obj, dict):
                prof_cm = str(prof_obj.get("compact_model") or "").strip()
        cfg.compact_model = prof_cm or str(new_settings.get("compact_model") or "").strip()
        cfg.subagent_model = str(new_settings.get("subagent_model") or "").strip()
        if "subagent_reasoning_effort" in new_settings:
            se = str(new_settings.get("subagent_reasoning_effort") or "").strip().lower()
            if se in ("auto", "off", "low", "medium", "high"):
                cfg.subagent_reasoning_effort = se
        cfg.aux_model = str(new_settings.get("aux_model") or "").strip()
        if new_settings.get("turn_cost_limit_usd") is not None:
            with contextlib.suppress(TypeError, ValueError):
                cfg.turn_cost_limit_usd = max(0.0, min(1000.0, float(new_settings["turn_cost_limit_usd"])))
        with contextlib.suppress(Exception):
            self._refresh_system_prompt()
        self.send({"type": "cockpit", **self._cockpit_snapshot()})

    def apply_plugin_config(self, name: str, plugin_cfg: dict[str, Any]) -> bool:
        """Update one plugin's config dict and hot-reload it in-place if active."""
        plugins_cfg = self.settings.setdefault("plugins", {})
        cfg_map = plugins_cfg.setdefault("config", {})
        if plugin_cfg:
            cfg_map[name] = dict(plugin_cfg)
        else:
            cfg_map.pop(name, None)
        agent_cfg_map = self.agent.config.plugins.setdefault("config", {})
        if plugin_cfg:
            agent_cfg_map[name] = dict(plugin_cfg)
        else:
            agent_cfg_map.pop(name, None)

        was_enabled = any(p["name"] == name and p["enabled"] for p in self.agent.plugins_state())
        reloaded = False
        eff_busy = self.busy or (self.managed is not None and self.managed.busy)
        if was_enabled and not eff_busy:
            self.agent.unmount_plugin(name)
            ok, msg = self.agent.mount_plugin(name)
            if not ok:
                self.send({"type": "notice", "message": f"Reload {name}: {msg}", "level": "warn"})
            reloaded = ok
        self.send(self._plugins_frame(self.agent))
        self.send({"type": "tools", "tools": self.agent.tools_state()})
        self.send({"type": "skills", "skills": self.agent.skills_state()})
        self.send({"type": "commands", "commands": self._commands_data()})
        self._send_panels()
        self.send({"type": "cockpit", **self._cockpit_snapshot()})
        return reloaded

    def _sandbox_status_data(self) -> dict[str, Any]:
        from ..sandbox import resolve_backend

        sbx = self.agent.config.sandbox.normalized()
        active = resolve_backend(sbx)
        return {
            **sbx.to_dict(),
            "active_backend": active.name,
            "recent_blocks": list(getattr(self.agent, "recent_sandbox_blocks", [])[-10:]),
        }

    def _profile_data(self, snap: CatalogSnapshot | None = None) -> dict[str, Any]:
        c = self.agent.config
        snap = snap if snap is not None else self._catalog_snapshot()
        model_ids, model_catalog, models_meta = _compose_models(
            snap,
            c.model,
            ttl_seconds=self.catalog.ttl_seconds,
            profile_models=_active_profile_models(self.settings, c.profile_name),
        )
        from ..config import effective_permission_cap, normalize_risk_tier
        rt = normalize_risk_tier(getattr(c, "risk_tier", "standard"))
        cap = effective_permission_cap(rt, getattr(c, "permission_mode_cap", ""))
        return {
            "profile": c.profile_name, "provider": c.provider.value, "model": c.model,
            "base_url": c.base_url or "", "mode": c.permission_mode.value,
            "risk_tier": rt,
            "permission_mode_cap": cap,
            "reasoning_effort": c.reasoning_effort,
            "api_key_configured": bool(c.api_key),
            "models": model_ids, "model_catalog": model_catalog,
            "models_meta": models_meta, "user": _current_user(),
            "sandbox": self._sandbox_status_data(),
            "profiles": sorted(
                k for k, v in (self.settings.get("profiles") or {}).items()
                if not is_example_profile(k, v)
            ),
        }

    def _workspace_data(self) -> dict[str, Any]:
        from ..config import effective_permission_cap, normalize_risk_tier
        rt = normalize_risk_tier(getattr(self.agent.config, "risk_tier", "standard"))
        cap = effective_permission_cap(rt, getattr(self.agent.config, "permission_mode_cap", ""))
        return {
            "cwd": self.workspace,
            "connection_id": self.connection_id,
            "fresh": not self.busy and not self.managed and not self.agent.context.messages,
            "session_id": self.store.id if self.store else "",
            "name": os.path.basename(self.workspace) or self.workspace,
            "risk_tier": rt,
            "permission_mode_cap": cap,
            "ui_state": dict(self._ws_ui_state),
        }


def _workspace_states_file() -> Path:
    return Path.home() / ".codelet" / "workspace_states.json"


def _workspace_state_key(workspace: str) -> str:
    if workspace == "__defaults__":
        return "__defaults__"
    try:
        norm = str(Path(workspace).resolve())
    except OSError:
        norm = workspace or ""
    return os.path.normcase(os.path.normpath(norm))


def _load_workspace_state(workspace: str) -> dict[str, Any]:
    path = _workspace_states_file()
    if not path.is_file():
        return {}
    try:
        all_states = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(all_states, dict):
            return {}
        entry = all_states.get(_workspace_state_key(workspace))
        return dict(entry) if isinstance(entry, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_workspace_state(workspace: str, patch: dict[str, Any]) -> dict[str, Any]:
    path = _workspace_states_file()
    key = _workspace_state_key(workspace)
    all_states: dict[str, Any] = {}
    if path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                all_states = parsed
    entry = dict(all_states.get(key) or {}) if isinstance(all_states.get(key), dict) else {}
    for k, v in patch.items():
        if k == "ui" and isinstance(v, dict):
            cur_ui = dict(entry.get("ui") or {}) if isinstance(entry.get("ui"), dict) else {}
            for uk, uv in v.items():
                if isinstance(uv, dict) and isinstance(cur_ui.get(uk), dict):
                    merged = dict(cur_ui[uk])
                    merged.update(uv)
                    cur_ui[uk] = merged
                else:
                    cur_ui[uk] = uv
            entry["ui"] = cur_ui
        else:
            entry[k] = v
    all_states[key] = entry
    with contextlib.suppress(OSError):
        _atomic_write_json(path, all_states)
    return entry


def _resolve_plugins_enabled(
    ws_state: dict[str, Any],
    base_enabled: list[str] | None,
    *,
    global_defaults: dict[str, Any] | None = None,
) -> list[str] | None:
    """Resolve effective `plugins.enabled` for a workspace.

    Precedence:
      1. Explicit per-workspace `plugins_enabled` list (including `[]` so an
         explicitly cleared workspace stays cleared).
      2. Explicit `settings.json` `plugins.enabled` list (`base_enabled`).
      3. Global built-in plugin defaults saved under `__defaults__.plugins_enabled`
         so entering a new/unseen workspace inherits built-in plugins instead of
         dropping all built-ins to OFF.
      4. `None` (no allowlist configured yet).
    """
    ws_enabled = ws_state.get("plugins_enabled")
    if isinstance(ws_enabled, list):
        return [str(x) for x in ws_enabled if x]
    if base_enabled is not None:
        return [str(x) for x in base_enabled if x]
    defaults = global_defaults if global_defaults is not None else _load_workspace_state("__defaults__")
    def_enabled = defaults.get("plugins_enabled")
    if isinstance(def_enabled, list):
        from ..plugins.loader import _BUILTIN
        return [str(x) for x in def_enabled if str(x) in _BUILTIN]
    return None


def _load_last_session_id() -> tuple[str | None, bool]:
    """Return `(last_session_id, has_explicit_record)` persisted across restarts."""
    path = _workspace_states_file()
    if not path.is_file():
        return None, False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            return None, False
        g = parsed.get("__global__")
        if not isinstance(g, dict) or "last_session_id" not in g:
            return None, False
        raw = g.get("last_session_id")
        return (str(raw).strip() or None) if raw is not None else None, True
    except (OSError, json.JSONDecodeError):
        return None, False


def _save_last_session_id(session_id: str | None) -> None:
    path = _workspace_states_file()
    all_states: dict[str, Any] = {}
    if path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                all_states = parsed
    g = dict(all_states.get("__global__") or {}) if isinstance(all_states.get("__global__"), dict) else {}
    g["last_session_id"] = (session_id.strip() or None) if isinstance(session_id, str) else None
    all_states["__global__"] = g
    with contextlib.suppress(OSError):
        _atomic_write_json(path, all_states)


_JSON_WRITE_LOCK = threading.RLock()


def _atomic_write_json(path: Path, data: Any) -> None:
    """Thread-safe atomic JSON write via unique temp file + Windows-safe retry replace."""
    from ..persistence.session import _replace_with_retry
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with _JSON_WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            _replace_with_retry(tmp_name, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise


def _mask_secret(secret: str | None) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return f"{s[:3]}••••{s[-4:]}"


def _user_settings_file() -> Path:
    return Path.home() / ".codelet" / "settings.json"


def _read_user_settings_raw() -> dict[str, Any]:
    path = _user_settings_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_user_settings_raw(data: dict[str, Any]) -> None:
    _atomic_write_json(_user_settings_file(), data)


def _current_user() -> str:
    """The signed-in user shown in the GUI. For now a default / env override;
    a real login flow can replace this (e.g. per-connection identity)."""
    env_user = (os.environ.get("CODELET_USER") or "").strip()
    if env_user:
        return env_user
    try:
        os_user = (getpass.getuser() or "").strip()
        if os_user:
            return os_user
    except Exception:
        pass
    return "user"


def _list_drives() -> list[str]:
    """Available drive roots (Windows: C:\\, D:\\, ...; POSIX: /)."""
    if os.name != "nt":
        return ["/"]
    import string
    return [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]


def _image_block(path: str) -> dict[str, Any] | None:
    """Read an image file into an Anthropic-shaped base64 image content block.
    Returns None if it can't be read (falls back to a path note)."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    media = mimetypes.guess_type(path)[0] or "image/png"
    if not media.startswith("image/"):
        return None
    return {"type": "image", "source": {
        "type": "base64", "media_type": media,
        "data": base64.b64encode(data).decode("ascii"),
    }}


def _btw_file_excerpt(path: str, max_chars: int = 12_000) -> str:
    """Read a bounded text excerpt of a non-image attachment for `/btw` (which has tools=[])."""
    p = Path(path)
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            raw = fh.read(max_chars * 4 + 1024)
    except OSError as exc:
        return f"[unable to read file: {exc}]"
    if b"\x00" in raw[:4096]:
        return f"[binary file: {p.name}, {size:,} bytes]"
    text = raw.decode("utf-8", errors="replace")
    if len(text) > max_chars or size > len(raw):
        return text[:max_chars] + f"\n… (truncated; total {size:,} bytes)"
    return text


def _clean_generated_title(raw: str, limit: int = 36) -> str:
    """Normalize LLM-generated session titles into a single clean line."""
    if not raw:
        return ""
    line = ""
    for part in raw.splitlines():
        s = part.strip()
        if s:
            line = s
            break
    if not line:
        return ""
    # Strip common prefixes/markdown/quotes
    line = line.lstrip("#*-•> ").strip()
    for prefix in ("标题：", "标题:", "Title:", "title:"):
        if line.startswith(prefix):
            line = line[len(prefix):].strip()
    line = line.strip(" \t\"'“”‘’`《》【】[]")
    line = line.rstrip("。.!！?？;；:：")
    line = " ".join(line.split())
    if not line:
        return ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def create_app(
    *,
    catalog: ModelCatalog | None = None,
    auto_refresh: bool | None = None,
    desktop_token: str | None = None,
) -> FastAPI:
    load_env_files()
    settings = load_settings(user_path=_user_settings_file())
    model_catalog = catalog or ModelCatalog(ttl_seconds=resolve_ttl_seconds(settings))
    token = (desktop_token or "").strip() or None

    if auto_refresh is None:
        env_flag = os.environ.get("LLM_MODELS_AUTO_REFRESH", "").strip().lower()
        if env_flag in ("0", "false", "no", "off"):
            auto_refresh_enabled = False
        else:
            auto_refresh_enabled = bool(settings.get("models_auto_refresh", True))
    else:
        auto_refresh_enabled = auto_refresh

    connections: set[Connection] = set()
    receipts: OrderedDict[tuple[str, str], None] = OrderedDict()
    event_subscribers: list[Any] = []

    def _emit_event(event: dict[str, Any]) -> None:
        payload = {"ts": time.time(), **event}
        for cb in list(event_subscribers):
            with contextlib.suppress(Exception):
                cb(payload)

    def _subscribe_events(cb: Any) -> Any:
        if cb not in event_subscribers:
            event_subscribers.append(cb)
        def _unsub() -> None:
            with contextlib.suppress(ValueError):
                event_subscribers.remove(cb)
        return _unsub

    def _broadcast(frame: dict[str, Any]) -> None:
        for c in list(connections):
            with contextlib.suppress(Exception):
                c.send(frame)

    def _managed_agent(*, workspace: Path, mode: str, sink: Any, session: Any) -> AgentLoop:
        """Build the AgentLoop for a managed session in `workspace`, honouring that
        workspace's model / effort / plugin choices like a normal session would."""
        ws_state = _load_workspace_state(str(workspace))
        defaults = _load_workspace_state("__defaults__")
        cfg_settings = dict(settings)
        raw_plugins = dict(settings.get("plugins") or {})
        base_en = raw_plugins.get("enabled")
        resolved_en = _resolve_plugins_enabled(
            ws_state,
            list(base_en) if isinstance(base_en, list) else None,
            global_defaults=defaults,
        )
        if resolved_en is not None:
            raw_plugins["enabled"] = resolved_en
        cfg_settings["plugins"] = raw_plugins
        model = ws_state.get("model") or defaults.get("model") or None
        effort = ws_state.get("reasoning_effort") or defaults.get("reasoning_effort") or "auto"
        valid_mode = mode if mode in ("normal", "ask", "plan", "auto") else "auto"
        ns = SimpleNamespace(profile=None, provider=None, model=model, base_url=None, api_key=None,
                             mode=valid_mode, effort=effort, max_turns=None, no_stream=False)
        config = _build_config(ns, cfg_settings)
        import io as _io
        from rich.console import Console
        quiet = Console(file=_io.StringIO())
        def _managed_mode_sync(new_mode: str, _source: str, _s=session) -> None:
            m = (new_mode or "").strip().lower()
            if m in ("normal", "ask", "auto", "plan"):
                _s.mode = m
                _s.manager.changed()

        agent = AgentLoop(config=config, console=quiet, sink=sink,
                          confirm_callback=session.confirm, ask_user_callback=session.ask_user,
                          plan_approval_callback=session.approve_plan,
                          on_mode_change=_managed_mode_sync,
                          skill_index=load_skills(), workspace=workspace)
        for tname in ws_state.get("disabled_tools") or []:
            if isinstance(tname, str) and tname:
                agent.set_tool_enabled(tname, False)
        for sname in ws_state.get("disabled_skills") or []:
            if isinstance(sname, str) and sname:
                agent.set_skill_enabled(sname, False)
        snap = model_catalog.get_cached(config.base_url, provider=config.provider.value)
        raw_ctx_ov = ws_state.get("context_window_override")
        if raw_ctx_ov is None:
            raw_ctx_ov = defaults.get("context_window_override")
        try:
            ctx_ov = int(raw_ctx_ov) if raw_ctx_ov is not None else 0
        except (TypeError, ValueError):
            ctx_ov = 0
        if snap.models:
            merged = snap.pricing_map()
            merged.update(settings.get("pricing") or {})
            agent.telemetry.update_pricing(merged)
            info = snap.get(config.model)
            if ctx_ov <= 0 and info and info.context_length:
                config.context_window = info.context_length
        if ctx_ov > 0:
            config.context_window = max(4096, ctx_ov)
        with contextlib.suppress(RuntimeError):
            agent.bind_event_loop(asyncio.get_running_loop())
        agent.prompt_submitter = lambda text, source: session.submit(text, source=source)
        agent.plugin_event_sink = lambda frame: sink.emit(frame, record=False)
        return agent

    def _images_for(atts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        blocks = []
        for a in atts:
            b = _image_block(str(a.get("path") or ""))
            if b is not None:
                blocks.append(b)
        return blocks

    managed = ManagedSessionManager(
        _managed_agent,
        broadcast=_broadcast,
        images_for=_images_for,
        on_event=_emit_event,
    )
    from ..autonomy import GoalRunManager, WatcherManager
    goal_mgr = GoalRunManager(managed)

    def _watcher_get_client() -> Any:
        for conn in list(connections):
            if getattr(conn, "agent", None) is not None and getattr(conn.agent, "client", None) is not None:
                return conn.agent.client
        return None

    def _watcher_get_workspace() -> str:
        for conn in list(connections):
            if getattr(conn, "workspace", None):
                return conn.workspace
        return os.getcwd()

    shared_bg_registry: dict[str, _BgSession] = {}

    def _persist_sandbox_domains(domains: list[str]) -> None:
        from ..config import SandboxConfig
        user_raw = _read_user_settings_raw()
        sbx_raw = SandboxConfig.from_dict(user_raw.get("sandbox") or settings.get("sandbox")).to_dict()
        cur = [str(d).strip().lower() for d in (sbx_raw.get("allowed_domains") or []) if str(d).strip()]
        changed = False
        for d in domains:
            ds = str(d or "").strip().lower()
            if ds and ds not in cur:
                cur.append(ds)
                changed = True
        if not changed:
            return
        sbx_raw["allowed_domains"] = cur
        user_raw["sandbox"] = sbx_raw
        with contextlib.suppress(Exception):
            _write_user_settings_raw(user_raw)
        settings["sandbox"] = dict(sbx_raw)
        for c in list(connections):
            if getattr(c, "settings", None) is not None and c.settings is not settings:
                c.settings["sandbox"] = dict(sbx_raw)
            if getattr(c, "agent", None) is not None and getattr(c.agent.config, "sandbox", None) is not None:
                for ds in cur:
                    if ds not in c.agent.config.sandbox.allowed_domains:
                        c.agent.config.sandbox.allowed_domains.append(ds)
                c.send({"type": "sandbox_status", **c._sandbox_status_data()})

    from ..plugins.builtin.cockpit import CockpitStore as _SharedCockpitStore
    shared_cockpit_store = _SharedCockpitStore()

    def _record_watcher_usage(model_name: str, usage: dict[str, Any]) -> None:
        from ..telemetry import Telemetry
        t_tmp = Telemetry()
        t_tmp.record_aux(model_name, usage, "watcher_triage")
        if t_tmp.aux:
            a_rec = t_tmp.aux[-1]
            shared_cockpit_store.record({
                "model": model_name,
                "input_tokens": a_rec.input_tokens,
                "output_tokens": a_rec.output_tokens,
                "cache_read_tokens": a_rec.cache_read_tokens,
                "cache_write_tokens": a_rec.cache_write_tokens,
                "cost_usd": a_rec.cost_usd,
                "cost_source": a_rec.cost_source,
                "cache_reported": a_rec.cache_reported,
                "kind": a_rec.kind,
                "source": "watcher_triage",
            })

    watcher_mgr = WatcherManager(
        broadcast=_broadcast,
        get_config=lambda: _default_config(),
        get_workspace=_watcher_get_workspace,
        get_client=_watcher_get_client,
        on_usage=_record_watcher_usage,
    )
    pending_reflections: list[dict[str, Any]] = []

    def _plugin_enabled_in(name: str, ws_path: Path) -> bool:
        from ..plugins.loader import _BUILTIN
        lst = _load_workspace_state(str(ws_path)).get("plugins_enabled")
        if isinstance(lst, list):
            return name in lst
        base = (settings.get("plugins") or {}).get("enabled")
        if base is not None:
            return name in base
        if name in _BUILTIN:
            def_lst = _load_workspace_state("__defaults__").get("plugins_enabled")
            if isinstance(def_lst, list):
                return name in def_lst
        return True

    def _app_config_for(name: str, plugin: Any) -> dict[str, Any]:
        from ..plugins.loader import _schema_for, secret_fields
        schema = _schema_for(name, plugin)
        hidden = set(secret_fields(schema))
        cfg = {f["key"]: f["default"] for f in schema if f.get("type") != "secret" and f.get("default") is not None}
        saved = ((settings.get("plugins") or {}).get("config") or {}).get(name) or {}
        cfg.update({k: v for k, v in saved.items() if k not in hidden})
        return cfg

    app_plugins = AppPluginHost(managed, broadcast=_broadcast, is_enabled=_plugin_enabled_in,
                                config_for=_app_config_for)
    set_app_host(app_plugins)

    def _default_config():
        ns = SimpleNamespace(profile=None, provider=None, model=None, base_url=None,
                             api_key=None, mode="ask", max_turns=None, no_stream=False)
        return _build_config(ns, settings)

    async def _periodic_refresh_loop() -> None:
        """Periodically refresh expired model catalogs while the server is running."""
        interval = max(60, min(model_catalog.ttl_seconds or 3600, 3600))
        while True:
            try:
                targets: dict[str, tuple[str | None, str | None, str]] = {}
                c = _default_config()
                if _can_fetch_models(c.base_url, c.api_key, c.provider.value):
                    key = normalize_base_url(c.base_url, provider=c.provider.value)
                    targets[key] = (c.base_url, c.api_key, c.provider.value)
                for conn in list(connections):
                    cc = conn.agent.config
                    if _can_fetch_models(cc.base_url, cc.api_key, cc.provider.value):
                        key = normalize_base_url(cc.base_url, provider=cc.provider.value)
                        targets[key] = (cc.base_url, cc.api_key, cc.provider.value)

                for key, (base_url, api_key, provider) in targets.items():
                    if not model_catalog.needs_refresh(base_url, provider=provider):
                        continue
                    snap = await model_catalog.arefresh(
                        base_url, api_key, provider=provider, force=False
                    )
                    if snap.source == "remote" and snap.models:
                        for conn in list(connections):
                            cc = conn.agent.config
                            if normalize_base_url(cc.base_url, provider=cc.provider.value) == key:
                                conn._apply_catalog_metadata(snap)
                                conn.send({"type": "profile", **conn._profile_data(snap)})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(interval)

    from ..scheduler import (
        UserScheduler,
        collect_upcoming_wake_targets,
        compute_next_wake_time,
        sync_windows_wake_task,
    )
    user_scheduler = UserScheduler()
    _wake_sync_lock = threading.Lock()
    _wake_sync_state: dict[str, Any] = {"sig": None, "plugins_restored": False}

    def _sync_windows_wake(*, enabled_override: bool | None = None, force: bool = False) -> dict[str, Any]:
        with _wake_sync_lock:
            enabled = bool(settings.get("windows_wake", False)) if enabled_override is None else bool(enabled_override)
            user_jobs = user_scheduler.list_jobs()
            plugin_jobs = app_plugins.collect_schedule_views()
            targets = collect_upcoming_wake_targets(
                user_jobs if enabled else [],
                plugin_jobs if enabled else [],
            )
            next_wake = compute_next_wake_time(targets) if enabled else None
            sig = (
                enabled,
                int(next_wake) if next_wake is not None else None,
                tuple((t["id"], int(t["next_run_at"])) for t in targets),
            )
            if not force and _wake_sync_state["sig"] == sig:
                return {"ok": True, "skipped": True, "next_wake_at": next_wake, "target_count": len(targets)}
            res = sync_windows_wake_task(
                enabled,
                user_jobs=user_jobs,
                plugin_jobs=plugin_jobs,
            )
            if res.get("ok"):
                _wake_sync_state["sig"] = sig
            return res

    def _broadcast_all(frame: dict[str, Any]) -> None:
        for conn in list(connections):
            with contextlib.suppress(Exception):
                conn.send(frame)

    def _fire_user_schedule(job: Any) -> None:
        ws_dir = Path(job.workspace).expanduser() if job.workspace else Path.cwd()
        if not ws_dir.is_dir():
            raise ValueError(f"Scheduled workspace unavailable: {ws_dir}")
        ms = managed.ensure(
            "scheduler",
            job.id,
            workspace=ws_dir,
            title=f"⏰ {job.name}",
            mode=job.mode or "auto",
        )
        if ms.workspace.resolve() != ws_dir.resolve():
            raise ValueError("Schedule workspace changed; create a new schedule for this workspace")
        run_number = job.run_count

        def report(state: str, error: str) -> None:
            user_scheduler.mark_status(job.id, state, run_count=run_number, error=error)
            _broadcast_all({"type": "schedules_changed"})

        ms._note(f"定时任务触发：{job.name} (#{run_number})", "info", "scheduler")
        try:
            ms.submit(job.prompt, source=f"schedule:{job.id}", on_status=report)
        except asyncio.QueueFull:
            return  # _enqueue already reported the failed admission

    user_scheduler.set_on_fire(_fire_user_schedule)

    async def _user_scheduler_loop() -> None:
        while True:
            try:
                user_scheduler.load()
                user_scheduler.tick()
                if _wake_sync_state["plugins_restored"] and bool(settings.get("windows_wake", False)):
                    await asyncio.to_thread(_sync_windows_wake)
            except Exception as exc:
                print(f"[scheduler] tick error: {exc}", file=sys.stderr)
            await asyncio.sleep(15)

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI):
        managed.bind(asyncio.get_running_loop())
        set_app_host(app_plugins)

        async def _restore_app_plugins_bg() -> None:
            try:
                restored = await asyncio.to_thread(app_plugins.restore)
                if restored:
                    print(f"[plugin] app scope restored: {', '.join(restored)}", file=sys.stderr)
                    for c in list(connections):
                        c.send({
                            "type": "sessions_changed",
                            "active_session_id": c.store.id if c.store is not None else None,
                            "running_sessions": c._running_session_ids(),
                        })
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[plugin] app scope restore failed: {exc}", file=sys.stderr)
            finally:
                _wake_sync_state["plugins_restored"] = True
                if bool(settings.get("windows_wake", False)):
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(_sync_windows_wake, force=True)

        async def _warm_sandbox_cache_bg() -> None:
            with contextlib.suppress(Exception):
                from ..config import SandboxConfig
                from ..sandbox import detect_available_backends
                sbx_cfg = SandboxConfig.from_dict(settings.get("sandbox"))
                await asyncio.to_thread(detect_available_backends, sbx_cfg)

        async def _warm_llm_sdk_bg() -> None:
            with contextlib.suppress(Exception):
                prof = resolve_profile(settings, None)
                await asyncio.to_thread(warm_provider_sdk, prof.get("provider"))

        restore_task: asyncio.Task[None] = asyncio.create_task(_restore_app_plugins_bg())
        warm_sbx_task: asyncio.Task[None] = asyncio.create_task(_warm_sandbox_cache_bg())
        warm_sdk_task: asyncio.Task[None] = asyncio.create_task(_warm_llm_sdk_bg())
        watcher_mgr.start()
        task: asyncio.Task[None] | None = None
        if auto_refresh_enabled:
            task = asyncio.create_task(_periodic_refresh_loop())
        sched_task: asyncio.Task[None] = asyncio.create_task(_user_scheduler_loop())
        try:
            yield
        finally:
            for bg_t in (restore_task, warm_sbx_task, warm_sdk_task, sched_task):
                bg_t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await bg_t
            with contextlib.suppress(Exception):
                watcher_mgr.stop()
            with contextlib.suppress(Exception):
                app_plugins.shutdown()
            with contextlib.suppress(Exception):
                managed.shutdown()
            if get_app_host() is app_plugins:
                set_app_host(None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    def _token_ok(candidate: str | None) -> bool:
        if not token:
            return True
        if not candidate:
            return False
        return hmac.compare_digest(candidate, token)

    app = FastAPI(title="codelet", lifespan=_lifespan)
    app.state.managed = managed
    app.state.app_plugins = app_plugins
    app.state.settings = settings
    app.state.catalog = model_catalog
    app.state.desktop_token = token

    _SESSION_AGNOSTIC_GET_PATHS = frozenset({
        "/api/sessions",
        "/api/settings",
        "/api/health",
        "/api/models",
        "/api/skills",
        "/api/commands",
        "/api/schedules",
        "/api/panels",
    })

    @app.middleware("http")
    async def _no_cache_ui_assets(request: Request, call_next: Any) -> Any:
        # Localhost serves UI assets in <1ms; disabling HTTP disk caching ensures
        # Electron/browser upgrades on the same fixed port never render stale HTML/JS.
        connection_id = request.headers.get("x-codelet-connection")
        sid = request.headers.get("x-codelet-session")
        viewer = next((c for c in connections if c.connection_id == connection_id), None)
        is_global_read = request.method == "GET" and request.url.path in _SESSION_AGNOSTIC_GET_PATHS
        if connection_id and not is_global_read and (not viewer or (sid and (not viewer.store or viewer.store.id != sid))):
            return JSONResponse({"detail": "Conversation changed, retry in the original tab"}, status_code=409)
        if not viewer and len(connections) == 1:
            viewer = next(iter(connections))
        if not viewer and (connections or sid) and request.url.path == "/api/upload":
            return JSONResponse({"detail": "Upload needs a target workspace"}, status_code=409)
        if request.url.path.startswith("/api/storage"):
            if not viewer or not connection_id or not sid:
                return JSONResponse({"detail": "Select an active workspace"}, status_code=409)
            request.state.upload_owners = {c.connection_id for c in connections}
        with _ws.use(Path(viewer.workspace) if viewer else Path.cwd()):
            request.state.viewer = viewer
            resp = await call_next(request)
        path = request.url.path
        if path == "/":
            resp.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/"):
            # Allow browser/Electron ETag conditional revalidation (304 Not Modified)
            # instead of re-sending ~1MB of static assets on every launch while still
            # guaranteeing zero stale upgrades.
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    # Registered AFTER `_no_cache_ui_assets` because Starlette wraps `@app.middleware`
    # LIFO — so desktop token authentication runs outermost BEFORE any route/header logic.
    if token:
        @app.middleware("http")
        async def _desktop_auth_middleware(request: Request, call_next: Any) -> Any:
            path = request.url.path
            if path in ("/", "/api/health") or path.startswith("/static/"):
                return await call_next(request)
            candidate = (
                request.cookies.get(DESKTOP_COOKIE)
                or request.headers.get("x-codelet-token")
                or request.query_params.get("desktop_token")
            )
            if not _token_ok(candidate):
                return JSONResponse({"detail": "desktop token required"}, status_code=403)
            return await call_next(request)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "pid": os.getpid(),
            "cwd": os.getcwd(),
            "desktop": bool(token),
        }

    @app.get("/")
    def index(request: Request) -> Any:
        if token:
            q_tok = request.query_params.get("desktop_token")
            if q_tok and _token_ok(q_tok):
                resp = RedirectResponse(url="/", status_code=302)
                resp.set_cookie(
                    key=DESKTOP_COOKIE,
                    value=token,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
                return resp
            if not _token_ok(request.cookies.get(DESKTOP_COOKIE)):
                return JSONResponse({"detail": "desktop token required"}, status_code=403)
        return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/api/profile")
    def api_profile(request: Request) -> dict[str, Any]:
        viewer = request.state.viewer
        c = viewer.agent.config if viewer else _default_config()
        snap = model_catalog.get_cached(c.base_url, provider=c.provider.value)
        model_ids, model_entries, models_meta = _compose_models(
            snap,
            c.model,
            ttl_seconds=model_catalog.ttl_seconds,
            profile_models=_active_profile_models(settings, c.profile_name),
        )
        return {
            "profile": c.profile_name, "provider": c.provider.value, "model": c.model,
            "base_url": c.base_url or "", "mode": c.permission_mode.value,
            "api_key_configured": bool(c.api_key),
            "models": model_ids, "model_catalog": model_entries,
            "models_meta": models_meta, "user": _current_user(),
            "profiles": sorted(
                k for k, v in (settings.get("profiles") or {}).items()
                if not is_example_profile(k, v)
            ),
        }

    def _plugins_settings_view() -> list[dict[str, Any]]:
        for conn in list(connections):
            return conn.agent.plugins_state()
        from ..plugins.loader import apply_plugins, list_available_plugins
        from ..tools.base import ToolRegistry
        reg = ToolRegistry.default()
        eff_plugins = dict(settings.get("plugins") or {})
        ws_state = _load_workspace_state(str(_ws.current()))
        base_en = eff_plugins.get("enabled")
        resolved_en = _resolve_plugins_enabled(
            ws_state,
            list(base_en) if isinstance(base_en, list) else None,
        )
        if resolved_en is not None:
            eff_plugins["enabled"] = resolved_en
        applied = None
        with contextlib.suppress(Exception):
            applied = apply_plugins(reg, eff_plugins)
        try:
            return list_available_plugins(eff_plugins, applied=applied)
        finally:
            if applied is not None:
                with contextlib.suppress(Exception):
                    applied.dispose_all(reg)

    def _settings_view() -> dict[str, Any]:
        c = _default_config()
        prof_res = resolve_profile(settings, None)
        raw_profiles = settings.get("profiles") or {}
        profiles_out: dict[str, dict[str, Any]] = {}
        for pname, pentry in raw_profiles.items():
            if not isinstance(pentry, dict) or is_example_profile(pname, pentry):
                continue
            r = resolve_profile(settings, pname)
            profiles_out[pname] = {
                "name": pname,
                "provider": r.get("provider") or "openai",
                "base_url": r.get("base_url") or "",
                "model": r.get("model") or "",
                "api_key_env": r.get("api_key_env") or "LLM_API_KEY",
                "api_key_configured": bool(r.get("api_key")),
                "api_key_preview": _mask_secret(r.get("api_key")),
                "models": _normalize_profile_models(pentry.get("models")),
                "cost_source": r.get("cost_source") or "auto",
            }
        active_name = prof_res.get("name") or "default"
        if active_name not in profiles_out:
            profiles_out[active_name] = {
                "name": active_name,
                "provider": prof_res.get("provider") or "openai",
                "base_url": prof_res.get("base_url") or "",
                "model": prof_res.get("model") or c.model or "",
                "api_key_env": prof_res.get("api_key_env") or "LLM_API_KEY",
                "api_key_configured": bool(prof_res.get("api_key")),
                "api_key_preview": _mask_secret(prof_res.get("api_key")),
                "models": [],
                "cost_source": prof_res.get("cost_source") or "auto",
            }
        cb_raw = str(settings.get("close_behavior") or "ask").strip().lower()
        close_behavior = cb_raw if cb_raw in ("ask", "tray", "quit") else "ask"
        lang_raw = str(settings.get("language") or "zh").strip().lower()
        language = lang_raw if lang_raw in ("zh", "en") else "zh"
        qmb_raw = str(settings.get("queued_message_behavior") or "queue").strip().lower()
        queued_message_behavior = qmb_raw if qmb_raw in ("queue", "immediate") else "queue"
        pal_raw = str(settings.get("color_palette") or "warm").strip().lower()
        color_palette = pal_raw if pal_raw in ("warm", "indigo", "nordic", "sage") else "warm"
        general_view = {
            "language": language,
            "color_palette": color_palette,
            "close_behavior": close_behavior,
            "queued_message_behavior": queued_message_behavior,
            "max_turns": int(settings.get("max_turns") or c.max_turns),
            "auto_continue": bool(settings.get("auto_continue"))
            if isinstance(settings.get("auto_continue"), bool) else bool(c.auto_continue),
            "auto_continue_max": int(
                settings.get("auto_continue_max")
                if settings.get("auto_continue_max") is not None
                else c.auto_continue_max
            ),
            "max_tokens": int(settings.get("max_tokens") or c.max_tokens),
            "context_window": int(settings.get("context_window") or c.context_window),
            "compact_threshold_ratio": float(
                settings.get("compact_threshold_ratio")
                if settings.get("compact_threshold_ratio") is not None
                else c.compact_threshold_ratio
            ),
            "compact_keep_recent": int(settings.get("compact_keep_recent") or c.compact_keep_recent),
            "compact_keep_recent_tokens": int(
                settings.get("compact_keep_recent_tokens")
                if settings.get("compact_keep_recent_tokens") is not None
                else c.compact_keep_recent_tokens
            ),
            "compact_clear_max_tokens": int(
                settings.get("compact_clear_max_tokens")
                if settings.get("compact_clear_max_tokens") is not None
                else c.compact_clear_max_tokens
            ),
            "max_context_messages": int(settings.get("max_context_messages") or c.max_context_messages),
            "subagent_max_turns": int(settings.get("subagent_max_turns") or c.subagent_max_turns),
            "subagent_max_depth": int(
                settings.get("subagent_max_depth")
                if settings.get("subagent_max_depth") is not None
                else c.subagent_max_depth
            ),
            "subagent_max_summary_chars": int(
                settings.get("subagent_max_summary_chars") or c.subagent_max_summary_chars
            ),
            "subagent_timeout_seconds": float(
                settings.get("subagent_timeout_seconds")
                if settings.get("subagent_timeout_seconds") is not None
                else c.subagent_timeout_seconds
            ),
            "compact_model": str(settings.get("compact_model") or ""),
            "subagent_model": str(settings.get("subagent_model") or ""),
            "subagent_reasoning_effort": str(
                settings.get("subagent_reasoning_effort") or c.subagent_reasoning_effort or "low"
            ),
            "aux_model": str(settings.get("aux_model") or ""),
            "turn_cost_limit_usd": float(
                settings.get("turn_cost_limit_usd")
                if settings.get("turn_cost_limit_usd") is not None
                else c.turn_cost_limit_usd
            ),
            "models_auto_refresh": bool(settings.get("models_auto_refresh", True)),
            "models_cache_ttl": int(resolve_ttl_seconds(settings)),
            "startup_view": str(settings.get("startup_view") or "last_session").strip().lower(),
            "windows_wake": bool(settings.get("windows_wake", False)),
            "input_prediction": (lambda: __import__("codelet.input_prediction", fromlist=["normalize_input_prediction_config"]).normalize_input_prediction_config(settings.get("input_prediction")))(),
        }
        def _decision_model_view() -> dict[str, Any]:
            from ..llm.decision import normalize_decision_config, resolve_decision_credentials
            dm = normalize_decision_config(settings.get("decision_model"))
            resolved_url, resolved_key = resolve_decision_credentials(dm, settings)
            return {
                "enabled": dm["enabled"],
                "source": dm["source"],
                "profile_name": dm["profile_name"] or active_name,
                "base_url": dm["base_url"],
                "model": dm["model"],
                "protocol": dm["protocol"],
                "timeout_s": dm["timeout_s"],
                "confidence_threshold": dm["confidence_threshold"],
                "features": dm["features"],
                "api_key_configured": bool(resolved_key),
                "api_key_preview": _mask_secret(resolved_key) if resolved_key else "",
                "resolved_base_url": resolved_url,
            }

        def _sandbox_settings_view() -> dict[str, Any]:
            from ..config import SandboxConfig
            from ..sandbox import detect_available_backends, resolve_backend

            sbx = SandboxConfig.from_dict(settings.get("sandbox"))
            return {
                **sbx.to_dict(),
                "active_backend": resolve_backend(sbx).name,
                "available_backends": detect_available_backends(sbx),
            }

        def _autonomy_settings_view() -> dict[str, Any]:
            from ..config import AutonomyConfig
            return AutonomyConfig.from_dict(settings.get("autonomy")).to_dict()

        def _web_search_settings_view() -> dict[str, Any]:
            from ..tools.web_search import web_search_settings_view
            return web_search_settings_view(settings.get("web_search"))

        return {
            "version": __version__,
            "active_profile": active_name,
            "provider": c.provider.value,
            "base_url": c.base_url or "",
            "model": c.model,
            "api_key_env": prof_res.get("api_key_env") or "LLM_API_KEY",
            "api_key_configured": bool(c.api_key),
            "api_key_preview": _mask_secret(c.api_key),
            "profiles": profiles_out,
            "general": general_view,
            "sandbox": _sandbox_settings_view(),
            "web_search": _web_search_settings_view(),
            "autonomy": _autonomy_settings_view(),
            "plugins": _plugins_settings_view(),
            "decision_model": _decision_model_view(),
            "desktop": bool(token),
        }

    @app.get("/api/settings")
    async def api_get_settings() -> dict[str, Any]:
        return await asyncio.to_thread(_settings_view)

    @app.post("/api/settings/sandbox")
    async def api_save_sandbox_settings(request: Request) -> Any:
        from ..config import SANDBOX_BACKENDS, SANDBOX_MODES, SANDBOX_NETWORK_MODES, SandboxConfig

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        if "mode" in body and str(body["mode"]).strip().lower() not in SANDBOX_MODES:
            return JSONResponse({"ok": False, "error": f"Invalid sandbox mode: {body['mode']}"}, status_code=400)
        if "backend" in body and str(body["backend"]).strip().lower() not in SANDBOX_BACKENDS:
            return JSONResponse({"ok": False, "error": f"Invalid sandbox backend: {body['backend']}"}, status_code=400)
        if "network" in body and str(body["network"]).strip().lower() not in SANDBOX_NETWORK_MODES:
            return JSONResponse({"ok": False, "error": f"Invalid sandbox network mode: {body['network']}"}, status_code=400)

        user_raw = _read_user_settings_raw()
        prev = SandboxConfig.from_dict(user_raw.get("sandbox")).to_dict()
        merged = dict(prev)
        for k in ("mode", "backend", "network", "auto_allow_in_sandbox", "allowed_domains", "excluded_commands", "extra_writable_dirs",
                  "extra_readable_dirs", "allow_sensitive_paths", "env_passthrough",
                  "memory_limit_mb", "max_processes", "docker_image", "wsl_distro"):
            if k in body and body[k] is not None:
                merged[k] = body[k]
        sbx = SandboxConfig.from_dict(merged)
        user_raw["sandbox"] = sbx.to_dict()
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings

        for conn in list(connections):
            conn.settings["sandbox"] = sbx.to_dict()
            if conn.agent is not None:
                conn.agent.config.sandbox = SandboxConfig.from_dict(sbx.to_dict())
                conn.agent.rebuild_system_prompt()
                conn.send({"type": "sandbox_status", **conn._sandbox_status_data()})
        for ms in list(managed.sessions.values()):
            ms.agent.config.sandbox = SandboxConfig.from_dict(sbx.to_dict())
            ms.agent.rebuild_system_prompt()

        return {"ok": True, **_settings_view()}

    def _active_workspace_for_api() -> str:
        return str(_ws.current())

    def _allowed_remote_workspaces() -> set[str]:
        allowed: set[str] = set()
        candidates: list[str] = [_active_workspace_for_api()]
        for c in list(connections):
            if getattr(c, "workspace", None):
                candidates.append(str(c.workspace))
        for ms in list(managed.sessions.values()):
            if getattr(ms, "workspace", None):
                candidates.append(str(ms.workspace))
        with contextlib.suppress(Exception):
            for rec in list_sessions(limit=200):
                if rec.get("workspace"):
                    candidates.append(str(rec["workspace"]))
        for raw in candidates:
            with contextlib.suppress(OSError):
                allowed.add(os.path.normcase(str(Path(raw).expanduser().resolve())))
        return allowed

    def _resolve_api_workspace(request: Request | None, workspace: str | None) -> str:
        raw = (workspace or "").strip()
        ws = raw or _active_workspace_for_api()
        if request is not None:
            remote_origin = str(request.headers.get("x-codelet-remote-origin") or "").strip()
            if remote_origin and remote_origin != "local":
                if re.search(r"(?i)quant[-_ ]?trading", ws):
                    raise HTTPException(status_code=403, detail="Remote access to protected workspace is forbidden")
                if raw:
                    try:
                        norm = os.path.normcase(str(Path(raw).expanduser().resolve()))
                    except OSError:
                        raise HTTPException(status_code=403, detail="Invalid workspace path") from None
                    if norm not in _allowed_remote_workspaces():
                        raise HTTPException(
                            status_code=403,
                            detail="Remote clients may only inspect active or registered workspaces",
                        )
        return ws

    @app.post("/api/settings/autonomy")
    async def api_save_autonomy_settings(request: Request) -> Any:
        from ..config import AutonomyConfig, SUPERVISOR_LEVELS

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        if "supervisor_level" in body and body["supervisor_level"] is not None:
            lvl = str(body["supervisor_level"]).strip().lower()
            if lvl not in SUPERVISOR_LEVELS:
                return JSONResponse({"ok": False, "error": f"Invalid supervisor_level: {lvl}"}, status_code=400)

        user_raw = _read_user_settings_raw()
        prev = AutonomyConfig.from_dict(user_raw.get("autonomy")).to_dict()
        merged = dict(prev)
        for k in prev.keys():
            if k in body and body[k] is not None:
                merged[k] = body[k]
        auto_cfg = AutonomyConfig.from_dict(merged)
        user_raw["autonomy"] = auto_cfg.to_dict()
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings

        for conn in list(connections):
            conn.settings["autonomy"] = auto_cfg.to_dict()
            if conn.agent is not None:
                conn.agent.config.autonomy = AutonomyConfig.from_dict(auto_cfg.to_dict())
                conn.send({"type": "cockpit", **conn._cockpit_snapshot()})
        for ms in list(managed.sessions.values()):
            ms.agent.config.autonomy = AutonomyConfig.from_dict(auto_cfg.to_dict())

        return {"ok": True, **_settings_view()}

    @app.get("/api/autonomy/rules")
    def api_list_autonomy_rules(request: Request, workspace: str | None = None) -> dict[str, Any]:
        from ..autonomy import ApprovalMemory
        ws = _resolve_api_workspace(request, workspace)
        return {"ok": True, "workspace": ws, "rules": ApprovalMemory().list_rules(ws)}

    @app.delete("/api/autonomy/rules/{rule_id}")
    def api_delete_autonomy_rule(rule_id: str, request: Request, workspace: str | None = None) -> Any:
        from ..autonomy import ApprovalMemory
        ws = _resolve_api_workspace(request, workspace)
        removed = ApprovalMemory().remove_rule(ws, rule_id)
        return {"ok": removed, "workspace": ws, "rules": ApprovalMemory().list_rules(ws)}

    @app.get("/api/autonomy/checkpoints")
    def api_list_autonomy_checkpoints(request: Request, workspace: str | None = None) -> dict[str, Any]:
        from ..autonomy import CheckpointManager
        ws = _resolve_api_workspace(request, workspace)
        return {"ok": True, "workspace": ws, "checkpoints": CheckpointManager().list_checkpoints(ws)}

    @app.post("/api/autonomy/checkpoints/rollback")
    async def api_rollback_autonomy_checkpoint(request: Request) -> Any:
        from ..autonomy import CheckpointManager
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict) or not str(body.get("id") or "").strip():
            return JSONResponse({"ok": False, "error": "Missing checkpoint id"}, status_code=400)
        ws = _resolve_api_workspace(request, str(body.get("workspace") or ""))
        cp_id = str(body["id"]).strip()
        ok, msg = await asyncio.to_thread(CheckpointManager().rollback, ws, cp_id)
        if ok:
            for conn in list(connections):
                if os.path.normcase(conn.workspace) == os.path.normcase(ws):
                    conn.send({"type": "notice", "level": "info", "message": f"↩ {msg}"})
        return JSONResponse(
            {"ok": ok, "message": msg, "checkpoints": CheckpointManager().list_checkpoints(ws)},
            status_code=200 if ok else 400,
        )

    @app.get("/api/autonomy/inbox")
    def api_autonomy_inbox() -> dict[str, Any]:
        pending_approvals: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        sinks = [c.sink for c in list(connections)] + [b.sink for b in list(shared_bg_registry.values())]
        for sink in sinks:
            for req_id, meta in list(sink.pending_meta.items()):
                if req_id not in seen_ids:
                    seen_ids.add(req_id)
                    pending_approvals.append(dict(meta))
        if managed is not None:
            for ms in list(managed.sessions.values()):
                for req_id, (_fut, frame) in list(ms.pending.items()):
                    if req_id not in seen_ids and frame.get("type") == "permission_request":
                        seen_ids.add(req_id)
                        pending_approvals.append({
                            **frame,
                            "session_id": ms.id,
                            "workspace": str(ms.workspace),
                            "workspace_name": Path(ms.workspace).name,
                            "managed": True,
                        })
        from ..autonomy import CheckpointManager
        ws = _active_workspace_for_api()
        return {
            "ok": True,
            "pending_approvals": pending_approvals,
            "goals": goal_mgr.list_goals()[:12],
            "watcher_alerts": list(reversed(watcher_mgr.alerts[-20:])),
            "reflections": list(reversed(pending_reflections[-12:])),
            "checkpoints": CheckpointManager().list_checkpoints(ws)[:8],
        }

    @app.get("/api/workspace/profile")
    def api_get_workspace_profile(request: Request, workspace: str | None = None) -> dict[str, Any]:
        ws = _resolve_api_workspace(request, workspace)
        st = _load_workspace_state(ws)
        prof = st.get("profile") if isinstance(st.get("profile"), dict) else {}
        return {"ok": True, "workspace": ws, "workspace_name": Path(ws).name, "profile": prof}

    @app.post("/api/workspace/profile")
    async def api_save_workspace_profile(request: Request) -> dict[str, Any]:
        body = await request.json()
        ws = _resolve_api_workspace(request, str(body.get("workspace") or ""))
        prev_st = _load_workspace_state(ws)
        prev_prof = prev_st.get("profile") if isinstance(prev_st.get("profile"), dict) else {}
        if "extra_allowed_domains" in body:
            raw_doms = body.get("extra_allowed_domains")
            if isinstance(raw_doms, str):
                doms = [x.strip().lower() for x in re.split(r"[\s,;]+", raw_doms) if x.strip()]
            elif isinstance(raw_doms, list):
                doms = [str(x).strip().lower() for x in raw_doms if str(x).strip()]
            else:
                doms = []
        else:
            doms = list(prev_prof.get("extra_allowed_domains") or [])
        sbx_mode = str(body.get("sandbox_mode") if "sandbox_mode" in body else prev_prof.get("sandbox_mode") or "").strip().lower()
        if sbx_mode not in ("", "workspace-write", "read-only", "off"):
            sbx_mode = ""
        sv_cap = str(body.get("supervisor_level_cap") if "supervisor_level_cap" in body else prev_prof.get("supervisor_level_cap") or "").strip().lower()
        if sv_cap == "aggressive":
            sv_cap = "autonomous"
        if sv_cap not in ("", "off", "conservative", "balanced", "autonomous"):
            sv_cap = ""
        tool_preset = str(body.get("tool_preset") if "tool_preset" in body else prev_prof.get("tool_preset") or "").strip().lower()
        if tool_preset not in ("", "full", "coding-minimal", "read-only"):
            tool_preset = ""

        def _parse_lines_or_list(raw_val: Any) -> list[str]:
            if isinstance(raw_val, str):
                return [x.strip() for x in re.split(r"[\r\n,]+", raw_val) if x.strip()]
            if isinstance(raw_val, list):
                return [str(x).strip() for x in raw_val if str(x).strip()]
            return []

        from ..config import PERMISSION_MODE_ORDER, RISK_TIERS
        risk_tier = str(body.get("risk_tier") if "risk_tier" in body else prev_prof.get("risk_tier") or "").strip().lower()
        if risk_tier not in ("", *RISK_TIERS):
            risk_tier = ""
        perm_cap = str(body.get("permission_mode_cap") if "permission_mode_cap" in body else prev_prof.get("permission_mode_cap") or "").strip().lower()
        if perm_cap not in ("", *PERMISSION_MODE_ORDER):
            perm_cap = ""
        prof = {
            "python_path": str(body.get("python_path") if "python_path" in body else prev_prof.get("python_path") or "").strip(),
            "verify_command": str(body.get("verify_command") if "verify_command" in body else prev_prof.get("verify_command") or "").strip(),
            "sandbox_mode": sbx_mode,
            "extra_allowed_domains": doms,
            "sandbox_excluded_commands": _parse_lines_or_list(body["sandbox_excluded_commands"]) if "sandbox_excluded_commands" in body else list(prev_prof.get("sandbox_excluded_commands") or []),
            "supervisor_level_cap": sv_cap,
            "tool_preset": tool_preset,
            "risk_tier": risk_tier,
            "permission_mode_cap": perm_cap,
            "protected_paths": _parse_lines_or_list(body["protected_paths"]) if "protected_paths" in body else list(prev_prof.get("protected_paths") or []),
            "confirm_patterns": _parse_lines_or_list(body["confirm_patterns"]) if "confirm_patterns" in body else list(prev_prof.get("confirm_patterns") or []),
            "denied_patterns": _parse_lines_or_list(body["denied_patterns"]) if "denied_patterns" in body else list(prev_prof.get("denied_patterns") or []),
            "trusted": bool(body["trusted"]) if "trusted" in body else bool(prev_prof.get("trusted", False)),
        }
        _save_workspace_state(ws, {"profile": prof})
        norm_ws = os.path.normcase(str(Path(ws).expanduser().resolve()))
        for c in list(connections):
            if os.path.normcase(str(Path(c.workspace).expanduser().resolve())) == norm_ws:
                c._apply_workspace_profile(c.agent, prof)
                c.mode = c.agent.config.permission_mode.value
                c._apply_workspace_tool_preset(c.agent, prof)
                c.send({"type": "workspace", **c._workspace_data()})
                c.send({"type": "profile", **c._profile_data()})
                c.send({"type": "sandbox_status", **c._sandbox_status_data()})
                c.send({"type": "tools", "tools": c.agent.tools_state()})
        return {"ok": True, "workspace": ws, "profile": prof}

    @app.post("/api/dream")
    async def api_dream(request: Request) -> dict[str, Any]:
        from ..dream import format_dream_markdown, run_dream

        body: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        ws = _resolve_api_workspace(request, str(body.get("workspace") or ""))
        do_apply = bool(body.get("apply", False))
        report = await asyncio.to_thread(run_dream, workspace=ws, apply=do_apply)
        return {"ok": True, "report": report, "markdown": format_dream_markdown(report)}

    @app.get("/api/autonomy/audit")
    def api_get_autonomy_audit(request: Request) -> dict[str, Any]:
        for conn in _viewers(request):
            audit = getattr(conn.agent, "autonomy_audit", None)
            if audit is not None:
                return {"ok": True, "audit": audit.summary()}
        return {"ok": True, "audit": {"total": 0, "recent": []}}

    @app.get("/api/autonomy/pulse")
    async def api_get_workspace_pulse(workspace: str | None = None, force: bool = False) -> dict[str, Any]:
        from ..autonomy import build_workspace_pulse
        from ..config import AutonomyConfig
        auto_cfg = AutonomyConfig.from_dict(settings.get("autonomy"))
        if not auto_cfg.workspace_pulse_enabled and not force:
            return {"ok": True, "enabled": False, "pulse": None}
        ws = (workspace or "").strip() or _active_workspace_for_api()
        ms_list = managed.state() if managed is not None else []
        sched_list: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            sched_list = list(user_scheduler.list_jobs() or [])
        pulse = await asyncio.to_thread(
            build_workspace_pulse, ws, managed_sessions=ms_list, schedules=sched_list
        )
        return {"ok": True, "enabled": True, "pulse": pulse}

    @app.get("/api/autonomy/goals")
    def api_list_goals() -> dict[str, Any]:
        from ..config import AutonomyConfig
        auto_cfg = AutonomyConfig.from_dict(settings.get("autonomy"))
        return {"ok": True, "enabled": auto_cfg.goal_runs_enabled, "goals": goal_mgr.list_goals()}

    @app.post("/api/autonomy/goals")
    async def api_start_goal(request: Request) -> Any:
        from ..config import AutonomyConfig
        auto_cfg = AutonomyConfig.from_dict(settings.get("autonomy"))
        if not auto_cfg.goal_runs_enabled:
            return JSONResponse(
                {"ok": False, "error": "Goal Runs are disabled; enable them in Settings -> Autonomy first."},
                status_code=403,
            )
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict) or not str(body.get("prompt") or "").strip():
            return JSONResponse({"ok": False, "error": "Missing goal prompt"}, status_code=400)
        ws = str(body.get("workspace") or "").strip() or _active_workspace_for_api()
        budget = float(body["budget_usd"]) if body.get("budget_usd") is not None else auto_cfg.goal_default_budget_usd
        max_t = int(body["max_turns"]) if body.get("max_turns") is not None else auto_cfg.goal_default_max_turns
        vcmd = str(body.get("verify_command") or "").strip()
        try:
            rec = goal_mgr.start_goal(
                title=str(body.get("title") or ""),
                prompt=str(body["prompt"]),
                workspace=ws,
                budget_usd=budget,
                max_turns=max_t,
                verify_command=vcmd,
            )
            return {"ok": True, "goal": rec, "goals": goal_mgr.list_goals()}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.post("/api/autonomy/goals/{goal_id}/cancel")
    def api_cancel_goal(goal_id: str) -> Any:
        ok, msg = goal_mgr.cancel_goal(goal_id)
        return JSONResponse(
            {"ok": ok, "message": msg, "goals": goal_mgr.list_goals()},
            status_code=200 if ok else 404,
        )

    @app.post("/api/autonomy/reflect/accept")
    async def api_accept_reflect_proposal(request: Request) -> Any:
        from ..autonomy import accept_experience_proposal_detail
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        proposal = body.get("proposal") if isinstance(body.get("proposal"), dict) else body
        ws = str(body.get("workspace") or proposal.get("workspace") or "").strip() or _active_workspace_for_api()
        res = await asyncio.to_thread(accept_experience_proposal_detail, ws, proposal)
        if res.get("ok"):
            pid = str(proposal.get("id") or body.get("id") or "")
            if pid:
                pending_reflections[:] = [x for x in pending_reflections if str(x.get("id") or "") != pid]
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)

    @app.post("/api/autonomy/reflect/dismiss")
    async def api_dismiss_reflect_proposal(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            body = {}
        pid = str((body or {}).get("id") or "").strip()
        key = str((body or {}).get("key") or "").strip()
        if pid:
            pending_reflections[:] = [x for x in pending_reflections if str(x.get("id") or "") != pid]
        elif key:
            pending_reflections[:] = [x for x in pending_reflections if str(x.get("key") or "") != key]
        return {"ok": True}

    @app.post("/api/autonomy/reflect/undo")
    async def api_undo_reflect_proposal(request: Request) -> Any:
        from ..autonomy import undo_experience_proposal
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        ws = str(body.get("workspace") or "").strip() or _active_workspace_for_api()
        key = str(body.get("key") or "").strip()
        scope = str(body.get("scope") or "dom").strip()
        prev_md = body.get("previous_markdown")
        if prev_md is not None and not isinstance(prev_md, str):
            prev_md = None
        ok, msg = await asyncio.to_thread(
            undo_experience_proposal, ws, key=key, scope=scope, previous_markdown=prev_md
        )
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)

    @app.get("/api/autonomy/watchers")
    def api_list_watchers() -> dict[str, Any]:
        from ..config import AutonomyConfig
        auto_cfg = AutonomyConfig.from_dict(settings.get("autonomy"))
        return {
            "ok": True,
            "enabled": auto_cfg.watchers_enabled,
            "watchers": list(auto_cfg.watchers),
            "alerts": list(reversed(watcher_mgr.alerts[-20:])),
        }

    @app.post("/api/autonomy/watchers")
    async def api_add_watcher(request: Request) -> Any:
        from ..autonomy import normalize_watcher_rule
        from ..config import AutonomyConfig
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        rule = normalize_watcher_rule(body if isinstance(body, dict) else {})
        if rule is None:
            return JSONResponse({"ok": False, "error": "Invalid watcher rule (log_pattern requires path)"}, status_code=400)
        user_raw = _read_user_settings_raw()
        auto_dict = AutonomyConfig.from_dict(user_raw.get("autonomy")).to_dict()
        watchers = [w for w in auto_dict.get("watchers", []) if str(w.get("id")) != rule["id"]]
        watchers.append(rule)
        auto_dict["watchers"] = watchers
        auto_cfg = AutonomyConfig.from_dict(auto_dict)
        user_raw["autonomy"] = auto_cfg.to_dict()
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings
        for conn in list(connections):
            conn.settings["autonomy"] = auto_cfg.to_dict()
            if conn.agent is not None:
                conn.agent.config.autonomy = AutonomyConfig.from_dict(auto_cfg.to_dict())
        return {"ok": True, "watcher": rule, "watchers": auto_cfg.watchers}

    @app.delete("/api/autonomy/watchers/{watcher_id}")
    def api_delete_watcher(watcher_id: str) -> dict[str, Any]:
        from ..config import AutonomyConfig
        user_raw = _read_user_settings_raw()
        auto_dict = AutonomyConfig.from_dict(user_raw.get("autonomy")).to_dict()
        watchers = [w for w in auto_dict.get("watchers", []) if str(w.get("id")) != watcher_id]
        auto_dict["watchers"] = watchers
        auto_cfg = AutonomyConfig.from_dict(auto_dict)
        user_raw["autonomy"] = auto_cfg.to_dict()
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings
        for conn in list(connections):
            conn.settings["autonomy"] = auto_cfg.to_dict()
            if conn.agent is not None:
                conn.agent.config.autonomy = AutonomyConfig.from_dict(auto_cfg.to_dict())
        return {"ok": True, "watchers": auto_cfg.watchers}

    @app.post("/api/autonomy/watchers/tick")
    async def api_tick_watchers() -> dict[str, Any]:
        alerts = await watcher_mgr.tick_once()
        return {"ok": True, "alerts": alerts}

    @app.post("/api/settings/sandbox/test")
    async def api_test_sandbox(request: Request) -> Any:
        from ..config import SandboxConfig
        from ..sandbox import run_sandbox_self_test

        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        base = SandboxConfig.from_dict(settings.get("sandbox")).to_dict()
        merged = {**base, **{k: v for k, v in body.items() if v is not None}}
        cfg = SandboxConfig.from_dict(merged)
        return await asyncio.to_thread(run_sandbox_self_test, cfg)

    @app.post("/api/settings/decision-model")
    async def api_save_decision_model(request: Request) -> Any:
        from ..llm.decision import normalize_decision_config
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        user_raw = _read_user_settings_raw()
        prev = normalize_decision_config(user_raw.get("decision_model"))
        merged = dict(prev)
        for k in ("enabled", "source", "profile_name", "base_url", "model", "protocol", "timeout_s", "confidence_threshold"):
            if k in body:
                merged[k] = body[k]
        if isinstance(body.get("features"), dict):
            feats = dict(prev["features"])
            feats.update(body["features"])
            merged["features"] = feats
        # Store custom API key in encrypted SecretStore (never persist plaintext to settings.json).
        from ..secret_store import default_store
        store = default_store()
        raw_key = body.get("api_key")
        if isinstance(raw_key, str) and raw_key.strip():
            store.set("decision_model.api_key", raw_key.strip())
        elif body.get("clear_api_key"):
            store.delete("decision_model.api_key")
        elif prev.get("api_key"):
            # Migrate any legacy plaintext key into SecretStore on save.
            with contextlib.suppress(Exception):
                store.set("decision_model.api_key", str(prev["api_key"]).strip())
        merged["api_key"] = ""

        normalized = normalize_decision_config(merged)
        normalized["api_key"] = ""
        user_raw["decision_model"] = normalized
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings

        for conn in list(connections):
            conn.agent.reload_decision_client(settings)

        return {"ok": True, **_settings_view()}

    @app.post("/api/settings/decision-model/test")
    async def api_test_decision_model(request: Request) -> Any:
        from ..llm.decision import DecisionClient, normalize_decision_config, resolve_decision_credentials
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        user_raw = _read_user_settings_raw()
        prev = normalize_decision_config(user_raw.get("decision_model"))
        merged = dict(prev)
        for k in ("source", "profile_name", "base_url", "model", "protocol", "timeout_s", "confidence_threshold"):
            if k in body and body[k] is not None:
                merged[k] = body[k]
        if isinstance(body.get("api_key"), str) and body["api_key"].strip():
            merged["api_key"] = body["api_key"].strip()
        merged["enabled"] = True

        cfg = normalize_decision_config(merged)
        base_url, api_key = resolve_decision_credentials(cfg, settings)
        client = DecisionClient(
            base_url=base_url,
            api_key=api_key,
            model=cfg["model"],
            protocol=cfg["protocol"],
            timeout_s=cfg["timeout_s"],
            confidence_threshold=cfg["confidence_threshold"],
        )
        result = await asyncio.to_thread(client.test_connection)
        return result

    @app.post("/api/settings/web-search")
    async def api_save_web_search_settings(request: Request) -> Any:
        from urllib.parse import urlparse
        from ..secret_store import default_store
        from ..tools.web_search import (
            WEB_SEARCH_PROVIDERS,
            WEB_SEARCH_SECRET_KEYS,
            normalize_web_search_config,
        )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        if "provider" in body:
            req_prov = str(body["provider"] or "").strip().lower()
            if req_prov not in WEB_SEARCH_PROVIDERS:
                return JSONResponse({"ok": False, "error": f"Invalid web_search provider: {body['provider']}"}, status_code=400)

        if "searxng_url" in body:
            raw_sx = str(body.get("searxng_url") or "").strip()
            if raw_sx:
                parsed_sx = urlparse(raw_sx)
                if parsed_sx.scheme not in ("http", "https") or not parsed_sx.hostname:
                    return JSONResponse({"ok": False, "error": "SearXNG URL 必须以 http:// 或 https:// 开头并包含主机名"}, status_code=400)

        user_raw = _read_user_settings_raw()
        prev = normalize_web_search_config(user_raw.get("web_search"))
        merged = dict(prev)
        for field in ("provider", "searxng_url", "timeout_seconds", "fetch_summarize_enabled", "allowed_domains", "blocked_domains"):
            if field in body and body[field] is not None:
                merged[field] = body[field]

        norm = normalize_web_search_config(merged)
        # Never persist plaintext API keys in settings.json; keep only non-secret config.
        persisted_ws = {
            "provider": norm["provider"],
            "searxng_url": norm["searxng_url"],
            "timeout_seconds": norm["timeout_seconds"],
            "fetch_summarize_enabled": norm["fetch_summarize_enabled"],
            "allowed_domains": norm["allowed_domains"],
            "blocked_domains": norm["blocked_domains"],
        }

        store = default_store()
        raw_keys = body.get("keys") if isinstance(body.get("keys"), dict) else {}
        clear_keys = set(body.get("clear_keys") or [])
        for cfg_key in WEB_SEARCH_SECRET_KEYS:
            secret_name = f"web_search:{cfg_key}"
            if cfg_key in clear_keys:
                store.delete(secret_name)
                continue
            val = raw_keys.get(cfg_key)
            if isinstance(val, str) and val.strip():
                store.set(secret_name, val.strip())

        user_raw["web_search"] = persisted_ws
        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings
        return {"ok": True, **_settings_view()}

    @app.post("/api/settings/web-search/test")
    async def api_test_web_search_settings(request: Request) -> Any:
        from ..tools.web_search import WebSearchTool

        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        query = str(body.get("query") or "Python latest release").strip() or "Python latest release"
        try:
            max_results = max(1, min(5, int(body.get("max_results") or 3)))
        except (TypeError, ValueError):
            max_results = 3

        override: dict[str, Any] = {}
        for k in ("provider", "searxng_url", "timeout_seconds", "allowed_domains", "blocked_domains", "keys", "clear_keys"):
            if k in body and body[k] is not None:
                override[k] = body[k]

        t0 = time.monotonic()
        tool = WebSearchTool()
        res, chosen_provider = await tool.execute_with_details(
            {"query": query, "max_results": max_results},
            config_override=override,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": not res.is_error,
            "provider": chosen_provider,
            "latency_ms": latency_ms,
            "preview": res.output[:1400] if not res.is_error else "",
            "error": res.output if res.is_error else "",
        }

    @app.post("/api/input/predict")
    async def api_predict_inline_input(request: Request) -> Any:
        from ..input_prediction import normalize_input_prediction_config, predict_inline_completion

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "suffix": "", "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "suffix": "", "error": "Body must be an object"}, status_code=400)

        prefix = str(body.get("prefix") or "")
        if len(prefix.strip()) < 4 or len(prefix) > 400:
            return {"ok": True, "suffix": ""}

        pred_cfg = normalize_input_prediction_config(settings.get("input_prediction"))
        if not pred_cfg["enabled"] or not pred_cfg["inline_ai_enabled"]:
            return {"ok": True, "suffix": ""}

        sid = str(body.get("session_id") or "").strip()
        target_agent: AgentLoop | None = None
        for conn in list(connections):
            if conn.agent is None:
                continue
            if sid and conn.store is not None and conn.store.id == sid:
                target_agent = conn.agent
                break
            if target_agent is None:
                target_agent = conn.agent
        if target_agent is None and sid:
            ms = managed.sessions.get(sid)
            if ms is not None:
                target_agent = ms.agent
        if target_agent is None:
            return {"ok": True, "suffix": ""}

        last_asst = str(getattr(target_agent, "last_turn_final_text", "") or "")
        if not last_asst:
            for msg in reversed(target_agent.context.messages):
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    c = msg.get("content")
                    if isinstance(c, str) and c.strip():
                        last_asst = c.strip()
                        break
                    if isinstance(c, list):
                        pts = [str(b.get("text") or "").strip() for b in c if isinstance(b, dict) and b.get("type") == "text"]
                        joined = " ".join(p for p in pts if p).strip()
                        if joined:
                            last_asst = joined
                            break

        suffix = await predict_inline_completion(
            client=target_agent.client,
            config=target_agent.config,
            telemetry=target_agent.telemetry,
            prefix=prefix,
            messages=list(target_agent.context.messages),
            last_assistant_text=last_asst,
            pred_cfg=pred_cfg,
        )
        return {"ok": True, "suffix": suffix}

    @app.post("/api/settings/general")
    async def api_apply_general_settings(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        user_raw = _read_user_settings_raw()
        int_bounds = {
            "max_turns": (1, 200),
            "auto_continue_max": (0, 50),
            "max_tokens": (256, 131072),
            "context_window": (4096, 2_000_000),
            "compact_keep_recent": (1, 100),
            "compact_keep_recent_tokens": (0, 500_000),
            "compact_clear_max_tokens": (0, 1_000_000),
            "max_context_messages": (40, 4000),
            "subagent_max_turns": (1, 100),
            "subagent_max_depth": (0, 5),
            "subagent_max_summary_chars": (500, 32000),
        }
        for k, (lo, hi) in int_bounds.items():
            if k in body and body[k] not in (None, ""):
                try:
                    val = int(body[k])
                except (TypeError, ValueError):
                    return JSONResponse({"ok": False, "error": f"Invalid integer for {k}"}, status_code=400)
                user_raw[k] = max(lo, min(hi, val))
        ttl_raw = body.get("models_cache_ttl_seconds")
        if ttl_raw in (None, ""):
            ttl_raw = body.get("models_cache_ttl")
        if ttl_raw not in (None, ""):
            try:
                ttl_val = int(ttl_raw)
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "Invalid integer for models_cache_ttl"}, status_code=400)
            user_raw["models_cache_ttl_seconds"] = max(60, min(604800, ttl_val))
        if "compact_threshold_ratio" in body and body["compact_threshold_ratio"] not in (None, ""):
            try:
                ratio = float(body["compact_threshold_ratio"])
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "Invalid compact_threshold_ratio"}, status_code=400)
            user_raw["compact_threshold_ratio"] = round(max(0.3, min(0.95, ratio)), 2)
        if "subagent_timeout_seconds" in body and body["subagent_timeout_seconds"] not in (None, ""):
            try:
                sto = float(body["subagent_timeout_seconds"])
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "Invalid subagent_timeout_seconds"}, status_code=400)
            user_raw["subagent_timeout_seconds"] = round(max(0.0, min(1800.0, sto)), 1)
        if "auto_continue" in body:
            user_raw["auto_continue"] = bool(body.get("auto_continue"))
        if "models_auto_refresh" in body:
            user_raw["models_auto_refresh"] = bool(body["models_auto_refresh"])
        if "close_behavior" in body and body["close_behavior"] not in (None, ""):
            cb_val = str(body["close_behavior"]).strip().lower()
            if cb_val not in ("ask", "tray", "quit"):
                return JSONResponse({"ok": False, "error": f"Invalid close_behavior: {cb_val}"}, status_code=400)
            user_raw["close_behavior"] = cb_val
        if "startup_view" in body and body["startup_view"] not in (None, ""):
            sv_val = str(body["startup_view"]).strip().lower()
            if sv_val not in ("last_session", "home"):
                return JSONResponse({"ok": False, "error": f"Invalid startup_view: {sv_val}"}, status_code=400)
            user_raw["startup_view"] = sv_val
        if "windows_wake" in body:
            ww_val = bool(body.get("windows_wake"))
            wake_res = _sync_windows_wake(enabled_override=ww_val, force=True)
            if ww_val and not wake_res.get("ok"):
                return JSONResponse({"ok": False, "error": wake_res.get("error") or "Failed to register Windows wake task"}, status_code=400)
            user_raw["windows_wake"] = ww_val
        if "language" in body and body["language"] not in (None, ""):
            lang_val = str(body["language"]).strip().lower()
            if lang_val not in ("zh", "en"):
                return JSONResponse({"ok": False, "error": f"Invalid language: {lang_val}"}, status_code=400)
            user_raw["language"] = lang_val
        if "color_palette" in body and body["color_palette"] not in (None, ""):
            pal_val = str(body["color_palette"]).strip().lower()
            if pal_val not in ("warm", "indigo", "nordic", "sage"):
                return JSONResponse({"ok": False, "error": f"Invalid color_palette: {pal_val}"}, status_code=400)
            user_raw["color_palette"] = pal_val
        if "queued_message_behavior" in body and body["queued_message_behavior"] not in (None, ""):
            qmb_val = str(body["queued_message_behavior"]).strip().lower()
            if qmb_val not in ("queue", "immediate"):
                return JSONResponse(
                    {"ok": False, "error": f"Invalid queued_message_behavior: {qmb_val}"}, status_code=400
                )
            user_raw["queued_message_behavior"] = qmb_val
        for model_key in ("compact_model", "subagent_model", "aux_model"):
            if model_key in body:
                mv = str(body.get(model_key) or "").strip()
                if mv:
                    user_raw[model_key] = mv
                else:
                    user_raw.pop(model_key, None)
        if "subagent_reasoning_effort" in body and body["subagent_reasoning_effort"] not in (None, ""):
            se_val = str(body["subagent_reasoning_effort"]).strip().lower()
            if se_val not in ("auto", "off", "low", "medium", "high"):
                return JSONResponse(
                    {"ok": False, "error": f"Invalid subagent_reasoning_effort: {se_val}"}, status_code=400
                )
            user_raw["subagent_reasoning_effort"] = se_val
        if "proactive_suggestions_enabled" in body:
            from ..config import AutonomyConfig
            auto_dict = AutonomyConfig.from_dict(user_raw.get("autonomy")).to_dict()
            auto_dict["proactive_suggestions_enabled"] = bool(body["proactive_suggestions_enabled"])
            user_raw["autonomy"] = auto_dict
            for conn in list(connections):
                conn.settings["autonomy"] = dict(auto_dict)
                if conn.agent is not None:
                    conn.agent.config.autonomy.proactive_suggestions_enabled = bool(body["proactive_suggestions_enabled"])
        if "turn_cost_limit_usd" in body and body["turn_cost_limit_usd"] not in (None, ""):
            try:
                lim = float(body["turn_cost_limit_usd"])
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "Invalid turn_cost_limit_usd"}, status_code=400)
            user_raw["turn_cost_limit_usd"] = round(max(0.0, min(1000.0, lim)), 4)
        if isinstance(body.get("input_prediction"), dict):
            from ..input_prediction import INPUT_PREDICTION_MODES, normalize_input_prediction_config
            ip_in = body["input_prediction"]
            if "mode" in ip_in and str(ip_in["mode"]).strip().lower() not in INPUT_PREDICTION_MODES:
                return JSONResponse(
                    {"ok": False, "error": f"Invalid input_prediction.mode: {ip_in['mode']}"}, status_code=400
                )
            prev_ip = normalize_input_prediction_config(user_raw.get("input_prediction"))
            merged_ip = {**prev_ip, **{k: v for k, v in ip_in.items() if v is not None}}
            user_raw["input_prediction"] = normalize_input_prediction_config(merged_ip)

        _write_user_settings_raw(user_raw)
        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings
        model_catalog.ttl_seconds = resolve_ttl_seconds(settings)

        for conn in list(connections):
            conn.apply_general_settings(settings)
        seen_agents = {id(c.agent) for c in list(connections) if c.agent is not None}
        for ms in list(managed.sessions.values()):
            if ms.agent is not None and id(ms.agent) not in seen_agents:
                cfg = ms.agent.config
                if settings.get("max_turns") is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        cfg.max_turns = max(1, int(settings["max_turns"]))
                if settings.get("turn_cost_limit_usd") is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        cfg.turn_cost_limit_usd = max(0.0, min(1000.0, float(settings["turn_cost_limit_usd"])))
                prof_cm = ""
                if cfg.profile_name and isinstance(settings.get("profiles"), dict):
                    prof_obj = settings["profiles"].get(cfg.profile_name)
                    if isinstance(prof_obj, dict):
                        prof_cm = str(prof_obj.get("compact_model") or "").strip()
                cfg.compact_model = prof_cm or str(settings.get("compact_model") or "").strip()
                cfg.aux_model = str(settings.get("aux_model") or "").strip()
                cfg.subagent_model = str(settings.get("subagent_model") or "").strip()

        return {"ok": True, **_settings_view()}

    @app.post("/api/settings/plugin")
    async def api_apply_plugin_settings(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        name = str(body.get("name") or "").strip()
        if not name:
            return JSONResponse({"ok": False, "error": "Plugin name is required"}, status_code=400)
        raw_cfg = body.get("config")
        if raw_cfg is None:
            raw_cfg = {}
        if not isinstance(raw_cfg, dict):
            return JSONResponse({"ok": False, "error": "Plugin config must be a JSON object"}, status_code=400)

        # Secret-typed fields go to the encrypted store, never into settings.json.
        from ..plugins.loader import secret_fields
        from ..secret_store import default_store, register_redaction, secret_key
        row = next((p for p in _plugins_settings_view() if p.get("name") == name), None)
        secret_keys = set(secret_fields((row or {}).get("settings_schema") or []))
        raw_secrets = body.get("secrets") or {}
        if not isinstance(raw_secrets, dict):
            return JSONResponse({"ok": False, "error": "secrets must be an object"}, status_code=400)
        unknown = [k for k in raw_secrets if k not in secret_keys]
        if unknown:
            return JSONResponse({"ok": False, "error": f"Not secret fields of {name}: {', '.join(unknown)}"},
                                status_code=400)
        store = default_store()
        try:
            for k, v in raw_secrets.items():
                if v is None or (isinstance(v, str) and v == ""):
                    store.delete(secret_key(name, k))          # explicit clear
                else:
                    store.set(secret_key(name, k), str(v))
                    register_redaction(str(v))
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"Could not save secret: {exc}"}, status_code=500)
        raw_cfg = {k: v for k, v in raw_cfg.items() if k not in secret_keys}

        user_raw = _read_user_settings_raw()
        u_plugins = dict(user_raw.get("plugins") or {}) if isinstance(user_raw.get("plugins"), dict) else {}
        u_cfg_map = dict(u_plugins.get("config") or {}) if isinstance(u_plugins.get("config"), dict) else {}
        if raw_cfg:
            u_cfg_map[name] = dict(raw_cfg)
        else:
            u_cfg_map.pop(name, None)
        u_plugins["config"] = u_cfg_map
        user_raw["plugins"] = u_plugins
        _write_user_settings_raw(user_raw)

        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings

        reloaded_any = False
        for conn in list(connections):
            if conn.apply_plugin_config(name, raw_cfg):
                reloaded_any = True

        return {"ok": True, "reloaded": reloaded_any, **_settings_view()}

    @app.post("/api/settings/apply")
    async def api_apply_settings(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        user_raw = _read_user_settings_raw()
        user_profiles = dict(user_raw.get("profiles") or {})

        delete_name = str(body.get("delete_profile") or "").strip()
        if delete_name:
            user_profiles.pop(delete_name, None)
            user_raw["profiles"] = user_profiles
            if user_raw.get("profile") == delete_name:
                next_name = next(iter(user_profiles.keys()), None)
                if next_name:
                    user_raw["profile"] = next_name
                else:
                    user_raw.pop("profile", None)
            _write_user_settings_raw(user_raw)
            fresh = load_settings(user_path=_user_settings_file())
            settings.clear()
            settings.update(fresh)
            app.state.settings = settings
            for conn in list(connections):
                conn.reload_settings(settings)
            return {"ok": True, **_settings_view()}

        profile_name = str(body.get("profile") or "default").strip() or "default"
        if profile_name == "_env":
            profile_name = "default"
        provider = str(body.get("provider") or "openai").strip().lower()
        if provider not in ("openai", "anthropic"):
            return JSONResponse({"ok": False, "error": f"Unsupported provider: {provider}"}, status_code=400)

        base_url = str(body.get("base_url") or "").strip() or None
        model = str(body.get("model") or "").strip() or None
        default_env = "ANTHROPIC_API_KEY" if provider == "anthropic" else "LLM_API_KEY"
        api_key_env = str(body.get("api_key_env") or default_env).strip() or default_env
        if not api_key_env.isidentifier():
            return JSONResponse({"ok": False, "error": f"Invalid env var name: {api_key_env}"}, status_code=400)

        clear_key = bool(body.get("clear_api_key"))
        raw_api_key = body.get("api_key")
        if clear_key:
            os.environ.pop(api_key_env, None)
        elif isinstance(raw_api_key, str) and raw_api_key.strip():
            # Keep API key strictly in memory (Desktop persists encrypted via DPAPI).
            os.environ[api_key_env] = raw_api_key.strip()

        # Persist ONLY non-secret profile metadata to ~/.codelet/settings.json.
        existing = dict(user_profiles.get(profile_name) or {})
        existing.pop("api_key", None)
        existing["provider"] = provider
        if base_url:
            existing["base_url"] = base_url
        else:
            existing.pop("base_url", None)
        if model:
            existing["model"] = model
        else:
            existing.pop("model", None)
        existing["api_key_env"] = api_key_env
        if "cost_source" in body:
            cs = normalize_cost_source(body.get("cost_source"))
            if cs == "auto":
                existing.pop("cost_source", None)
            else:
                existing["cost_source"] = cs
        if "models" in body:
            custom_models = _normalize_profile_models(body.get("models"))
            if custom_models:
                existing["models"] = custom_models
            else:
                existing.pop("models", None)

        user_profiles[profile_name] = existing
        user_raw["profiles"] = user_profiles
        user_raw["profile"] = profile_name
        _write_user_settings_raw(user_raw)

        fresh = load_settings(user_path=_user_settings_file())
        settings.clear()
        settings.update(fresh)
        app.state.settings = settings

        if model:
            _save_workspace_state(str(_ws.current()), {"model": model})
            _save_workspace_state("__defaults__", {"model": model})

        seen_agents: set[int] = set()
        for conn in list(connections):
            if conn.agent is not None:
                seen_agents.add(id(conn.agent))
            conn.reload_settings(settings, force_model=model if Path(conn.workspace) == _ws.current() else None)
            c = conn.agent.config
            if _can_fetch_models(c.base_url, c.api_key, c.provider.value):
                with contextlib.suppress(Exception):
                    await conn.refresh_models(force=True, notify=False)
        prof_now = resolve_profile(settings, None)
        for ms in list(managed.sessions.values()):
            if ms.agent is None or id(ms.agent) in seen_agents:
                continue
            cfg = ms.agent.config
            cfg.profile_name = prof_now.get("name")
            with contextlib.suppress(KeyError, ValueError):
                cfg.provider = LLMProvider(prof_now["provider"])
            target_m = model or prof_now.get("model")
            if target_m:
                cfg.model = target_m
            cfg.base_url = prof_now.get("base_url") or None
            cfg.api_key = prof_now.get("api_key") or None
            cfg.cost_source = prof_now.get("cost_source") or "auto"
            ms.agent.telemetry.cost_mode = cfg.cost_source
            with contextlib.suppress(Exception):
                ms.agent.client = build_client(cfg)
            if not ms.busy:
                with contextlib.suppress(Exception):
                    ms.agent.rebuild_system_prompt()

        return {"ok": True, **_settings_view()}

    @app.post("/api/settings/test")
    async def api_test_settings(request: Request) -> Any:
        import time as _time
        import httpx

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        provider = str(body.get("provider") or "openai").strip().lower()
        base_url = str(body.get("base_url") or "").strip()
        api_key_env = str(body.get("api_key_env") or "").strip()
        api_key = str(body.get("api_key") or "").strip()
        if not api_key and api_key_env:
            api_key = (os.environ.get(api_key_env) or "").strip()
        if not api_key:
            api_key = (_default_config().api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "尚未输入或保存 API Key"}

        if provider == "anthropic":
            root = (base_url or "https://api.anthropic.com").rstrip("/")
            url = f"{root}/models" if root.endswith("/v1") else f"{root}/v1/models"
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "accept": "application/json",
            }
        else:
            root = (base_url or "https://api.openai.com/v1").rstrip("/")
            url = f"{root}/models"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "accept": "application/json",
            }

        t0 = _time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                resp = await client.get(url, headers=headers)
            ms = int((_time.perf_counter() - t0) * 1000)
            if resp.status_code == 200:
                models_count: int | None = None
                with contextlib.suppress(Exception):
                    payload = resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                        models_count = len(payload["data"])
                    elif isinstance(payload, list):
                        models_count = len(payload)
                return {
                    "ok": True,
                    "latency_ms": ms,
                    "models_count": models_count,
                    "message": (
                        f"连接成功 · 发现 {models_count} 个模型 · {ms} ms"
                        if models_count is not None
                        else f"连接成功 · {ms} ms"
                    ),
                }
            if resp.status_code in (401, 403):
                return {"ok": False, "latency_ms": ms, "error": f"鉴权失败 (HTTP {resp.status_code})，请检查 API Key"}
            return {"ok": False, "latency_ms": ms, "error": f"接口返回 HTTP {resp.status_code} ({url})"}
        except Exception as exc:
            ms = int((_time.perf_counter() - t0) * 1000)
            return {"ok": False, "latency_ms": ms, "error": f"连接失败: {type(exc).__name__}: {exc}"}

    @app.post("/api/settings/discover-models")
    async def api_discover_models(request: Request) -> Any:
        """Discover available models for a relay/provider via /models API and/or
        reading the relay's documentation using the currently configured model."""
        from urllib.parse import urlparse
        import httpx

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)

        provider = str(body.get("provider") or "openai").strip().lower()
        base_url = str(body.get("base_url") or "").strip()
        model = str(body.get("model") or "").strip()
        api_key_env = str(body.get("api_key_env") or "").strip()
        docs_url = str(body.get("docs_url") or "").strip()
        use_llm = bool(body.get("use_llm", True))

        api_key = str(body.get("api_key") or "").strip()
        if not api_key and api_key_env:
            api_key = (os.environ.get(api_key_env) or "").strip()
        if not api_key:
            api_key = (_default_config().api_key or "").strip()
        if not api_key:
            return {"ok": False, "error": "请先填写并保存 API Key"}

        # Stage 1: direct /models API probe
        api_models: list[dict[str, str]] = []
        if provider == "anthropic":
            root = (base_url or "https://api.anthropic.com").rstrip("/")
            models_url = f"{root}/models" if root.endswith("/v1") else f"{root}/v1/models"
            hdrs = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "accept": "application/json"}
        else:
            root = (base_url or "https://api.openai.com/v1").rstrip("/")
            models_url = f"{root}/models"
            hdrs = {"Authorization": f"Bearer {api_key}", "accept": "application/json"}

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            with contextlib.suppress(Exception):
                resp = await client.get(models_url, headers=hdrs)
                if resp.status_code == 200:
                    payload = resp.json()
                    rows = payload.get("data") if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
                    for row in rows or []:
                        if isinstance(row, dict) and row.get("id"):
                            mid = str(row["id"]).strip()
                            dname = str(row.get("display_name") or row.get("name") or "").strip() or mid
                            api_models.append({"id": mid, "display_name": dname})
                        elif isinstance(row, str) and row.strip():
                            api_models.append({"id": row.strip(), "display_name": row.strip()})
                    api_models = _normalize_profile_models(api_models)

            if not use_llm:
                if api_models:
                    return {
                        "ok": True,
                        "models": api_models,
                        "source": "api",
                        "message": f"已从接口拉取 {len(api_models)} 个模型",
                    }
                return {
                    "ok": False,
                    "error": f"接口 {models_url} 未返回模型列表，可尝试点击「AI 读文档发现」",
                }

            # Stage 2: fetch relay documentation pages in parallel
            cand_urls: list[str] = []
            if docs_url:
                cand_urls.append(docs_url)
            parsed_base = urlparse(base_url) if base_url else None
            if parsed_base and parsed_base.scheme in ("http", "https") and parsed_base.netloc:
                origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
                for suffix in ("/llms.txt", "/docs", "/models", "/pricing", "/"):
                    u = origin + suffix
                    if u not in cand_urls:
                        cand_urls.append(u)

            async def _fetch_doc(u: str) -> tuple[str, str]:
                try:
                    r = await client.get(
                        u,
                        headers={"User-Agent": "codelet-desktop/0.1", "Accept": "text/html,text/plain,application/json"},
                        timeout=7.0,
                    )
                    if r.status_code == 200 and r.text:
                        txt = _strip_html_to_text(r.text, limit=7000)
                        if len(txt) >= 60:
                            return u, txt
                except Exception:
                    pass
                return u, ""

            doc_chunks: list[str] = []
            docs_fetched: list[str] = []
            if cand_urls:
                fetched = await asyncio.gather(*(_fetch_doc(u) for u in cand_urls[:5]))
                total_len = 0
                for u, txt in fetched:
                    if not txt:
                        continue
                    docs_fetched.append(u)
                    room = max(0, 15000 - total_len)
                    if room < 200:
                        break
                    snippet = txt[:room]
                    doc_chunks.append(f"=== Source: {u} ===\n{snippet}")
                    total_len += len(snippet)

        if not doc_chunks and not api_models:
            return {
                "ok": False,
                "error": "未能从接口或默认文档路径读取到模型信息，请填写该中转站的模型文档 URL 后重试。",
            }

        target_model = model or _default_config().model
        if not target_model:
            return {
                "ok": True if api_models else False,
                "models": api_models,
                "source": "api",
                "docs_fetched": docs_fetched,
                "message": f"未指定默认模型，已直接返回接口的 {len(api_models)} 个模型" if api_models else "请先填写默认模型",
            }

        # Stage 3: ask the configured model to read docs + /models list and output structured JSON
        context_parts: list[str] = []
        if api_models:
            sample_ids = "\n".join(f"- {m['id']}" for m in api_models[:160])
            context_parts.append(f"Models returned by GET /models ({len(api_models)} total):\n{sample_ids}")
        if doc_chunks:
            context_parts.append("Documentation excerpts fetched from the relay:\n" + "\n\n".join(doc_chunks))

        sys_prompt = (
            "You extract available LLM models from an API relay's documentation and/or /models endpoint. "
            "Respond ONLY with valid JSON of the shape:\n"
            '{"models": [{"id": "<exact_api_model_id>", "display_name": "<concise_readable_name>"}]}\n'
            "Rules:\n"
            "1. Keep exact API model IDs verbatim (never invent IDs).\n"
            "2. Provide clean, human-readable display_name values (e.g. 'DeepSeek-V3' for 'deepseek-chat').\n"
            "3. Deduplicate by id and order the most notable/flagship coding models first (up to 80 entries).\n"
            "4. Output ONLY JSON with no surrounding explanation."
        )
        user_msg = (
            f"Relay base_url: {base_url or '(default)'}\n\n"
            + "\n\n".join(context_parts)
        )

        llm_models: list[dict[str, str]] = []
        llm_err: str | None = None
        try:
            tmp_cfg = Config(
                provider=LLMProvider(provider) if provider in ("openai", "anthropic") else LLMProvider.OPENAI,
                model=target_model,
                base_url=base_url or None,
                api_key=api_key,
                stream=False,
                max_tokens=4096,
            )
            llm_client = build_client(tmp_cfg)
            resp_obj = await asyncio.to_thread(
                llm_client.chat,
                messages=[{"role": "user", "content": user_msg}],
                system=sys_prompt,
                tools=[],
                model=target_model,
                max_tokens=4096,
            )
            raw_out = "".join(resp_obj.text_blocks or [])
            llm_models = _parse_discovered_models(raw_out)
        except Exception as exc:
            llm_err = f"{type(exc).__name__}: {exc}"

        # Merge LLM curated list first, then any remaining /models entries not covered
        merged: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for m in llm_models + api_models:
            if m["id"] not in seen_ids:
                seen_ids.add(m["id"])
                merged.append(m)

        if not merged:
            return {
                "ok": False,
                "docs_fetched": docs_fetched,
                "error": f"未能提取到可用模型{(' (' + llm_err + ')') if llm_err else '，建议直接粘贴该中转站的模型列表文档网址重试'}",
            }

        if llm_models and api_models:
            src = "docs+api" if docs_fetched else "llm+api"
            msg = f"已通过 {target_model} 整理并拉取 {len(merged)} 个可用模型"
        elif llm_models:
            src = "docs"
            msg = f"已通过 {target_model} 阅读文档提取 {len(merged)} 个可用模型"
        else:
            src = "api"
            msg = f"已从接口直接拉取 {len(merged)} 个模型" + (f"（文档解析回退: {llm_err}）" if llm_err else "")

        return {
            "ok": True,
            "models": merged,
            "source": src,
            "docs_fetched": docs_fetched,
            "message": msg,
        }

    @app.get("/api/models")
    def api_models() -> dict[str, Any]:
        c = _default_config()
        snap = model_catalog.get_cached(c.base_url, provider=c.provider.value)
        model_ids, model_entries, models_meta = _compose_models(
            snap,
            c.model,
            ttl_seconds=model_catalog.ttl_seconds,
            profile_models=_active_profile_models(settings, c.profile_name),
        )
        return {"models": model_entries, "model_ids": model_ids, "meta": models_meta}

    @app.post("/api/models/refresh")
    async def api_models_refresh() -> dict[str, Any]:
        c = _default_config()
        if not _can_fetch_models(c.base_url, c.api_key, c.provider.value):
            snap = CatalogSnapshot(error="No base_url configured for model refresh")
        else:
            snap = await model_catalog.arefresh(
                c.base_url, c.api_key, provider=c.provider.value, force=True
            )
            key = normalize_base_url(c.base_url, provider=c.provider.value)
            for conn in list(connections):
                cc = conn.agent.config
                if normalize_base_url(cc.base_url, provider=cc.provider.value) == key:
                    conn._last_catalog_error = snap.error
                    conn._apply_catalog_metadata(snap)
                    conn.send({"type": "profile", **conn._profile_data(snap)})
        model_ids, model_entries, models_meta = _compose_models(
            snap,
            c.model,
            ttl_seconds=model_catalog.ttl_seconds,
            profile_models=_active_profile_models(settings, c.profile_name),
        )
        return {"models": model_entries, "model_ids": model_ids, "meta": models_meta}

    _IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}

    @app.post("/api/upload")
    def api_upload(request: Request, files: list[UploadFile] = File(...)) -> Any:
        owner = getattr(request.state.viewer, "connection_id", "")
        try:
            return {"files": storage.save_uploads(_ws.current(), files, _IMAGE_EXTS, owner)}
        except storage.TooLarge as exc:
            return JSONResponse({"detail": str(exc)}, status_code=413)
        except (ValueError, OSError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/api/uploads/{upload_id}")
    def api_download_upload(upload_id: str, request: Request) -> Any:
        target = storage.resolve_upload(_ws.current(), upload_id)
        if target is None:
            return JSONResponse({"detail": "Upload not found"}, status_code=404)
        media = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        resp = FileResponse(str(target), media_type=media, filename=target.name)
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.get("/api/storage")
    def api_storage(request: Request) -> Any:
        try:
            return storage.overview(_ws.current(), request.state.upload_owners)
        except (OSError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.post("/api/storage")
    def api_manage_storage(request: Request, body: dict[str, Any]) -> Any:
        try:
            count = storage.manage(_ws.current(), body.get("action"), body.get("ids"), request.state.upload_owners)
            return {"count": count}
        except (OSError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    DRIVES = "::drives::"

    @app.get("/api/browse")
    def api_browse(path: str = "") -> dict[str, Any]:
        """List subdirectories for the workspace picker. `entries` carry full
        paths so drive roots (E:\\, D:\\) are navigable, not just C:.

        No path (the picker's initial open) lists the drive roots rather than
        the home directory -- projects live all over the disk, so starting at
        the very top is one click to any drive instead of climbing out of ~."""
        if not path or path == DRIVES:
            entries = [{"name": d, "path": d} for d in _list_drives()]
            return {"path": "This PC", "parent": None, "entries": entries, "is_root": True}
        try:
            base = (Path(path).expanduser() if path else Path.home()).resolve()
            if not base.is_dir():
                base = Path.home().resolve()
            entries = sorted(
                ({"name": p.name, "path": str(p)}
                 for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=lambda e: e["name"].lower(),
            )[:500]
        except Exception as exc:
            return {"path": str(Path.home()), "parent": DRIVES, "entries": [], "error": str(exc)}
        # ".." from a drive root (parent == self) goes to the drive list.
        parent = DRIVES if base.parent == base else str(base.parent)
        return {"path": str(base), "parent": parent, "entries": entries}

    @app.post("/api/shutdown")
    def api_shutdown() -> dict[str, str]:
        """Stop the server promptly. Runs cleanup in a bounded background thread
        so slow Docker/MCP teardown can never stall desktop window quit."""
        def _cleanup_and_exit() -> None:
            done = threading.Event()

            def _do_cleanup() -> None:
                try:
                    if _wake_sync_state["plugins_restored"] and bool(settings.get("windows_wake", False)):
                        with contextlib.suppress(Exception):
                            _sync_windows_wake(force=False)
                    for conn in list(connections):
                        if conn.managed is not None:
                            continue                               # disposed by managed.shutdown()
                        with contextlib.suppress(Exception):
                            conn.agent._applied_plugins.dispose_all(conn.agent.registry)
                    for bg in list(shared_bg_registry.values()):
                        if bg.task is not None and not bg.task.done():
                            bg.task.cancel()
                        with contextlib.suppress(Exception):
                            bg.agent._applied_plugins.dispose_all(bg.agent.registry)
                    shared_bg_registry.clear()
                    with contextlib.suppress(Exception):
                        managed.shutdown()
                    with contextlib.suppress(Exception):
                        from ..sandbox.windows_native import _cleanup_granted_acls
                        _cleanup_granted_acls()
                    with contextlib.suppress(Exception):
                        from ..sandbox.docker_backend import _cleanup_warm_containers
                        _cleanup_warm_containers()
                finally:
                    done.set()

            threading.Thread(target=_do_cleanup, daemon=True).start()
            # Give fast cleanup up to 0.55s, then force-exit cleanly so desktop quits fast.
            done.wait(timeout=0.55)
            time.sleep(0.05)
            os._exit(0)

        threading.Thread(target=_cleanup_and_exit, daemon=True).start()
        return {"status": "shutting down"}

    @app.get("/api/sessions")
    def api_sessions() -> dict[str, Any]:
        cur = str(_ws.current())
        last_sid, last_explicit = _load_last_session_id()
        all_rows = list_sessions()
        return {
            "project": list_project_sessions(_ws.current() / ".codelet")[:20],
            "global": all_rows[:20],
            "current_workspace": cur,
            "groups": list_sessions_by_workspace(current_workspace=cur, all_rows=all_rows),
            "managed": managed.state(),          # plugin-owned sessions: busy / attention / unread
            "last_session_id": last_sid,
            "last_session_explicit": last_explicit,
            "startup_view": str(settings.get("startup_view") or "last_session").strip().lower(),
        }

    @app.get("/api/activity")
    def api_activity(request: Request, totals_only: bool = False) -> Any:
        from .activity import diagnostics
        viewer = request.state.viewer
        if not viewer:
            raise HTTPException(409, "Select a session")
        agent, store = viewer.agent, viewer.store
        if not store or not agent or request.headers.get("x-codelet-session", store.id) != store.id:
            raise HTTPException(409, "Session changed")
        return diagnostics(agent, store.id, totals_only=totals_only)

    @app.get("/api/activity/tasks")
    def api_activity_tasks() -> Any:
        from .activity import task_rows
        from ..config import AutonomyConfig
        auto = AutonomyConfig.from_dict(settings.get("autonomy"))
        return task_rows(managed.state(), user_scheduler.list_jobs(), goal_mgr.list_goals(),
                         auto.watchers, list(watcher_mgr.alerts))

    @app.get("/api/activity/branches")
    def api_activity_branches() -> Any:
        rows = list_sessions()
        return [{k: r.get(k) for k in ("id", "summary", "branch", "workspace")} for r in rows]

    @app.get("/api/schedules")
    def api_list_schedules() -> dict[str, Any]:
        user_scheduler.load()
        jobs = user_scheduler.list_jobs()
        plugin_jobs = app_plugins.collect_schedule_views()
        ww_enabled = bool(settings.get("windows_wake", False))
        next_wake = (
            compute_next_wake_time(collect_upcoming_wake_targets(jobs, plugin_jobs))
            if ww_enabled
            else None
        )
        return {
            "jobs": jobs,
            "plugin_jobs": plugin_jobs,
            "windows_wake": ww_enabled,
            "next_wake_at": next_wake,
        }

    @app.post("/api/schedules")
    async def api_create_schedule(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        try:
            job = user_scheduler.create_job(
                name=str(body.get("name") or ""),
                kind=str(body.get("kind") or "cron"),
                expr=str(body.get("expr") or ""),
                prompt=str(body.get("prompt") or ""),
                workspace=str(body.get("workspace") or _ws.current()),
                mode=str(body.get("mode") or "auto"),
                enabled=bool(body.get("enabled", True)),
                missed_grace_minutes=int(body.get("missed_grace_minutes", 60)),
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if bool(settings.get("windows_wake", False)):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_sync_windows_wake)
        _broadcast_all({"type": "schedules_changed"})
        return {"ok": True, "job": job.to_dict(), "jobs": user_scheduler.list_jobs()}

    @app.patch("/api/schedules/{job_id}")
    async def api_update_schedule(job_id: str, request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        try:
            job = user_scheduler.update_job(job_id, body)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if job is None:
            return JSONResponse({"ok": False, "error": f"Schedule not found: {job_id}"}, status_code=404)
        if bool(settings.get("windows_wake", False)):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_sync_windows_wake)
        _broadcast_all({"type": "schedules_changed"})
        return {"ok": True, "job": job.to_dict(), "jobs": user_scheduler.list_jobs()}

    @app.delete("/api/schedules/{job_id}")
    def api_delete_schedule(job_id: str) -> Any:
        if not user_scheduler.delete_job(job_id):
            return JSONResponse({"ok": False, "error": f"Schedule not found: {job_id}"}, status_code=404)
        if bool(settings.get("windows_wake", False)):
            with contextlib.suppress(Exception):
                _sync_windows_wake()
        _broadcast_all({"type": "schedules_changed"})
        return {"ok": True, "jobs": user_scheduler.list_jobs()}

    @app.post("/api/schedules/{job_id}/run")
    async def api_run_schedule_now(job_id: str) -> Any:
        job = user_scheduler.run_now(job_id)
        if job is None:
            return JSONResponse({"ok": False, "error": f"Schedule not found: {job_id}"}, status_code=404)
        if bool(settings.get("windows_wake", False)):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_sync_windows_wake)
        _broadcast_all({"type": "schedules_changed"})
        return {"ok": True, "job": job.to_dict(), "jobs": user_scheduler.list_jobs()}

    sessions = SessionService(managed, connections)

    def session_history(session_id: str) -> tuple[HistoryView, bool]:
        try:
            return sessions.resolve(session_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, f"no session: {session_id}") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(500, str(exc)) from exc

    @app.get("/api/sessions/{session_id}/messages")
    def api_session_messages(
        session_id: str,
        before: int | None = None,
        limit: int = RESUME_PAGE_SIZE,
        start: int | None = None,
        end: int | None = None,
    ) -> Any:
        all_ui, _is_managed = session_history(session_id)
        if start is not None and end is not None:
            total = len(all_ui)
            s = max(0, min(total, int(start)))
            e = max(s, min(total, int(end)))
            return {
                "messages": all_ui[s:e],
                "total_messages": total,
                "loaded_start": s,
                "loaded_end": e,
                "has_older": s > 0,
            }
        return _paginate_messages(all_ui, before=before, limit=limit)

    @app.get("/api/sessions/{session_id}/buckets")
    def api_session_buckets(
        session_id: str,
        granularity: str = "day",
    ) -> Any:
        all_ui, is_managed = session_history(session_id)
        gran = "week" if str(granularity or "").lower() == "week" else "day"
        return {
            "session_id": session_id,
            "granularity": gran,
            "total_messages": len(all_ui),
            "is_managed": is_managed,
            "buckets": _group_transcript_buckets(all_ui.headers, gran),
        }

    @app.get("/api/sessions/{session_id}/search")
    def api_session_search(
        session_id: str,
        q: str = "",
        limit: int = 30,
    ) -> Any:
        """Full-text search across the entire session transcript (including folded
        day/week buckets, archived messages, and plugin progress notes)."""
        query = (q or "").strip()
        if not query:
            return {"session_id": session_id, "query": "", "total": 0, "matches": []}
        all_ui, _is_managed = session_history(session_id)
        return sessions.search(session_id, all_ui, query, limit)

    @app.post("/api/sessions/{session_id}/fork")
    async def api_session_fork(session_id: str, request: Request) -> Any:
        """Fork an existing session into a brand-new session (optionally up to
        `up_to_message` count) so users can branch off a long conversation cleanly."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            return await asyncio.to_thread(sessions.fork, session_id, body.get("up_to_message"))
        except FileNotFoundError:
            return JSONResponse({"ok": False, "error": f"no session: {session_id}"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def _viewers(request: Request) -> list[Connection]:
        viewer = getattr(request.state, "viewer", None)
        return [viewer] if viewer else []

    _MENTION_SKIP_DIRS = frozenset({
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".pytest_cache",
        ".venv", "venv", ".mypy_cache", ".ruff_cache", "dist", "build",
        "backend-dist", ".next", ".nuxt", "target", ".tox", "ui-results",
    })
    _MENTION_SAFE_ENV_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})

    def _is_mention_excluded_file(fname: str) -> bool:
        low = fname.lower()
        if low in _MENTION_SAFE_ENV_NAMES:
            return False
        if low == ".env" or low.startswith(".env."):
            return True
        if low == "secrets.dpapi.json" or ("secret" in low and low.endswith(".json")):
            return True
        return low.endswith((".pyc", ".pyo", ".lock", ".pem", ".key", ".p12", ".pfx"))

    def _fuzzy_match_score(needle: str, low_name: str, low_path: str) -> int | None:
        if low_name.startswith(needle):
            return 0
        if needle in low_name:
            return 1
        if needle in low_path:
            return 2
        # Multi-token or subsequence match (e.g. "ops/tr" -> ".codelet/plugins/quant-ops/trends.py")
        tokens = [t for t in re.split(r"[\s/_-]+", needle) if t]
        if len(tokens) > 1 and all(t in low_path for t in tokens):
            return 3
        if len(needle) >= 2:
            it = iter(low_path)
            if all(ch in it for ch in needle):
                return 4
        return None

    def _collect_workspace_entries(root: Path) -> tuple[list[str], list[str]]:
        """Collect relative file paths and directory paths across the whole workspace.

        Uses `git ls-files` first (fast, respects `.gitignore`, avoids huge `data/`
        or cache dirs starving source files), plus `.codelet/plugins` and `.codelet/skills`
        even if gitignored; falls back to breadth-first traversal for non-git workspaces.
        """
        from collections import deque

        files: list[str] = []
        seen_files: set[str] = set()
        dirs_set: set[str] = set()

        def _add_file(rel: str) -> None:
            rel = rel.replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            rel = rel.lstrip("/")
            if not rel or rel in seen_files:
                return
            parts = rel.split("/")
            if any(p in _MENTION_SKIP_DIRS or p.endswith(".egg-info") for p in parts[:-1]):
                return
            if _is_mention_excluded_file(parts[-1]):
                return
            seen_files.add(rel)
            files.append(rel)
            cur = ""
            for p in parts[:-1]:
                cur = f"{cur}/{p}" if cur else p
                dirs_set.add(cur)

        used_git = False
        if (root / ".git").exists():
            try:
                proc = subprocess.run(
                    ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                    cwd=str(root),
                    capture_output=True,
                    timeout=2.5,
                )
                if proc.returncode == 0 and proc.stdout:
                    used_git = True
                    for raw in proc.stdout.split(b"\x00"):
                        if not raw:
                            continue
                        try:
                            rel = raw.decode("utf-8", errors="surrogateescape")
                        except Exception:
                            continue
                        _add_file(rel)
                        if len(files) >= 15_000:
                            break
            except Exception:
                used_git = False

        if used_git:
            # Always include project-local `.codelet/plugins` & `.codelet/skills` even if gitignored.
            for extra_sub in (".codelet/plugins", ".codelet/skills"):
                sub_root = root / extra_sub
                if sub_root.is_dir():
                    for dirpath, dirnames, filenames in os.walk(sub_root):
                        dirnames[:] = sorted(
                            d for d in dirnames
                            if d not in _MENTION_SKIP_DIRS and not d.endswith(".egg-info")
                        )
                        rel_d = os.path.relpath(dirpath, root).replace("\\", "/")
                        for fn in filenames:
                            _add_file(f"{rel_d}/{fn}")
        else:
            # Breadth-first scan so a single huge folder never starves sibling directories.
            q_dirs: deque[Path] = deque([root])
            scanned = 0
            while q_dirs and scanned < 15_000:
                cur_dir = q_dirs.popleft()
                rel_dir = os.path.relpath(cur_dir, root).replace("\\", "/")
                if rel_dir == ".":
                    rel_dir = ""
                try:
                    entries = sorted(os.scandir(cur_dir), key=lambda e: e.name.lower())
                except OSError:
                    continue
                dir_file_count = 0
                for ent in entries:
                    name = ent.name
                    try:
                        if ent.is_dir(follow_symlinks=False):
                            if name in _MENTION_SKIP_DIRS or name.endswith(".egg-info"):
                                continue
                            child_rel = f"{rel_dir}/{name}" if rel_dir else name
                            dirs_set.add(child_rel)
                            q_dirs.append(Path(ent.path))
                        elif ent.is_file(follow_symlinks=False):
                            dir_file_count += 1
                            if dir_file_count > 400:
                                continue
                            scanned += 1
                            rel_p = f"{rel_dir}/{name}" if rel_dir else name
                            _add_file(rel_p)
                            if scanned >= 15_000:
                                break
                    except OSError:
                        continue

        return files, sorted(dirs_set, key=lambda d: (d.count("/"), d.lower()))

    _WS_FILES_CACHE_TTL = 5.0
    _ws_files_cache: dict[str, tuple[float, list[str], list[str], list[tuple[float, str]] | None]] = {}
    _ws_files_cache_lock = threading.Lock()

    def _get_cached_workspace_entries(root: Path, *, with_mtimes: bool = False) -> tuple[list[str], list[str], list[tuple[float, str]] | None]:
        key = os.path.normcase(str(root))
        now = time.monotonic()
        with _ws_files_cache_lock:
            entry = _ws_files_cache.get(key)
            if entry is not None and (now - entry[0]) < _WS_FILES_CACHE_TTL:
                ts, files, dirs, mtimes = entry
                if not with_mtimes or mtimes is not None:
                    return files, dirs, mtimes
        files, dirs = _collect_workspace_entries(root)
        mtimes_out: list[tuple[float, str]] | None = None
        if with_mtimes:
            fm: list[tuple[float, str]] = []
            for rel_path in files[:4000]:
                try:
                    mt = (root / rel_path).stat().st_mtime
                except OSError:
                    mt = 0.0
                fm.append((mt, rel_path))
            fm.sort(key=lambda pair: (-pair[0], pair[1].lower()))
            mtimes_out = fm
        with _ws_files_cache_lock:
            if len(_ws_files_cache) > 16:
                _ws_files_cache.clear()
            _ws_files_cache[key] = (now, files, dirs, mtimes_out)
        return files, dirs, mtimes_out

    @app.get("/api/artifacts/content")
    def api_artifact_content(
        request: Request,
        path: str = "",
        workspace: str | None = None,
    ) -> Any:
        from ..persistence.artifacts import MAX_PREVIEW_BYTES, classify_artifact_path, extract_artifact_title
        from ..workspace import check_path_access

        raw_path = (path or "").strip()
        if not raw_path:
            return JSONResponse({"ok": False, "error": "Missing path parameter"}, status_code=400)
        ws = _resolve_api_workspace(request, workspace)
        ws_root = Path(ws).expanduser().resolve()
        cfg_sbx = _build_sandbox_config(ws) if "_build_sandbox_config" in locals() else None
        resolved, denial = check_path_access(raw_path, mode="read", sandbox=cfg_sbx, workspace=ws_root)
        if denial is not None:
            return JSONResponse({"ok": False, "error": denial}, status_code=403)
        if not resolved.is_file():
            return JSONResponse({"ok": False, "error": f"File not found: {raw_path}"}, status_code=404)

        kind = classify_artifact_path(resolved) or "text"
        try:
            st = resolved.stat()
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

        try:
            rel_path = resolved.relative_to(ws_root).as_posix()
        except ValueError:
            rel_path = str(resolved)
        title = extract_artifact_title(resolved, kind, fallback=resolved.name)

        if kind == "image":
            return {
                "ok": True,
                "path": str(resolved),
                "rel_path": rel_path,
                "kind": "image",
                "title": title,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "content": "",
                "raw_url": f"/api/artifacts/raw?path={urllib.parse.quote(str(resolved))}&workspace={urllib.parse.quote(str(ws_root))}",
            }

        truncated = False
        try:
            with resolved.open("rb") as fh:
                raw_bytes = fh.read(MAX_PREVIEW_BYTES + 1)
            if len(raw_bytes) > MAX_PREVIEW_BYTES:
                raw_bytes = raw_bytes[:MAX_PREVIEW_BYTES]
                truncated = True
            text_content = raw_bytes.decode("utf-8", errors="replace")
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

        return {
            "ok": True,
            "path": str(resolved),
            "rel_path": rel_path,
            "kind": kind,
            "title": title,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "truncated": truncated,
            "content": text_content,
        }

    @app.get("/api/artifacts/raw")
    def api_artifact_raw(
        request: Request,
        path: str = "",
        workspace: str | None = None,
    ) -> Any:
        from ..persistence.artifacts import classify_artifact_path
        from ..workspace import check_path_access

        raw_path = (path or "").strip()
        if not raw_path:
            return JSONResponse({"ok": False, "error": "Missing path"}, status_code=400)
        ws = _resolve_api_workspace(request, workspace)
        ws_root = Path(ws).expanduser().resolve()
        resolved, denial = check_path_access(raw_path, mode="read", workspace=ws_root)
        if denial is not None:
            return JSONResponse({"ok": False, "error": denial}, status_code=403)
        if not resolved.is_file():
            return JSONResponse({"ok": False, "error": "File not found"}, status_code=404)
        kind = classify_artifact_path(resolved)
        if kind != "image":
            return JSONResponse({"ok": False, "error": "Raw preview only supports image files"}, status_code=400)
        media_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        media_type = media_map.get(resolved.suffix.lower(), "application/octet-stream")
        try:
            data = resolved.read_bytes()
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return Response(
            content=data,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/artifacts/open-external")
    async def api_artifact_open_external(request: Request) -> Any:
        from ..workspace import check_path_access

        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_path = str((body or {}).get("path") or "").strip()
        if not raw_path:
            return JSONResponse({"ok": False, "error": "Missing path"}, status_code=400)
        ws = _resolve_api_workspace(request, (body or {}).get("workspace"))
        ws_root = Path(ws).expanduser().resolve()
        resolved, denial = check_path_access(raw_path, mode="read", workspace=ws_root)
        if denial is not None:
            return JSONResponse({"ok": False, "error": denial}, status_code=403)
        if not resolved.is_file():
            return JSONResponse({"ok": False, "error": "File not found"}, status_code=404)
        try:
            if sys.platform == "win32":
                os.startfile(str(resolved))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(resolved)])
            else:
                subprocess.Popen(["xdg-open", str(resolved)])
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return {"ok": True, "path": str(resolved)}

    @app.get("/api/workspace/files")
    def api_workspace_files(
        request: Request,
        q: str = "",
        limit: int = 60,
        workspace: str | None = None,
    ) -> dict[str, Any]:
        ws = _resolve_api_workspace(request, workspace)
        root = Path(ws).expanduser().resolve()
        if not root.is_dir():
            return {"ok": True, "workspace": str(root), "files": [], "total": 0}
        needle = (q or "").strip().lower().replace("\\", "/")
        cap = max(1, min(200, int(limit or 60)))
        all_files, all_dirs, cached_mtimes = _get_cached_workspace_entries(root, with_mtimes=not needle)

        # (score, sub_rank, rel_path, is_dir)
        matches: list[tuple[int, float, str, bool]] = []
        if needle:
            # Directory prefix browsing (e.g. "tests/" or ".codelet/plugins/")
            if needle.endswith("/"):
                prefix = needle
                for d in all_dirs:
                    dl = d.lower() + "/"
                    if dl.startswith(prefix) and dl != prefix:
                        rest = dl[len(prefix):].rstrip("/")
                        if "/" not in rest:
                            matches.append((0, 0.0, d, True))
                for rel_path in all_files:
                    lp = rel_path.lower()
                    if lp.startswith(prefix):
                        rest = lp[len(prefix):]
                        depth = rest.count("/")
                        matches.append((1 if depth == 0 else 2, float(depth), rel_path, False))
            else:
                for d in all_dirs:
                    low_d = d.lower()
                    low_name = d.rsplit("/", 1)[-1].lower()
                    sc = _fuzzy_match_score(needle, low_name, low_d)
                    if sc is not None:
                        matches.append((sc, float(d.count("/")) + 0.5, d, True))
                for rel_path in all_files:
                    low_p = rel_path.lower()
                    low_name = rel_path.rsplit("/", 1)[-1].lower()
                    sc = _fuzzy_match_score(needle, low_name, low_p)
                    if sc is not None:
                        matches.append((sc, float(rel_path.count("/")), rel_path, False))
            matches.sort(key=lambda item: (item[0], item[1], item[2].lower()))
        else:
            # Empty query: surface top-level directories for quick drill-down AND
            # recently modified files balanced across directories (so a data folder
            # with hundreds of fresh CSVs never crowds out root/source/plugin files).
            top_dirs = [d for d in all_dirs if "/" not in d]
            for d in top_dirs[:20]:
                matches.append((0, 0.0, d, True))
            file_mtimes = cached_mtimes or []
            dir_counts: dict[str, int] = {}
            for idx, (_, rel_path) in enumerate(file_mtimes):
                parent_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                cnt = dir_counts.get(parent_dir, 0)
                dir_counts[parent_dir] = cnt + 1
                # First 6 most-recent files per directory sit in tier 1; overflow goes to tier 2.
                tier = 1 if cnt < 6 else 2
                matches.append((tier, float(idx), rel_path, False))
            matches.sort(key=lambda item: (item[0], item[1], item[2].lower()))

        total_matches = len(matches)
        out = []
        for _, _, rel_path, is_dir in matches[:cap]:
            p_obj = Path(rel_path)
            parent = str(p_obj.parent).replace("\\", "/")
            if parent == ".":
                parent = ""
            out.append({
                "path": f"{rel_path}/" if is_dir else rel_path,
                "name": f"{p_obj.name}/" if is_dir else p_obj.name,
                "dir": parent,
                "ext": "" if is_dir else p_obj.suffix.lstrip(".").lower(),
                "is_dir": is_dir,
            })
        return {"ok": True, "workspace": str(root), "files": out, "total": total_matches}

    @app.get("/api/tools")
    def api_tools(request: Request) -> list[dict[str, str]]:
        for conn in _viewers(request):
            if conn.agent is not None:
                return [{"name": t.name, "description": t.description} for t in conn.agent.registry.all_tools()]
        from ..tools.base import ToolRegistry
        reg = ToolRegistry.default()
        return [{"name": t.name, "description": t.description} for t in reg.all_tools()]

    @app.get("/api/plugins")
    def api_plugins(request: Request) -> list[dict[str, Any]]:
        from ..plugins.loader import list_available_plugins
        for conn in _viewers(request):
            if conn.agent is not None:
                return list_available_plugins(conn.agent.config.plugins, applied=conn.agent._applied_plugins)
        return list_available_plugins(settings.get("plugins") or {}, applied=None)

    @app.get("/api/skills")
    def api_skills(request: Request) -> list[dict[str, Any]]:
        for conn in _viewers(request):
            if conn.agent is not None:
                idx = conn.agent.skill_index
                return [
                    {
                        "name": name,
                        "description": s.description,
                        "source": str(s.source or (f"plugin:{s.plugin}" if s.plugin else s.scope)),
                        "plugin": s.plugin,
                        "scope": s.scope,
                        "category": s.category,
                    }
                    for name in idx.names()
                    if (s := idx.get(name)) is not None
                ]
        idx = load_skills()
        return [
            {
                "name": name,
                "description": s.description,
                "source": str(s.source or (f"plugin:{s.plugin}" if s.plugin else s.scope)),
                "plugin": s.plugin,
                "scope": s.scope,
                "category": s.category,
            }
            for name in idx.names()
            if (s := idx.get(name)) is not None
        ]

    @app.get("/api/commands")
    def api_commands() -> list[dict[str, str]]:
        idx = load_commands()
        out = [dict(c) for c in _BUILTIN_SLASH_COMMANDS]
        seen = {c["name"] for c in out}
        for name in idx.names():
            if name in seen:
                continue
            c = idx.get(name)
            if c is not None:
                out.append({"name": name, "description": c.description or "", "source": "custom"})
        return out

    @app.get("/api/cockpit")
    def api_cockpit(request: Request, session_id: str = "") -> dict[str, Any]:
        sid = (session_id or "").strip()
        if sid and sid != "__live__":
            ms_live = managed.get(sid) if managed is not None else None
            if ms_live is not None:
                rt_ms = getattr(ms_live.agent, "_cockpit", None)
                if rt_ms is not None:
                    snap_live = rt_ms.snapshot()
                    snap_live["session_id"] = sid
                    snap_live["viewing_history"] = False
                    return snap_live
            for conn in list(connections):
                if conn.store is not None and conn.store.id == sid:
                    return conn._cockpit_snapshot()
                bg = conn._bg_sessions.get(sid)
                if bg is not None:
                    rt = getattr(bg.agent, "_cockpit", None)
                    if rt is not None:
                        snap_live = rt.snapshot()
                        snap_live["session_id"] = sid
                        snap_live["viewing_history"] = False
                        return snap_live
            from ..context import ConversationContext
            from ..telemetry import Telemetry
            try:
                snap = load_session(sid, lazy_archive=True)
            except Exception as exc:
                return {"enabled": True, "error": f"session not found: {exc}"}
            msgs = snap.get("messages") or []
            sys_prompt = snap.get("system_prompt") or ""
            tele_data = snap.get("telemetry") or {}
            hist_tele = Telemetry()
            hist_tele.load_dict(tele_data)
            limit = int(settings.get("context_window") or 200_000)
            ctx_obj = ConversationContext(config=Config(context_window=limit))
            ctx_obj.set_system_prompt(sys_prompt)
            ctx_obj.messages = list(msgs)
            if isinstance(snap.get("message_timestamps"), list):
                ctx_obj.message_timestamps = [float(x or 0.0) for x in snap["message_timestamps"]]
            from ..persistence.session import count_tool_calls, restore_context_anchor
            restore_context_anchor(ctx_obj, snap, hist_tele)
            ctx_info = ctx_obj.breakdown()
            saved_tc = snap.get("tool_call_counts")
            if isinstance(saved_tc, dict):
                tool_counts = {str(k): int(v) for k, v in saved_tc.items() if k and int(v or 0) > 0}
            else:
                tool_counts = count_tool_calls(msgs)
            ctx_info["top_tools"] = [
                {"name": k, "count": v}
                for k, v in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
            ]
            ctx_info["total_tool_calls"] = sum(tool_counts.values())
            return {
                "enabled": True,
                "viewing_history": True,
                "session_id": sid,
                "session_title": snap.get("summary") or sid,
                "workspace": snap.get("workspace") or "",
                "mode": snap.get("permission_mode") or "ask",
                "context": ctx_info,
                "cache": hist_tele.cache_stats(),
                "perf": hist_tele.perf_summary(),
                "usage": shared_cockpit_store.summary(),
            }
        for conn in _viewers(request):
            return conn._cockpit_snapshot()
        from ..plugins.builtin.cockpit import ZenMuxBalanceClient
        return {
            "enabled": True,
            "usage": shared_cockpit_store.summary(),
            "balance": ZenMuxBalanceClient().cached_view(),
        }

    @app.post("/api/cockpit/balance/refresh")
    async def api_cockpit_balance_refresh(request: Request) -> dict[str, Any]:
        c = _default_config()
        from ..plugins.builtin.cockpit import ZenMuxBalanceClient
        if _viewers(request):
            last: dict[str, Any] = {}
            for conn in _viewers(request):
                await conn._send_cockpit(force_balance=True)
                last = conn._cockpit_snapshot()
            return last
        bal = await ZenMuxBalanceClient().aget(c.base_url, force=True)
        return {"balance": bal}

    @app.get("/api/git/changes")
    def api_git_changes() -> dict[str, Any]:
        return _git_changes(_ws.current())

    @app.get("/api/git/diff")
    def api_git_diff(path: str = "") -> dict[str, Any]:
        return _git_file_diff(path, _ws.current())

    @app.get("/api/panels")
    def api_panels(request: Request) -> list[dict[str, Any]]:
        for conn in _viewers(request):
            return conn.agent.panels_state()
        return []

    @app.get("/api/panels/{panel_id}")
    def api_panel_data(panel_id: str, request: Request) -> dict[str, Any]:
        params = dict(request.query_params) if request.query_params else None
        for conn in _viewers(request):
            res = conn.agent.render_panel(panel_id, params=params)
            if res is not None:
                return res
        return {"id": panel_id, "error": "panel not found"}

    @app.get("/api/panels/{panel_id}/app")
    def api_panel_app_html(panel_id: str, request: Request) -> Any:
        for conn in _viewers(request):
            html, err = conn.agent.render_app_html(panel_id)
            if html is not None:
                bridge = (
                    "<script>(function(){"
                    "var seq=0,pending={},themeCbs=[],curTheme={};"
                    f"var pid={json.dumps(panel_id)};"
                    "function applyTheme(t){if(!t||typeof t!=='object')return;curTheme=t;"
                    "var r=document.documentElement;if(t.mode)r.dataset.theme=t.mode;"
                    "Object.keys(t).forEach(function(k){if(k.indexOf('--')===0)r.style.setProperty(k,t[k]);});"
                    "themeCbs.forEach(function(fn){try{fn(t);}catch(_){}});}"
                    "window.addEventListener('message',function(e){var d=e.data;if(!d||typeof d!=='object')return;"
                    "if(d.type==='codelet_theme'){applyTheme(d.tokens);return;}"
                    "if(d.type==='codelet_rpc_result'&&d.id&&pending[d.id]){"
                    "var p=pending[d.id];delete pending[d.id];"
                    "if(d.payload&&d.payload.ok===false)p.reject(new Error(d.payload.error||'RPC failed'));"
                    "else p.resolve(d.payload);}});"
                    "function rpc(method,params){return new Promise(function(resolve,reject){"
                    "var id='rpc_'+(++seq)+'_'+Date.now().toString(36);"
                    "pending[id]={resolve:resolve,reject:reject};"
                    "window.parent.postMessage({type:'codelet_rpc',id:id,panelId:pid,method:String(method||''),params:params||{}},'*');});}"
                    "window.codeletApp={panelId:pid,rpc:rpc,"
                    "notify:function(message,level){return rpc('host/notify',{message:message,level:level||'info'});},"
                    "submitPrompt:function(text,opts){return rpc('host/submit_prompt',Object.assign({text:text},opts||{}));},"
                    "openChat:function(){return rpc('host/open_chat',{});},"
                    "onTheme:function(fn){if(typeof fn==='function'){themeCbs.push(fn);if(Object.keys(curTheme).length)fn(curTheme);}},"
                    "getTheme:function(){return curTheme;}};"
                    "window.parent.postMessage({type:'codelet_app_ready',panelId:pid},'*');"
                    "})();</script>"
                )
                lower = html.lower()
                head_idx = lower.find("<head>")
                if head_idx >= 0:
                    injected = html[: head_idx + 6] + bridge + html[head_idx + 6 :]
                else:
                    injected = bridge + html
                return {"ok": True, "id": panel_id, "html": injected}
            if err and err != "panel not found":
                return JSONResponse({"ok": False, "id": panel_id, "error": err}, status_code=400)
        return JSONResponse({"ok": False, "id": panel_id, "error": "panel not found"}, status_code=404)

    @app.post("/api/panels/{panel_id}/rpc")
    async def api_panel_rpc(panel_id: str, request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        method = str(body.get("method") or "").strip()
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        for conn in _viewers(request):
            panel = conn.agent._applied_plugins.panels.get(panel_id)
            if panel is not None:
                res = await conn.agent.invoke_panel_rpc(panel_id, method, params)
                return res
        return JSONResponse({"ok": False, "error": f"panel '{panel_id}' not found"}, status_code=404)

    @app.post("/api/permissions/{req_id}/respond")
    async def api_respond_permission(req_id: str, request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        allow = bool(body.get("allow", False))
        decision: Any = allow
        if allow:
            allow_domains = (
                [str(d).strip().lower() for d in body["allow_domains"] if str(d).strip()]
                if isinstance(body.get("allow_domains"), list) else []
            )
            remember = bool(body.get("remember"))
            persist_domain = bool(body.get("persist_domain"))
            if allow_domains or remember or persist_domain:
                decision = {"allow": True}
                if allow_domains:
                    decision["allow_domains"] = allow_domains
                if persist_domain:
                    decision["persist_domain"] = True
                if remember:
                    decision["remember"] = True
        expected_sha = str(body.get("preview_sha256") or "").strip().lower()
        for conn in list(connections):
            status = conn._resolve_permission(req_id, decision, expected_sha256=expected_sha)
            if status == "resolved":
                return {"ok": True, "resolved": True}
            if status == "hash_mismatch":
                return JSONResponse(
                    {"ok": False, "resolved": False, "error": "Approval preview hash mismatch"},
                    status_code=409,
                )
        for bg in list(shared_bg_registry.values()):
            fut = bg.sink.pending.get(req_id)
            if fut is not None and not fut.done():
                if expected_sha:
                    actual = str((bg.sink.pending_meta.get(req_id) or {}).get("preview_sha256") or "")
                    if actual and not hmac.compare_digest(actual, expected_sha):
                        return JSONResponse(
                            {"ok": False, "resolved": False, "error": "Approval preview hash mismatch"},
                            status_code=409,
                        )
                fut.set_result(decision)
                return {"ok": True, "resolved": True}
        for ms in list(managed.sessions.values()):
            entry = ms.pending.get(req_id)
            if entry is not None and not entry[0].done():
                if expected_sha:
                    actual = hashlib.sha256(str(entry[1].get("diff") or "").encode("utf-8")).hexdigest()
                    if not hmac.compare_digest(actual, expected_sha):
                        return JSONResponse(
                            {"ok": False, "resolved": False, "error": "Approval preview hash mismatch"},
                            status_code=409,
                        )
                if ms.resolve(req_id, decision):
                    return {"ok": True, "resolved": True}
        return JSONResponse({"ok": False, "resolved": False, "expired": True}, status_code=404)

    @app.post("/api/questions/{req_id}/answer")
    async def api_answer_question(req_id: str, request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        raw_ans = body.get("answers")
        answer = {
            "skipped": bool(body.get("skipped", False)),
            "answers": raw_ans if isinstance(raw_ans, dict) else {},
        }
        for conn in list(connections):
            if conn._resolve_question(req_id, answer):
                return {"ok": True, "resolved": True}
        for ms in list(managed.sessions.values()):
            if ms.resolve(req_id, answer):
                return {"ok": True, "resolved": True}
        return JSONResponse({"ok": False, "resolved": False, "expired": True}, status_code=404)

    @app.post("/api/plan-approvals/{req_id}/respond")
    async def api_respond_plan_approval(req_id: str, request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Body must be an object"}, status_code=400)
        resp = {
            "decision": str(body.get("decision") or "reject").strip().lower(),
            "target_mode": str(body.get("target_mode") or "").strip().lower(),
            "feedback": str(body.get("feedback") or ""),
        }
        for conn in list(connections):
            if conn._resolve_plan_approval(req_id, resp):
                return {"ok": True, "resolved": True}
        for ms in list(managed.sessions.values()):
            if ms.resolve(req_id, resp):
                return {"ok": True, "resolved": True}
        return JSONResponse({"ok": False, "resolved": False, "expired": True}, status_code=404)

    async def _serve_ws_transport(
        websocket: Any,
        *,
        origin: str = "local",
        device_id: str = "",
    ) -> None:
        conn = Connection(
            websocket,
            settings,
            catalog=model_catalog,
            managed=managed,
            all_connections=connections,
            bg_registry=shared_bg_registry,
            on_persist_domains=_persist_sandbox_domains,
            origin=origin,
            device_id=device_id,
            on_event=_emit_event,
        )
        conn.receipts = receipts
        conn._pending_reflections = pending_reflections
        connections.add(conn)
        conn.send({"type": "profile", **conn._profile_data()})
        conn.send({"type": "workspace", **conn._workspace_data()})
        conn.send({"type": "tools", "tools": conn.agent.tools_state()})
        conn.send({"type": "skills", "skills": conn.agent.skills_state()})
        conn.send(conn._plugins_frame(conn.agent))
        conn.send({"type": "commands", "commands": conn._commands_data()})
        conn.send(conn._todos_frame())
        conn.send({"type": "cockpit", **conn._cockpit_snapshot()})
        if conn.agent.panels_state():
            conn._send_panels()
        sender_task = asyncio.create_task(conn.sender())
        tasks: set[asyncio.Task] = set()

        # Non-blocking refresh on connect if cache is missing or past TTL.
        if auto_refresh_enabled:
            c = conn.agent.config
            if _can_fetch_models(c.base_url, c.api_key, c.provider.value) and model_catalog.needs_refresh(
                c.base_url, provider=c.provider.value
            ):
                t = asyncio.create_task(conn.refresh_models(force=False, notify=False))
                tasks.add(t)
                t.add_done_callback(tasks.discard)

        async def _run_bg_frame(f: dict[str, Any]) -> None:
            try:
                await conn.handle(f)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                print(f"[ws] background handler error for {f.get('type')}: {exc}", file=sys.stderr)
                conn.send({"type": "error", "message": f"internal error: {exc}"})

        try:
            while True:
                frame = await websocket.receive_json()
                if not isinstance(frame, dict):
                    continue
                # Long-running frames run as background tasks so approvals, cancel,
                # and concurrent `/btw` side questions can flow freely.
                ftype = frame.get("type")
                if ftype in ("prompt", "slash", "refresh_models", "btw_ask", "compact", "refresh_balance"):
                    t = asyncio.create_task(_run_bg_frame(frame))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)
                    if ftype in ("prompt", "slash", "compact"):
                        conn._pending_turn_tasks.add(t)
                        t.add_done_callback(conn._pending_turn_tasks.discard)
                else:
                    try:
                        await conn.handle(frame)
                    except Exception as exc:
                        print(f"[ws] handler error for {ftype}: {exc}", file=sys.stderr)
                        conn.send({"type": "error", "message": f"internal error: {exc}"})
        except (WebSocketDisconnect, StopAsyncIteration, EOFError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            connections.discard(conn)
            sender_task.cancel()
            conn.outbound.close()
            # Keep actively running foreground turns alive in shared_bg_registry across
            # transient WS disconnects or page refreshes instead of killing them.
            detached_fg = conn._detach_if_shared()
            fg_task = conn._active_turn_task
            if (not detached_fg and conn.busy and conn.managed is None and conn.store is not None
                    and fg_task is not None and not fg_task.done()):
                detached_fg = conn._detach_foreground_if_busy()
            for t in tasks:
                if detached_fg and t is fg_task:
                    continue
                if any(bg.task is t for bg in shared_bg_registry.values()):
                    continue
                t.cancel()
            conn._plugin_prompt_queue.clear()
            for t in list(conn._aux_tasks):
                t.cancel()
            conn._dispose_saved_fg()
            if conn._leave_managed():
                pass                                   # a managed session outlives its viewers
            elif not detached_fg:
                with contextlib.suppress(Exception):
                    conn.agent._applied_plugins.dispose_all(conn.agent.registry)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        if token:
            ws_tok = (
                websocket.cookies.get(DESKTOP_COOKIE)
                or websocket.headers.get("x-codelet-token")
                or websocket.query_params.get("desktop_token")
            )
            if not _token_ok(ws_tok):
                await websocket.close(code=1008)
                return
        await websocket.accept()
        await _serve_ws_transport(websocket, origin="local", device_id="")

    # ---- Plugin API v5: bind kernel-guarded gateway capabilities ----

    def _gateway_open_ws(
        transport: Any,
        *,
        origin: str = "remote_mobile",
        device_id: str = "",
    ) -> asyncio.Task[None]:
        loop = managed.loop or asyncio.get_running_loop()
        return loop.create_task(_serve_ws_transport(transport, origin=origin, device_id=device_id))

    async def _gateway_proxy_http(
        method: str,
        path: str,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        origin: str = "remote_mobile",
    ) -> tuple[int, dict[str, str], bytes]:
        from .remote_guard import check_remote_http_route
        import httpx

        if origin != "local":
            allowed, reason = check_remote_http_route(method, path)
            if not allowed:
                err_body = json.dumps({"detail": reason, "code": "remote_forbidden"}, ensure_ascii=False).encode("utf-8")
                return 403, {"content-type": "application/json"}, err_body

        clean_headers: dict[str, str] = {}
        for k, v in (headers or {}).items():
            kl = str(k).lower()
            if kl in ("host", "cookie", "x-codelet-token", "x-codelet-remote-origin", "content-length"):
                continue
            clean_headers[str(k)] = str(v)
        if token:
            clean_headers["x-codelet-token"] = token
        if origin != "local":
            clean_headers["x-codelet-remote-origin"] = origin

        target_url = "/" + str(path or "").lstrip("/")
        if query:
            target_url = f"{target_url}?{str(query).lstrip('?')}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://codelet.local",
        ) as client:
            resp = await client.request(
                method=str(method or "GET").upper(),
                url=target_url,
                headers=clean_headers,
                content=body or b"",
            )
        return resp.status_code, dict(resp.headers), resp.content

    def _gateway_start_prompt(
        workspace: Path,
        prompt: str,
        *,
        title: str | None = None,
        mode: str = "normal",
        origin: str = "local",
    ) -> str:
        ws_path = Path(workspace).expanduser().resolve()
        if not ws_path.is_dir():
            ws_path = Path.cwd().resolve()
        eff_mode = mode if mode in ("normal", "ask", "plan", "auto") else "normal"
        key = f"task-{uuid.uuid4().hex[:8]}"
        ms = managed.ensure("remote", key, workspace=ws_path, title=title or "远程待办任务", mode=eff_mode)
        ms.submit(str(prompt or ""), source="user", origin=origin)
        return ms.id

    app_plugins.bind_gateway(
        open_ws_channel=_gateway_open_ws,
        proxy_http=_gateway_proxy_http,
        subscribe_events=_subscribe_events,
        start_session_prompt=_gateway_start_prompt,
    )

    return app
