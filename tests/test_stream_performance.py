"""Cache reporting, stream backpressure and replay boundaries."""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.events import RecordingSink
from codelet.llm.anthropic_client import AnthropicClient
from codelet.llm.base import LLMResponse
from codelet.llm.openai_compat import OpenAICompatClient
from codelet.session_audit import analyze_session_snapshot, _load_usage_summary
from codelet.telemetry import Telemetry
from codelet.web.managed import FanoutSink
from codelet.web.outbound import Outbox
from codelet.web.server import Connection


@pytest.mark.parametrize("fields, expected", [
    ({}, None),
    ({"prompt_tokens_details": {"cached_tokens": None}}, None),
    ({"prompt_tokens_details": {"cached_tokens": "bad"}}, None),
    ({"prompt_tokens_details": {"cached_tokens": 0}}, 0),
    ({"input_tokens_details": {"cached_tokens": 100}}, 100),
    ({"cached_tokens": 200}, 200),
    ({"prompt_cache_hit_tokens": 300}, 300),
    ({"prompt_tokens_details": {"cached_tokens": 0}, "cache_read_input_tokens": 500}, 500),
])
def test_cache_aliases_preserve_explicit_zero(fields, expected):
    usage = OpenAICompatClient._extract_usage({"prompt_tokens": 5000, **fields})
    assert usage.get("cache_read_tokens") == expected
    row = Telemetry().record_chat("m", usage)
    assert row.cache_reported == (expected is not None)
    assert row.input_tokens == (5500 if expected == 500 else 5000)


def test_cache_reporting_and_audit_roundtrip(tmp_path):
    t = Telemetry()
    t.record_chat("m", {"input_tokens": 30000})
    assert t.cache_stats()["cumulative_hit_pct"] is None
    zero = AnthropicClient._assemble(SimpleNamespace(content=[], usage=SimpleNamespace(
        input_tokens=1000, cache_read_input_tokens=0, cache_creation_input_tokens=4000)))
    t.record_chat("m", zero.usage)
    assert t.cache_stats()["latest_hit_pct"] == 0
    hit = OpenAICompatClient._extract_usage({"prompt_cache_hit_tokens": 4000, "prompt_cache_miss_tokens": 1000})
    t.record_chat("m", hit)
    t.record_aux("m", {"input_tokens": 9000, "cache_read_tokens": 9000}, "title")
    data = t.to_dict()
    old = Telemetry()
    old.load_dict({"turns": [{"input_tokens": 9000, "cache_read_tokens": 0}]})
    assert old.cache_stats()["reported_calls"] == 0
    old.load_dict(data)
    stats = t.cache_stats()
    assert old.cache_stats() == stats
    assert stats["reported_calls"] == 2 and stats["total_calls"] == 3
    assert stats["long_zero_calls"] == 1 and stats["total_cache_write"] == 4000
    assert stats["latest_hit_pct"] == 80 and stats["cumulative_hit_pct"] == 40
    log = tmp_path / "calls.jsonl"
    log.write_text("\n".join(json.dumps(row) for row in data["turns"] + data["aux"]), encoding="utf8")
    assert _load_usage_summary(log)["cache_hit_ratio"] == .4
    assert analyze_session_snapshot({"telemetry": data}, log)["cache_hit_ratio"] == .4


def test_long_zero_clues_are_local_observations():
    def chat(**kwargs):
        return LLMResponse(usage={"input_tokens": 6000, "cache_read_tokens": 0})

    agent = AgentLoop(Config(model="sample"), client=SimpleNamespace(chat=chat))

    def observe():
        agent._record_usage(agent._chat_blocking())
        return agent.telemetry.cache_stats()["last_zero_hint"]

    assert observe() == "first_call"
    assert observe() == "unknown"
    agent.context.compactions += 1
    assert observe() == "compacted"
    agent.context.set_system_prompt("private test material")
    assert observe() == "prefix_changed"
    agent.telemetry.turns[-1].ts -= 1000
    assert observe() == "long_gap"
    agent._last_cache_shape = None
    assert observe() == "resumed"
    agent.config.model = "other"
    assert observe() == "model_changed"
    assert "private test material" not in json.dumps(agent.telemetry.to_dict())


