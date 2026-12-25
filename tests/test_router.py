"""Intent router (P3): questions, plans and vague requests run read-only.

The contract: restrict only on a confident call, fall through to the unrouted
behaviour otherwise, and let a short confirmation turn changes back on.
"""
from __future__ import annotations

from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.plugins.base import TurnPolicy
from codelet.plugins.builtin.router import classify
from codelet.tools.base import ToolRegistry
from codelet.tools.file_read import FileReadTool
from codelet.tools.file_write import FileWriteTool


@pytest.mark.parametrize("text, label", [
    ("calc.py 里的 divide 是做什么的？", "question"),
    ("Explain how the retry decorator works", "question"),
    ("为什么这里用 gather 而不是 TaskGroup", "question"),
    ("Where is the config loaded?", "question"),
    ("能帮我把 timeout 改成 30 秒吗？", "edit"),            # polite request phrased as a question
    ("Can you add tests for utils.py?", "edit"),
    ("把 parse_cfg 重命名为 load_config", "edit"),
    ("跑一下测试", "command"),
    ("Why is the build failing?", "command"),                # needs running, not read-only
    ("先别改代码，给我一个重构方案", "plan"),                  # plan beats the edit verb
    ("How should we split this module?", "plan"),
    ("请根据以下对方案的审阅意见修订计划（仍保持在 Plan 模式，暂不修改文件）：", "plan"),
    ("方案已批准，请按上述计划逐步开始实施。", "edit"),
    ("方案已批准，请开始按计划实施，并在实现时落实以下补充意见：\n1. 针对片段：「先别改」\n评论：这里也要改", "edit"),
    ("Plan approved. Please proceed with implementing the plan step by step.", "edit"),
    ("按上述方案开始实施吧", "edit"),
    ("帮我复盘最近的对话并自进化", "edit"),
    ("复盘并沉淀经验卡", "edit"),
    ("优化一下", None),                                      # vague requests fall through to main model
    ("fix it", "edit"),                                      # edit verb runs normally without unclear lock
    ("hello there", None),                                   # no signal: unrouted
])
def test_classify(text, label):
    assert classify(text)[0] == label


def test_a_confirmation_only_counts_after_a_restricted_turn():
    assert classify("好的，改吧", after_restricted=True)[0] == "edit"
    assert classify("go ahead", after_restricted=True)[0] == "edit"
    assert classify("好的", after_restricted=False)[0] is None


# ---------- through the loop ----------

