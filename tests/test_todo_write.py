"""TodoWrite tool tests."""
from __future__ import annotations

from codelet.tools.todo_write import TodoStore, TodoWriteTool


def test_replace_list_renders_table():
    tool = TodoWriteTool()
    result = tool.execute({"todos": [
        {"content": "design", "status": "completed"},
        {"content": "build", "status": "in_progress", "activeForm": "Building"},
        {"content": "test", "status": "pending"},
    ]})
    assert not result.is_error
    assert "design" in result.output
    assert "Building" in result.output  # active form shown for in_progress
    assert "test" in result.output


def test_rejects_multiple_in_progress():
    tool = TodoWriteTool()
    result = tool.execute({"todos": [
        {"content": "a", "status": "in_progress"},
        {"content": "b", "status": "in_progress"},
    ]})
    assert result.is_error
    assert "in_progress" in result.output


def test_rejects_invalid_status():
    tool = TodoWriteTool()
    result = tool.execute({"todos": [{"content": "x", "status": "blocked"}]})
    assert result.is_error


def test_empty_content_rejected():
    tool = TodoWriteTool()
    result = tool.execute({"todos": [{"content": "", "status": "pending"}]})
    assert result.is_error


def test_store_is_shared_with_external_consumers():
    store = TodoStore()
    tool = TodoWriteTool(store)
    tool.execute({"todos": [{"content": "shared", "status": "pending"}]})
    assert len(store.todos) == 1
    assert store.todos[0].content == "shared"
    assert "shared" in store.render()


def test_overwrite_drops_old_items():
    tool = TodoWriteTool()
    tool.execute({"todos": [{"content": "first", "status": "pending"}]})
    tool.execute({"todos": [{"content": "second", "status": "pending"}]})
    assert len(tool.store.todos) == 1
    assert tool.store.todos[0].content == "second"


def test_render_plain_is_compact_text_for_the_model():
    from codelet.tools.todo_write import Todo, TodoStore

    store = TodoStore()
    store.replace([Todo(content="baseline", status="completed"), Todo(content="runner", status="in_progress")])
    text = store.render_plain()
    assert text.splitlines()[1:] == ["1. [completed] baseline", "2. [in_progress] runner"]
    assert "┌" not in text and "│" not in text


def test_agent_loop_injects_todo_sync_hint_on_tool_result_without_breaking_cache(tmp_path):
    from codelet.agent_loop import AgentLoop
    from codelet.config import Config, PermissionMode
    from codelet.llm.base import LLMClient, LLMResponse, ToolCall

    (tmp_path / "f.py").write_text("a = 1\n", encoding="utf-8")

    class _TodoDriftClient(LLMClient):
        def __init__(self) -> None:
            self.calls = 0
            self.systems: list[str] = []
            self.saw_hint = False

        def chat(self, *, messages=None, system="", **kw) -> LLMResponse:
            self.calls += 1
            self.systems.append(system)
            for m in (messages or []):
                c = m.get("content")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_result" and "<todo_sync_hint>" in str(b.get("content") or ""):
                            self.saw_hint = True
            if self.calls == 1:
                call = ToolCall(
                    id="t1",
                    name="todo_write",
                    input={"todos": [
                        {"content": "Step 1 edit file", "status": "in_progress"},
                        {"content": "Step 2 verify", "status": "pending"},
                    ]},
                )
                return LLMResponse(text_blocks=[], tool_calls=[call], stop_reason="tool_use",
                                   raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}])
            if self.calls in (2, 3, 4):
                call = ToolCall(id=f"w{self.calls}", name="write_file", input={"path": "f.py", "content": f"a = {self.calls}\n"})
                return LLMResponse(text_blocks=[], tool_calls=[call], stop_reason="tool_use",
                                   raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}])
            if self.calls == 5:
                assert self.saw_hint is True
                call = ToolCall(
                    id="t2",
                    name="todo_write",
                    input={"todos": [
                        {"content": "Step 1 edit file", "status": "completed"},
                        {"content": "Step 2 verify", "status": "completed"},
                    ]},
                )
                return LLMResponse(text_blocks=[], tool_calls=[call], stop_reason="tool_use",
                                   raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}])
            return LLMResponse(text_blocks=["all done"], raw_content=[{"type": "text", "text": "all done"}], stop_reason="end_turn")

    cli = _TodoDriftClient()
    loop = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), client=cli, workspace=tmp_path)
    out = loop.run("完成两步修改")
    assert cli.saw_hint is True
    assert len(set(cli.systems)) == 1
    assert "all done" in out

