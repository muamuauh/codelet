"""P2 token savings (reasoning_content stripping, read_file dedup) & bounded memory tests."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.llm.openai_compat import OpenAICompatClient
from codelet.persistence import session as sess_mod
from codelet.tools.base import ToolRegistry


def test_strip_historical_turn_reasoning_content_keep_current_turn():
    messages = [
        {"role": "user", "content": "turn 1 prompt"},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "reasoning": "huge turn 1 thought chain"},
                {"type": "text", "text": "turn 1 answer"},
            ],
        },
        {"role": "user", "content": "turn 2 prompt"},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "reasoning": "current turn thought"},
                {"type": "tool_use", "id": "tc1", "name": "read_file", "input": {"path": "a.py"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tc1", "content": "ok"}],
        },
    ]
    oa = OpenAICompatClient._to_openai_messages(messages)
    # Turn 1 assistant message must NOT carry stale reasoning_content.
    assert "reasoning_content" not in oa[1]
    assert oa[1]["content"] == "turn 1 answer"
    # Current turn (after last real user prompt) MUST keep reasoning_content.
    assert oa[3]["reasoning_content"] == "current turn thought"


def test_duplicate_read_file_dedup_and_invalidation_on_edit(tmp_path: Path):
    target = tmp_path / "sample.py"
    body = "\n".join(f"line_{i} = {i}" for i in range(40)) + "\n"
    target.write_text(body, encoding="utf-8")

    step = {"n": 0}
    seen_tool_results: list[str] = []

    class _ScriptClient(LLMClient):
        def chat(self, *, messages, system, tools, model, max_tokens=8192, on_text=None):
            step["n"] += 1
            if messages and isinstance(messages[-1].get("content"), list):
                for b in messages[-1]["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        seen_tool_results.append(str(b.get("content") or ""))
            if step["n"] == 1:
                return LLMResponse(
                    tool_calls=[ToolCall(id="r1", name="read_file", input={"path": str(target)})],
                    raw_content=[{"type": "tool_use", "id": "r1", "name": "read_file", "input": {"path": str(target)}}],
                    stop_reason="tool_use",
                )
            if step["n"] == 2:
                # Re-read the exact same unchanged file -> should get compact dedup stub.
                return LLMResponse(
                    tool_calls=[ToolCall(id="r2", name="read_file", input={"path": str(target)})],
                    raw_content=[{"type": "tool_use", "id": "r2", "name": "read_file", "input": {"path": str(target)}}],
                    stop_reason="tool_use",
                )
            if step["n"] == 3:
                # Edit the file -> invalidates read cache.
                return LLMResponse(
                    tool_calls=[ToolCall(id="e1", name="edit_file", input={
                        "path": str(target),
                        "old_string": "line_0 = 0",
                        "new_string": "line_0 = 999",
                    })],
                    raw_content=[{"type": "tool_use", "id": "e1", "name": "edit_file", "input": {
                        "path": str(target),
                        "old_string": "line_0 = 0",
                        "new_string": "line_0 = 999",
                    }}],
                    stop_reason="tool_use",
                )
            if step["n"] == 4:
                # Read again after edit -> must return fresh content, NOT stub.
                return LLMResponse(
                    tool_calls=[ToolCall(id="r3", name="read_file", input={"path": str(target)})],
                    raw_content=[{"type": "tool_use", "id": "r3", "name": "read_file", "input": {"path": str(target)}}],
                    stop_reason="tool_use",
                )
            return LLMResponse(
                text_blocks=["done"],
                raw_content=[{"type": "text", "text": "done"}],
                stop_reason="end_turn",
            )

    reg = ToolRegistry.default()
    cfg = Config(permission_mode=PermissionMode.AUTO)
    loop = AgentLoop(cfg, registry=reg, client=_ScriptClient(), workspace=tmp_path)
    assert loop.run("inspect and edit") == "done"

    assert "line_0 = 0" in seen_tool_results[0]
    assert "unchanged since earlier read" in seen_tool_results[1]
    assert "line_0 = 999" in seen_tool_results[3]


def test_notes_cache_lru_is_bounded(tmp_path: Path):
    sess_mod._NOTES_CACHE.clear()
    for i in range(sess_mod._NOTES_CACHE_MAX + 5):
        sid = f"s{i}"
        sess_mod.append_note(sid, {"ts": float(i), "text": f"n{i}", "level": "info"}, tmp_path)
        sess_mod.load_notes(sid, tmp_path)
    assert len(sess_mod._NOTES_CACHE) <= sess_mod._NOTES_CACHE_MAX
