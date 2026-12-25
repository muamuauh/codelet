"""Stage 3 regression tests: subagent presets/progress/streaming, scheduler barriers,
per-model cache isolation, MCP single-reader stdio, workspace file cache, and UI UX."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codelet.agent_loop import AgentLoop
from codelet.autonomy.checkpoint import CheckpointManager
from codelet.config import AutonomyConfig, Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.llm.openai_compat import OpenAICompatClient
from codelet.persistence import session as session_mod
from codelet.plugins.builtin.mcp import StdioMCPClient
from codelet.skills.loader import Skill, SkillIndex
from codelet.subagent.runner import (
    EXPLORE_TOOLS,
    SubAgentProgressSink,
    SubAgentSession,
    SubAgentSpec,
    _resolve_subagent_context_window,
    normalize_agent_type,
)
from codelet.tool_scheduler import dispatch_tools
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.task_tool import TaskTool
from codelet.web.server import create_app


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


class _DummyTool(Tool):
    def __init__(self, tool_name: str, *, read_only: bool = True) -> None:
        self._name = tool_name
        self._ro = read_only

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"dummy {self._name}"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"path": {"type": "string"}}}

    def is_read_only(self, params: dict[str, Any]) -> bool:
        return self._ro

    def execute(self, params: dict[str, Any]) -> ToolResult:
        return ToolResult(output=f"ok:{self._name}")


class _StreamingProbeClient(LLMClient):
    """Declares explicit `on_text` parameter like real OpenAI/Anthropic clients."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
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
    ) -> LLMResponse:
        self.calls.append({
            "system": system,
            "tools": tools or [],
            "model": model,
            "reasoning_effort": reasoning_effort,
            "prompt_cache_key": prompt_cache_key,
            "streamed": on_text is not None,
        })
        resp = self.responses.pop(0) if self.responses else LLMResponse(
            text_blocks=["done"],
            raw_content=[{"type": "text", "text": "done"}],
            stop_reason="end_turn",
        )
        if on_text is not None and resp.text_blocks:
            on_text(resp.text_blocks[0])
        return resp


def test_normalize_agent_type_and_task_read_only():
    assert normalize_agent_type("explore") == "explore"
    assert normalize_agent_type("research") == "explore"
    assert normalize_agent_type("Read-Only") == "explore"
    assert normalize_agent_type("audit") == "explore"
    assert normalize_agent_type("worker") == "worker"
    assert normalize_agent_type("general") == "worker"
    assert normalize_agent_type("") == "worker"

    cfg = Config(permission_mode=PermissionMode.AUTO)
    parent = AgentLoop(config=cfg, registry=ToolRegistry(), client=_StreamingProbeClient([]))
    tt = TaskTool(parent)
    assert tt.is_read_only({"agent_type": "explore"}) is True
    assert tt.is_read_only({"agent_type": "research"}) is True
    assert tt.is_read_only({"agent_type": "worker"}) is False
    assert tt.is_read_only({}) is False


@pytest.mark.asyncio
async def test_explore_preset_slim_prefix_streaming_and_progress_sink(tmp_path):
    reg = ToolRegistry()
    for tname, ro in (
        ("read_file", True),
        ("glob", True),
        ("grep", True),
        ("bash", False),
        ("write_file", False),
        ("edit_file", False),
    ):
        reg.register(_DummyTool(tname, read_only=ro))

    emitted: list[dict[str, Any]] = []

    class _ParentSink:
        wants_stream = True

        def _emit(self, frame: dict[str, Any]) -> None:
            emitted.append(frame)

    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        model="big-main-1m",
        aux_model="fast-aux-small",
        context_window=1_000_000,
        subagent_reasoning_effort="",
    )
    assert _resolve_subagent_context_window(cfg, "fast-aux-small") == 128_000
    assert _resolve_subagent_context_window(cfg, "big-main-1m") == 1_000_000

    skill_idx = SkillIndex({"heavy-skill": Skill(name="heavy-skill", description="very long skill", body="body")})
    client = _StreamingProbeClient([
        LLMResponse(
            tool_calls=[ToolCall(id="c1", name="grep", input={"pattern": "needle"})],
            raw_content=[{"type": "tool_use", "id": "c1", "name": "grep", "input": {"pattern": "needle"}}],
            stop_reason="tool_use",
        ),
        LLMResponse(
            text_blocks=["Found needle in a.py"],
            raw_content=[{"type": "text", "text": "Found needle in a.py"}],
            stop_reason="end_turn",
        ),
    ])

    parent = AgentLoop(
        config=cfg,
        registry=reg,
        client=client,
        skill_index=skill_idx,
        workspace=tmp_path,
    )
    parent._sink = _ParentSink()
    parent.set_cache_key("sess-1")

    session = SubAgentSession(
        parent_config=cfg,
        parent_registry=reg,
        client=client,
        parent_depth=0,
        skill_index=skill_idx,
        parent_loop=parent,
    )
    res = await session.run(
        SubAgentSpec(
            description="find needle",
            prompt="locate needle",
            agent_type="research",
            tool_use_id="task-call-42",
        )
    )
    assert "Found needle" in res.summary
    assert len(client.calls) == 2

    first_call = client.calls[0]
    # 1. Preset normalized to explore, routed to aux_model + low effort, stable cache key
    assert first_call["model"] == "fast-aux-small"
    assert first_call["reasoning_effort"] == "low"
    assert first_call["prompt_cache_key"] == "sess-1:sub:explore"
    # 2. Silent streaming enabled on streaming-capable client
    assert first_call["streamed"] is True
    # 3. Explore preset stripped write/shell tools and omitted skill index
    sent_tool_names = {t["name"] for t in first_call["tools"]}
    assert sent_tool_names.issubset(set(EXPLORE_TOOLS))
    assert "bash" not in sent_tool_names
    assert "write_file" not in sent_tool_names
    assert "heavy-skill" not in first_call["system"]
    # 4. Live progress event forwarded to parent sink with exact tool_use_id
    prog_events = [e for e in emitted if e.get("type") == "subagent_progress"]
    assert len(prog_events) >= 1
    assert prog_events[0]["tool_use_id"] == "task-call-42"
    assert prog_events[0]["agent_type"] == "explore"
    assert prog_events[0]["tool"] == "grep"


