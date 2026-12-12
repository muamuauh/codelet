"""App-level managed sessions: conversations owned by the backend, not by a tab.

A managed session (e.g. a plugin's "Quant Ops" duty session) keeps running while
nobody looks at it -- no browser tab, desktop minimized to tray. It has:

- its own AgentLoop pinned to its own workspace (codelet.workspace isolation),
- a FanoutSink that records the in-flight turn and forwards every frame to the
  connections currently viewing it (zero, one or several),
- a FIFO of prompts (from the plugin or from a user who opened it), run one at a time,
- approvals / clarifying questions that WAIT when nobody is attached; the session
  is flagged "attention" in every sidebar until someone answers,
- display-only plugin notes (progress lines that never go to the model).

`ManagedSessionManager` is created once per web app; the plugin side
(`codelet.plugins.app`) reaches it through `app.session(...)`.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .. import workspace as _ws
from ..config import PermissionMode
from .outbound import FrameSink
from ..persistence.plans import update_plan_state
from ..persistence.session import (
    SessionStore,
    _replace_with_retry,
    append_note,
    load_notes,
    load_session,
    notes_path,
    restore_into,
    write_notes,
)


def _registry_path() -> Path:
    return Path.home() / ".codelet" / "managed_sessions.json"


class FanoutSink:
    """AgentSink that records the current turn and forwards frames to subscribers."""

    wants_stream = True
    handles_max_turns_ui = True

    def __init__(self, session: "ManagedSession") -> None:
        self._session = session
        self.subscribers: list[FrameSink] = []
        self.recording = False
        self.turn_events: list[dict[str, Any]] = []

    def start_turn(self) -> None:
        self._turn_events_raw: list[dict[str, Any]] = []
        self._pending_chunks: list[str] | None = None
        self.recording = True

    def end_turn(self) -> None:
        self._turn_events_raw = []
        self._pending_chunks = None
        self.recording = False

    def _flush_pending(self) -> None:
        if self._pending_chunks is not None and self._turn_events_raw:
            self._turn_events_raw[-1]["text"] = "".join(self._pending_chunks)
            self._pending_chunks = None

    @property
    def turn_events(self) -> list[dict[str, Any]]:
        self._flush_pending()
        return getattr(self, "_turn_events_raw", [])

    @turn_events.setter
    def turn_events(self, value: list[dict[str, Any]]) -> None:
        self._pending_chunks = None
        self._turn_events_raw = list(value)

    def emit(self, frame: dict[str, Any], *, record: bool = True) -> None:
        frame = {**frame, "session_id": self._session.id}
        if record and self.recording:
            raw = getattr(self, "_turn_events_raw", None)
            if raw is None:
                raw = []
                self._turn_events_raw = raw
            ftype = frame.get("type")
            last = raw[-1] if raw else None
            if ftype in ("text_delta", "reasoning_delta") and last and last.get("type") == ftype:
                if self._pending_chunks is None:
                    self._pending_chunks = [str(last.get("text") or "")]
                self._pending_chunks.append(str(frame.get("text") or ""))
            else:
                self._flush_pending()
                item = dict(frame)
                raw.append(item)
                if ftype in ("text_delta", "reasoning_delta"):
                    self._pending_chunks = [str(item.get("text") or "")]
        for q in list(self.subscribers):
            with contextlib.suppress(Exception):
                q.put_nowait(frame)

    # AgentSink protocol ------------------------------------------------------
    _emit = emit

    def text_delta(self, text: str) -> None:
        self.emit({"type": "text_delta", "text": text})

    def text_block(self, text: str) -> None:
        self.emit({"type": "text_delta", "text": text})

    def stream_end(self) -> None:
        self.emit({"type": "stream_end"})

    def phase(self, name: str) -> None:
        self.emit({"type": "phase", "name": name})

    def tool_start(self, name: str, tool_input: dict[str, Any], *, tool_use_id: str = "") -> None:
        self.emit({"type": "tool_start", "tool_use_id": tool_use_id, "name": name, "input": tool_input, "ts": time.time()})

    def tool_result(self, name: str, output: str, is_error: bool, *, tool_use_id: str = "") -> None:
        self.emit({"type": "tool_result", "tool_use_id": tool_use_id, "name": name, "output": output, "is_error": is_error, "ts": time.time()})

    def notice(self, message: str, *, level: str = "info") -> None:
        self.emit({"type": "notice", "message": message, "level": level, "ts": time.time()})

    @contextlib.contextmanager
    def thinking(self):
        self.emit({"type": "thinking", "on": True})
        try:
            yield _NullStatus()
        finally:
            self.emit({"type": "thinking", "on": False})

    def reasoning_delta(self, text: str) -> None:
        self.emit({"type": "reasoning_delta", "text": text})

    def todos_updated(self, todos: list[dict[str, Any]]) -> None:
        self.emit({"type": "todos", "todos": todos})


class _NullStatus:
    def update(self, text: str) -> None:
        pass


RunStatus = Callable[[str, str], None]


def _report(callback: RunStatus | None, state: str, error: str = "") -> None:
    if callback:
        try:
            callback(state, error)
        except Exception as exc:
            print(f"[session] could not report {state}: {exc}", file=sys.stderr)


class ManagedSession:
    def __init__(self, manager: "ManagedSessionManager", *, owner: str, key: str, workspace: Path,
                 store: SessionStore, agent: Any, mode: str) -> None:
        self.manager = manager
        self.owner = owner
        self.key = key
        self.workspace = workspace
        self.store = store
        self.agent = agent
        self.mode = mode
        # The agent is built after the session (its callbacks point here); the manager
        # fills in `agent` and `sink` right after construction.
        self.sink: FanoutSink = agent._sink if agent is not None else None  # type: ignore[assignment]
        legacy_inline = list(store.extra.get("plugin_notes") or [])
        all_notes = load_notes(store.id, store.base_dir, legacy_inline=legacy_inline)
        if all_notes and not notes_path(store.id, store.base_dir).is_file():
            with contextlib.suppress(Exception):
                write_notes(store.id, all_notes, store.base_dir)
        # Keep only a bounded hot tail in RAM; full unlimited log lives in `{id}.notes.jsonl`.
        self._max_mem_notes = 120
        self._total_notes = max(len(all_notes), int(store.extra.get("plugin_notes_count") or 0))
        self.notes: list[dict[str, Any]] = all_notes[-self._max_mem_notes:]
        self.busy = False
        self.unread = False
        self.cancelled_last_turn = False
        self._cancel_requested = False
        self._queue: asyncio.Queue[tuple[str, str, list[dict[str, Any]], RunStatus | None]] = asyncio.Queue(maxsize=32)
        self._status: RunStatus | None = None
        self._runner: asyncio.Task[Any] | None = None
        self._current: asyncio.Task[Any] | None = None
        self.pending: dict[str, tuple[asyncio.Future[Any], dict[str, Any]]] = {}

    @property
    def id(self) -> str:
        return self.store.id

    @property
    def title(self) -> str:
        return self.store.title or self.key

    @property
    def attention(self) -> bool:
        return bool(self.pending)

    def info(self) -> dict[str, Any]:
        return {"id": self.id, "owner": self.owner, "key": self.key, "title": self.title,
                "workspace": str(self.workspace), "busy": self.busy, "attention": self.attention,
                "unread": self.unread, "queued": self._queue.qsize(), "mode": self.agent.config.permission_mode.value}

    # ---- viewers ----------------------------------------------------------------
    def attach(self, q: FrameSink) -> None:
        if q not in self.sink.subscribers:
            self.sink.subscribers.append(q)
        self.unread = False
        for _fut, frame in list(self.pending.values()):          # re-show waiting approvals
            q.put_nowait(frame)
        self.manager.changed()

    def detach(self, q: FrameSink) -> None:
        with contextlib.suppress(ValueError):
            self.sink.subscribers.remove(q)

    # ---- notes / prompts (thread-safe entry points) -------------------------------
    def note(self, text: str, *, level: str = "info", source: str | None = None) -> None:
        self.manager.call_soon(lambda: self._note(text, level, source or self.owner))

    def _note(self, text: str, level: str, source: str) -> None:
        entry = {"ts": time.time(), "text": str(text), "level": level, "source": source}
        self.notes.append(entry)
        self._total_notes += 1
        if len(self.notes) > self._max_mem_notes:
            del self.notes[:-self._max_mem_notes]
        try:
            append_note(self.id, entry, self.store.base_dir)
        except Exception as exc:                      # never kill the runner, but don't hide it
            print(f"[session] could not append note for {self.id}: {exc}", file=sys.stderr)
        self.sink.emit({"type": "plugin_note", **entry}, record=False)
        if not self.sink.subscribers:
            self.unread = True
        self.manager.changed()

    @property
    def queue_full(self) -> bool:
        return self._queue.full()

    def submit(self, text: str, *, source: str, attachments: list[dict[str, Any]] | None = None,
               on_status: RunStatus | None = None) -> None:
        self.manager.call_soon(lambda: self._enqueue(text, source, attachments or [], on_status))

    def _enqueue(self, text: str, source: str, attachments: list[dict[str, Any]],
                 on_status: RunStatus | None = None) -> None:
        try:
            self._queue.put_nowait((text, source, attachments, on_status))
        except asyncio.QueueFull:
            _report(on_status, "error", "Session queue full")
            if on_status is None:
                self.sink.emit({"type": "error", "message": "Session queue full"}, record=False)
            raise
        self._cancel_requested = False
        _report(on_status, "queued")
        if self._runner is None or self._runner.done():
            self._runner = asyncio.get_running_loop().create_task(self._run_queue())
        self.manager.changed()

    def cancel(self) -> None:
        self._cancel_requested = True
        self.cancelled_last_turn = True
        # Drain pending queued prompts so cancel stops the whole queue, not just the current turn.
        while not self._queue.empty():
            try:
                *_, status = self._queue.get_nowait()
                self._queue.task_done()
                _report(status, "cancelled")
            except asyncio.QueueEmpty:
                break
        for fut, _frame in list(self.pending.values()):
            if not fut.done():
                fut.set_result(False if _frame.get("type") == "permission_request" else {"skipped": True, "answers": {}})
        if self._current is not None and not self._current.done():
            self._current.cancel()

    async def _run_queue(self) -> None:
        while not self._queue.empty() and not self._cancel_requested:
            text, source, attachments, self._status = await self._queue.get()
            self._current = asyncio.current_task()
            _report(self._status, "running")
            try:
                outcome, error = await self._run_turn(text, source, attachments)
                _report(self._status, outcome, error)
            except asyncio.CancelledError:
                _report(self._status, "cancelled")
                raise
            except Exception as exc:
                _report(self._status, "error", str(exc))
                self.sink.emit({"type": "error", "message": str(exc)}, record=False)
            finally:
                self.busy = False
                self._current = None
                self._status = None
                self._queue.task_done()
            if self._cancel_requested:
                break

    async def _run_turn(self, text: str, source: str, attachments: list[dict[str, Any]]) -> tuple[str, str]:
        prompt = text if source == "user" else f"[auto · plugin {source}]\n{text}"
        self.busy = True
        self.cancelled_last_turn = False
        self.manager.changed()
        if source != "user":
            self.sink.emit({"type": "external_prompt", "text": prompt, "source": source, "ts": time.time()}, record=False)
        self.sink.start_turn()
        error = None
        cancelled = False
        plan_updated = False
        try:
            images = self.manager.images_for(attachments)
            final_text = await self.agent.run_async(prompt, images=images or None, turn_source=source)
            is_plan_turn = (
                self.agent.config.permission_mode == PermissionMode.PLAN
                or getattr(getattr(self.agent, "_turn", None), "label", "") == "plan"
            )
            if is_plan_turn and isinstance(final_text, str) and final_text.strip():
                with contextlib.suppress(Exception):
                    self.agent.plan_state = update_plan_state(
                        getattr(self.agent, "plan_state", None),
                        session_id=self.id,
                        content=final_text,
                        status="draft",
                    )
                    plan_updated = True
        except asyncio.CancelledError:
            cancelled = True
            self.cancelled_last_turn = True
        except Exception as exc:                                    # never kill the runner
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.sink.end_turn()
            # Save BEFORE flipping busy: anyone who sees "not busy" (sidebar, API,
            # another tab) must find the finished turn on disk.
            just_completed_todos = self.agent.todo_store.archive_completed()
            await asyncio.to_thread(self._persist)
            self.busy = False
            if plan_updated:
                self.sink.emit({"type": "plan", "plan": self.agent.plan_state}, record=False)
            if just_completed_todos > 0:
                self.sink.emit({
                    "type": "todos",
                    "todos": self.agent.todos_state(),
                    "completed_todos": self.agent.completed_todos_state(),
                    "just_completed": just_completed_todos,
                }, record=False)
            if cancelled:
                self.sink.emit({"type": "turn_cancelled"}, record=False)
            elif error:
                self.sink.emit({"type": "error", "message": error}, record=False)
            self.sink.emit({"type": "telemetry", **self.agent.telemetry.snapshot()}, record=False)
            self.sink.emit({
                "type": "turn_done",
                "cancelled": cancelled,
                "failed": bool(error),
                "mode": self.agent.config.permission_mode.value,
                "max_turns_hit": bool(getattr(self.agent, "last_max_turns_hit", False)),
                "max_turns": int(self.agent.config.max_turns),
                "stop_reason": str(getattr(self.agent, "last_stop_reason", "done")),
                "open_todos": int(getattr(self.agent, "last_open_todos", 0)),
                "auto_continues": int(getattr(self.agent, "last_auto_continues", 0)),
                "auto_continue_max": int(getattr(self.agent.config, "auto_continue_max", 5)),
            }, record=False)
            if not self.sink.subscribers:
                self.unread = True
            self.manager.changed()

        if cancelled:
            return "cancelled", ""
        reason = getattr(self.agent, "last_stop_reason", "done")
        if error or reason in ("cost_limit", "max_turns", "verify_failed"):
            return "error", error or reason
        return "ok", ""

    # ---- approvals / questions (agent callbacks) ---------------------------------
    async def confirm(self, tool_name: str, diff: str) -> Any:
        res = await self._wait({"type": "permission_request", "tool": tool_name, "diff": diff})
        return res if isinstance(res, dict) else bool(res)

    async def ask_user(self, questions: list[dict[str, Any]]) -> dict[str, Any]:
        res = await self._wait({"type": "user_question", "questions": questions})
        return res if isinstance(res, dict) else {"skipped": True, "answers": {}}

    async def _wait(self, frame: dict[str, Any]) -> Any:
        req_id = uuid.uuid4().hex[:8]
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        full = {**frame, "id": req_id, "session_id": self.id}
        self.pending[req_id] = (fut, full)
        _report(self._status, "waiting")
        self.sink.emit(full, record=False)
        self.manager.changed(attention_for=self)
        try:
            return await fut
        finally:
            self.pending.pop(req_id, None)
            if not self.pending and not self._cancel_requested:
                _report(self._status, "running")
            if frame["type"] == "user_question":
                self.sink.emit({"type": "user_question_resolved", "id": req_id}, record=False)
            self.manager.changed()

    def resolve(self, req_id: str, value: Any) -> bool:
        entry = self.pending.get(req_id)
        if entry is None or entry[0].done():
            return False
        entry[0].set_result(value)
        return True

    # ---- persistence / display ---------------------------------------------------
    def _persist(self) -> None:
        self.store.extra["owner"] = self.owner
        self.store.extra["plugin_notes_count"] = max(self._total_notes, len(self.notes))
        # Keep only a tiny recent tail inline in `{id}.json` for backwards-compatible
        # direct readers; the complete unlimited log lives in `{id}.notes.jsonl`.
        self.store.extra["plugin_notes"] = self.notes[-20:]
        if self.notes and not notes_path(self.id, self.store.base_dir).is_file():
            with contextlib.suppress(Exception):
                write_notes(self.id, self.notes, self.store.base_dir)
        try:
            self.store.record(self.agent)
        except Exception as exc:                      # never kill the runner, but don't hide it
            print(f"[session] could not save managed session {self.id}: {exc}", file=sys.stderr)

    def live_events(self) -> list[dict[str, Any]]:
        return list(self.sink.turn_events) if self.busy else []


class ManagedSessionManager:
    """One per web app. `agent_factory(workspace, mode, sink, session)` builds an AgentLoop."""

    def __init__(self, agent_factory: Callable[..., Any], *, broadcast: Callable[[dict[str, Any]], None],
                 images_for: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None) -> None:
        self._agent_factory = agent_factory
        self._broadcast = broadcast
        self._images_for = images_for
        self.sessions: dict[str, ManagedSession] = {}
        self._by_key: dict[str, str] = {}
        self._lock = threading.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None

    # ---- loop plumbing ----
    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def call_soon(self, fn: Callable[[], Any]) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            raise RuntimeError("managed sessions need the web app's event loop")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            fn()
        else:
            loop.call_soon_threadsafe(fn)

    def images_for(self, attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._images_for(attachments) if (self._images_for and attachments) else []

    # ---- registry ----
    def _read_registry(self) -> dict[str, Any]:
        try:
            data = json.loads(_registry_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_registry(self, data: dict[str, Any]) -> None:
        path = _registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        _replace_with_retry(str(tmp), path)

    # ---- lookup / creation ----
    def get(self, session_id: str) -> ManagedSession | None:
        return self.sessions.get(session_id)

    def ensure(self, owner: str, key: str, *, workspace: str | Path, title: str | None = None,
               mode: str = "auto") -> ManagedSession:
        """Get (or create / reload from disk) the session `owner:key`. Runs on the loop thread."""
        reg_key = f"{owner}:{key}"
        with self._lock:
            sid = self._by_key.get(reg_key)
            if sid and sid in self.sessions:
                return self.sessions[sid]
            ws_path = Path(workspace).expanduser().resolve()
            reg = self._read_registry()
            entry = reg.get(reg_key) if isinstance(reg.get(reg_key), dict) else {}
            snapshot = None
            if entry.get("id"):
                with contextlib.suppress(Exception):
                    snapshot = load_session(entry["id"], lazy_archive=True)
            if snapshot is not None and snapshot.get("workspace"):
                ws_path = Path(snapshot["workspace"])
            eff_mode = (snapshot or {}).get("permission_mode") or mode
            store = SessionStore(session_id=(snapshot or {}).get("id"), project_dir=ws_path / ".codelet",
                                 title=(snapshot or {}).get("summary") or title or f"{owner} · {key}",
                                 created_at=(snapshot or {}).get("created_at"))
            store.extra = {"owner": owner, "plugin_notes": list((snapshot or {}).get("plugin_notes") or [])}
            ms = ManagedSession(self, owner=owner, key=key, workspace=ws_path, store=store, agent=None, mode=eff_mode)
            sink = FanoutSink(ms)
            with _ws.use(ws_path):
                agent = self._agent_factory(workspace=ws_path, mode=eff_mode, sink=sink, session=ms)
            if snapshot is not None:
                restore_into(agent, snapshot)
            if hasattr(agent, "context"):
                agent.context._page_archive = True
            if hasattr(agent, "set_cache_key"):
                agent.set_cache_key(ms.id)
            ms.agent = agent
            ms.sink = sink
            ms._persist()
            self.sessions[ms.id] = ms
            self._by_key[reg_key] = ms.id
            reg[reg_key] = {"id": ms.id, "workspace": str(ws_path), "title": ms.title}
            self._write_registry(reg)
        self.changed()
        with contextlib.suppress(Exception):
            self._broadcast({"type": "sessions_changed", "running_sessions": self.running_ids()})  # sidebars reload
        return ms

    def stop_owner(self, owner: str) -> None:
        """Plugin disabled: cancel its sessions' work; they stay on disk as normal sessions."""
        for ms in [m for m in self.sessions.values() if m.owner == owner]:
            ms.cancel()
            for q in list(ms.sink.subscribers):
                q.put_nowait({"type": "notice", "level": "warn", "session_id": ms.id,
                              "message": f"[{owner}] plugin stopped; this session is no longer managed"})
            with contextlib.suppress(Exception):
                ms.agent._applied_plugins.dispose_all(ms.agent.registry)
            self.sessions.pop(ms.id, None)
            self._by_key.pop(f"{ms.owner}:{ms.key}", None)
        self.changed()

    def running_ids(self) -> list[str]:
        return [m.id for m in self.sessions.values() if m.busy]

    def state(self) -> list[dict[str, Any]]:
        return [m.info() for m in self.sessions.values()]

    def changed(self, *, attention_for: ManagedSession | None = None) -> None:
        frame: dict[str, Any] = {"type": "managed_sessions", "sessions": self.state()}
        if attention_for is not None and not attention_for.sink.subscribers:
            frame["attention"] = {"id": attention_for.id, "title": attention_for.title, "owner": attention_for.owner}
        with contextlib.suppress(Exception):
            self._broadcast(frame)

    def shutdown(self) -> None:
        for ms in list(self.sessions.values()):
            ms.cancel()
            with contextlib.suppress(Exception):
                ms.agent._applied_plugins.dispose_all(ms.agent.registry)
