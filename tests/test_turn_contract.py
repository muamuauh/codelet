"""Live web events, replay and the browser share tests/turn-events.json."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codelet.events import AgentSink
from codelet.llm.base import ToolCall
from codelet.persistence import session
from codelet.tool_scheduler import dispatch_tools
from codelet.web.managed import FanoutSink
from codelet.web.server import WebSocketSink
from codelet.web.session_service import SessionService
from codelet.web.turn_events import turn_done


@pytest.mark.parametrize("managed", [False, True])
def test_browser_contract_and_live_replay(managed, monkeypatch):
    monkeypatch.setattr("codelet.web.turn_events.time", SimpleNamespace(time=lambda: 100.0))
    frames = json.loads(Path(__file__).with_name("turn-events.json").read_text(encoding="utf-8"))
    queue = asyncio.Queue()
    if managed:
        sink = FanoutSink(SimpleNamespace(id="task"))
        sink.subscribers.append(queue)
        frames = [dict(f, session_id="task") for f in frames]
    else:
        sink = WebSocketSink(queue)
    assert isinstance(sink, AgentSink)
    sink.start_turn()
    sink.tool_start("read_file", {"path": "a"}, tool_use_id="one")
    sink.tool_start("read_file", {"path": "b"}, tool_use_id="two")
    sink.tool_result("read_file", "second", False, tool_use_id="two")
    sink.tool_result("read_file", "first", True, tool_use_id="one")
    assert sink.turn_events == frames[:-1]
    sink.end_turn()
    config = SimpleNamespace(permission_mode=SimpleNamespace(value="auto"), max_turns=60,
                             turn_cost_limit_usd=0.1)
    agent = SimpleNamespace(config=config, last_stop_reason="cost_limit", last_open_todos=2,
                            last_turn_cost_usd=0.12, last_cost_limit_hit=True)
    sink._emit(turn_done(agent, cancelled=False, failed=False))
    assert sink.turn_events == []
    emitted = [queue.get_nowait() for _ in frames]
    assert [f.get("seq") for f in emitted] == list(range(1, len(frames) + 1))
    assert [{k: v for k, v in f.items() if k != "seq"} for f in emitted] == frames
    assert queue.empty()


def test_detached_replay_snapshot_is_stable_and_preserves_metadata():
    queue = asyncio.Queue()
    sink = WebSocketSink(queue)
    sink.attached = False
    sink.start_turn()
    sink.text_delta("one")
    first = sink.turn_events
    sink.text_block(" two")
    sink._emit({"type": "text_delta", "text": "three", "source": "side"})
    sink.reasoning_delta("a")
    sink.reasoning_delta("b")
    sink.phase("tools")
    assert sink.turn_events == [
        {"type": "text_delta", "text": "one two"},
        {"type": "text_delta", "text": "three", "source": "side"},
        {"type": "reasoning_delta", "text": "ab"},
        {"type": "phase", "name": "tools"},
    ]
    sink.end_turn()
    assert first == [{"type": "text_delta", "text": "one"}]
    assert queue.empty()


@pytest.mark.asyncio
async def test_scheduler_preserves_positions_and_isolates_errors():
    calls = [ToolCall("same", "read_file", {"n": i}) for i in range(10)]
    active = peak = 0

    async def dispatch(call, batch):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        if not call.input["n"]:
            raise ValueError("bad input")
        return dict(call.input, batch=batch)

    def error(call, exc):
        return {"error": str(exc)}

    failure = {"error": "bad input"}
    assert await dispatch_tools(calls[:1], dispatch, error) == [failure]
    assert await dispatch_tools(calls, dispatch, error) == [failure] + [
        {"n": n, "batch": 10} for n in range(1, 10)
    ]
    assert peak == 6


@pytest.mark.asyncio
async def test_cancelled_child_stops_other_groups():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def dispatch(call, batch):
        if call.id == "a":
            await started.wait()
            raise asyncio.CancelledError
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    calls = [ToolCall(key, "read_file", {}) for key in "ab"]
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(dispatch_tools(calls, dispatch, lambda *_: pytest.fail()), 2)
    assert stopped.is_set()


def test_legacy_snapshot_search_and_fork():
    service = SessionService({}, set())
    snapshot = {
        "id": "old", "owner": "plugin", "messages": [
            {"role": "user", "content": "hello"}, {"role": "assistant", "content": "answer"},
        ],
        "message_timestamps": [10, 20], "message_costs": [0, 0.1],
        "plugin_notes": [{"ts": 15, "text": "legacy progress"}],
    }
    session._write_atomic(session.SESSION_DIR / "old.json", snapshot)
    view, managed = service.resolve("old")
    assert managed
    assert service.search("old", view, "progress", 1)["matches"][0]["index"] == 1
    branch = service.fork("old", 1)
    forked = session.load_session(branch["session_id"])
    assert "owner" not in forked
    for key in ("messages", "message_timestamps", "message_costs"):
        assert forked[key] == snapshot[key][:1]
    assert session.load_session("old") == snapshot
