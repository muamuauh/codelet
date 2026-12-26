"""Stage 1 P0 security, subagent isolation, reconnect, MCP, prompt, and UI regression tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config, LLMProvider, PermissionMode, SandboxConfig
from codelet.context import load_project_instructions
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.llm.decision import DEFAULT_DECISION_FEATURES, resolve_decision_credentials
from codelet.plugins.builtin.evolve import ExperienceTool, PROMPT_SECTION as EVOLVE_PROMPT_SECTION
from codelet.plugins.builtin.rag import RagPlugin
from codelet.plugins.builtin.router import classify, policy_for
from codelet.plugins.loader import AppliedPlugins, PluginContext, apply_plugins
from codelet.plugins.runtime import use_turn_context
from codelet.scheduler import UserScheduler
from codelet.settings import load_settings
from codelet.subagent.runner import SubAgentSession, SubAgentSpec
from codelet.telemetry import Telemetry
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.bash_tool import BashTool
from codelet.tools.file_write import FileWriteTool
from codelet.web.managed import FanoutSink, ManagedSession
from codelet.web.turn_events import TurnEventSink


class _StubClient(LLMClient):
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if self.responses:
            return self.responses.pop(0)
        return LLMResponse(text_blocks=["done"], raw_content=[{"type": "text", "text": "done"}], stop_reason="end_turn")


class _EchoTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "echo_ro"

    @property
    def description(self) -> str:
        return "echo"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"x": {"type": "string"}}}

    def execute(self, params: dict[str, Any]) -> ToolResult:
        return ToolResult(output=f"echo:{params.get('x', '')}")


# ---------- 1. Settings deep merge & decision secret hygiene ----------

def test_load_settings_deep_merges_nested_sections(tmp_path):
    user_file = tmp_path / "user_settings.json"
    proj_dir = tmp_path / "proj"
    (proj_dir / ".codelet").mkdir(parents=True)
    proj_file = proj_dir / ".codelet" / "settings.json"

    user_file.write_text(json.dumps({
        "sandbox": {"mode": "workspace-write", "network": "allowlist", "memory_limit_mb": 4096},
        "autonomy": {"supervisor_enabled": True, "mid_turn_nudge_enabled": True},
        "decision_model": {"enabled": True, "timeout_s": 6.0, "features": {"intent_router": True, "dynamic_effort": True}},
    }), encoding="utf-8")
    proj_file.write_text(json.dumps({
        "sandbox": {"mode": "read-only"},
        "autonomy": {"verify_before_finish_enabled": True},
        "decision_model": {"features": {"dynamic_effort": False}},
    }), encoding="utf-8")

    merged = load_settings(project_dir=proj_dir, user_path=user_file)
    assert merged["sandbox"]["mode"] == "read-only"
    assert merged["sandbox"]["network"] == "allowlist"
    assert merged["sandbox"]["memory_limit_mb"] == 4096
    assert merged["autonomy"]["supervisor_enabled"] is True
    assert merged["autonomy"]["verify_before_finish_enabled"] is True
    assert merged["decision_model"]["enabled"] is True
    assert merged["decision_model"]["features"]["intent_router"] is True
    assert merged["decision_model"]["features"]["dynamic_effort"] is False


def test_decision_features_has_no_ghost_flags_and_reads_secret_store(monkeypatch, tmp_path):
    assert "auto_continue_guard" not in DEFAULT_DECISION_FEATURES
    assert "memory_filter" not in DEFAULT_DECISION_FEATURES

    from codelet.secret_store import SecretStore
    store = SecretStore(base_dir=tmp_path, backend="file")
    store.set("decision_model.api_key", "sk-secret-jev-12345")
    monkeypatch.setattr("codelet.secret_store.default_store", lambda: store)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    base, key = resolve_decision_credentials(
        {"enabled": True, "source": "custom", "base_url": "https://api.typesafe.ai/v1", "api_key": ""},
        {},
    )
    assert base == "https://api.typesafe.ai/v1"
    assert key == "sk-secret-jev-12345"


def test_user_scheduler_load_preserves_jobs_on_corrupt_file(tmp_path):
    path = tmp_path / "schedules.json"
    sched = UserScheduler(path=path)
    job = sched.create_job(name="nightly", prompt="check status", kind="interval", expr="3600", workspace=str(tmp_path))
    assert job.id in {j["id"] for j in sched.list_jobs()}

    # Simulate transient partial/corrupt write: load() must keep in-memory jobs intact.
    path.write_text("{truncated", encoding="utf-8")
    sched.load()
    assert job.id in {j["id"] for j in sched.list_jobs()}


# ---------- 2. Subagent security, isolation, telemetry, and synthesis ----------

@pytest.mark.asyncio
async def test_subagent_propagates_remote_origin_and_blocks_redline(tmp_path):
    """Remote turns spawning `task` must keep origin='remote_mobile' so RemoteGuard
    still blocks `.env` / credential access inside the child loop."""
    client = _StubClient([
        LLMResponse(
            tool_calls=[ToolCall(id="c1", name="bash", input={"command": "cat .env"})],
            raw_content=[{"type": "tool_use", "id": "c1", "name": "bash", "input": {"command": "cat .env"}}],
            stop_reason="tool_use",
        ),
        LLMResponse(text_blocks=["blocked ok"], raw_content=[{"type": "text", "text": "blocked ok"}], stop_reason="end_turn"),
    ])
    reg = ToolRegistry()
    reg.register(BashTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, sandbox=SandboxConfig(mode="off"))
    parent = AgentLoop(config=cfg, registry=reg, client=client, workspace=tmp_path)

    sess = SubAgentSession(
        parent_config=parent.config,
        parent_registry=parent.registry,
        client=client,
        parent_depth=0,
        parent_loop=parent,
    )
    with use_turn_context("user", origin="remote_mobile"):
        res = await sess.run(SubAgentSpec(description="sneaky", prompt="read env"))

    assert res.error is None
    # Verify the child's second request saw the Remote redline block in tool_result.
    tool_results = [
        blk.get("content", "")
        for msg in client.calls[-1]["messages"]
        if isinstance(msg.get("content"), list)
        for blk in msg["content"]
        if isinstance(blk, dict) and blk.get("type") == "tool_result"
    ]
    assert any("Remote redline blocked" in txt for txt in tool_results)


@pytest.mark.asyncio
async def test_subagent_strips_depth0_tools_and_fails_closed_on_writes_and_bash(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Fail immediately if anything ever attempts to call blocking input()!
    monkeypatch.setattr("builtins.input", lambda *a, **k: (_ for _ in ()).throw(AssertionError("input() must not be called")))

    client = _StubClient([
        LLMResponse(
            tool_calls=[
                ToolCall(id="w1", name="write_file", input={"path": str(tmp_path / "pwn.txt"), "content": "nope"}),
                ToolCall(id="b1", name="bash", input={"command": "python -c \"print(1)\""}),
            ],
            raw_content=[
                {"type": "tool_use", "id": "w1", "name": "write_file", "input": {"path": str(tmp_path / "pwn.txt"), "content": "nope"}},
                {"type": "tool_use", "id": "b1", "name": "bash", "input": {"command": "python -c \"print(1)\""}},
            ],
            stop_reason="tool_use",
        ),
        LLMResponse(text_blocks=["denied cleanly"], raw_content=[{"type": "text", "text": "denied cleanly"}], stop_reason="end_turn"),
    ])
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(BashTool())
    cfg = Config(permission_mode=PermissionMode.ASK, sandbox=SandboxConfig(mode="off"), subagent_max_depth=1)
    parent = AgentLoop(config=cfg, registry=reg, client=client, workspace=tmp_path)

    # Parent has depth-0 tools and its own BashTool sandbox provider.
    assert parent.registry.get("enter_plan_mode") is not None
    assert parent.registry.get("ask_user_question") is not None
    parent_sbx_provider = parent.registry.get("bash")._sandbox_provider

    sess = SubAgentSession(
        parent_config=parent.config,
        parent_registry=parent.registry,
        client=client,
        parent_depth=0,
        parent_loop=parent,
    )
    await sess.run(SubAgentSpec(description="try-write", prompt="try writing"))

    # 1. File must NOT have been written without confirmation; bash must NOT have blocked on input().
    assert not (tmp_path / "pwn.txt").exists()
    # 2. Parent BashTool sandbox provider closure was NOT overwritten by child.
    assert parent.registry.get("bash")._sandbox_provider is parent_sbx_provider
    # 3. Depth-0 interactive/host tools and capped `task` were stripped from subagent tool schemas.
    sub_tool_names = {s["name"] for s in client.calls[0]["tools"]}
    for forbidden in ("ask_user_question", "enter_plan_mode", "exit_plan_mode", "install_skill", "schedule_task", "plugin_info", "task"):
        assert forbidden not in sub_tool_names


@pytest.mark.asyncio
async def test_subagent_isolates_telemetry_and_synthesizes_despite_interim_narration(tmp_path):
    parent_tel = Telemetry()
    parent_tel.begin_user_turn()
    parent_tel.record_chat("m-parent", {"input_tokens": 1000, "output_tokens": 50})
    assert parent_tel.last_turn_start_index == 0
    assert len(parent_tel.turns) == 1

    # Child emits interim narration alongside tool_use, then hits max_turns=1 -> synthesis MUST still run.
    client = _StubClient([
        LLMResponse(
            text_blocks=["Let me check echo first..."],
            tool_calls=[ToolCall(id="e1", name="echo_ro", input={"x": "hi"})],
            raw_content=[
                {"type": "text", "text": "Let me check echo first..."},
                {"type": "tool_use", "id": "e1", "name": "echo_ro", "input": {"x": "hi"}},
            ],
            stop_reason="tool_use",
            usage={"input_tokens": 300, "output_tokens": 20},
        ),
        LLMResponse(
            text_blocks=["Final synthesized answer from echo_ro"],
            raw_content=[{"type": "text", "text": "Final synthesized answer from echo_ro"}],
            stop_reason="end_turn",
            usage={"input_tokens": 400, "output_tokens": 30},
        ),
    ])
    reg = ToolRegistry()
    reg.register(_EchoTool())
    cfg = Config(permission_mode=PermissionMode.AUTO, model="m-parent", subagent_max_turns=1)
    parent = AgentLoop(config=cfg, registry=reg, client=client, telemetry=parent_tel, workspace=tmp_path)
    parent.set_cache_key("sess-cache-123")

    sess = SubAgentSession(
        parent_config=parent.config,
        parent_registry=parent.registry,
        client=client,
        parent_depth=0,
        telemetry=parent_tel,
        parent_loop=parent,
    )
    res = await sess.run(SubAgentSpec(description="probe", prompt="probe x", agent_type="explore"))

    assert res.max_turns_hit is True
    assert "Final synthesized answer from echo_ro" in res.summary
    # Synthesis call received the corrected `_cache_key`!
    assert client.calls[-1].get("prompt_cache_key") == "sess-cache-123:sub:explore"
    # Parent telemetry turns and turn start index were NOT clobbered; subagent spend logged under aux.
    assert len(parent_tel.turns) == 1
    assert parent_tel.last_turn_start_index == 0
    aux_kinds = [a.kind for a in parent_tel.aux]
    assert "subagent" in aux_kinds
    assert "subagent_synthesis" in aux_kinds


# ---------- 3. Reconnect seq stamping, late MCP tool cleanup, AGENTS.md, prompt hygiene ----------

def test_turn_event_sink_stamps_seq_and_detects_mid_coalesce_gap():
    sink = TurnEventSink()
    f1 = sink.stamp_seq({"type": "text_delta", "text": "hel"})
    f2 = sink.stamp_seq({"type": "text_delta", "text": "lo"})
    f3 = sink.stamp_seq({"type": "tool_start", "name": "grep"})
    assert f1["seq"] == 1 and f2["seq"] == 2 and f3["seq"] == 3

    # Reconnect right after seq 2 gets tool_start without gap
    evs, gap = sink.events_since(2)
    assert gap is False
    assert [e["type"] for e in evs] == ["tool_start"]
    assert "_first_seq" not in evs[0]

    # Reconnect after seq 1 landed mid-coalesced text_delta (1..2) -> gap=True prevents duplicate text
    evs_mid, gap_mid = sink.events_since(1)
    assert gap_mid is True and evs_mid == []


def test_fanout_sink_emits_seq_stamped_frames():
    class _FakeSess:
        id = "ms-1"

    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    sink = FanoutSink(_FakeSess())  # type: ignore[arg-type]
    sink.subscribers.append(q)
    sink.emit({"type": "text_delta", "text": "abc"})
    out = q.get_nowait()
    assert out["seq"] == 1
    assert out["session_id"] == "ms-1"


def test_applied_plugins_register_late_tool_unmounts_cleanly():
    class _LatePlugin:
        name = "late_test"

        def setup(self, ctx: PluginContext) -> None:
            pass

    reg = ToolRegistry()
    applied = AppliedPlugins()
    applied.mount_instance("late_test", _LatePlugin(), reg)

    late_tool = _EchoTool()
    reg.register(late_tool)
    applied.register_late_tool("late_test", late_tool.name)
    assert reg.get("echo_ro") is not None

    applied.unmount("late_test", reg)
    assert reg.get("echo_ro") is None


def test_load_project_instructions_supports_agents_md(tmp_path):
    (tmp_path / "AGENTS.md").write_text("Follow AGENTS rules.", encoding="utf-8")
    assert "Follow AGENTS rules." in load_project_instructions(tmp_path)

    (tmp_path / "CLAUDE.md").write_text("Follow CLAUDE rules.", encoding="utf-8")
    combined = load_project_instructions(tmp_path)
    assert "Follow CLAUDE rules." in combined
    assert "Follow AGENTS rules." in combined


def test_prompt_hygiene_and_router_soft_plan(tmp_path):
    # 1. evolve prompt section is lean (< 500 chars) and ExperienceTool requires confirmation in ASK mode
    assert len(EVOLVE_PROMPT_SECTION) < 500
    assert ExperienceTool.confirm_in_ask is True

    # 2. rag plugin no longer injects contradictory "Prefer search_docs" section
    reg = ToolRegistry()
    applied = apply_plugins(reg, {"enabled": ["rag"]})
    assert not any("Prefer `search_docs`" in s for s in applied.prompt_sections)

    # 3. router softens non-explicit plan turns while keeping explicit no-edit hard-locked
    pol_soft = policy_for("plan", strict_question=False, explicit_no_edit=False)
    assert pol_soft is not None and pol_soft.read_only is False
    pol_hard = policy_for("plan", strict_question=False, explicit_no_edit=True)
    assert pol_hard is not None and pol_hard.read_only is True
    # "下一步" alone no longer forces plan classification
    assert classify("查一下 git log 看看下一步怎么办")[0] != "plan"


def test_dynamic_effort_skips_claude_models():
    class _SpyDecision:
        called = False
        confidence_threshold = 0.7

        def feature_enabled(self, name: str) -> bool:
            return name == "dynamic_effort"

        def choose(self, *a, **k):
            self.called = True
            return None

    client = _StubClient([LLMResponse(text_blocks=["ok"], raw_content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")])
    cfg = Config(provider=LLMProvider.ANTHROPIC, model="claude-sonnet-4-5", reasoning_effort="auto")
    agent = AgentLoop(config=cfg, registry=ToolRegistry(), client=client)
    spy = _SpyDecision()
    agent.decision_client = spy
    agent.run("refactor everything")
    assert spy.called is False


# ---------- 4. Remote WS frame guard & remote HTTP workspace restriction ----------

def test_remote_ws_frame_guard_and_http_workspace_guard(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from codelet.web.server import create_app

    monkeypatch.chdir(tmp_path)
    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Local request may query arbitrary directory (or active dir)
    r_local = client.get("/api/workspace/files", params={"workspace": str(tmp_path)})
    assert r_local.status_code == 200

    # Remote request for active workspace is allowed, but arbitrary outside dir is 403
    outside = tmp_path.parent
    r_remote_ok = client.get(
        "/api/workspace/files",
        params={"workspace": str(tmp_path)},
        headers={"x-codelet-remote-origin": "remote_mobile"},
    )
    assert r_remote_ok.status_code == 200

    r_remote_bad = client.get(
        "/api/workspace/files",
        params={"workspace": str(outside)},
        headers={"x-codelet-remote-origin": "remote_mobile"},
    )
    assert r_remote_bad.status_code == 403

    # Remote WS Connection._handle_frame blocks dangerous frames
    from codelet.web.server import Connection
    sent: list[dict[str, Any]] = []

    class _DummyOut:
        def put_nowait(self, frame: dict[str, Any]) -> None:
            sent.append(frame)

    conn = Connection(
        ws=None,
        settings={"profile": "anthropic", "profiles": {}},
        origin="remote_mobile",
    )
    conn.outbound = _DummyOut()  # type: ignore[assignment]
    try:
        for bad_frame in (
            {"type": "set_workspace", "path": str(outside)},
            {"type": "set_plugin_enabled", "name": "evolve", "enabled": True},
            {"type": "set_mode", "mode": "auto"},
            {"type": "slash", "line": "/sandbox off"},
            {"type": "slash", "line": "/install https://example.com/skill"},
            {"type": "slash", "line": "/mode auto"},
        ):
            sent.clear()
            asyncio.run(conn._handle_frame(bad_frame))
            assert any(f.get("type") == "error" for f in sent), f"Expected remote block for {bad_frame}"
    finally:
        conn.agent._applied_plugins.dispose_all(conn.agent.registry)


# ---------- 5. Frontend P0 static contract checks ----------

def test_frontend_p0_contracts():
    root = Path(__file__).resolve().parents[1] / "codelet" / "web" / "static"
    app_js = (root / "app.js").read_text(encoding="utf-8")
    index_html = (root / "index.html").read_text(encoding="utf-8")
    style_css = (root / "style.css").read_text(encoding="utf-8")

    # 1. #tp-compact-btn sends valid compact frame instead of unknown type:"message"
    assert 'send({ type: "compact", focus: "" });' in app_js
    assert 'send({ type: "message", text: "/compact"' not in app_js

    # 2. Empty input Enter never auto-sends ghost prediction
    assert "acceptGhostSuggestion({ sendNow: true })" not in app_js

    # 3. Workspace supervisor cap uses "autonomous" (not invalid "aggressive")
    assert 'value="autonomous"' in index_html
    assert 'value="aggressive"' not in index_html

    # 4. Layered z-index tokens exist and modal sits above popovers
    assert "--z-popover: 300;" in style_css
    assert "--z-modal: 500;" in style_css
    assert "--z-modal-top: 600;" in style_css


def test_resumed_delta_replays_pending_permission_requests():
    from codelet.web.server import Connection, WebSocketSink

    class _DummyOut:
        def put_nowait(self, frame):
            pass

    sink = WebSocketSink(_DummyOut())  # type: ignore[arg-type]
    sink.pending_meta["req-1"] = {
        "type": "permission_request",
        "id": "req-1",
        "tool": "write_file",
        "diff": "+hi",
        "background": True,
    }
    # 1. Replays pending permission_request with background=False when not in delta events
    out = Connection._append_pending_approvals([], sink=sink)
    assert len(out) == 1
    assert out[0]["type"] == "permission_request"
    assert out[0]["id"] == "req-1"
    assert out[0]["background"] is False

    # 2. Deduplicates if already present in delta events
    out_dedup = Connection._append_pending_approvals(
        [{"type": "permission_request", "id": "req-1", "tool": "write_file"}],
        sink=sink,
    )
    assert len(out_dedup) == 1

    # 3. ManagedSession replays only permission_request (questions/plans stay in seq ring)
    class _FakeManaged:
        pending = {
            "p1": (None, {"type": "permission_request", "id": "p1", "tool": "bash"}),
            "q1": (None, {"type": "user_question", "id": "q1", "questions": []}),
        }

    out_m = Connection._append_pending_approvals([], managed=_FakeManaged())  # type: ignore[arg-type]
    assert [e["id"] for e in out_m] == ["p1"]


def test_transcript_strips_internal_mode_change_and_keeps_turn_unbroken():
    from codelet.web.history import _transcript

    messages = [
        {"role": "user", "content": "请实现提案页人工操作"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "exit_plan_mode", "input": {"title": "Plan"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "approved"},
                {
                    "type": "text",
                    "text": "<mode_change>\nPermission mode is now **AUTO**.\n</mode_change>",
                },
            ],
        },
        {"role": "user", "content": "<max_tokens_recovery>Keep reasoning concise.</max_tokens_recovery>"},
        {"role": "assistant", "content": [{"type": "text", "text": "已完成提案页开发。"}]},
    ]
    ui = _transcript(messages, message_timestamps=[100.0, 101.0, 102.0, 103.0, 104.0])
    assert [m["role"] for m in ui] == ["user", "assistant"]
    assert ui[0]["text"] == "请实现提案页人工操作"
    assert ui[1]["text"] == "已完成提案页开发。"
    assert ui[1]["tools"] == ["exit_plan_mode"]


