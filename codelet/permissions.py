"""Layered permission gate with workspace risk tiers and deterministic redlines.

Layer 1 (Always enforced, even in AUTO):
  - Tool.check_permissions() (built-in dangerous patterns)
  - config.denied_patterns (plain substring or `re:<regex>`)
  - config.protected_paths (blocks writes & mutating bash touching protected files)
  - high-stakes built-in domain redlines (e.g. `unlock_trade`, `risk_limits.yaml`)

Layer 2 (Mode & Workspace Boundary):
  - PLAN read-only enforcement
  - Workspace path boundary & sensitive-credential guard for file tools
  - Forced human confirmation (`confirm_patterns` + high-stakes irreversible actions)
  - NORMAL lexical compound-command + safeBins matcher & sandbox-bounded edit auto-allow
"""
from __future__ import annotations

import fnmatch
from pathlib import Path
import re
from typing import Any

from . import workspace as _ws
from .config import Config, PermissionMode, normalize_risk_tier
from .shell_policy import command_matches_allowed
from .tools.base import Tool, ToolResult

# Tools whose primary target path is validated by workspace/sensitive-file guards.
_FILE_TOOL_PATH_ARG: dict[str, tuple[str, str]] = {
    "read_file": ("path", "read"),
    "write_file": ("path", "write"),
    "edit_file": ("path", "write"),
    "glob": ("directory", "read"),
    "grep": ("path", "read"),
}

_HIGH_STAKES_DENY_RE = re.compile(r"\bunlock_trade\b", re.IGNORECASE)
_HIGH_STAKES_LIVE_EXEC_RE = re.compile(r"\b04_execute\.py\b", re.IGNORECASE)
_GIT_PUSH_RE = re.compile(r"\bgit\s+push\b", re.IGNORECASE)
_DESTRUCTIVE_DELETE_RE = re.compile(
    r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r|\bdel\s+/[sqf]|\bremove-item\b[^\n]*-recurse[^\n]*-force|\brmdir\s+/s",
    re.IGNORECASE,
)


def _pattern_matches(pattern: str, text: str) -> bool:
    pat = str(pattern or "").strip()
    if not pat or not text:
        return False
    if pat.startswith("re:"):
        expr = pat[3:].strip()
        if not expr:
            return False
        try:
            return bool(re.search(expr, text, re.IGNORECASE))
        except re.error:
            return expr.lower() in text.lower()
    return pat.lower() in text.lower()


