import json
from types import SimpleNamespace

import httpx
import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.events import RecordingSink
from codelet.llm.base import LLMResponse, ToolCall
from codelet.llm.failures import ModelFailure, error_frame
from codelet.llm.invocation import invoke_model
from codelet.persistence import session
from codelet.plugins.builtin.cockpit import CockpitStore
from codelet.telemetry import Telemetry
from codelet.tools.base import count_line_changes
from codelet.web.activity import diagnostics, task_rows
from codelet.web.session_service import SessionService


class Rejected(Exception):
    def __init__(self, status):
        self.status_code = status
        self.response = SimpleNamespace(headers={"retry-after": "0"})


@pytest.mark.parametrize("status, kind", [(400, "parameters"), (401, "auth"), (403, "auth"),
                                          (404, "model"), (429, "rate_limit"), (500, "provider"),
                                          (502, "provider"), (503, "provider"), (504, "provider"),
                                          (529, "provider")])
def test_classification(status, kind):
    failure = ModelFailure(Rejected(status))
    assert failure.kind == kind
    assert (failure.retry_delay is not None) == (status in (429, 500, 502, 503, 504, 529))
    assert ModelFailure(Rejected(500), emitted=True).retry_delay is None
    assert ModelFailure(httpx.ReadTimeout("ambiguous")).retry_delay is None
    assert ModelFailure(httpx.ConnectTimeout("not sent")).retry_delay is not None


@pytest.mark.parametrize("streaming", [False, True])
async def test_retries_only_the_model_request(streaming):
    attempts = []

    def chat(*callbacks):
        attempts.append(1)
        if len(attempts) == 1:
            raise Rejected(429)
        if callbacks:
            callbacks[0]("ok")
        return LLMResponse(text_blocks=["ok"])

    sink = RecordingSink()
    _, streamed = await invoke_model(chat, sink, streaming=streaming, wait_first=lambda q: q.get())
    assert streamed == streaming
    assert len(attempts) == 2
    assert sink.kinds().count("notice") == 1


async def test_partial_turn_is_saved_and_continuation_cannot_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []

    def chat(*, messages, tools, on_text=None, **kwargs):
        calls.append(tools)
        if len(calls) == 1:
            on_text("partial")
            raise Rejected(429)
        tool = ToolCall("bad", "write_file", {"path": "wrong", "content": "x"})
        return LLMResponse(text_blocks=["done"], tool_calls=[tool],
                           raw_content=[dict(type="tool_use", **vars(tool)), dict(type="text", text="done")])

    agent = AgentLoop(config=Config(), client=SimpleNamespace(chat=chat), sink=RecordingSink(),
                      workspace=tmp_path, confirm_callback=lambda *_: True)
    with pytest.raises(ModelFailure) as caught:
        await agent.run_async("question")
    assert error_frame(caught.value)["partial"]
    assert len(calls) == 1
    assert agent.context.messages[-1]["content"][0]["text"] == "partial"
    await agent.run_async("continue", turn_source="continue_text")
    assert calls[1] == []
    assert len(calls) == 2
    assert not (tmp_path / "wrong").exists()
    assert agent.reports[0]["status"] == "error"
    assert agent.reports[1]["status"] == "done"


def test_diagnostics_keep_unknown_separate_and_exclude_prompt(tmp_path):
    store = CockpitStore(tmp_path / "usage")
    store.record({"kind": "model_error", "session_id": "b", "input_tokens": 5000, "prompt": "secret"})
    store.record({"kind": "chat", "session_id": "b", "cache_read_tokens": 0, "input_tokens": 10})
    store.record({"kind": "chat", "session_id": "a", "input_tokens": 100})
    store.record({"kind": "aux", "session_id": "a", "input_tokens": 1})
    tele = Telemetry()
    tele.record_chat("demo", {"input_tokens": 100, "cache_read_tokens": 0, "prefix_change": "tools"})
    agent = SimpleNamespace(telemetry=tele, reports=[], report=None, _cockpit=SimpleNamespace(store=store))
    data = diagnostics(agent, "a")
    assert data["today"]["input_tokens"] == 111
    assert len(data["calls"]) == 3
    assert "secret" not in json.dumps(data)
    assert "calls" not in diagnostics(agent, "a", totals_only=True)
    by_sid = {r["session_id"]: r for r in data["calls"] if r["kind"] == "chat"}
    assert by_sid["a"]["cache_reported"] and by_sid["a"]["prefix_change"] == "tools"
    assert not by_sid["b"]["cache_reported"]


def test_branch_and_timeline_survive_restore_without_parent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = {"id": "parent", "messages": [{"role": "user", "content": "hello"}],
              "reports": [{"id": "parent-turn"}]}
    session._write_atomic(session.SESSION_DIR / "parent.json", source)
    sid = SessionService.fork("parent")["session_id"]
    session.delete_session("parent")
    snap = session.load_session(sid)
    agent = AgentLoop(config=Config(), client=SimpleNamespace(), workspace=tmp_path)
    session.restore_into(agent, snap)
    assert agent.branch == {"parent": "parent", "at": 1}
    assert not agent.reports
    agent.reports.append({"id": "child"})
    session.SessionStore(session_id=sid).record(agent)
    assert session.list_sessions()[0]["branch"] == agent.branch
    assert session.load_session(sid)["reports"] == [{"id": "child"}]


def test_task_rows_correlate_live_approvals_and_schedules():
    live = [dict(id="sid", key="job", owner="scheduler", attention=True, workspace="project")]
    rows = task_rows(live, [dict(id="job", name="build", last_status="running")], [],
                     [dict(id="rule", name="watch")], [dict(watcher_id="rule", summary="changed")])
    assert len(rows) == 2
    assert rows[0]["session_id"] == "sid" and rows[0]["status"] == "waiting"
    assert rows[1]["status"] == "alert"


def test_diff_counts_and_large_file_limit():
    assert count_line_changes("a\nb\n", "a\nc\nd\n") == (2, 1)
    assert count_line_changes("", "x" * 600000) is None

def test_report_bounds_and_invalidates_checks_after_an_edit():
    from codelet.activity import EVENT_LIMIT, TurnReport
    agent = SimpleNamespace(telemetry=Telemetry(), _cache_key="a", config=Config(), last_checkpoint=None)
    report = TurnReport(agent)
    report.verify("pytest", True, "x" * 5000)
    report.edit("a.py", (3, 2))
    report.edit("a.py", (2, 0))
    for i in range(EVENT_LIMIT + 5):
        report.event("tool_start", tool_use_id=str(i))
    report.finish(agent, "done")
    assert report.data["files"]["a.py"] == [5, 2]
    assert report.data["checks"][0]["before_edit"]
    assert len(report.data["checks"][0]["log"]) == 1200
    assert len(report.data["events"]) == EVENT_LIMIT
    assert report.data["omitted"] == 6
    assert report.data["cost_usd"] is None
