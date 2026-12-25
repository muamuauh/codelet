"""Isolated side-panel Q&A (`/btw`) runner.

Extracted from `AgentLoop.ask_btw` so `/btw` stays decoupled from the main turn
loop: it never mutates `ConversationContext.messages` and runs with `tools=[]`
so it can execute concurrently even while a main agent turn is in flight.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from typing import Any, Callable

from .config import Config
from .llm.base import LLMClient, LLMResponse
from .llm.cancellation import StreamControl
from .telemetry import Telemetry


def _build_context_snapshot(messages: list[dict[str, Any]]) -> str:
    snippets: list[str] = []
    total = 0
    for m in messages[-12:]:
        role = m.get("role", "?")
        raw = m.get("content", "")
        if isinstance(raw, list):
            pieces: list[str] = []
            for b in raw:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "text":
                    pieces.append(str(b.get("text", "")))
                elif btype == "tool_use":
                    pieces.append(f"[tool:{b.get('name')}]")
                elif btype == "tool_result":
                    pieces.append(f"[result:{str(b.get('content', ''))[:240]}]")
            txt = " ".join(pieces)
        else:
            txt = str(raw)
        txt = txt.strip()
        if not txt:
            continue
        if len(txt) > 1200:
            txt = txt[:1200] + "…"
        if total + len(txt) > 8000:
            break
        snippets.append(f"- {role}: {txt}")
        total += len(txt)
    if not snippets:
        return ""
    return (
        "Read-only snapshot of the main conversation (for background reference only):\n"
        + "\n".join(snippets)
    )


async def run_btw(
    *,
    client: LLMClient,
    config: Config,
    telemetry: Telemetry,
    context_messages: list[dict[str, Any]],
    question: str,
    history: list[dict[str, str]] | None = None,
    include_context: bool = True,
    images: list[dict[str, Any]] | None = None,
    on_text: Callable[[str], None] | None = None,
) -> str:
    """Execute one isolated `/btw` side question and return the assistant text."""
    sys_parts = [
        "You are answering a quick side question (`/btw`) from the user in a side panel.",
        "Be direct, concise, and helpful. Do NOT attempt tool calls or file edits.",
    ]
    if include_context and context_messages:
        snap = _build_context_snapshot(context_messages)
        if snap:
            sys_parts.append(snap)

    msgs: list[dict[str, Any]] = []
    hist_chars = 0
    for h in (history or [])[-12:]:
        r = h.get("role")
        c = h.get("text") or h.get("content")
        if r in ("user", "assistant") and c:
            cs = str(c)
            if len(cs) > 2000:
                cs = cs[:2000] + "…"
            if hist_chars + len(cs) > 12000:
                break
            hist_chars += len(cs)
            msgs.append({"role": r, "content": cs})
    if images:
        blocks: list[dict[str, Any]] = []
        if question:
            blocks.append({"type": "text", "text": question})
        blocks.extend(images)
        msgs.append({"role": "user", "content": blocks})
    else:
        msgs.append({"role": "user", "content": question})

    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue[str | None]" = asyncio.Queue()
    control = StreamControl()

    def _delta(d: str) -> None:
        control.check()
        if loop.is_closed():
            raise asyncio.CancelledError
        try:
            loop.call_soon_threadsafe(queue.put_nowait, d)
        except RuntimeError:
            raise asyncio.CancelledError from None

    btw_model = (str(getattr(config, "aux_model", "") or "").strip() if not images else "") or config.model

    def _call() -> LLMResponse:
        started = time.perf_counter()
        call_kw: dict[str, Any] = {
            "messages": msgs,
            "system": "\n\n".join(sys_parts),
            "tools": [],
            "model": btw_model,
            "max_tokens": min(config.max_tokens, 4096),
            "on_text": _delta if on_text is not None else None,
        }
        try:
            sig = inspect.signature(client.chat)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "reasoning_effort" in sig.parameters or has_varkw:
                call_kw["reasoning_effort"] = "off"
        except (TypeError, ValueError):
            pass
        resp = client.chat(**call_kw)
        if resp.usage is not None and not resp.usage.get("latency_ms"):
            resp.usage["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        return resp

    if on_text is None:
        try:
            response = await asyncio.to_thread(control.run, _call)
        except asyncio.CancelledError:
            control.stopped.set()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(control.stop)
            raise
        if response.usage:
            telemetry.record_aux(btw_model, response.usage, "btw")
        return "\n".join(response.text_blocks).strip()

    def _call_wrapped() -> LLMResponse:
        try:
            return control.run(_call)
        finally:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, None)

    task = asyncio.create_task(asyncio.to_thread(_call_wrapped))
    got_any = False
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            got_any = True
            on_text(item)
        response = await task
    finally:
        if not task.done():
            control.stopped.set()
            closer = asyncio.create_task(asyncio.to_thread(control.stop))
            task.cancel()
            await asyncio.gather(task, closer, return_exceptions=True)
        elif not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()
    text = "\n".join(response.text_blocks).strip()
    if not got_any and text:
        on_text(text)
    if response.usage:
        telemetry.record_aux(btw_model, response.usage, "btw")
    return text
