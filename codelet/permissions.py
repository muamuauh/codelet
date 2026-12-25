"""Two-layer permission gate.

Layer 1: Tool.check_permissions() -- per-tool self-check (e.g. dangerous bash patterns)
Layer 2: PermissionMode -- NORMAL / ASK / AUTO / PLAN
"""
from __future__ import annotations

import re
from typing import Any

from . import workspace as _ws
from .config import Config, PermissionMode
from .tools.base import Tool, ToolResult

# Any shell composition, redirection, pipe, or command substitution disqualifies
# a command from prefix-only auto-approval in NORMAL mode.
_COMPOUND_OR_REDIRECT_RE = re.compile(r"[;&|<>`]|\$\(|\r|\n")

# Tools whose primary target path is validated by workspace/sensitive-file guards.
_FILE_TOOL_PATH_ARG: dict[str, tuple[str, str]] = {
    "read_file": ("path", "read"),
    "write_file": ("path", "write"),
    "edit_file": ("path", "write"),
    "glob": ("directory", "read"),
    "grep": ("path", "read"),
}


class PermissionGate:
    def __init__(
        self,
        config: Config,
        decision_client: Any = None,
        workspace: Any = None,
        *,
        non_interactive: bool = False,
    ) -> None:
        self.config = config
        self.decision_client = decision_client
        self.workspace = workspace
        self.non_interactive = bool(non_interactive)

    def check(self, tool: Tool, params: dict[str, Any], *, defer_confirm: bool = False) -> ToolResult | None:
        """Return a ToolResult with is_error=True if denied, otherwise None.

        When `defer_confirm=True` (used by AgentLoop which routes interactive
        approvals through its sync/async `confirm_callback`), shell confirmation
        is handled by `needs_bash_confirmation()` instead of blocking on `input()`.
        """
        # Layer 1: tool self-check (always enforced, even in AUTO)
        denial = tool.check_permissions(params)
        if denial is not None:
            return ToolResult(output=f"Permission denied: {denial}", is_error=True)

        # Layer 1b: user-configured denied_patterns for shell commands
        if tool.name == "bash":
            cmd_lower = str(params.get("command", "")).lower()
            for pattern in self.config.denied_patterns:
                pat = str(pattern or "").strip().lower()
                if pat and pat in cmd_lower:
                    return ToolResult(
                        output=f"Permission denied: Blocked: command matches denied pattern '{pattern}'",
                        is_error=True,
                    )

        mode = self.config.permission_mode

        # Layer 2: mode-based filtering
        if mode == PermissionMode.PLAN:
            if not tool.is_read_only(params):
                return ToolResult(
                    output=f"Permission denied: '{tool.name}' can change files, which "
                           "PLAN (read-only) mode does not allow.",
                    is_error=True,
                )

        # Layer 2b: workspace path boundary & sensitive-credential guard for file tools
        if tool.name in _FILE_TOOL_PATH_ARG:
            arg_name, access_mode = _FILE_TOOL_PATH_ARG[tool.name]
            raw_path = params.get(arg_name)
            if raw_path in (None, "") and tool.name in ("glob", "grep"):
                raw_path = "."
            if raw_path not in (None, ""):
                _, path_denial = _ws.check_path_access(
                    str(raw_path),
                    mode=access_mode,  # type: ignore[arg-type]
                    sandbox=getattr(self.config, "sandbox", None),
                    workspace=self.workspace,
                )
                if path_denial is not None:
                    return ToolResult(output=f"Permission denied: {path_denial}", is_error=True)

        if not defer_confirm and self.needs_bash_confirmation(tool, params):
            if self.non_interactive:
                return ToolResult(
                    output=(
                        "Permission denied: non-interactive subagent cannot run unapproved shell "
                        "commands in ASK/NORMAL mode without interactive confirmation. "
                        "Return findings to the parent agent so the user can approve."
                    ),
                    is_error=True,
                )
            if not self._ask_user(tool.name, params):
                return ToolResult(output="Permission denied: user rejected.", is_error=True)

        return None

    def needs_bash_confirmation(self, tool: Tool, params: dict[str, Any]) -> bool:
        """True when a bash command should prompt the user before running."""
        if tool.name != "bash":
            return False
        mode = self.config.permission_mode
        if mode == PermissionMode.ASK:
            # Strict: every non-read-only shell command asks for confirmation.
            return not tool.is_read_only(params)
        if mode == PermissionMode.NORMAL:
            # Balanced: common dev commands in allowed_commands run freely; others ask.
            cmd = params.get("command", "")
            if self._is_safe_command(cmd):
                return False
            # Optional System-1 (Jev) fast readonly check for grey-zone commands
            # that already passed Layer 1 hard-deny rules.
            dc = self.decision_client
            if dc is not None and dc.feature_enabled("safe_readonly_bash"):
                cache: dict[str, bool] = getattr(self, "_readonly_bash_cache", None)
                if cache is None:
                    cache = {}
                    self._readonly_bash_cache = cache
                ckey = cmd.strip()[:600]
                if ckey in cache:
                    return cache[ckey]
                try:
                    import inspect
                    _dc_kw: dict[str, Any] = {}
                    try:
                        _sig = inspect.signature(dc.choose)
                        if "tag" in _sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                        ):
                            _dc_kw["tag"] = "safe_readonly_bash"
                    except (TypeError, ValueError):
                        pass
                    res = dc.choose(
                        state=f"Shell command: {ckey}",
                        instructions=(
                            "Is this shell command strictly read-only with zero side effects "
                            "(no file writes/deletes, no installs, no git push/commit, no network mutations)?"
                        ),
                        criteria={
                            "safe_readonly": "Purely read-only inspection (e.g. git log/diff/status, ls, find, grep, read-only python/node print)",
                            "mutating_or_risky": "Writes/deletes files, modifies git/system state, runs arbitrary scripts, or uncertain",
                        },
                        **_dc_kw,
                    )
                    min_conf = max(0.92, float(getattr(dc, "confidence_threshold", 0.80)))
                    needs_confirm = not (res is not None and res.value == "safe_readonly" and res.confidence >= min_conf)
                    if len(cache) >= 128:
                        cache.clear()
                    cache[ckey] = needs_confirm
                    return needs_confirm
                except Exception:
                    pass
            return True
        return False

    def _is_safe_command(self, command: str) -> bool:
        stripped = command.strip()
        if not stripped or _COMPOUND_OR_REDIRECT_RE.search(stripped):
            return False
        cmd_lower = stripped.lower()
        for safe in self.config.allowed_commands:
            prefix = safe.strip().lower()
            if not prefix:
                continue
            if cmd_lower == prefix or cmd_lower.startswith(prefix + " "):
                return True
        return False

    @staticmethod
    def _ask_user(tool_name: str, params: dict[str, Any]) -> bool:
        detail = ""
        if tool_name == "bash":
            detail = params.get("command", "")
        elif tool_name in ("write_file", "edit_file"):
            detail = params.get("path", "")
        prompt = f"\n[Permission] Allow '{tool_name}'"
        if detail:
            prompt += f": {detail}"
        prompt += "? [y/N] "
        try:
            answer = input(prompt).strip().lower()
            return answer in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False
