"""Schedule independent tools concurrently and serialize writes per file."""
from __future__ import annotations

import asyncio
import os
from typing import Any, Awaitable, Callable

from . import workspace as _ws
from .llm.base import ToolCall

Result = dict[str, Any]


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


async def dispatch_tools(
    calls: list[ToolCall],
    dispatch: Callable[[ToolCall, int], Awaitable[Result]],
    on_error: Callable[[ToolCall, Exception], Result],
) -> list[Result]:
    """Stream tool completions live but return results in provider request order.

    Serializes read/write operations touching the same file, and places a barrier
    around shell (`bash`) calls whenever the batch also writes files so tests or
    linters never observe a half-written workspace.
    """
    batch = len(calls)
    if not batch:
        return []
    slots = asyncio.Semaphore(6)
    results: list[Result] = [{} for _ in calls]

    async def run_group(indices: list[int]) -> None:
        for index in indices:
            call = calls[index]
            try:
                async with slots:
                    results[index] = await dispatch(call, batch)
            except Exception as exc:
                results[index] = on_error(call, exc)

    if batch == 1:
        await run_group([0])
        return results

    write_targets = {t for c in calls if (t := _write_target(c)) is not None}
    has_writes = bool(write_targets)

    # Split into barrier waves when `bash` co-occurs with file writes in the same batch.
    waves: list[list[int]] = []
    cur: list[int] = []
    for i, call in enumerate(calls):
        if has_writes and call.name == "bash":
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
