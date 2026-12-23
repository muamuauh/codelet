"""Bridge a synchronous provider to an async caller and its UI sink."""
from __future__ import annotations

import asyncio
import contextlib
import random
import threading
import time
from typing import Awaitable, Callable

from ..events import AgentSink
from .base import LLMResponse
from .cancellation import StreamControl
from .failures import ModelFailure

StreamItem = tuple[str, str] | None
StreamQueue = asyncio.Queue[StreamItem]
FirstReader = Callable[[StreamQueue], Awaitable[StreamItem]]

# Playful status words shown while waiting for the first streamed token.
_SPINNER_WORDS = (
    "Pondering", "Brewing", "Conjuring", "Noodling", "Percolating",
    "Ruminating", "Synthesizing", "Tinkering", "Musing", "Computing",
    "Scheming", "Wrangling", "Cogitating", "Marinating", "Spelunking",
)


async def wait_for_first(sink: AgentSink, queue: StreamQueue) -> StreamItem:
    """Show a "thinking" status with a rotating word until the first queue item
    lands. Returns that item (a text delta, or None if the turn produced no text).
    The status is owned by the sink -- a no-op for headless/web sinks."""
    start = time.monotonic()
    word = random.choice(_SPINNER_WORDS)
    with sink.thinking() as status:
        status.update(f"[dim]{word}…[/dim]")
        # On Python 3.10 wait_for can swallow outer cancellation when the
        # first delta completes in the same loop tick. Keep one reader and
        # use wait only to refresh the spinner, without cancelling the read.
        first = asyncio.create_task(queue.get())
        try:
            while True:
                done, _ = await asyncio.wait({first}, timeout=2.5)
                if done:
                    return first.result()
                word = random.choice(_SPINNER_WORDS)
                elapsed = time.monotonic() - start
                status.update(f"[dim]{word}… ({elapsed:.0f}s)[/dim]")
        finally:
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)


MAX_MODEL_RETRIES = 3
MAX_RETRY_BACKOFF_SECONDS = 10.0


async def invoke_model(
    chat: Callable[..., LLMResponse], sink: AgentSink, *, streaming: bool, wait_first: FirstReader,
) -> tuple[LLMResponse, bool]:
    """Return the response and whether the sink already displayed its text."""
    started = time.perf_counter()
    for attempt in range(MAX_MODEL_RETRIES + 1):
        try:
            if streaming and sink.wants_stream:
                response, printed = await _stream(chat, sink, wait_first)
            else:
                control = StreamControl()
                try:
                    response, printed = await asyncio.to_thread(control.run, chat), False
                except asyncio.CancelledError:
                    control.stopped.set()
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(control.stop)
                    raise
                except Exception as exc:
                    raise ModelFailure(exc) from exc
            break
        except ModelFailure as exc:
            if attempt >= MAX_MODEL_RETRIES or exc.retry_delay is None:
                raise
            delay = min(MAX_RETRY_BACKOFF_SECONDS, exc.retry_delay * (2 ** attempt))
            sink.notice(
                f"{exc.kind} · retrying model request ({attempt + 1}/{MAX_MODEL_RETRIES}) in {delay:g}s",
                level="warn",
            )
            await asyncio.sleep(delay)
    if response.usage is not None and not response.usage.get("latency_ms"):
        response.usage["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
    return response, printed


async def _stream(
    chat: Callable[..., LLMResponse], sink: AgentSink, wait_first: FirstReader,
) -> tuple[LLMResponse, bool]:
    loop = asyncio.get_running_loop()
    control = StreamControl()
    # Tuple queue: ("text", delta) | ("reasoning", delta) | None (sentinel)
    queue: StreamQueue = asyncio.Queue()

    # Reserve capacity before scheduling callbacks. A bounded asyncio.Queue
    # alone would leave an unbounded call_soon_threadsafe backlog.
    slots = threading.BoundedSemaphore(128)

    def publish(kind: str, delta: str) -> None:
        while not slots.acquire(timeout=0.05):
            control.check()
        control.check()
        if loop.is_closed():
            raise asyncio.CancelledError
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, delta))
        except RuntimeError:
            raise asyncio.CancelledError from None

    def on_text(delta: str) -> None:
        publish("text", delta)

    def on_reasoning(delta: str) -> None:
        publish("reasoning", delta)

    async def call() -> LLMResponse:
        try:
            return await asyncio.to_thread(control.run, chat, on_text, on_reasoning)
        finally:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, None)  # end sentinel

    task = asyncio.create_task(call())
    printed_text = False
    stream_ended = False

    try:
        first = await wait_first(queue)
        parts: list[str] = []
        emit_reasoning = getattr(sink, "reasoning_delta", None)

        def _emit(item: tuple[str, str]) -> None:
            nonlocal printed_text
            slots.release()
            kind, chunk = item
            if kind == "reasoning":
                if callable(emit_reasoning):
                    emit_reasoning(chunk)
            else:
                parts.append(chunk)
                sink.text_delta(chunk)
                printed_text = True

        if first is not None:
            _emit(first)
            burst = 0
            while True:
                item = await queue.get()
                if item is None:
                    break
                _emit(item)
                burst += 1
                # Yield to the event loop when draining a burst so WebSocket
                # sender tasks flush streamed deltas live instead of buffering.
                if not queue.empty() and burst >= 4:
                    burst = 0
                    await asyncio.sleep(0)
        if printed_text:
            sink.stream_end()
            stream_ended = True

        try:
            response = await task
        except Exception as exc:
            raise ModelFailure(exc, "".join(parts), emitted=first is not None) from exc
    finally:
        if printed_text and not stream_ended:
            with contextlib.suppress(Exception):
                sink.stream_end()
            stream_ended = True
        if not task.done():
            control.stopped.set()
            # Closing a synchronous SDK stream may block on transport cleanup.
            closer = asyncio.create_task(asyncio.to_thread(control.stop))
            task.cancel()
            await asyncio.gather(task, closer, return_exceptions=True)
        elif not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()
    return response, printed_text
