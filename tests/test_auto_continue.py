"""AUTO-mode auto-continue: a turn that ends while the todo list still has open
items keeps going (bounded), and every pause reports why."""
from __future__ import annotations

from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import RecordingSink
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.plugins.base import TurnPolicy
from codelet.tools.base import ToolRegistry
from codelet.tools.todo_write import Todo


def _text(t: str) -> LLMResponse:
    return LLMResponse(text_blocks=[t], raw_content=[{"type": "text", "text": t}], stop_reason="end_turn")


def _todo_call(cid: str, statuses: list[str]) -> LLMResponse:
    todos = [{"content": f"step {i + 1}", "status": s} for i, s in enumerate(statuses)]
    call = ToolCall(id=cid, name="todo_write", input={"todos": todos})
    return LLMResponse(text_blocks=[], tool_calls=[call],
                       raw_content=[{"type": "tool_use", "id": cid, "name": "todo_write", "input": call.input}],
                       stop_reason="tool_use")


class Scripted(LLMClient):
    def __init__(self, script: list[LLMResponse]) -> None:
        self.script = list(script)
        self.seen: list[list[dict[str, Any]]] = []

    def chat(self, *, messages: Any = None, on_text: Any = None, **kw: Any) -> LLMResponse:
        self.seen.append(list(messages or []))
        return self.script.pop(0) if self.script else _text("(script exhausted)")


def _agent(script: list[LLMResponse], *, mode=PermissionMode.AUTO, **cfg: Any) -> tuple[AgentLoop, Scripted, RecordingSink]:
    client, sink = Scripted(script), RecordingSink()
    agent = AgentLoop(config=Config(permission_mode=mode, **cfg), registry=ToolRegistry(), client=client, sink=sink)
    agent.todo_store.replace([Todo(content="step 1", status="completed"),
                              Todo(content="step 2", status="in_progress"),
                              Todo(content="step 3", status="pending")])
    return agent, client, sink


def test_auto_mode_continues_until_todos_are_done():
    agent, client, sink = _agent([
        _text("Step 2 done. Next I'll do step 3."),                 # stops early -> nudged
        _todo_call("a", ["completed", "completed", "completed"]),
        _text("All done."),
    ])
    out = agent.run("go")
    assert out == "All done."
    assert agent.last_stop_reason == "done" and agent.last_auto_continues == 1 and agent.last_open_todos == 0
    nudge = client.seen[1][-1]["content"]
    assert nudge.startswith("<auto_continue>") and "[pending] step 3" in nudge
    assert any(e[0] == "notice" and e[1].startswith("auto-continue 1/5") for e in sink.events)


def test_manual_modes_never_auto_continue_but_report_open_todos():
    agent, client, _ = _agent([_text("Did step 2.")], mode=PermissionMode.NORMAL)
    agent.run("go")
    assert agent.last_stop_reason == "manual_mode" and agent.last_open_todos == 2
    assert len(client.seen) == 1


def test_question_waits_for_the_user():
    agent, client, _ = _agent([_text("Two options:\n1. A\n2. B\n\n你想用哪种方案？")])
    agent.run("go")
    assert agent.last_stop_reason == "needs_input" and len(client.seen) == 1


def test_stalls_when_the_nudge_produces_no_progress():
    agent, client, _ = _agent([_text("Progress report."), _text("Still just reporting.")])
    agent.run("go")
    assert agent.last_stop_reason == "stalled" and agent.last_auto_continues == 1
    assert len(client.seen) == 2


def test_auto_continue_limit_is_respected():
    agent, client, _ = _agent([
        _text("pause 1"), _todo_call("a", ["completed", "completed", "in_progress"]),
        _text("pause 2"), _todo_call("b", ["completed", "completed", "in_progress"]),
        _text("pause 3"),
    ], auto_continue_max=2)
    agent.run("go")
    assert agent.last_stop_reason == "auto_continue_limit" and agent.last_auto_continues == 2


def test_disabled_and_read_only_turns_do_not_continue():
    agent, _, _ = _agent([_text("report")], auto_continue=False)
    agent.run("go")
    assert agent.last_stop_reason == "auto_continue_off"

    agent, client, _ = _agent([_text("We are at step 2.")])
    async def as_question(text: str) -> TurnPolicy:
        return TurnPolicy(label="question", read_only=True)
    agent._turn_policies.append(as_question)
    agent.run("where are we?")
    assert agent.last_stop_reason == "read_only" and len(client.seen) == 1


def test_no_open_todos_means_plain_done():
    agent, client, _ = _agent([_text("hi")])
    agent.todo_store.replace([])
    agent.run("hello")
    assert agent.last_stop_reason == "done" and len(client.seen) == 1


def test_resumed_transcript_shows_auto_continue_as_marker():
    from codelet.web.server import _transcript

    out = _transcript([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "text", "text": "partial"}]},
        {"role": "user", "content": "<auto_continue>\nAutomatic continuation 1/5 (AUTO mode): ...\n</auto_continue>"},
    ])
    assert [e["role"] for e in out] == ["user", "assistant", "auto_continue"]
    assert out[2]["text"] == "1/5"