@pytest.mark.asyncio
async def test_subagent_skips_auto_checkpoint_and_tool_scheduler_barriers():
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        autonomy=AutonomyConfig(auto_checkpoint_enabled=True),
    )
    child = AgentLoop(config=cfg, registry=ToolRegistry(), client=_StreamingProbeClient([]), _is_subagent=True, _depth=1)
    await child._maybe_create_turn_checkpoint("write_file")
    assert child._turn_checkpoint_created is False

    # Scheduler barrier: write_file + worker task must serialize in separate waves
    order: list[str] = []

    async def _dispatch(call: ToolCall, batch: int) -> dict[str, Any]:
        order.append(f"start:{call.id}")
        await asyncio.sleep(0.02 if call.name == "write_file" else 0.005)
        order.append(f"end:{call.id}")
        return {"id": call.id}

    calls = [
        ToolCall(id="w1", name="write_file", input={"path": "a.py"}),
        ToolCall(id="t1", name="task", input={"agent_type": "worker", "description": "d", "prompt": "p"}),
    ]
    await dispatch_tools(calls, _dispatch, lambda c, e: {"err": str(e)})
    assert order.index("end:w1") < order.index("start:t1")


def test_openai_client_cache_downgrade_isolated_per_model():
    client = OpenAICompatClient(api_key="test-key", base_url="http://127.0.0.1:9/v1")
    client._prompt_cache_key_unsupported_models.add("cheap-aux")
    client._cache_control_unsupported_models.add("cheap-aux")
    assert "claude-sonnet-4" not in client._prompt_cache_key_unsupported_models
    assert "claude-sonnet-4" not in client._cache_control_unsupported_models


def test_checkpoint_atomic_write_and_session_cache_lock(tmp_path, monkeypatch):
    cp_file = tmp_path / "checkpoints.json"
    monkeypatch.setattr("codelet.autonomy.checkpoint._checkpoints_path", lambda: cp_file)
    mgr = CheckpointManager()
    mgr._write_all({"ws": [{"id": "cp1"}]})
    assert json.loads(cp_file.read_text(encoding="utf-8")) == {"ws": [{"id": "cp1"}]}
    # No lingering .tmp files
    assert list(tmp_path.glob("*.tmp")) == []

    assert session_mod._SESSION_META_CACHE_MAX >= 2048
    assert hasattr(session_mod, "_CACHE_LOCK")


def test_stdio_mcp_single_reader_handles_requests_cleanly():
    # Minimal inline Python JSON-RPC echo server over stdio
    script = (
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' in msg:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'echo': msg['method']}}), flush=True)\n"
    )
    mcp = StdioMCPClient("echo-test", [sys.executable, "-c", script], timeout=5.0)
    try:
        r1 = mcp.request("ping")
        r2 = mcp.request("tools/list")
        assert r1 == {"echo": "ping"}
        assert r2 == {"echo": "tools/list"}
        # Dedicated single reader thread stays alive across requests
        assert mcp._reader_thread is not None and mcp._reader_thread.is_alive()
    finally:
        mcp.close()


def test_server_subagent_timeout_static_cache_and_workspace_files_cache(tmp_path, monkeypatch):
    fake_settings = tmp_path / "settings.json"
    (tmp_path / "hello.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: fake_settings)
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "workspace_states.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Static assets use ETag revalidation (`no-cache`) instead of `no-store`; root stays `no-store`
    r_root = client.get("/")
    assert r_root.headers.get("cache-control") == "no-store"
    r_static = client.get("/static/style.css")
    assert r_static.status_code == 200
    assert r_static.headers.get("cache-control") == "no-cache"

    # subagent_timeout_seconds persists cleanly via /api/settings/general
    r_set = client.post("/api/settings/general", json={"subagent_timeout_seconds": 240.0})
    assert r_set.status_code == 200
    assert r_set.json()["general"]["subagent_timeout_seconds"] == 240.0

    # /api/workspace/files returns indexed files cleanly across cached & queried calls
    r_f1 = client.get("/api/workspace/files", params={"workspace": str(tmp_path)})
    r_f2 = client.get("/api/workspace/files", params={"workspace": str(tmp_path), "q": "hello"})
    assert r_f1.status_code == 200 and r_f2.status_code == 200
    assert any(f["path"] == "hello.py" for f in r_f2.json()["files"])


def test_stage3_frontend_ux_and_perf_contracts():
    app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")

    assert 'case "subagent_progress":' in app_js
    assert "function updateSubagentCardProgress(" in app_js
    assert "function _compactTrailingReadOnlyTools(" in app_js
    assert "function _measureAndFitCodeBlockBatch(" in app_js
    assert "_codeBlockRO.unobserve(" in app_js
    assert "async function _runBucketFetch(" in app_js
    # Plan approval card no longer auto-dismisses after 4.5s
    assert "scheduleAutoDismiss(" not in app_js

    assert ".tool > .tsubprog" in css
    assert ".ro-tool-group" in css