class _Scripted(LLMClient):
    def __init__(self, script: list[LLMResponse]) -> None:
        self.script, self.calls = list(script), []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return self.script.pop(0) if self.script else LLMResponse(
            text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")


def _write(path: str) -> LLMResponse:
    call = ToolCall(id=f"toolu_{path}", name="write_file", input={"path": path, "content": "x"})
    return LLMResponse(tool_calls=[call], stop_reason="tool_use", raw_content=[
        {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}])


def _agent(client, tmp_path) -> AgentLoop:
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(FileReadTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={"enabled": ["router"]})
    return AgentLoop(config=cfg, registry=reg, client=client)


def _last_result(client) -> str:
    return client.calls[-1]["messages"][-1]["content"][0]["content"]


def test_question_turn_defaults_to_soft_advisory_and_strict_mode_opt_in(tmp_path, monkeypatch):
    from tests.test_events import RecordingSink

    monkeypatch.chdir(tmp_path)

    # Default mode: questions get an advisory hint without hard-locking tools.
    client = _Scripted([_write("soft_ok.py")])
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(FileReadTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={"enabled": ["router"]})
    agent = AgentLoop(config=cfg, registry=reg, client=client)
    agent.run("calc.py 里的 divide 是做什么的？")
    assert agent._turn is not None and agent._turn.label == "question" and not agent._turn.read_only
    assert "Advisory:" in client.calls[0]["messages"][0]["content"]
    assert (tmp_path / "soft_ok.py").exists()

    # Opt-in strict_question=True preserves legacy hard read-only lock until confirmed.
    client2 = _Scripted([_write("fixed.py")])
    reg2 = ToolRegistry()
    reg2.register(FileWriteTool())
    reg2.register(FileReadTool())
    cfg2 = Config(
        permission_mode=PermissionMode.AUTO,
        plugins={"enabled": ["router"], "config": {"router": {"strict_question": True}}},
    )
    sink = RecordingSink()
    agent2 = AgentLoop(config=cfg2, registry=reg2, client=client2, sink=sink)
    agent2.run("calc.py 里的 divide 是做什么的？")
    assert agent2._turn.label == "question" and agent2._turn.read_only
    assert not (tmp_path / "fixed.py").exists()
    assert "routed as 'question'" in _last_result(client2)
    assert "<turn_note>Routed as a question" in client2.calls[0]["messages"][0]["content"]
    assert not any(e[0] == "notice" and "Tell the user" in e[1] for e in sink.events)
    assert any(e[0] == "tool_result" and e[1] == "write_file" and e[3] is True for e in sink.events)

    client2.script = [_write("fixed.py")]
    agent2.run("好的，改吧")
    assert agent2._turn.label == "edit" and not agent2._turn.read_only
    assert (tmp_path / "fixed.py").exists()


def test_edit_turn_runs_as_if_unrouted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = _Scripted([_write("new.py")])
    agent = _agent(client, tmp_path)
    agent.run("创建一个 new.py")
    assert (tmp_path / "new.py").exists()


def test_plan_approval_prompt_is_not_blocked_by_router(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = _Scripted([_write("implemented.py")])
    agent = _agent(client, tmp_path)
    agent.run("方案已批准，请按上述计划逐步开始实施。")
    assert agent._turn is not None
    assert agent._turn.label == "edit" and not agent._turn.read_only
    assert (tmp_path / "implemented.py").exists()


def test_a_failing_policy_leaves_the_turn_unrouted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = _Scripted([_write("x.py")])
    agent = _agent(client, tmp_path)

    def broken(text: str) -> TurnPolicy:
        raise RuntimeError("classifier down")

    agent._turn_policies = [broken]
    agent.run("what is this?")
    assert agent._turn is None and (tmp_path / "x.py").exists()


def test_router_is_off_unless_enabled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = _Scripted([_write("x.py")])
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg, client=client)
    agent.run("what is this?")
    assert agent._turn is None and (tmp_path / "x.py").exists()


@pytest.mark.parametrize("text", [
    "继续", "继续执行", "继续吧", "开始", "开始吧", "动手吧", "执行吧", "continue", "Continue", "resume", "proceed",
])
def test_continue_commands_unlock_edits_after_restricted_or_active_session(text):
    assert classify(text, after_restricted=True)[0] == "edit"
    assert classify(text, after_restricted=False, has_context=True)[0] == "edit"


def test_continue_beats_unclear_decision_client_and_injects_policy_reset(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    client = _Scripted([_write("blocked.py")])
    agent = _agent(client, tmp_path)
    seen_states: list[str] = []

    class _AlwaysUnclearDC:
        confidence_threshold = 0.80

        def feature_enabled(self, name: str) -> bool:
            return name == "intent_router"

        def choose(self, *, state: str, instructions: str, criteria: dict) -> Any:
            seen_states.append(state)
            return SimpleNamespace(value="unclear", confidence=0.95)

    agent.decision_client = _AlwaysUnclearDC()
    agent.todos = [{"content": "Step 0", "status": "in_progress"}]

    # Turn 1: explicit no-edit planning turn -> hard read-only lock
    agent.run("先别改代码，给我一个排查方案")
    assert agent._turn is not None and agent._turn.read_only
    assert not (tmp_path / "blocked.py").exists()

    # Turn 2: user clicks "继续执行" -> sends "继续"
    client.script = [_write("fixed.py")]
    agent.run("继续")
    assert agent._turn is not None and agent._turn.label == "edit" and not agent._turn.read_only
    assert (tmp_path / "fixed.py").exists()
    # Rule matched directly without letting the auxiliary classifier misroute "继续" as unclear.
    assert seen_states == []
    # And the model explicitly received <turn_policy_reset> on the writable follow-up turn.
    sent_turn2 = client.calls[-2]["messages"][-1]["content"]
    assert "<turn_policy_reset>" in sent_turn2


def test_decision_classify_receives_conversation_context_hint(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    client = _Scripted([LLMResponse(text_blocks=["回复「冲吧」我就开始改。"],
                                    raw_content=[{"type": "text", "text": "回复「冲吧」我就开始改。"}],
                                    stop_reason="end_turn")])
    agent = _agent(client, tmp_path)
    seen_states: list[str] = []

    class _RecordingDC:
        confidence_threshold = 0.80

        def feature_enabled(self, name: str) -> bool:
            return name == "intent_router"

        def choose(self, *, state: str, instructions: str, criteria: dict) -> Any:
            seen_states.append(state)
            return SimpleNamespace(value="edit", confidence=0.95)

    agent.decision_client = _RecordingDC()
    agent.todos = [{"content": "Step 0", "status": "pending"}]
    agent.run("先别改代码，给我一个排查方案")
    client.script = [_write("go.py")]
    agent.run("冲吧")
    assert len(seen_states) == 1
    assert "Previous turn was read-only" in seen_states[0]
    assert "1 unfinished todo item(s)" in seen_states[0]
    assert "回复「冲吧」我就开始改" in seen_states[0]
    assert (tmp_path / "go.py").exists()


@pytest.mark.parametrize("text", [
    "确认，按你说的改吧",
    "确认，按你说的做吧",
    "好的，按你说的改吧",
    "可以，直接改",
    "没问题，动手吧",
    "按你说的来",
    "全做",
    "confirmed, go ahead",
])
def test_active_session_confirmations_never_misrouted_as_unclear(text):
    assert classify(text, after_restricted=False, has_context=True)[0] == "edit"


def test_affirmative_lead_before_question_or_no_edit_still_respected():
    assert classify("好的，先别改，先出个方案", after_restricted=True, has_context=True)[0] == "plan"
    assert classify("好的，为什么这里会报错？", after_restricted=False, has_context=True)[0] in ("question", "command")


def test_unclear_turn_unlocks_writes_immediately_after_ask_user_question(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ask_call = ToolCall(
        id="ask_u1",
        name="ask_user_question",
        input={
            "questions": [
                {
                    "header": "Scope",
                    "question": "Apply all 4 items?",
                    "options": [
                        {"label": "All 4", "description": "Full fix", "recommended": True},
                        {"label": "Only 1+2", "description": "Minimal fix"},
                    ],
                }
            ]
        },
    )
    step1 = LLMResponse(
        tool_calls=[ask_call],
        stop_reason="tool_use",
        raw_content=[{"type": "tool_use", "id": ask_call.id, "name": ask_call.name, "input": ask_call.input}],
    )
    step2 = _write("done_same_turn.py")
    client = _Scripted([step1, step2])
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(FileReadTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, plugins={})
    agent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        ask_user_callback=lambda qs: {"skipped": False, "answers": {"q0": {"selected": ["All 4"], "custom": ""}}},
    )
    # Simulate a custom plugin locking a turn as unclear (read-only).
    agent._turn_policies = [lambda _t: TurnPolicy("unclear", read_only=True, note="Clarify first.")]

    agent.run("优化一下")
    assert (tmp_path / "done_same_turn.py").exists()
    assert agent._turn is not None and not agent._turn.read_only
    # Tool result explicitly tells the model writes are unlocked and NOT to output another plan.
    ask_result_msg = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "[Turn unlocked" in ask_result_msg
    assert "Proceed directly with implementing" in ask_result_msg
    assert "produce the final concrete plan" not in ask_result_msg
    # Prefix immutability: the first user message sent in step 2 still matches step 1 (cache-friendly).
    assert client.calls[1]["messages"][0]["content"] == client.calls[0]["messages"][0]["content"]


def test_plan_mode_ask_user_question_keeps_plan_guidance_and_stays_readonly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ask_call = ToolCall(
        id="ask_p1",
        name="ask_user_question",
        input={
            "questions": [
                {
                    "header": "Design",
                    "question": "Pick storage?",
                    "options": [
                        {"label": "SQLite", "recommended": True},
                        {"label": "JSON"},
                    ],
                }
            ]
        },
    )
    step1 = LLMResponse(
        tool_calls=[ask_call],
        stop_reason="tool_use",
        raw_content=[{"type": "tool_use", "id": ask_call.id, "name": ask_call.name, "input": ask_call.input}],
    )
    step2 = _write("should_stay_blocked.py")
    client = _Scripted([step1, step2])
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.PLAN, plugins={"enabled": ["router"]})
    agent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        ask_user_callback=lambda qs: {"skipped": False, "answers": {"q0": {"selected": ["SQLite"], "custom": ""}}},
    )

    agent.run("优化一下")
    assert not (tmp_path / "should_stay_blocked.py").exists()
    ask_result_msg = client.calls[1]["messages"][-1]["content"][0]["content"]
    assert "produce the final concrete plan" in ask_result_msg

