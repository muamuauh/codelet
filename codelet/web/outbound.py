"""One bounded, ordered WebSocket outbox per viewer (event loop only)."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol

from .turn_events import delta_metadata


class FrameSink(Protocol):
    def put_nowait(self, frame: dict[str, Any]) -> None: ...


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass
class _Batch:
    payload: str
    size: int
    # Only adjacent deltas with identical metadata can share a batch.
    meta: dict[str, Any] | None = None
    parts: list[str] | None = None
    snapshot: bool = False
    seq: int | None = None


class Outbox:
    """On overflow disconnect this viewer so it can replay from the session.

    Frames cannot be silently dropped: a tool approval or receipt can sit
    between deltas. Reserve one separate slot for a paginated resume snapshot
    so a large history page won't itself cause an endless reconnect loop.
    """

    def __init__(self, max_bytes: int = 4 * 1024 * 1024, max_frames: int = 512):
        self.max_bytes = max_bytes
        self.max_frames = max_frames
        self.queued_bytes = self.peak_bytes = 0
        self.snapshot_bytes = 0
        self._items: deque[_Batch] = deque()
        self._ready = asyncio.Event()
        self.closed = False

    def qsize(self) -> int:
        return len(self._items)

    def close(self) -> None:
        self.closed = True
        self._items.clear()
        self.queued_bytes = self.snapshot_bytes = 0
        self._ready.set()

    def put_nowait(self, frame: dict[str, Any]) -> None:
        if self.closed:
            return
        kind = frame.get("type")
        snapshot = kind == "resumed" and not self.snapshot_bytes
        meta = delta_metadata(frame)
        if meta is not None:
            text = frame["text"]
            seq = frame.get("seq")
            tail = self._items[-1] if self._items else None
            # JSON string escaping is additive, excluding the surrounding quotes.
            extra = len(_encode(text).encode()) - 2
            if (tail and tail.parts and tail.meta == meta and len(tail.parts) < 128
                    and tail.size + extra <= 16384):
                if self.queued_bytes + extra > self.max_bytes:
                    self.close()
                    return
                tail.parts.append(text)
                tail.size += extra
                if isinstance(seq, int):
                    tail.seq = seq
                self.queued_bytes += extra
                self.peak_bytes = max(self.peak_bytes, self.queued_bytes)
                return
            base_meta = {**meta, "text": ""}
            if isinstance(seq, int):
                base_meta["seq"] = seq
            size = len(_encode(base_meta).encode()) + extra
            batch = _Batch("", size, meta, [text], seq=seq if isinstance(seq, int) else None)
        else:
            payload = _encode(frame)
            size = len(payload.encode())
            batch = _Batch(payload, size, snapshot=snapshot)
        if len(self._items) >= self.max_frames or (not snapshot and self.queued_bytes + size > self.max_bytes):
            self.close()
            return
        if snapshot:
            self.snapshot_bytes = size
        else:
            self.queued_bytes += size
            self.peak_bytes = max(self.peak_bytes, self.queued_bytes)
        self._items.append(batch)
        self._ready.set()

    async def get(self) -> str | None:
        await self._ready.wait()
        if self.closed:
            return None
        batch = self._items.popleft()
        if not self._items:
            self._ready.clear()
        if batch.snapshot:
            self.snapshot_bytes = 0
        else:
            self.queued_bytes -= batch.size
        if batch.parts and batch.meta:
            out_frame = {**batch.meta, "text": "".join(batch.parts)}
            if batch.seq is not None:
                out_frame["seq"] = batch.seq
            return _encode(out_frame)
        return batch.payload
