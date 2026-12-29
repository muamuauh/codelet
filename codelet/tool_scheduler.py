"""Schedule independent tools concurrently and serialize writes per file."""
from __future__ import annotations

import asyncio
import os
import weakref
from typing import Any, Awaitable, Callable

from . import workspace as _ws
from .llm.base import ToolCall
from .subagent.runner import infer_agent_type

Result = dict[str, Any]

_GLOBAL_TOOL_SLOTS = 12
_LOOP_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


def _global_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _LOOP_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_GLOBAL_TOOL_SLOTS)
        _LOOP_SEMAPHORES[loop] = sem
    return sem


def _file_key(call: ToolCall) -> str | None:
    """Normalized file path key for file-targeting tools (None otherwise)."""
    raw = (call.input or {}).get("path") or (call.input or {}).get("file_path")
    if not raw:
        return None
    try:
        return "file:" + os.path.normcase(str(_ws.resolve(str(raw)).resolve()))
    except (OSError, ValueError):
        return "file:" + os.path.normcase(str(raw))


def _write_target(call: ToolCall) -> str | None:
    """Normalized file path a file-writing tool call targets (None otherwise)."""
    if call.name not in ("write_file", "edit_file"):
        return None
    return _file_key(call)


def _is_barrier_call(call: ToolCall) -> bool:
    """True for shell commands or write-capable `task` calls that must not race
    with sibling file writes in the same assistant batch."""
    if call.name == "bash":
        return True
    if call.name == "task":
        inp = call.input or {}
        if str(inp.get("isolation") or "").strip().lower() == "worktree":
            return False
        return infer_agent_type(
            inp.get("agent_type"),
            description=str(inp.get("description") or ""),
            prompt=str(inp.get("prompt") or ""),
            allowed_tools=inp.get("allowed_tools") if isinstance(inp.get("allowed_tools"), list) else None,
        ) != "explore"
    return False


async def dispatch_tools(
    calls: list[ToolCall],
    dispatch: Callable[[ToolCall, int], Awaitable[Result]],
    on_error: Callable[[ToolCall, Exception], Result],
) -> list[Result]:
    """Stream tool completions live but return results in provider request order.

    Serializes read/write operations touching the same file, caps global
    concurrency across nested subagents, and places a barrier around shell
    (`bash`) and write-capable `task` calls whenever the batch also writes files
    so tests, linters, or subagents never observe a half-written workspace.
    """
    batch = len(calls)
    if not batch:
        return []
    slots = asyncio.Semaphore(6)
    gslots = _global_slots()
    results: list[Result] = [{} for _ in calls]

    async def run_group(indices: list[int]) -> None:
        for index in indices:
            call = calls[index]
            try:
                async with slots, gslots:
                    results[index] = await dispatch(call, batch)
            except Exception as exc:
                results[index] = on_error(call, exc)

    if batch == 1:
        await run_group([0])
        return results

    write_targets = {t for c in calls if (t := _write_target(c)) is not None}
    has_writes = bool(write_targets)

    # Split into barrier waves when `bash` or write-capable `task` co-occurs with file writes.
    waves: list[list[int]] = []
    cur: list[int] = []
    for i, call in enumerate(calls):
        if has_writes and _is_barrier_call(call):
            if cur:
                waves.append(cur)
                cur = []
            waves.append([i])
        else:
            cur.append(i)
    if cur:
        waves.append(cur)

    for wave in waves:
        if len(wave) == 1:
            await run_group(wave)
            continue
        groups: dict[str | int, list[int]] = {}
        for i in wave:
            call = calls[i]
            key = _write_target(call)
            if key is None and call.name == "read_file":
                rk = _file_key(call)
                if rk is not None and rk in write_targets:
                    key = rk
            groups.setdefault(key or i, []).append(i)

        tasks = [asyncio.create_task(run_group(group)) for group in groups.values()]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            # Stop pending groups even if cancellation originated inside one child.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    return results
