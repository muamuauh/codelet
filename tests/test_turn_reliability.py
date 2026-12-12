"""Regression tests for cancellation, context clearing and managed run admission."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from codelet.agent_loop import AgentLoop
from codelet.events import RecordingSink
from codelet.llm.cancellation import stream_items
from codelet.scheduler import UserScheduler
from codelet.tools.file_read import FileReadTool


async def test_stopping_stream_closes_only_this_request():
    started = threading.Event()
    closed = threading.Event()
    exited = threading.Event()

    class Stream:
        def __iter__(self):
            yield "first"
            started.set()
            closed.wait(3)
            yield "late"

        def close(self):
            closed.set()

    def chat(on_text, on_reasoning):
        try:
            for chunk in stream_items(Stream()):
                on_text(chunk)
        finally:
            exited.set()

    loop = object.__new__(AgentLoop)
    loop._stream, loop._sink, loop._chat_blocking = True, RecordingSink(), chat
    task = asyncio.create_task(loop._call_llm())
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert await asyncio.to_thread(exited.wait, 1)
    assert ("text_delta", "late") not in loop._sink.events


async def test_read_cache_rejects_matching_header_and_truncated_result(tmp_path):
    loop = object.__new__(AgentLoop)
    loop.workspace, loop._read_file_cache, loop._tool_middleware = tmp_path, {}, []
    loop.context = SimpleNamespace(messages=[])

    async def read(name, call_id):
        res = await loop._exec_with_middleware("read_file", FileReadTool(),
                                               {"path": str(tmp_path / name)}, call_id=call_id)
        return res.output

    for name in ("first", "second"):
        (tmp_path / name).write_text("header" * 40 + name)
    one = await read("first", "a")
    two = await read("second", "b")
    loop.context.messages = [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "a", "content": "[cleared]"},
        {"type": "tool_result", "tool_use_id": "b", "content": two},
    ]}]
    assert await read("first", "c") == one
    loop.context.messages[0]["content"].append(
        {"type": "tool_result", "tool_use_id": "c", "content": one[:100]})
    assert await read("first", "d") == one


def test_old_completion_cannot_override_newer_schedule(tmp_path):
    scheduler = UserScheduler(path=tmp_path / "jobs.json")
    job = scheduler.create_job(name="sample", kind="cron", expr="0 9 * * *", prompt="hello")
    scheduler.run_now(job.id)
    scheduler.run_now(job.id)
    scheduler.mark_status(job.id, "queued", run_count=2)
    scheduler.mark_status(job.id, "ok", run_count=1)
    scheduler.load()
    assert scheduler.get_job(job.id).last_status == "queued"
    scheduler.mark_status(job.id, "error", error="failed", run_count=2)
    assert scheduler.get_job(job.id).last_error == "failed"


async def test_queue_reports_overflow_cancellation_and_completion():
    from codelet.web.managed import ManagedSession

    ms = object.__new__(ManagedSession)
    ms._runner = ms._current = None
    ms.pending = {}
    ms.manager = SimpleNamespace(changed=lambda: None)
    ms._queue = asyncio.Queue(maxsize=1)
    states = []

    def report(state, error):
        states.append(state)

    async def run(*args):
        return "error", "model failure"

    ms._run_turn = run
    ms._enqueue("first", "schedule", [], report)
    with pytest.raises(asyncio.QueueFull):
        ms._enqueue("second", "schedule", [], report)
    ms.cancel()
    await ms._runner
    assert states == ["queued", "error", "cancelled"]
    ms._enqueue("third", "schedule", [], report)
    await ms._runner
    assert states[-3:] == ["queued", "running", "error"]
