"""Multi-Agent P0 + P1 + P2 tests:
- P0: explore preset activation & auto-inference, synthesis warm-cache preservation + aux fallback,
      trivial/fragmented summary deterministic recovery, transient API error retry & partial recovery.
- P1: resumable subagents (`agent_id` + `resume`), parallel shared-workspace write guard,
      optional git worktree isolation & cleanup.
- P2: structured SubAgent step trace recording & frontend contract.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.subagent.runner import (
    SubAgentSession,
    SubAgentSpec,
    infer_agent_type,
    normalize_effort,
    resolve_subagent_budget,
)
from codelet.system_prompt import build_system_prompt
from codelet.tool_scheduler import _is_barrier_call
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.file_write import FileWriteTool
from codelet.tools.task_tool import TaskTool


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


def _text(text: str) -> LLMResponse:
    return LLMResponse(
        text_blocks=[text],
        raw_content=[{"type": "text", "text": text}],
        stop_reason="end_turn",
    )


def _tool(*calls: ToolCall, narration: str = "") -> LLMResponse:
    raw: list[dict[str, Any]] = []
    if narration:
        raw.append({"type": "text", "text": narration})
    raw.extend(
        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input}
        for c in calls
    )
    return LLMResponse(
        text_blocks=[narration] if narration else [],
        tool_calls=list(calls),
        raw_content=raw,
        stop_reason="tool_use",
    )


class _ProbeTool(Tool):
    def __init__(self, tool_name: str = "probe", *, read_only: bool = True, fail: bool = False) -> None:
        self._name = tool_name
        self._ro = read_only
        self._fail = fail

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"probe tool {self._name}"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"query": {"type": "string"}}}

    def is_read_only(self, params: dict[str, Any]) -> bool:
        return self._ro

    def execute(self, params: dict[str, Any]) -> ToolResult:
        if self._fail:
            return ToolResult(output="boom: simulated tool failure", is_error=True)
        return ToolResult(
            output=f"Finding for {params.get('query', 'q')}: confirmed module architecture in detail."
        )


class _QueueClient(LLMClient):
    """Scripted client supporting exceptions, kwargs inspection, and per-call outcomes."""

    def __init__(self, items: list[Any]) -> None:
        self.items = list(items)
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
        model: str = "",
        max_tokens: int = 1024,
        on_text=None,
        on_reasoning=None,
        reasoning_effort: str | None = None,
        prompt_cache_key: str | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls.append({
            "messages": messages,
            "system": system,
            "tools": tools or [],
            "model": model,
            "reasoning_effort": reasoning_effort,
            "prompt_cache_key": prompt_cache_key,
        })
        nxt = self.items.pop(0) if self.items else _text("default final summary text with enough detail.")
        if isinstance(nxt, BaseException):
            raise nxt
        if callable(nxt):
            return nxt(self.calls[-1])
        return nxt


# ---------- P0 tests ----------

def test_p0_task_schema_infer_agent_type_and_prompt_guidance():
    cfg = Config(permission_mode=PermissionMode.AUTO)
    reg = ToolRegistry()
    parent = AgentLoop(config=cfg, registry=reg, client=_QueueClient([]))
    tt = TaskTool(parent)

    props = tt.input_schema["properties"]
    assert props["agent_type"]["enum"] == ["explore", "worker"]
    assert "resume" in props
    assert props["isolation"]["enum"] == ["shared", "worktree"]

    # Explicit always wins
    assert infer_agent_type("worker", description="audit code", prompt="read only") == "worker"
    assert infer_agent_type("research", description="edit files", prompt="write patch") == "explore"

    # Omitted infers explore for read-only audit/research prompts, worker for edits/empty
    assert infer_agent_type(None, description="Audit auth flow", prompt="Inspect login modules and summarize") == "explore"
    assert infer_agent_type(None, description="调研插件架构", prompt="只读梳理现有插件与钩子") == "explore"
    assert infer_agent_type(None, description="Audit and fix auth", prompt="Inspect and fix bug in auth.py") == "worker"
    assert infer_agent_type(None, description="实现 P1", prompt="修改 runner.py 并运行 pytest") == "worker"
    assert infer_agent_type(None, description="", prompt="") == "worker"

    # Explicit read-only tool whitelist infers explore
    assert infer_agent_type(None, description="scan", prompt="check repo", allowed_tools=["grep", "read_file"]) == "explore"

    # System prompt Rule 7 guides explore/worker/resume/worktree
    sys_prompt = build_system_prompt(parent.registry, permission_mode="auto")
    assert 'agent_type="explore"' in sys_prompt
    assert 'agent_type="worker"' in sys_prompt
    assert "resume=" in sys_prompt
    assert 'isolation="worktree"' in sys_prompt


@pytest.mark.asyncio
async def test_p0_synthesis_prefers_warm_child_model_and_falls_back_to_aux():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True))
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        model="primary-model",
        aux_model="cheap-aux-model",
        subagent_max_turns=1,
    )

    # Case 1: primary synthesis succeeds -> stays on child's own model + tool schemas + cache key
    client1 = _QueueClient([
        _tool(ToolCall(id="c1", name="read_file", input={"query": "a"})),
        _text("Warm-cache synthesis completed with concrete findings from read_file."),
    ])
    parent1 = AgentLoop(config=cfg, registry=reg, client=client1)
    parent1.set_cache_key("sess-cache")
    sess1 = SubAgentSession(
        parent_config=cfg,
        parent_registry=reg,
        client=client1,
        parent_depth=0,
        parent_loop=parent1,
    )
    res1 = await sess1.run(SubAgentSpec(description="work", prompt="inspect and edit", agent_type="worker"))
    assert res1.max_turns_hit is True
    assert "Warm-cache synthesis completed" in res1.summary
    assert len(client1.calls) == 2
    # Synthesis reused primary-model + tool schemas + cache key!
    assert client1.calls[1]["model"] == "primary-model"
    assert client1.calls[1]["prompt_cache_key"] == "sess-cache:sub:worker"
    assert len(client1.calls[1]["tools"]) == len(client1.calls[0]["tools"])

    # Case 2: primary synthesis fails -> falls back to aux_model with tools=[]
    client2 = _QueueClient([
        _tool(ToolCall(id="c1", name="read_file", input={"query": "b"})),
        RuntimeError("primary overloaded"),
        _text("Fallback aux synthesis succeeded with full findings."),
    ])
    sess2 = SubAgentSession(
        parent_config=cfg,
        parent_registry=reg,
        client=client2,
        parent_depth=0,
    )
    res2 = await sess2.run(SubAgentSpec(description="work2", prompt="inspect and edit", agent_type="worker"))
    assert "Fallback aux synthesis succeeded" in res2.summary
    assert client2.calls[1]["model"] == "primary-model"
    assert client2.calls[2]["model"] == "cheap-aux-model"
    assert client2.calls[2]["tools"] == []


@pytest.mark.asyncio
async def test_p0_recovers_partial_findings_on_fragmented_or_divider_summary():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True))

    # Case 1: max_turns hit with interim narration + failed synthesis -> must NOT return bare narration
    cfg1 = Config(permission_mode=PermissionMode.AUTO, subagent_max_turns=1)
    client1 = _QueueClient([
        _tool(
            ToolCall(id="c1", name="read_file", input={"query": "auth"}),
            narration="Now let me implement the plugin branch:",
        ),
        RuntimeError("synth unavailable"),
    ])
    sess1 = SubAgentSession(parent_config=cfg1, parent_registry=reg, client=client1, parent_depth=0)
    res1 = await sess1.run(SubAgentSpec(description="wire plugin", prompt="do work", agent_type="worker"))
    assert res1.max_turns_hit is True
    assert "partial progress recovered below" in res1.summary
    assert "confirmed module architecture in detail" in res1.summary

    # Case 2: normal end_turn after tools with divider-only '---' -> deterministic recovery
    cfg2 = Config(permission_mode=PermissionMode.AUTO, subagent_max_turns=5)
    client2 = _QueueClient([
        _tool(ToolCall(id="c1", name="read_file", input={"query": "billing"})),
        _text("---"),
    ])
    sess2 = SubAgentSession(parent_config=cfg2, parent_registry=reg, client=client2, parent_depth=0)
    res2 = await sess2.run(SubAgentSpec(description="check billing", prompt="check", agent_type="worker"))
    assert "terse final message" in res2.summary
    assert "confirmed module architecture in detail" in res2.summary


@pytest.mark.asyncio
async def test_p0_transient_api_error_retries_once_on_cold_and_recovers_mid_run():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True))
    cfg = Config(permission_mode=PermissionMode.AUTO, subagent_timeout_seconds=30.0)

    # Case 1: cold ConnectionError (0 turns) retries once and succeeds
    client1 = _QueueClient([
        ConnectionError("APIConnectionError: temporary reset"),
        _text("Recovered cleanly after one transient retry."),
    ])
    sess1 = SubAgentSession(parent_config=cfg, parent_registry=reg, client=client1, parent_depth=0)
    res1 = await sess1.run(SubAgentSpec(description="retry check", prompt="say hi", agent_type="worker"))
    assert res1.error is None
    assert "Recovered cleanly after one transient retry" in res1.summary
    assert len(client1.calls) == 2

    # Case 2: mid-run ConnectionError after a tool call recovers partial findings (not lost!)
    client2 = _QueueClient([
        _tool(ToolCall(id="c1", name="read_file", input={"query": "research_topic"})),
        ConnectionError("APIConnectionError: mid-stream drop"),
    ])
    parent2 = AgentLoop(config=cfg, registry=reg, client=client2)
    tt = TaskTool(parent2)
    tr = await tt.aexecute({"description": "long research", "prompt": "research topic", "agent_type": "explore"})
    assert tr.is_error is False  # work was recovered!
    assert "confirmed module architecture in detail" in tr.output
    assert "partial_error=" in tr.output
    assert "agent_id=sub_" in tr.output


# ---------- P1 tests ----------

@pytest.mark.asyncio
async def test_p1_resumable_subagent_reuses_warm_context_and_rejects_unknown_id():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True))
    cfg = Config(permission_mode=PermissionMode.AUTO)

    seen_second_turn_messages: list[dict[str, Any]] = []

    def _on_second_turn(call: dict[str, Any]) -> LLMResponse:
        seen_second_turn_messages.extend(call["messages"])
        return _text("Follow-up completed using warm prior context.")

    client = _QueueClient([
        _text("First pass remembered SECRET_FINDING_42."),
        _on_second_turn,
    ])
    parent = AgentLoop(config=cfg, registry=reg, client=client)
    tt = TaskTool(parent)

    r1 = await tt.aexecute({
        "description": "initial explore",
        "prompt": "inspect code",
        "agent_type": "explore",
    })
    assert not r1.is_error
    m = re.search(r"agent_id=(sub_[a-f0-9]+)", r1.output)
    assert m, f"missing agent_id in: {r1.output}"
    agent_id = m.group(1)
    assert agent_id in parent._subagent_sessions
    assert tt.is_read_only({"resume": agent_id}) is True

    # Resume the exact same subagent
    r2 = await tt.aexecute({
        "description": "follow-up",
        "prompt": "now verify edge case",
        "resume": agent_id,
    })
    assert not r2.is_error
    assert "resumed=True" in r2.output
    assert f"agent_id={agent_id}" in r2.output
    # Second turn saw the first turn's assistant message in warm context!
    serialized = str(seen_second_turn_messages)
    assert "SECRET_FINDING_42" in serialized
    assert "now verify edge case" in serialized

    # Unknown agent_id fails cleanly
    r_bad = await tt.aexecute({
        "description": "bad resume",
        "prompt": "continue",
        "resume": "sub_deadbeef",
    })
    assert r_bad.is_error is True
    assert "not found" in r_bad.output


@pytest.mark.asyncio
async def test_p1_parallel_shared_write_guard_notifies_sibling_conflict(tmp_path):
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.AUTO)

    captured_tool_results: list[str] = []

    def _finish_and_capture(call: dict[str, Any]) -> LLMResponse:
        for msg in call["messages"]:
            if msg.get("role") == "user" and isinstance(msg.get("content"), list):
                for b in msg["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        captured_tool_results.append(str(b.get("content") or ""))
        return _text("Finished writing shared.txt cleanly.")

    client = _QueueClient([
        _tool(ToolCall(id="w1", name="write_file", input={"path": "shared.txt", "content": "from A\n"})),
        _finish_and_capture,
        _tool(ToolCall(id="w2", name="write_file", input={"path": "shared.txt", "content": "from B\n"})),
        _finish_and_capture,
    ])
    parent = AgentLoop(config=cfg, registry=reg, client=client, workspace=tmp_path)
    tt = TaskTool(parent)

    r1 = await tt.aexecute({"description": "writer A", "prompt": "write A", "agent_type": "worker"})
    r2 = await tt.aexecute({"description": "writer B", "prompt": "write B", "agent_type": "worker"})
    assert not r1.is_error and not r2.is_error
    assert any("parallel-write notice" in txt and "writer A" in txt for txt in captured_tool_results)


@pytest.mark.asyncio
async def test_p1_git_worktree_isolation_clean_and_dirty_lifecycle(tmp_path):
    # Initialize a real minimal git repo in tmp_path
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "base.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Worktree-isolated task is NOT a shared-workspace barrier in tool_scheduler
    assert _is_barrier_call(ToolCall(
        id="wt", name="task",
        input={"description": "iso", "prompt": "edit", "agent_type": "worker", "isolation": "worktree"},
    )) is False

    reg = ToolRegistry()
    reg.register(FileWriteTool())
    cfg = Config(permission_mode=PermissionMode.AUTO)

    # 1. Clean worktree run -> auto-removed immediately
    client_clean = _QueueClient([_text("Checked repo in isolated worktree without changes.")])
    parent = AgentLoop(config=cfg, registry=reg, client=client_clean, workspace=repo)
    sess_clean = SubAgentSession(
        parent_config=cfg, parent_registry=reg, client=client_clean, parent_depth=0, parent_loop=parent,
    )
    res_clean = await sess_clean.run(SubAgentSpec(
        description="clean check", prompt="inspect only", agent_type="worker", isolation="worktree",
    ))
    assert res_clean.worktree_path is None
    assert res_clean.worktree_dirty is False

    # 2. Dirty worktree run -> writes stay isolated from main repo, worktree kept & reported, then cleaned up
    client_dirty = _QueueClient([
        _tool(ToolCall(id="w1", name="write_file", input={"path": "isolated.txt", "content": "sandboxed edit\n"})),
        _text("Created isolated.txt in isolated worktree."),
    ])
    sess_dirty = SubAgentSession(
        parent_config=cfg, parent_registry=reg, client=client_dirty, parent_depth=0, parent_loop=parent,
    )
    res_dirty = await sess_dirty.run(SubAgentSpec(
        description="isolated edit", prompt="create isolated.txt", agent_type="worker", isolation="worktree",
    ))
    assert res_dirty.worktree_dirty is True
    assert res_dirty.worktree_path is not None
    wt_dir = Path(res_dirty.worktree_path)
    try:
        assert wt_dir.exists()
        assert (wt_dir / "isolated.txt").read_text(encoding="utf-8") == "sandboxed edit\n"
        # Main repo must NOT be modified!
        assert not (repo / "isolated.txt").exists()
        assert "[worktree isolation]" in res_dirty.summary
        assert "isolated.txt" in res_dirty.summary
    finally:
        cleaned = parent.cleanup_subagent_worktrees()
        assert cleaned >= 1
        assert not wt_dir.exists()


# ---------- P2 tests ----------

@pytest.mark.asyncio
async def test_p2_subagent_step_trace_recording_and_ui_contract():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True, fail=False))
    reg.register(_ProbeTool("grep", read_only=True, fail=True))

    emitted: list[dict[str, Any]] = []

    class _ParentSink:
        wants_stream = True

        def _emit(self, frame: dict[str, Any]) -> None:
            emitted.append(frame)

    cfg = Config(permission_mode=PermissionMode.AUTO)
    client = _QueueClient([
        _tool(ToolCall(id="s1", name="read_file", input={"query": "alpha"})),
        _tool(ToolCall(id="s2", name="grep", input={"query": "beta"})),
        _text("Completed two-step exploration with full trace."),
    ])
    parent = AgentLoop(config=cfg, registry=reg, client=client)
    parent._sink = _ParentSink()

    sess = SubAgentSession(
        parent_config=cfg, parent_registry=reg, client=client, parent_depth=0, parent_loop=parent,
    )
    res = await sess.run(SubAgentSpec(
        description="trace test",
        prompt="explore alpha and beta",
        agent_type="explore",
        tool_use_id="task-ui-99",
    ))

    assert len(res.steps) == 2
    assert res.steps[0]["tool"] == "read_file"
    assert res.steps[0]["status"] == "ok"
    assert isinstance(res.steps[0]["duration_ms"], float)
    assert res.steps[1]["tool"] == "grep"
    assert res.steps[1]["status"] == "error"

    final_frames = [e for e in emitted if e.get("type") == "subagent_progress" and e.get("final")]
    assert len(final_frames) == 1
    assert final_frames[0]["tool_use_id"] == "task-ui-99"
    assert final_frames[0]["agent_id"] == res.agent_id
    assert len(final_frames[0]["steps"]) == 2

    # Frontend contract verification
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    assert "function _parseSubagentMeta(" in app_js
    assert "function _applySubagentHeaderChip(" in app_js
    assert "function _renderSubagentTrace(" in app_js
    assert ".tsubtrace" in css
    assert ".tsub-chip" in css


# ---------- Effort budget tiers & graceful wind-down nudge ----------

def test_subagent_effort_budget_tiers_and_timeout_scaling():
    assert Config().subagent_max_turns == 35

    # Standard role-aware defaults
    assert resolve_subagent_budget("explore", None, cfg_turns=35, cfg_timeout=180.0) == (20, 180.0, "standard")
    assert resolve_subagent_budget("worker", None, cfg_turns=35, cfg_timeout=180.0) == (35, 280.0, "standard")

    # Quick tier tightens turns and timeout
    assert resolve_subagent_budget("explore", "quick", cfg_turns=35, cfg_timeout=180.0) == (12, 120.0, "quick")
    assert resolve_subagent_budget("worker", "fast", cfg_turns=35, cfg_timeout=180.0) == (18, 120.0, "quick")

    # Thorough tier expands turns and extends soft timeout
    assert resolve_subagent_budget("explore", "thorough", cfg_turns=35, cfg_timeout=180.0) == (35, 360.0, "thorough")
    assert resolve_subagent_budget("worker", "very thorough", cfg_turns=35, cfg_timeout=180.0) == (60, 480.0, "thorough")

    # Explicit max_turns override wins over effort and scales timeout when appropriate
    assert resolve_subagent_budget("worker", "quick", cfg_turns=35, cfg_timeout=180.0, max_turns_override=50) == (50, 400.0, "quick")
    # Explicit timeout_override and unlimited (0.0) are always preserved verbatim
    assert resolve_subagent_budget("worker", "thorough", cfg_turns=35, cfg_timeout=180.0, timeout_override=25.0) == (60, 25.0, "thorough")
    assert resolve_subagent_budget("worker", "thorough", cfg_turns=35, cfg_timeout=0.0) == (60, 0.0, "thorough")
    # Small test configs are never inflated
    assert resolve_subagent_budget("worker", "standard", cfg_turns=5, cfg_timeout=0.5) == (5, 0.5, "standard")
    assert normalize_effort("deep") == "thorough"

    cfg = Config(permission_mode=PermissionMode.AUTO)
    parent = AgentLoop(config=cfg, registry=ToolRegistry(), client=_QueueClient([]))
    tt = TaskTool(parent)
    assert tt.input_schema["properties"]["effort"]["enum"] == ["quick", "standard", "thorough"]
    assert "effort" in build_system_prompt(parent.registry, permission_mode="auto")


@pytest.mark.asyncio
async def test_subagent_graceful_wind_down_nudge_at_two_steps_remaining():
    reg = ToolRegistry()
    reg.register(_ProbeTool("read_file", read_only=True))
    cfg = Config(permission_mode=PermissionMode.AUTO, subagent_max_turns=4)

    seen_after_step2: list[str] = []

    def _capture_step3(call: dict[str, Any]) -> LLMResponse:
        for msg in call["messages"]:
            if msg.get("role") == "user" and isinstance(msg.get("content"), list):
                for b in msg["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        seen_after_step2.append(str(b.get("content") or ""))
        return _text("Wrapped up cleanly right after receiving the 2-step budget notice.")

    client = _QueueClient([
        _tool(ToolCall(id="t1", name="read_file", input={"query": "step1"})),
        _tool(ToolCall(id="t2", name="read_file", input={"query": "step2"})),
        _capture_step3,
    ])
    sess = SubAgentSession(parent_config=cfg, parent_registry=reg, client=client, parent_depth=0)
    res = await sess.run(SubAgentSpec(description="wind down", prompt="check repo", agent_type="worker"))

    assert res.max_turns_hit is False
    assert "Wrapped up cleanly" in res.summary
    assert any("<budget_notice>" in txt and "2 step(s) remaining" in txt for txt in seen_after_step2)
