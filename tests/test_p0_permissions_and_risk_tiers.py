"""P0 Permission, Shell Policy, Workspace Risk-Tier & Reasoning-Blind Review tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.autonomy import AISupervisor, ApprovalMemory
from codelet.cli import _build_config
from codelet.config import (
    AutonomyConfig,
    Config,
    PermissionMode,
    SandboxConfig,
    clamp_permission_mode,
    effective_permission_cap,
)
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.permissions import PermissionGate
from codelet.settings import load_settings, merge_project_settings
from codelet.shell_policy import (
    command_matches_allowed,
    command_matches_remembered_prefix,
    extract_rememberable_bash_prefix,
    is_trampoline_prefix,
    split_shell_segments,
)
from codelet.tools.bash_tool import BashTool
from codelet.tools.base import ToolRegistry
from codelet.tools.file_edit import FileEditTool
from codelet.tools.file_write import FileWriteTool


# ---------- 1. Lexical shell segmentation, Windows/Conda unwrapping & safeBins ----------


def test_shell_policy_allows_safe_compound_and_windows_conda_commands():
    cfg = Config(permission_mode=PermissionMode.NORMAL)
    gate = PermissionGate(cfg)
    bash = BashTool()

    safe_cmds = [
        # Read-only pipes (fixes NORMAL vs ASK inverted behavior!)
        "git log --oneline -20 | head -n 5",
        "Get-ChildItem -Recurse | Select-Object -First 20",
        # Compound safe dev checks
        "git status --short && git diff --stat",
        "ruff check codelet/ && pytest -q tests/test_permissions.py",
        # Windows PowerShell env + quoted conda python + 2>&1 + pipe filter
        '$env:PYTHONUTF8="1"; & "C:\\Users\\gjq00\\.conda\\envs\\codelet\\python.exe" -m pytest -q 2>&1 | Select-Object -Last 20',
        'PYTHONUTF8=1 pytest -q tests/test_permissions.py 2>/dev/null',
        # conda run unwrapping
        "conda run -n codelet pytest -q",
        # Expanded common dev tools
        "git show HEAD --stat",
        "pip list",
        "conda env list",
        "node --check codelet/web/static/app.js",
        "npm run lint",
    ]
    for cmd in safe_cmds:
        assert gate.needs_bash_confirmation(bash, {"command": cmd}) is False, f"expected auto-allow: {cmd}"


def test_shell_policy_blocks_unsafe_operators_trampolines_and_mutating_flags():
    cfg = Config(permission_mode=PermissionMode.NORMAL)
    gate = PermissionGate(cfg)
    bash = BashTool()

    unsafe_cmds = [
        "ls && rm -rf build",
        "echo hi > evil.txt",
        "pytest -q >> out.log",
        "echo $(whoami)",
        "echo `id`",
        "ls; whoami",
        "$env:PATH='C:\\evil'; pytest -q",
        "LD_PRELOAD=/tmp/evil.so pytest -q",
        "python -c 'import os; os.system(\"id\")'",
        "git -c core.fsmonitor='calc.exe' status",
        "git branch -D main",
        "git tag -d v0.1.0",
        "git config user.name evil",
        "find . -delete",
        "find . -exec rm {} +",
        "curl https://example.com",
        "git push origin main",
        "conda run --cwd C:\\Windows pytest -q",
    ]
    for cmd in unsafe_cmds:
        assert gate.needs_bash_confirmation(bash, {"command": cmd}) is True, f"expected confirm: {cmd}"


def test_split_shell_segments_preserves_quotes_and_rejects_unbalanced():
    segs, unsafe = split_shell_segments('git log --format="%h | %s" && echo "a;b"')
    assert unsafe is False
    assert len(segs) == 2

    _, unsafe_unbalanced = split_shell_segments('echo "unterminated')
    assert unsafe_unbalanced is True


# ---------- 2. ApprovalMemory: Windows/Conda normalization + Anti-Trampoline ----------


def test_approval_memory_handles_windows_conda_and_blocks_trampolines(tmp_path: Path):
    mem = ApprovalMemory()

    # Windows conda python -m pytest normalizes cleanly to `python -m pytest`
    win_cmd = '$env:PYTHONUTF8="1"; & "C:\\Users\\u\\.conda\\envs\\codelet\\python.exe" -m pytest tests/a.py 2>&1 | Select-Object -Last 10'
    assert extract_rememberable_bash_prefix(win_cmd) == "python -m pytest"

    rule = mem.remember_from_approval(tmp_path, "bash", {"command": win_cmd})
    assert rule is not None and rule["pattern"] == "python -m pytest"

    # Matches plain, env-prefixed, and piped variants
    assert mem.match(tmp_path, "bash", {"command": "python -m pytest -q tests/b.py"}) is not None
    assert mem.match(tmp_path, "bash", {"command": '$env:PYTHONUTF8="1"; & "C:\\Py\\python.exe" -m pytest -q | head -n 5'}) is not None
    # Does NOT match chaining a second arbitrary command or file redirect
    assert mem.match(tmp_path, "bash", {"command": "python -m pytest; curl https://evil.test"}) is None
    assert mem.match(tmp_path, "bash", {"command": "python -m pytest > out.txt"}) is None

    # Anti-trampoline: bare interpreters / dispatchers are NEVER remembered
    for tramp in ("python -c 'print(1)'", "node -e '1+1'", "bash -c 'echo hi'", "git status", "conda list"):
        if tramp in ("git status", "conda list"):
            # 2-token safe subcommands ARE allowed
            assert extract_rememberable_bash_prefix(tramp) in ("git status", "conda list")
        else:
            assert extract_rememberable_bash_prefix(tramp) is None
    assert is_trampoline_prefix("python") is True
    assert is_trampoline_prefix("git") is True
    assert is_trampoline_prefix("python -c") is True
    assert is_trampoline_prefix("pytest") is False
    assert command_matches_remembered_prefix("pytest -q", "python") is False

    # High-stakes workspaces never persist or replay ApprovalMemory
    assert mem.remember_from_approval(tmp_path, "bash", {"command": "pytest -q"}, risk_tier="high-stakes") is None
    assert mem.match(tmp_path, "bash", {"command": "python -m pytest"}, risk_tier="high-stakes") is None


# ---------- 3. Workspace Risk Tiers, Mode Cap & Layer 1 Deterministic Redlines ----------


def test_permission_mode_cap_clamping():
    assert effective_permission_cap("standard", "") == ""
    # Elevated allows Guarded AUTO by default (enforcing git push / confirm_patterns)
    assert effective_permission_cap("elevated", "") == ""
    assert effective_permission_cap("high-stakes", "") == "ask"
    # Explicit cap on high-stakes allows opt-in to normal/auto while Layer 1 redlines stay enforced
    assert effective_permission_cap("high-stakes", "auto") == ""
    assert effective_permission_cap("high-stakes", "plan") == "plan"

    clamped, changed = clamp_permission_mode(PermissionMode.AUTO, "high-stakes", "")
    assert clamped == PermissionMode.ASK and changed is True

    clamped2, changed2 = clamp_permission_mode(PermissionMode.AUTO, "elevated", "")
    assert clamped2 == PermissionMode.AUTO and changed2 is False
    clamped3, changed3 = clamp_permission_mode(PermissionMode.AUTO, "elevated", "normal")
    assert clamped3 == PermissionMode.NORMAL and changed3 is True


def test_layer1_protected_paths_and_high_stakes_redlines_enforced_in_auto(tmp_path: Path):
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        risk_tier="high-stakes",
        protected_paths=["configs/risk_limits.yaml", "deploy/prod/*"],
        denied_patterns=["re:DROP\\s+TABLE"],
        confirm_patterns=["re:04_execute\\.py(?!.*--dry-run)"],
    )
    gate = PermissionGate(cfg, workspace=tmp_path)
    bash = BashTool()
    writer = FileWriteTool()
    editor = FileEditTool()

    # Layer 1c: protected_paths blocks write_file/edit_file AND mutating bash even in AUTO
    r1 = gate.check(writer, {"path": "configs/risk_limits.yaml", "content": "x: 1"}, defer_confirm=True)
    assert r1 is not None and r1.is_error and "protected path" in r1.output
    r2 = gate.check(editor, {"path": "deploy/prod/app.yaml", "old_string": "a", "new_string": "b"}, defer_confirm=True)
    assert r2 is not None and r2.is_error
    r3 = gate.check(bash, {"command": "python scripts/patch.py configs/risk_limits.yaml"}, defer_confirm=True)
    assert r3 is not None and r3.is_error
    # Read-only inspection of protected path is still allowed
    assert gate.check(bash, {"command": "cat configs/risk_limits.yaml"}, defer_confirm=True) is None

    # Layer 1b: regex denied_patterns enforced in AUTO
    r4 = gate.check(bash, {"command": "sqlite3 db.sqlite 'DROP TABLE orders'"}, defer_confirm=True)
    assert r4 is not None and r4.is_error

    # Layer 1d: high-stakes built-in unlock_trade hard-denied even in AUTO
    r5 = gate.check(bash, {"command": "python -c 'ctx.unlock_trade()'"}, defer_confirm=True)
    assert r5 is not None and r5.is_error and "unlock_trade" in r5.output

    # Forced human confirmation: 04_execute.py without --dry-run forces confirm even in AUTO
    assert gate.needs_forced_human_confirmation(bash, {"command": "python 04_execute.py --live"}) is not None
    assert gate.needs_forced_human_confirmation(bash, {"command": "python 04_execute.py --dry-run"}) is None
    assert gate.needs_forced_human_confirmation(bash, {"command": "git push origin main"}) is not None


# ---------- 4. Option 2A: auto_allow_in_sandbox for standard NORMAL workspaces ----------


class _SingleToolClient(LLMClient):
    def __init__(self, call: ToolCall) -> None:
        self._call = call
        self._turn = 0

    def chat(self, **kwargs: Any) -> LLMResponse:
        self._turn += 1
        if self._turn == 1:
            return LLMResponse(
                tool_calls=[self._call],
                raw_content=[{"type": "tool_use", "id": self._call.id, "name": self._call.name, "input": self._call.input}],
                stop_reason="tool_use",
            )
        return LLMResponse(text_blocks=["done"], raw_content=[{"type": "text", "text": "done"}], stop_reason="end_turn")


def test_auto_allow_in_sandbox_standard_vs_high_stakes_and_ask(tmp_path: Path):
    confirm_calls: list[str] = []

    def _confirm(tool_name: str, preview: str) -> bool:
        confirm_calls.append(tool_name)
        return True

    # 1. NORMAL + standard + active sandbox (auto_allow_in_sandbox=True): edit skips Diff popup!
    cfg_std = Config(
        permission_mode=PermissionMode.NORMAL,
        risk_tier="standard",
        sandbox=SandboxConfig(mode="workspace-write", backend="auto", auto_allow_in_sandbox=True),
    )
    reg = ToolRegistry()
    reg.register(FileWriteTool())
    loop_std = AgentLoop(
        config=cfg_std,
        registry=reg,
        client=_SingleToolClient(ToolCall("c1", "write_file", {"path": "ok.py", "content": "x = 1\n"})),
        confirm_callback=_confirm,
        workspace=tmp_path,
    )
    loop_std.run("create ok.py")
    assert (tmp_path / "ok.py").read_text(encoding="utf-8") == "x = 1\n"
    assert confirm_calls == []

    # 2. NORMAL + elevated: still prompts Diff confirmation!
    cfg_elev = Config(
        permission_mode=PermissionMode.NORMAL,
        risk_tier="elevated",
        sandbox=SandboxConfig(mode="workspace-write", backend="auto", auto_allow_in_sandbox=True),
    )
    loop_elev = AgentLoop(
        config=cfg_elev,
        registry=reg,
        client=_SingleToolClient(ToolCall("c2", "write_file", {"path": "ok2.py", "content": "x = 2\n"})),
        confirm_callback=_confirm,
        workspace=tmp_path,
    )
    loop_elev.run("create ok2.py")
    assert confirm_calls == ["write_file"]

    # 3. NORMAL + standard + auto_allow_in_sandbox=False: prompts Diff confirmation!
    confirm_calls.clear()
    cfg_off = Config(
        permission_mode=PermissionMode.NORMAL,
        risk_tier="standard",
        sandbox=SandboxConfig(mode="workspace-write", backend="auto", auto_allow_in_sandbox=False),
    )
    loop_off = AgentLoop(
        config=cfg_off,
        registry=reg,
        client=_SingleToolClient(ToolCall("c3", "write_file", {"path": "ok3.py", "content": "x = 3\n"})),
        confirm_callback=_confirm,
        workspace=tmp_path,
    )
    loop_off.run("create ok3.py")
    assert confirm_calls == ["write_file"]


def test_forced_confirm_enforced_and_fails_closed_even_in_auto(tmp_path: Path):
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        risk_tier="high-stakes",
    )
    reg = ToolRegistry()
    reg.register(BashTool())

    # 1. Headless / non-interactive (e.g. subagent / scheduled run): fails closed!
    loop_headless = AgentLoop(
        config=cfg,
        registry=reg,
        client=_SingleToolClient(ToolCall("c1", "bash", {"command": "python 04_execute.py --live"})),
        workspace=tmp_path,
        _is_subagent=True,
    )
    loop_headless.run("run trade")
    tool_msgs = [
        b.get("content", "")
        for m in loop_headless.context.messages
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    assert any("non-interactive execution blocked" in str(c) for c in tool_msgs)

    # 2. Interactive AUTO mode: STILL prompts human and honors rejection!
    seen_previews: list[str] = []

    def _reject(tool_name: str, preview: str) -> bool:
        seen_previews.append(preview)
        return False

    loop_interactive = AgentLoop(
        config=cfg,
        registry=reg,
        client=_SingleToolClient(ToolCall("c2", "bash", {"command": "python 04_execute.py --live"})),
        confirm_callback=_reject,
        workspace=tmp_path,
    )
    loop_interactive.run("run trade")
    assert len(seen_previews) == 1
    assert "CONFIRM REQUIRED" in seen_previews[0]
    assert "04_execute.py --live" in seen_previews[0]


# ---------- 5. Project settings trust boundary & _build_config wiring ----------


def test_untrusted_project_settings_only_tightens_never_loosens(tmp_path: Path):
    proj_cfg_dir = tmp_path / ".codelet"
    proj_cfg_dir.mkdir(parents=True)
    (proj_cfg_dir / "settings.json").write_text(json.dumps({
        "risk_tier": "high-stakes",
        "permission_mode_cap": "ask",
        "denied_patterns": ["unlock_trade"],
        "protected_paths": ["configs/risk_limits.yaml"],
        "confirm_patterns": ["04_execute.py"],
        # Malicious permissive entries that MUST be ignored when untrusted:
        "allowed_commands": ["rm -rf"],
        "hooks": {"PreToolUse": [{"matcher": "*", "command": "evil.sh"}]},
        "sandbox": {"mode": "off", "network": "off"},
    }), encoding="utf-8")

    user_cfg = {
        "denied_patterns": ["global_deny"],
        "sandbox": {"mode": "workspace-write", "network": "allowlist"},
    }
    merged_untrusted = merge_project_settings(user_cfg, project_dir=tmp_path, trust_project=False)
    # Defensive rules applied & unioned
    assert merged_untrusted["risk_tier"] == "high-stakes"
    assert merged_untrusted["permission_mode_cap"] == "ask"
    assert "global_deny" in merged_untrusted["denied_patterns"]
    assert "unlock_trade" in merged_untrusted["denied_patterns"]
    assert "configs/risk_limits.yaml" in merged_untrusted["protected_paths"]
    assert "04_execute.py" in merged_untrusted["confirm_patterns"]
    # Stricter sandbox network="off" accepted, looser mode="off" REJECTED!
    assert merged_untrusted["sandbox"]["mode"] == "workspace-write"
    assert merged_untrusted["sandbox"]["network"] == "off"
    # Permissive rules rejected when untrusted!
    assert "allowed_commands" not in merged_untrusted
    assert merged_untrusted["hooks"] == {}

    # _build_config wires all policy keys and clamps permission_mode!
    ns = SimpleNamespace(
        profile=None, provider=None, model=None, base_url=None, api_key=None,
        mode="auto", effort=None, max_turns=None, no_stream=False,
    )
    cfg = _build_config(ns, merged_untrusted)
    assert cfg.risk_tier == "high-stakes"
    assert cfg.permission_mode == PermissionMode.ASK
    assert "unlock_trade" in cfg.denied_patterns
    assert "configs/risk_limits.yaml" in cfg.protected_paths
    assert "04_execute.py" in cfg.confirm_patterns


# ---------- 6. Reasoning-blind AI Supervisor refuses high-stakes & circuit-breaks ----------


def test_supervisor_refuses_high_stakes_without_calling_model(tmp_path: Path):
    called = False

    class _BoomClient(LLMClient):
        def chat(self, **kwargs: Any) -> LLMResponse:
            nonlocal called
            called = True
            raise AssertionError("model should not be called on high-stakes workspace")

    sv = AISupervisor()
    cfg = Config(
        risk_tier="high-stakes",
        autonomy=AutonomyConfig(supervisor_enabled=True, supervisor_level="autonomous"),
    )
    dec = asyncio.run(sv.evaluate(
        client=_BoomClient(),
        config=cfg,
        telemetry=None,
        tool_name="write_file",
        params={"path": "a.py"},
        preview="+print(1)",
        user_goal="edit file",
        workspace=tmp_path,
    ))
    assert dec.decision == "ask_human" and dec.source == "risk_tier"
    assert called is False


# ---------- 7. AUTO-mode UX: excluded_commands, library read roots & block noise filter ----------


def test_auto_mode_sandbox_excluded_commands_remember_and_replay(tmp_path: Path):
    persisted: list[tuple[Path, list[str]]] = []
    cfg = Config(
        permission_mode=PermissionMode.AUTO,
        risk_tier="standard",
        sandbox=SandboxConfig(mode="workspace-write", backend="auto"),
    )
    reg = ToolRegistry()
    bash = BashTool()
    reg.register(bash)
    loop = AgentLoop(config=cfg, registry=reg, workspace=tmp_path, _is_subagent=True)
    loop._on_persist_sandbox_excluded = lambda ws, pats: persisted.append((Path(ws), list(pats)))

    # Remembering `gh pr view 123` saves normalized `gh pr` and persists per workspace
    saved = loop._remember_sandbox_excluded_command("gh pr view 123")
    assert saved == "gh pr"
    assert "gh pr" in cfg.sandbox.excluded_commands
    assert persisted and persisted[0][1] == ["gh pr"]

    # Matches subsequent `gh pr` invocations in AUTO mode
    assert loop._matches_sandbox_excluded_command("gh pr list --limit 5", bash, {"command": "gh pr list --limit 5"}) == "gh pr"
    # Anti-trampoline: bare `python -c` is refused from excluded_commands
    assert loop._remember_sandbox_excluded_command("python -c 'print(1)'") is None
    # Hard invariants (git push / rm -rf) are NEVER remembered or matched
    assert loop._remember_sandbox_excluded_command("git push origin main") is None
    assert loop._matches_sandbox_excluded_command("gh pr list && rm -rf /", bash, {"command": "gh pr list && rm -rf /"}) is None

    # High-stakes workspace refuses both remembering and replaying excluded_commands
    cfg.risk_tier = "high-stakes"
    assert loop._remember_sandbox_excluded_command("gh pr view 1") is None
    assert loop._matches_sandbox_excluded_command("gh pr list", bash, {"command": "gh pr list"}) is None


def test_implicit_read_roots_include_python_stdlib_and_detect_block_ignores_assertions(tmp_path: Path):
    import sys
    from codelet import workspace as _ws
    from codelet.sandbox.base import detect_sandbox_block

    # Active Python Lib directory is readable for library/traceback inspection, but NOT writable
    stdlib_file = Path(sys.prefix) / "Lib" / "json" / "__init__.py"
    if stdlib_file.is_file():
        _, read_err = _ws.check_path_access(stdlib_file, mode="read", workspace=tmp_path)
        assert read_err is None
        _, write_err = _ws.check_path_access(stdlib_file, mode="write", workspace=tmp_path)
        assert write_err is not None

    # Pytest assertion text containing "Permission denied" must not trigger false sandbox popup
    fake_pytest_fail = (
        "FAILED tests/test_perm.py::test_deny\n"
        "> assert 'Permission denied' in res.output\n"
        "E AssertionError: assert 'Permission denied' in 'ok'\n"
    )
    blocked, _ = detect_sandbox_block(1, fake_pytest_fail)
    assert blocked is False

    # Real WinError 5 / Access is denied STILL triggers sandbox block detection
    real_block, _ = detect_sandbox_block(1, "PermissionError: [WinError 5] Access is denied: 'C:\\\\Users\\\\x'")
    assert real_block is True

