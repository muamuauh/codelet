"""Fewer model round-trips: multi-edit `edit_file`, batching guidance in the
system prompt, and safe parallel dispatch of writes to the same file."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.events import NullSink
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.file_edit import FileEditTool


def _file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "m.py"
    p.write_text(text, encoding="utf-8")
    return p


def test_multi_edit_applies_in_order(tmp_path):
    p = _file(tmp_path, "a = 1\nb = 2\nc = 3\n")
    res = FileEditTool().execute({"path": str(p), "edits": [
        {"old_string": "a = 1", "new_string": "a = 10"},
        {"old_string": "a = 10\nb = 2", "new_string": "a = 10\nb = 20"},   # sees the previous edit
        {"old_string": "c = 3", "new_string": "c = 30"},
    ]})
    assert not res.is_error, res.output
    assert p.read_text(encoding="utf-8") == "a = 10\nb = 20\nc = 30\n"
    assert "Applied 3 edit(s)" in res.output


def test_multi_edit_is_all_or_nothing(tmp_path):
    p = _file(tmp_path, "a = 1\nb = 2\n")
    res = FileEditTool().execute({"path": str(p), "edits": [
        {"old_string": "a = 1", "new_string": "a = 10"},
        {"old_string": "zzz", "new_string": "q"},
    ]})
    assert res.is_error and "edit #2" in res.output and "No changes were written" in res.output
    assert p.read_text(encoding="utf-8") == "a = 1\nb = 2\n"


def test_replace_all_and_uniqueness(tmp_path):
    p = _file(tmp_path, "foo(1)\nfoo(2)\n")
    res = FileEditTool().execute({"path": str(p), "old_string": "foo", "new_string": "bar"})
    assert res.is_error and "must be unique" in res.output and "replace_all" in res.output
    res = FileEditTool().execute({"path": str(p), "old_string": "foo", "new_string": "bar", "replace_all": True})
    assert not res.is_error and p.read_text(encoding="utf-8") == "bar(1)\nbar(2)\n"
    assert "2 replacement(s)" in res.output


def test_single_edit_unchanged_behaviour(tmp_path):
    p = _file(tmp_path, "x = 1\n")
    res = FileEditTool().execute({"path": str(p), "old_string": "x = 1", "new_string": "x = 2"})
    assert res.output == f"Replaced 1 occurrence in {p}"
    assert FileEditTool().execute({"path": str(p)}).is_error            # nothing to do
    assert FileEditTool().execute({"path": str(p), "old_string": "", "new_string": "y"}).is_error


def test_preview_shows_the_combined_diff(tmp_path):
    p = _file(tmp_path, "a = 1\nb = 2\n")
    diff = FileEditTool().preview_diff({"path": str(p), "edits": [
        {"old_string": "a = 1", "new_string": "a = 10"},
        {"old_string": "b = 2", "new_string": "b = 20"},
    ]})
    assert "+a = 10" in diff and "+b = 20" in diff
    bad = FileEditTool().preview_diff({"path": str(p), "edits": [{"old_string": "nope", "new_string": "x"}]})
    assert bad.startswith("(cannot preview:")


def test_system_prompt_asks_for_batched_calls():
    from codelet.system_prompt import build_system_prompt

    text = build_system_prompt(ToolRegistry())
    assert "Batch independent tool calls" in text and "`edits`" in text


# ---------------------------------------------------------------- dispatcher


class _SlowWrite(Tool):
    """Stands in for edit_file/write_file: records how many run at once per path."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.lock = threading.Lock()
        self.active: dict[str, int] = {}
        self.max_active: dict[str, int] = {}
        self.order: list[str] = []
        self.overall_active = 0
        self.overall_max = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "slow write"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"path": {"type": "string"}, "tag": {"type": "string"}}}

    def execute(self, params: dict[str, Any]) -> ToolResult:
        path = params["path"]
        with self.lock:
            self.active[path] = self.active.get(path, 0) + 1
            self.max_active[path] = max(self.max_active.get(path, 0), self.active[path])
            self.overall_active += 1
            self.overall_max = max(self.overall_max, self.overall_active)
        time.sleep(0.15)
        with self.lock:
            self.active[path] -= 1
            self.overall_active -= 1
            self.order.append(params.get("tag", ""))
        return ToolResult(output="ok")


class _NoLLM(LLMClient):
    def chat(self, **kw: Any) -> LLMResponse:  # pragma: no cover - not called
        raise AssertionError


def test_same_file_writes_run_in_order_other_files_in_parallel(tmp_path):
    tool = _SlowWrite("edit_file")
    reg = ToolRegistry()
    reg.register(tool)
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg,
                      client=_NoLLM(), sink=NullSink(), workspace=tmp_path)
    a, b = str(tmp_path / "a.py"), str(tmp_path / "b.py")
    calls = [
        ToolCall(id="1", name="edit_file", input={"path": a, "tag": "a1"}),
        ToolCall(id="2", name="edit_file", input={"path": b, "tag": "b1"}),
        ToolCall(id="3", name="edit_file", input={"path": a, "tag": "a2"}),
    ]
    results = asyncio.run(agent._dispatch_parallel(calls))
    assert [r["tool_use_id"] for r in results] == ["1", "2", "3"]        # API order preserved
    assert tool.max_active[a] == 1                                       # never two writers on a.py
    assert tool.order.index("a1") < tool.order.index("a2")               # in request order
    assert tool.overall_max == 2                                         # a.py and b.py overlapped


def test_real_parallel_edits_to_one_file_are_not_lost(tmp_path):
    p = _file(tmp_path, "one = 1\ntwo = 2\nthree = 3\n")
    reg = ToolRegistry()
    reg.register(FileEditTool())
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO), registry=reg,
                      client=_NoLLM(), sink=NullSink(), workspace=tmp_path)
    calls = [ToolCall(id=str(i), name="edit_file",
                      input={"path": str(p), "old_string": f"{w} = {i}", "new_string": f"{w} = {i * 10}"})
             for i, w in ((1, "one"), (2, "two"), (3, "three"))]
    results = asyncio.run(agent._dispatch_parallel(calls))
    assert not any(r.get("is_error") for r in results)
    assert p.read_text(encoding="utf-8") == "one = 10\ntwo = 20\nthree = 30\n"
