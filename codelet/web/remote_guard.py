"""Kernel-enforced remote gateway security guard (unbypassable by plugins).

Enforces two invariants whenever requests arrive through Plugin API v5's
`gateway` capability (e.g. an external remote-bridge plugin):

1. Remote HTTP Route Allowlist (`check_remote_http_route`):
   Physically blocks dangerous host-management endpoints (`/api/browse`,
   `/api/shutdown`, `/api/settings/*`, mutating `/api/storage`) regardless of
   what the remote plugin asks `app.proxy_http(...)` to invoke.

2. Desktop-Only Tool Redline & Remote Side-Effect Guard (`evaluate_remote_tool`):
   Active whenever `current_turn_context()["origin"] != "local"`.
   - `deny`: Hard fail-closed block even in AUTO mode (live trading repo/commands,
     `.env` / secrets files, `create_tool` / `create_plugin_pack`, sandbox bypass,
     destructive OS commands).
   - `confirm`: Forces interactive human confirmation (skipping ApprovalMemory
     and AI Supervisor) even in AUTO mode for commands with real external or
     destructive side effects (`git push`, `rm`, `Remove-Item`, etc.).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Literal

RemoteAction = Literal["allow", "confirm", "deny"]


@dataclass(frozen=True)
class RemoteToolVerdict:
    action: RemoteAction
    reason: str = ""


# --------------------------------------------------------------------------- HTTP route allowlist

_REMOTE_HTTP_DENY_PREFIXES: tuple[str, ...] = (
    "/api/browse",
    "/api/shutdown",
    "/api/settings",
)

_REMOTE_GET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/health$"),
    re.compile(r"^/api/profile$"),
    re.compile(r"^/api/models$"),
    re.compile(r"^/api/sessions(?:/[^/]+/(?:messages|buckets|search))?$"),
    re.compile(r"^/api/activity(?:/(?:tasks|branches))?$"),
    re.compile(r"^/api/autonomy/(?:inbox|rules|checkpoints|audit|pulse|goals|watchers)$"),
    re.compile(r"^/api/workspace/(?:files|profile)$"),
    re.compile(r"^/api/git/(?:changes|diff)$"),
    re.compile(r"^/api/panels(?:/[^/]+)?$"),
    re.compile(r"^/api/cockpit$"),
    re.compile(r"^/api/(?:tools|plugins|skills|commands|schedules)$"),
    re.compile(r"^/api/uploads/[0-9a-f]{32}$"),
)

_REMOTE_POST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/sessions/[^/]+/fork$"),
    re.compile(r"^/api/permissions/[^/]+/respond$"),
    re.compile(r"^/api/questions/[^/]+/answer$"),
    re.compile(r"^/api/plan-approvals/[^/]+/respond$"),
    re.compile(r"^/api/autonomy/goals(?:/[^/]+/cancel)?$"),
    re.compile(r"^/api/autonomy/checkpoints/rollback$"),
    re.compile(r"^/api/autonomy/reflect/(?:accept|dismiss|undo)$"),
    re.compile(r"^/api/autonomy/watchers/tick$"),
    re.compile(r"^/api/upload$"),
    re.compile(r"^/api/cockpit/balance/refresh$"),
    re.compile(r"^/api/schedules(?:/[^/]+/run)?$"),
)

_REMOTE_MUTATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/schedules/[^/]+$"),
    re.compile(r"^/api/autonomy/(?:rules|watchers)/[^/]+$"),
)


def check_remote_http_route(method: str, path: str) -> tuple[bool, str]:
    """Validate whether `(method, path)` may be proxied from a remote client."""
    verb = str(method or "").strip().upper()
    raw = str(path or "").strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return False, "Invalid remote request path"
    clean = "/" + raw.lstrip("/")
    if "/.." in clean or clean.endswith("/.."):
        return False, "Path traversal rejected"

    for blocked in _REMOTE_HTTP_DENY_PREFIXES:
        if clean == blocked or clean.startswith(blocked + "/"):
            return False, f"Route '{clean}' is restricted to local desktop only"

    patterns: tuple[re.Pattern[str], ...]
    if verb == "GET":
        patterns = _REMOTE_GET_PATTERNS
    elif verb == "POST":
        patterns = _REMOTE_POST_PATTERNS
    elif verb in ("PATCH", "DELETE"):
        patterns = _REMOTE_MUTATE_PATTERNS
    else:
        return False, f"HTTP method '{verb}' is not allowed over remote gateway"

    if any(p.match(clean) for p in patterns):
        return True, ""
    return False, f"Route '{verb} {clean}' is not in the remote gateway allowlist"


# --------------------------------------------------------------------------- Desktop-only tool redlines

_DESKTOP_ONLY_TOOLS = frozenset({
    "create_tool",
    "create_plugin_pack",
    "bash_sandbox_bypass",
})

# Hard redlines aligned with `codelet.autonomy.supervisor` + personal safety rules.
_HARD_REDLINE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(?:quant[-_ ]?trading|unlock_trade|04_execute\.py|risk_limits\.yaml)"),
        "Live trading / real-money paths and commands are strictly desktop-only",
    ),
    (
        re.compile(
            r"(?i)(?:^|[\s/\\`'\"=])"
            r"(?:\.env(?:\.(?!example\b|sample\b|template\b)[\w-]+)?(?![\w.-])"
            r"|secrets(?:\.dpapi)?\.json(?![\w.-])"
            r"|id_rsa(?:\.pub)?(?![\w.-])"
            r"|id_ed25519(?:\.pub)?(?![\w.-])"
            r"|\.pypirc(?![\w.-])"
            r"|\.npmrc(?![\w.-])"
            r"|credentials\.json(?![\w.-]))"
        ),
        "Credential and secret files cannot be accessed remotely",
    ),
    (
        re.compile(r"(?i)\b(?:rm\s+-[a-z]*r[a-z]*f|format\s+[a-z]:|mkfs\b|dd\s+if=|shutdown\b|reboot\b|sudo\b)"),
        "Destructive or privileged OS commands are strictly desktop-only",
    ),
    (
        re.compile(r"(?i)(?:curl|wget|iwr|invoke-webrequest)[^\n|]*\|\s*(?:sh|bash|zsh|pwsh|powershell|iex)\b"),
        "Pipe-to-shell commands are strictly desktop-only",
    ),
)

# Real external or destructive side effects: allowed remotely ONLY with explicit human confirmation.
_REMOTE_CONFIRM_BASH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bgit\s+push\b"), "git push"),
    (re.compile(r"(?i)\bgit\s+reset\s+--hard\b"), "git reset --hard"),
    (re.compile(r"(?i)\bgit\s+clean\b"), "git clean"),
    (re.compile(r"(?i)\bgit\s+branch\s+-[dD]\b"), "git branch delete"),
    (re.compile(r"(?i)\bgit\s+tag\s+-d\b"), "git tag delete"),
    (re.compile(r"(?i)\bgh\s+(?:release\s+create|pr\s+merge|repo\s+delete)\b"), "GitHub publish/merge/delete"),
    (re.compile(r"(?i)\b(?:npm\s+publish|twine\s+upload|docker\s+push)\b"), "package/image publish"),
    (re.compile(r"(?i)(?:^|[;&|]\s*)(?:rm|remove-item|del|erase|rmdir|rd)\s+"), "file/directory deletion"),
)


def _stringify_tool_inputs(tool_input: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, val in (tool_input or {}).items():
        if val is None:
            continue
        if isinstance(val, (str, int, float, bool)):
            parts.append(f"{key}={val}")
        elif isinstance(val, (list, tuple)):
            parts.append(f"{key}=" + " ".join(str(x) for x in val[:20]))
        elif isinstance(val, dict):
            parts.append(f"{key}=" + " ".join(f"{k}:{v}" for k, v in list(val.items())[:20]))
    return "\n".join(parts)


def evaluate_remote_tool(
    tool_name: str,
    tool_input: dict[str, Any] | None,
    *,
    workspace: Path | str | None = None,
    proactive_bypass: bool = False,
) -> RemoteToolVerdict:
    """Evaluate a tool call executed during a remote (`origin != 'local'`) turn."""
    name = str(tool_name or "").strip()
    params = dict(tool_input or {})

    if proactive_bypass or name in _DESKTOP_ONLY_TOOLS:
        return RemoteToolVerdict(
            "deny",
            f"Tool '{name}' (or sandbox bypass) is restricted to local desktop execution only",
        )

    ws_str = str(workspace or "")
    if re.search(r"(?i)quant[-_ ]?trading", ws_str):
        return RemoteToolVerdict(
            "deny",
            "Live trading workspace is strictly blocked from remote control",
        )

    haystack = _stringify_tool_inputs(params)
    for pat, reason in _HARD_REDLINE_PATTERNS:
        if pat.search(haystack):
            return RemoteToolVerdict("deny", reason)

    if name == "bash":
        cmd = str(params.get("command") or "")
        for pat, label in _REMOTE_CONFIRM_BASH_PATTERNS:
            if pat.search(cmd):
                return RemoteToolVerdict(
                    "confirm",
                    f"Remote side-effect confirmation required ({label})",
                )
    elif name == "schedule_task":
        action = str(params.get("action") or "").strip().lower()
        if action and action != "list":
            return RemoteToolVerdict(
                "confirm",
                f"Remote schedule modification requires confirmation (action={action})",
            )

    return RemoteToolVerdict("allow")
