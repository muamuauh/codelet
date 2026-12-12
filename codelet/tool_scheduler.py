"""Schedule independent tools concurrently and serialize writes per file."""
from __future__ import annotations

import asyncio
import os
from typing import Any, Awaitable, Callable

from . import workspace as _ws
from .llm.base import ToolCall

Result = dict[str, Any]


def _write_target(call: ToolCall) -> str | None:
    """Normalized file path a file-writing tool call targets (None otherwise)."""
    if call.name not in ("write_file", "edit_file"):
        return None
    raw = (call.input or {}).get("path") or (call.input or {}).get("file_path")
    if not raw:
        return None
    try:
        return "file:" + os.path.normcase(str(_ws.resolve(str(raw)).resolve()))
    except (OSError, ValueError):
        return "file:" + os.path.normcase(str(raw))


async def dispatch_tools(
    calls: list[ToolCall],
    dispatch: Callable[[ToolCall, int], Awaitable[Result]],
    on_error: Callable[[ToolCall, Exception], Result],
) -> list[Result]:
    """Stream tool completions live but return results in provider request order."""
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

    groups: dict[str | int, list[int]] = {}
    for i, call in enumerate(calls):
        groups.setdefault(_write_target(call) or i, []).append(i)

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
