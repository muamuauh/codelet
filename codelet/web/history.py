"""Map UI ranges to raw live/archive messages, keeping tool steps together."""
from __future__ import annotations

from typing import Any, Callable, Iterator

from ..persistence.history import describe


class HistoryView:
    def __init__(self, ctx: Any, render: Callable, merge: Callable, notes: list | None = None,
                 limit: int | None = None):
        live = ctx.messages[:limit]
        self.disk = getattr(ctx, "_disk_archive", None) if live else None
        self.count = len(self.disk.entries) if self.disk else 0
        pending = getattr(ctx, "archived_messages", []) if live else []
        self.messages = live[:1] + pending + live[1:]
        self.render = render
        self.tools = getattr(ctx, "tool_timestamps", {})

        def aligned(name: str, count: int) -> list:
            v = getattr(ctx, name, []) or []
            return v[:count] + [0.0] * max(0, count - len(v))

        def combine(tail: str) -> list:
            data = aligned("message_" + tail, len(live))
            return data[:1] + aligned("archived_" + tail, len(pending)) + data[1:]

        self.times = combine("timestamps")
        self.costs = combine("costs")
        rows: list[dict] = []
        assistant = False
        for i in range(len(self.messages) + self.count):
            if 1 <= i <= self.count:
                _, ts, role, preview = self.disk.entries[i - 1]
            else:
                j = i - self.count if i else 0
                ts = self.times[j]
                role, preview = describe(self.messages[j])
            if role == "skip":
                continue
            if role == "reset":
                assistant = False
                continue
            if assistant and role == "assistant":
                rows[-1]["text"] = preview
                continue
            assistant = role == "assistant"
            # A user row can carry both the preceding tool's result and
            # the next prompt. Include it at a page boundary for result lookup.
            if rows:
                rows[-1]["end"] = i + int(role == "user_result")
            if role == "user_result":
                role = "user"
            rows.append({"role": role, "text": preview, "ts": ts, "start": i})
        if rows:
            rows[-1]["end"] = len(self.messages) + self.count
        self.headers = merge(rows, notes)

    def __len__(self) -> int:
        return len(self.headers)

    def __iter__(self) -> Iterator[dict]:
        # Full-text search stops as soon as the match limit is reached.
        for start in range(0, len(self), 32):
            yield from self[start:start + 32]

    def __getitem__(self, window: slice) -> list[dict]:
        selected = self.headers[window]
        turns = [h for h in selected if "start" in h]
        if not turns:
            return selected
        lo, hi = turns[0]["start"], turns[-1]["end"]
        disk = self.disk.read(max(0, lo - 1), min(hi - 1, self.count)) if self.disk else ([], [], [])

        def take(values: list, middle: list) -> list:
            if not self.disk:
                return values[lo:hi]
            return values[lo:1] + middle + values[max(1, lo - self.count):max(1, hi - self.count)]

        rendered = iter(self.render(take(self.messages, disk[0]),
                                    message_timestamps=take(self.times, disk[1]),
                                    message_costs=take(self.costs, disk[2]), tool_timestamps=self.tools))
        return [next(rendered) if "start" in row else row for row in selected]