def test_relay_rejecting_stream_options_keeps_cache_hints(monkeypatch):
    client = OpenAICompatClient(api_key="test")
    calls = []

    def stream(kw, *args, include_usage, **kwargs):
        calls.append((kw, include_usage))
        if include_usage:
            raise RuntimeError("400 unsupported stream_options")
        return LLMResponse()

    monkeypatch.setattr(client, "_chat_streaming", stream)
    for _ in range(2):
        client.chat(model="claude", messages=[{"role": "user", "content": "hello"}], tools=[],
                    system="", prompt_cache_key="session", on_text=lambda _: None)
    assert [flag for _, flag in calls] == [True, False, False]
    for kw, _ in calls:
        assert kw["prompt_cache_key"] == "session"
        assert kw["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


async def test_outbox_counts_escaped_utf8_and_never_merges_across_boundaries():
    q = Outbox()
    for sid, kind, text in [
        ("a", "text_delta", "中\n"), ("a", "text_delta", '文"'),
        ("b", "text_delta", "β"), ("b", "reasoning_delta", "why"),
        ("b", "permission_request", "approve"), ("b", "text_delta", "done"),
    ]:
        q.put_nowait({"type": kind, "session_id": sid, "text": text})
    assert q.qsize() == 5
    frames = [await q.get() for _ in range(5)]
    assert sum(len(frame.encode()) for frame in frames) == q.peak_bytes
    assert q.queued_bytes == 0
    assert [json.loads(frame)["text"] for frame in frames] == ['中\n文"', "β", "why", "approve", "done"]


async def test_stalled_viewer_does_not_block_live_viewer_or_damage_replay():
    slow, live = Outbox(max_bytes=100), Outbox()
    sink = FanoutSink(SimpleNamespace(id="s"))
    sink.subscribers.extend([slow, live])
    sink.start_turn()
    for _ in range(500):
        sink.text_delta("中文")
    assert slow.closed and slow.peak_bytes <= 100 and slow.qsize() == 0
    assert not live.closed and live.qsize() == 4
    assert "".join([json.loads(await live.get())["text"] for _ in range(4)]) == "中文" * 500
    assert sink.turn_events[0]["text"] == "中文" * 500
    conn = SimpleNamespace(outbound=slow, ws=AsyncMock())
    await Connection.sender(conn)
    assert conn.ws.close.await_args.kwargs["code"] == 1013


async def test_outbox_single_resume_reservation_and_frame_limit():
    q = Outbox(max_bytes=64, max_frames=2)
    q.put_nowait({"type": "resumed", "text": "a" * 120})
    q.put_nowait({"type": "turn_done"})
    assert q.snapshot_bytes > 64 and not q.closed
    assert json.loads(await q.get())["type"] == "resumed" and not q.snapshot_bytes
    q.put_nowait({"type": "turn_done"})
    q.put_nowait({"type": "turn_done"})
    assert q.closed and await q.get() is None


async def test_cancel_releases_blocked_producer():
    full, done = threading.Event(), threading.Event()
    sent = []

    def chat(on_text, on_reasoning):
        try:
            for n in range(500):
                on_text(str(n))
                sent.append(n)
                if len(sent) == 128:
                    full.set()
        finally:
            done.set()

    async def stall(queue):
        await asyncio.Event().wait()

    agent = object.__new__(AgentLoop)
    agent._stream, agent._sink, agent._chat_blocking = True, RecordingSink(), chat
    agent._spin_until_first_token = stall
    task = asyncio.create_task(agent._call_llm())
    assert await asyncio.to_thread(full.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(done.wait, 2)
    assert len(sent) == 128


def test_watcher_usage_keeps_cost_and_stays_out_of_chat_stats(monkeypatch):
    from codelet.autonomy.watchers import WatcherManager
    from codelet.plugins.builtin.cockpit import CockpitStore
    from codelet.web.server import create_app

    rows = []
    monkeypatch.setattr(CockpitStore, "record", lambda self, row: rows.append(row))
    monkeypatch.setattr(WatcherManager, "__init__", lambda self, **kw: kw["on_usage"](
        "sample", {"input_tokens": 100, "cache_read_tokens": 0, "provider_cost_usd": .03}))
    create_app(auto_refresh=False)
    assert rows[0]["kind"] == "watcher_triage" and rows[0]["cost_source"] == "provider"
    assert rows[0]["cache_reported"] is True and rows[0]["cost_usd"] == .03


async def test_first_delta_and_stop_in_same_tick():
    agent = object.__new__(AgentLoop)
    agent._sink = RecordingSink()

    class CancelOnDelivery:
        async def get(self):
            # Schedule cancellation before the waiting task gets to consume
            # this completed read. Python 3.10 wait_for used to lose the stop.
            asyncio.get_running_loop().call_soon(reader.cancel)
            return ("text", "first")

    reader = asyncio.create_task(agent._spin_until_first_token(CancelOnDelivery()))
    with pytest.raises(asyncio.CancelledError):
        await reader