def _match_protected_path(
    raw_path: str,
    protected_paths: list[str],
    workspace: Path | None,
) -> str | None:
    if not raw_path or not protected_paths:
        return None
    ws = (workspace or _ws.current()).resolve(strict=False)
    p = Path(str(raw_path)).expanduser()
    resolved = (p if p.is_absolute() else ws / p).resolve(strict=False)
    candidates = [resolved.name.lower(), resolved.as_posix().lower()]
    try:
        rel = resolved.relative_to(ws).as_posix().lower()
        candidates.append(rel)
    except ValueError:
        pass
    for raw_pat in protected_paths:
        pat = str(raw_pat or "").strip().replace("\\", "/").lower()
        if not pat:
            continue
        pat_clean = pat.lstrip("./")
        for cand in candidates:
            if cand == pat_clean or fnmatch.fnmatch(cand, pat_clean):
                return raw_pat
            if pat_clean.startswith("**/") and fnmatch.fnmatch(cand, pat_clean[3:]):
                return raw_pat
    return None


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

    def _effective_protected_paths(self) -> list[str]:
        paths = [str(p).strip() for p in (getattr(self.config, "protected_paths", None) or []) if str(p).strip()]
        if normalize_risk_tier(getattr(self.config, "risk_tier", "standard")) == "high-stakes":
            if not any("risk_limits.yaml" in p.lower() for p in paths):
                paths.append("configs/risk_limits.yaml")
                paths.append("risk_limits.yaml")
        return paths

    def check(self, tool: Tool, params: dict[str, Any], *, defer_confirm: bool = False) -> ToolResult | None:
        """Return a ToolResult with is_error=True if denied, otherwise None.

        When `defer_confirm=True` (used by AgentLoop which routes interactive
        approvals through its sync/async `confirm_callback`), shell confirmation
        is handled by `needs_bash_confirmation()` / `needs_forced_human_confirmation()`
        instead of blocking on `input()`.
        """
        risk_tier = normalize_risk_tier(getattr(self.config, "risk_tier", "standard"))

        # Layer 1: tool self-check (always enforced, even in AUTO)
        denial = tool.check_permissions(params)
        if denial is not None:
            return ToolResult(output=f"Permission denied: {denial}", is_error=True)

        # Layer 1b: user/workspace denied_patterns for shell commands (plain or `re:...`)
        if tool.name == "bash":
            cmd_raw = str(params.get("command", ""))
            for pattern in (getattr(self.config, "denied_patterns", None) or []):
                if _pattern_matches(pattern, cmd_raw):
                    return ToolResult(
                        output=f"Permission denied: Blocked: command matches denied pattern '{pattern}'",
                        is_error=True,
                    )
            if risk_tier == "high-stakes" and _HIGH_STAKES_DENY_RE.search(cmd_raw):
                return ToolResult(
                    output="Permission denied: Blocked: high-stakes redline forbids 'unlock_trade'",
                    is_error=True,
                )

        # Layer 1c: workspace protected_paths (blocks writes & non-read-only bash touching protected files)
        protected = self._effective_protected_paths()
        if protected:
            if tool.name in ("write_file", "edit_file"):
                hit = _match_protected_path(str(params.get("path") or ""), protected, self.workspace)
                if hit is not None:
                    return ToolResult(
                        output=f"Permission denied: Blocked: path matches protected path '{hit}'",
                        is_error=True,
                    )
            elif tool.name == "bash" and not tool.is_read_only(params):
                cmd_norm = str(params.get("command", "")).replace("\\", "/").lower()
                for raw_pat in protected:
                    token = str(raw_pat or "").strip().replace("\\", "/").lstrip("./").lower()
                    # Check concrete filename/path segment (skip pure wildcards)
                    literal = token.rsplit("/", 1)[-1] if "/" in token else token
                    if literal and "*" not in literal and "?" not in literal and literal in cmd_norm:
                        return ToolResult(
                            output=f"Permission denied: Blocked: mutating command references protected path '{raw_pat}'",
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

        if not defer_confirm:
            forced = self.needs_forced_human_confirmation(tool, params)
            if forced:
                if self.non_interactive:
                    return ToolResult(
                        output=f"Permission denied: non-interactive execution blocked ({forced}).",
                        is_error=True,
                    )
                if not self._ask_user(tool.name, params):
                    return ToolResult(output="Permission denied: user rejected.", is_error=True)
            elif self.needs_bash_confirmation(tool, params):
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

    def needs_forced_human_confirmation(self, tool: Tool, params: dict[str, Any]) -> str | None:
        """Return a reason string when an action MUST obtain explicit human approval
        even in AUTO mode (bypassing ApprovalMemory and AI Supervisor)."""
        risk_tier = normalize_risk_tier(getattr(self.config, "risk_tier", "standard"))
        confirm_pats = getattr(self.config, "confirm_patterns", None) or []

        if tool.name == "bash":
            cmd = str(params.get("command", ""))
            for pat in confirm_pats:
                if _pattern_matches(pat, cmd):
                    return f"command matches confirm pattern '{pat}'"
            if risk_tier == "high-stakes":
                if _HIGH_STAKES_LIVE_EXEC_RE.search(cmd) and "--dry-run" not in cmd.lower():
                    return "high-stakes live execution without --dry-run"
                if _GIT_PUSH_RE.search(cmd):
                    return "high-stakes remote git push"
                if _DESTRUCTIVE_DELETE_RE.search(cmd):
                    return "high-stakes destructive delete"
            elif risk_tier == "elevated":
                if _GIT_PUSH_RE.search(cmd):
                    return "elevated workspace remote git push"
        elif tool.name in ("write_file", "edit_file"):
            raw_path = str(params.get("path") or "")
            for pat in confirm_pats:
                if _pattern_matches(pat, raw_path):
                    return f"path matches confirm pattern '{pat}'"
        return None

    def can_auto_allow_workspace_edit(self, tool_name: str, params: dict[str, Any]) -> bool:
        """True when a bounded workspace edit in NORMAL mode can run silently
        without a Diff popup (Option 2A: `standard` tier + active sandbox)."""
        if tool_name not in ("write_file", "edit_file"):
            return False
        if self.config.permission_mode != PermissionMode.NORMAL:
            return False
        if normalize_risk_tier(getattr(self.config, "risk_tier", "standard")) != "standard":
            return False
        sbx = getattr(self.config, "sandbox", None)
        if sbx is None:
            return False
        sbx_norm = sbx.normalized()
        if not sbx_norm.auto_allow_in_sandbox:
            return False
        if sbx_norm.mode != "workspace-write" or sbx_norm.backend == "off":
            return False
        raw_path = str(params.get("path") or "")
        if not raw_path:
            return False
        # Must stay within workspace and not hit protected/sensitive paths
        if _match_protected_path(raw_path, self._effective_protected_paths(), self.workspace) is not None:
            return False
        _, path_denial = _ws.check_path_access(
            raw_path,
            mode="write",
            sandbox=sbx_norm,
            workspace=self.workspace,
        )
        return path_denial is None

    def needs_bash_confirmation(self, tool: Tool, params: dict[str, Any]) -> bool:
        """True when a bash command should prompt the user before running."""
        if tool.name != "bash":
            return False
        if self.needs_forced_human_confirmation(tool, params) is not None:
            return True
        mode = self.config.permission_mode
        if mode == PermissionMode.ASK:
            # Strict: every non-read-only shell command asks for confirmation.
            return not tool.is_read_only(params)
        if mode == PermissionMode.NORMAL:
            # Fix inverted NORMAL vs ASK behavior: pure read-only commands never prompt.
            if tool.is_read_only(params):
                return False
            # Balanced: lexically verified safe commands / safeBins / Conda-unwrapped dev commands run freely.
            cmd = params.get("command", "")
            if self._is_safe_command(cmd):
                return False
            # High-stakes workspaces never delegate grey-zone shell approval to heuristic Jev.
            if normalize_risk_tier(getattr(self.config, "risk_tier", "standard")) == "high-stakes":
                return True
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
        return command_matches_allowed(
            command,
            self.config.allowed_commands,
            allow_safe_bins=True,
        )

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
