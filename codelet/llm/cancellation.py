"""Per-request cooperative cancellation for synchronous streaming clients."""
from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from contextvars import ContextVar
from typing import Any, Iterable, Iterator

_current: ContextVar[StreamControl | None] = ContextVar("stream_control", default=None)


class StreamControl:
    def __init__(self) -> None:
        self.stopped = threading.Event()
        self.stream: Any = None

    def run(self, fn, *args):
        token = _current.set(self)
        try:
            self.check()
            return fn(*args)
        finally:
            _current.reset(token)

    def check(self) -> None:
        if self.stopped.is_set():
            raise asyncio.CancelledError

    def stop(self) -> None:
        self.stopped.set()
        close = getattr(self.stream, "close", None)
        if close:
            with suppress(Exception):
                close()


def check_cancelled() -> None:
    """Raise CancelledError if the current thread's active request was cancelled."""
    control = _current.get()
    if control is not None:
        control.check()


def stream_items(stream: Iterable[Any]) -> Iterator[Any]:
    """Register only this request, even if several calls share the same SDK client."""
    control = _current.get()
    if control is None:
        try:
            yield from stream
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                with suppress(Exception):
                    close()
        return
    control.stream = stream
    try:
        if control.stopped.is_set():
            control.stop()
        control.check()
        for item in stream:
            control.check()
            yield item
        control.check()
    except Exception:
        control.check()  # a closed socket must never trigger provider fallback
        raise
    finally:
        control.stream = None
        close = getattr(stream, "close", None)
        if callable(close):
            with suppress(Exception):
                close()
