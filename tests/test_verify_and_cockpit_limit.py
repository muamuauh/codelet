"""Regression tests for:
1. Recognition of custom test tools (e.g. `pytest_lean`) & bash checks in
   `last_ran_tests` and `TurnReport.checks` (fixing stale 'Unverified' & false nudges).
2. Persistence and catalog-refresh protection of Cockpit `set_context_limit` (e.g. 500K).
"""
from __future__ import annotations

from typing import Any

from codelet.agent_loop import AgentLoop, _verification_check_label
from codelet.autonomy.advisor import collect_inline_nudges
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.file_write import FileWriteTool


class _PytestLeanTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "pytest_lean"

    @property
    def description(self) -> str:
        return "Run project pytest suite with lean output."

    @property
    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"paths": {"type": "string"}}}

    def execute(self, params: dict[str, Any]) -> ToolResult:
        return ToolResult(output="1061 passed in 12.3s")


class _ScriptedClient(LLMClient):
    def __init__(self, script: list[LLMResponse]) -> None:
        self.script = list(script)

    def chat(self, **kwargs: Any) -> LLMResponse:
        if self.script:
            return self.script.pop(0)
        return LLMResponse(
            text_blocks=["all good"],
            raw_content=[{"type": "text", "text": "all good"}],
            stop_reason="end_turn",
        )


def _tc(cid: str, name: str, inp: dict[str, Any]) -> LLMResponse:
    call = ToolCall(id=cid, name=name, input=inp)
    return LLMResponse(
        tool_calls=[call],
        stop_reason="tool_use",
        raw_content=[{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}],
    )


def test_verification_check_label_recognizes_custom_and_bash_checks():
    assert _verification_check_label("pytest_lean", {}) == "pytest_lean"
    assert _verification_check_label("run_tests", {}) == "run_tests"
    assert _verification_check_label("verify_build", {}) == "verify_build"
    assert _verification_check_label("bash", {"command": "pytest -q tests/"}) == "pytest -q tests/"
    assert _verification_check_label("bash", {"command": "git diff --check"}) == "git diff --check"
    assert _verification_check_label("bash", {"command": "Get-ChildItem"}) is None
    assert _verification_check_label("read_file", {"path": "test_foo.py"}) is None
    assert _verification_check_label("edit_file", {"path": "test_foo.py"}) is None


def test_custom_test_tool_marks_turn_verified_and_suppresses_nudge(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(_PytestLeanTool())
    client = _ScriptedClient([
        _tc("c1", "write_file", {"path": "app.py", "content": "x = 1\n"}),
        _tc("c2", "pytest_lean", {"paths": "tests/"}),
    ])
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO, plugins={}), registry=reg, client=client)
    agent.run("fix app.py and test")

    assert agent.last_ran_tests is True
    assert agent.reports
    checks = agent.reports[-1]["checks"]
    assert len(checks) == 1
    assert checks[0]["name"] == "pytest_lean"
    assert checks[0]["ok"] is True
    assert not checks[0].get("before_edit")

    # Inline nudge must NOT ask to run tests again.
    nudges = collect_inline_nudges(
        edited_files=agent.last_edited_files,
        ran_tests=agent.last_ran_tests,
        context_ratio=0.2,
    )
    assert not any(n["id"] == "unverified_edits" for n in nudges)


def test_edit_after_test_marks_prior_check_before_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    reg.register(_PytestLeanTool())
    client = _ScriptedClient([
        _tc("c1", "pytest_lean", {}),
        _tc("c2", "write_file", {"path": "later.py", "content": "y = 2\n"}),
    ])
    agent = AgentLoop(config=Config(permission_mode=PermissionMode.AUTO, plugins={}), registry=reg, client=client)
    agent.run("run tests then edit")

    checks = agent.reports[-1]["checks"]
    assert len(checks) == 1
    assert checks[0].get("before_edit") is True


def test_cockpit_context_limit_persists_across_reconnect_and_catalog_refresh(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from codelet.web.server import create_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("codelet.persistence.session.SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr("codelet.web.server._workspace_states_file", lambda: tmp_path / "ws_states.json")
    monkeypatch.setattr("codelet.web.server._user_settings_file", lambda: tmp_path / "settings.json")

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # First connection: pick 500K in Cockpit
    with client.websocket_connect("/ws") as ws:
        for _ in range(30):
            if ws.receive_json().get("type") == "cockpit":
                break
        ws.send_json({"type": "set_context_limit", "limit": 500_000})
        ck = None
        for _ in range(30):
            ev = ws.receive_json()
            if ev.get("type") == "cockpit" and ev.get("context_window_override") == 500_000:
                ck = ev
                break
        assert ck is not None
        assert ck.get("context_window_override") == 500_000
        if ck.get("context"):
            assert ck["context"]["limit"] == 500_000

    # Second connection (simulates restart / reopen): 500K must survive across sessions
    with client.websocket_connect("/ws") as ws2:
        ck2 = None
        for _ in range(30):
            ev = ws2.receive_json()
            if ev.get("type") == "cockpit":
                ck2 = ev
                break
        assert ck2 is not None
        assert ck2.get("context_window_override") == 500_000
        if ck2.get("context"):
            assert ck2["context"]["limit"] == 500_000

        # Switching back to Auto (0) persists 0 and restores default window.
        ws2.send_json({"type": "set_context_limit", "limit": 0})
        ck3 = None
        for _ in range(30):
            ev = ws2.receive_json()
            if ev.get("type") == "cockpit" and ev.get("context_window_override") == 0:
                ck3 = ev
                break
        assert ck3 is not None
        assert ck3.get("context_window_override") == 0


def test_apply_catalog_metadata_does_not_clobber_context_window_override():
    from types import SimpleNamespace
    from codelet.web.server import Connection

    dummy_snap = SimpleNamespace(
        models=[SimpleNamespace(id="m1", context_length=128_000)],
        pricing_map=lambda: {},
        get=lambda mid: SimpleNamespace(id=mid, context_length=128_000),
    )
    dummy_conn = SimpleNamespace(
        settings={},
        _context_window_override=500_000,
        agent=SimpleNamespace(
            config=SimpleNamespace(model="m1", context_window=500_000),
            telemetry=SimpleNamespace(update_pricing=lambda _m: None),
        ),
    )
    Connection._apply_catalog_metadata(dummy_conn, dummy_snap)
    assert dummy_conn.agent.config.context_window == 500_000

    # When set back to Auto (0), catalog context_length applies normally.
    dummy_conn._context_window_override = 0
    Connection._apply_catalog_metadata(dummy_conn, dummy_snap)
    assert dummy_conn.agent.config.context_window == 128_000

