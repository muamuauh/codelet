"""Lexical shell command analyzer, Windows/Conda normalizer, and safeBins matcher.

Replaces fragile raw-string prefix matching and blanket rejection of compound
commands (`&&`, `;`, `|`, Windows `& "C:\\...\\python.exe"`, `$env:KEY=VAL; ...`)
with quote-aware lexical segmentation, anti-trampoline prefix extraction, and
strictest-wins evaluation across every command segment.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
from typing import Iterable

# Pure read-only inspection / stdin filter utilities (OpenClaw `safeBins` style).
# Deliberately excludes interpreters (python/node/bash/pwsh), mutators (rm/tee/sed/awk),
# network tools (curl/wget/iwr), and identity probes tested as unapproved (`whoami`).
SAFE_BINS: frozenset[str] = frozenset({
    # POSIX / cross-platform read-only inspection & stdin filters
    "ls", "dir", "cat", "head", "tail", "wc", "sort", "uniq", "cut", "tr",
    "grep", "rg", "pwd", "which", "where", "date", "echo", "true", "false",
    "basename", "dirname", "realpath", "stat", "file", "du", "df", "diff",
    "cmp", "tree",
    # PowerShell read-only inspection & pipeline filter cmdlets (case-insensitive)
    "get-childitem", "gci", "get-content", "gc", "select-string", "sls",
    "select-object", "select", "where-object", "where", "measure-object",
    "measure", "sort-object", "format-table", "ft", "format-list", "fl",
    "out-string", "test-path", "get-location", "gl", "get-item", "gi",
    "get-date", "write-output", "write-host", "get-process", "gps",
})

# Single-token generic dispatchers / interpreters that MUST NOT be persisted as
# blanket `bash_prefix` rules in ApprovalMemory (Anti-Trampoline protection).
TRAMPOLINE_HEADS: frozenset[str] = frozenset({
    "python", "python3", "py", "node", "deno", "bun",
    "bash", "sh", "zsh", "dash", "fish", "pwsh", "powershell", "cmd",
    "git", "env", "xargs", "sudo", "runas", "su",
    "conda", "mamba", "micromamba", "uv", "pip", "pip3", "poetry",
    "npm", "npx", "pnpm", "pnpx", "yarn",
    "docker", "podman", "kubectl", "helm", "terraform",
    "curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
    "iex", "invoke-expression", "start-process", "start",
})

# Environment variables whose mutation can hijack execution (trampolines).
_DANGEROUS_ENV_KEYS: frozenset[str] = frozenset({
    "PATH", "PATHEXT", "COMSPEC", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
    "NODE_OPTIONS", "NODE_PATH", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH",
    "GIT_ASKPASS", "SSH_ASKPASS", "BASH_ENV", "ENV", "PROMPT_COMMAND",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})

# Safe pure PowerShell `$env:KEY = 'val'` or POSIX `export KEY=val` / `KEY=val` assignments.
_PWSH_ENV_ASSIGN_RE = re.compile(
    r"^\$env:([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:'[^']*'|\"[^\"]*\"|[^\s;&|<>`]+)\s*$",
    re.IGNORECASE,
)
_POSIX_ENV_ASSIGN_RE = re.compile(
    r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(?:'[^']*'|\"[^\"]*\"|[^\s;&|<>`]*)\s*$"
)
_INLINE_ENV_TOKEN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=.*$")

# Safe stream redirections that never write to arbitrary files:
# `2>&1`, `1>&2`, `2>$null`, `>$null`, `>/dev/null`, `2>/dev/null`, `> NUL`, `2> NUL`.
_SAFE_REDIRECT_RE = re.compile(
    r"(?:^|\s)(?:[12]>&[12]|[12*]?>\s*(?:\$null|/dev/null|nul(?:\b|$)))",
    re.IGNORECASE,
)

# Command substitution / process substitution / subshell expansions (fail-closed).
_UNSAFE_EXPANSION_RE = re.compile(r"\$\(|`|\<\(|\>\(")

# Remaining unquoted redirection tokens after stripping safe null/fd redirects.
_ANY_REDIRECT_RE = re.compile(r"[<>]")

_FIND_MUTATING_FLAGS: frozenset[str] = frozenset({
    "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls",
})
_GIT_READ_ONLY_SUBS: frozenset[str] = frozenset({
    "status", "diff", "log", "show", "branch", "tag", "rev-parse", "blame",
    "ls-files", "describe", "shortlog", "check-ignore", "remote", "stash", "config",
})
_PYTHON_BASENAMES: frozenset[str] = frozenset({
    "python", "python3", "py", "pythonw",
})
_SUBCOMMAND_CLIS: frozenset[str] = frozenset({
    "git", "npm", "pnpm", "yarn", "pip", "pip3", "uv", "poetry", "conda",
    "cargo", "go", "ruff", "docker", "kubectl", "gh",
})


def _strip_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
        return tok[1:-1]
    return tok


def _has_unquoted_pattern(text: str, pattern: re.Pattern[str]) -> bool:
    """Scan `text` ignoring single-quoted literals (and honoring `\"` inside double quotes).

    Note: inside double quotes in both POSIX sh and PowerShell, `$(...)` and backticks
    ARE still expanded, so only single quotes neutralize `_UNSAFE_EXPANSION_RE`.
    For redirections (`<` / `>`), both single and double quotes neutralize them.
    """
    is_redir = pattern is _ANY_REDIRECT_RE
    in_sq = False
    in_dq = False
    i = 0
    n = len(text)
    buf: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            if not (is_redir and in_dq):
                buf.append(text[i : i + 2])
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if in_sq:
            i += 1
            continue
        if is_redir and in_dq:
            i += 1
            continue
        buf.append(ch)
        i += 1
    return bool(pattern.search("".join(buf)))


def split_shell_segments(command: str) -> tuple[list[str], bool]:
    """Quote-aware lexical splitter for `&&`, `||`, `;`, `|`, and newlines.

    Returns `(segments, has_unsafe_syntax)`.
    `has_unsafe_syntax` is True on unbalanced quotes, command/process substitution
    (`$(...)`, backticks, `<(`, `>(`), or any file-writing/reading redirection
    (except benign `2>&1` and `> $null` / `> /dev/null` / `> NUL`).
    """
    raw = (command or "").strip()
    if not raw:
        return [], True

    if _has_unquoted_pattern(raw, _UNSAFE_EXPANSION_RE):
        return [], True

    segments: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(raw)

    while i < n:
        ch = raw[i]
        if ch == "\\" and not in_sq and i + 1 < n:
            # Preserve Windows paths like C:\Users\...; only skip escaping quotes inside "..."
            nxt = raw[i + 1]
            if in_dq and nxt in ('"', "\\"):
                cur.append(ch)
                cur.append(nxt)
                i += 2
                continue
            cur.append(ch)
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            cur.append(ch)
            i += 1
            continue

        if not in_sq and not in_dq:
            two = raw[i : i + 2]
            if two in ("&&", "||"):
                seg = "".join(cur).strip()
                if not seg:
                    return [], True
                segments.append(seg)
                cur = []
                i += 2
                continue
            if ch in (";", "|", "\n", "\r"):
                seg = "".join(cur).strip()
                if seg:
                    segments.append(seg)
                elif ch == "|":
                    # Leading/empty pipe stage is invalid/unsafe
                    return [], True
                cur = []
                i += 1
                continue
            # Single `&` NOT at segment start (i.e. backgrounding `cmd &`) is unsafe;
            # PowerShell call operator `& "C:\...\python.exe"` IS allowed at segment start
            # and `2>&1` is handled inside segment redirect stripping.
            if ch == "&":
                prev_nonspace = "".join(cur).strip()
                if prev_nonspace and not prev_nonspace.endswith(">"):
                    return [], True
        cur.append(ch)
        i += 1

    if in_sq or in_dq:
        return [], True

    tail = "".join(cur).strip()
    if tail:
        segments.append(tail)

    if not segments:
        return [], True

    cleaned: list[str] = []
    for seg in segments:
        # Remove benign fd-merge / null redirects before checking for file redirects.
        stripped = _SAFE_REDIRECT_RE.sub(" ", seg).strip()
        if _has_unquoted_pattern(stripped, _ANY_REDIRECT_RE):
            return [], True
        if stripped:
            cleaned.append(stripped)

    if not cleaned:
        return [], True
    return cleaned, False


def _is_safe_env_assignment(segment: str) -> tuple[bool, bool]:
    """Return `(is_env_assignment, is_safe)`."""
    m = _PWSH_ENV_ASSIGN_RE.match(segment) or _POSIX_ENV_ASSIGN_RE.match(segment)
    if not m:
        return False, False
    key = m.group(1).upper()
    return True, key not in _DANGEROUS_ENV_KEYS


def _tokenize_segment(segment: str) -> list[str] | None:
    """Tokenize a single shell segment while preserving Windows backslashes."""
    try:
        # posix=False preserves Windows backslashes in paths like C:\Users\foo\python.exe
        raw_tokens = shlex.split(segment, posix=False)
    except ValueError:
        return None
    return [_strip_quotes(t) for t in raw_tokens if t]


def _normalize_exe_name(token: str) -> str:
    """Normalize an executable path/name to its lowercase canonical command name."""
    t = _strip_quotes(token).strip()
    if not t:
        return ""
    # Extract basename for Windows/POSIX paths (e.g. C:\Users\...\python.exe -> python)
    if "/" in t or "\\" in t or (len(t) >= 2 and t[1] == ":"):
        base = Path(t.replace("\\", "/")).name.lower()
    else:
        base = t.lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext) and len(base) > len(ext):
            base = base[: -len(ext)]
            break
    if base in _PYTHON_BASENAMES or re.fullmatch(r"python3\.\d+", base):
        return "python"
    return base


def normalize_segment(segment: str) -> tuple[list[str], bool]:
    """Normalize a single shell segment into canonical tokens.

    Returns `(tokens, is_safe_syntax)`:
    - Pure safe env assignment (`$env:PYTHONUTF8="1"`) -> `([], True)`
    - Dangerous env assignment (`$env:PATH=...`) -> `([], False)`
    - Normal command -> `(normalized_tokens, True)` where `tokens[0]` is the
      canonical executable basename and wrappers (`&`, safe inline `KEY=VAL`,
      `conda run -n <env>`) are unwrapped.
    """
    is_env, env_ok = _is_safe_env_assignment(segment)
    if is_env:
        return ([], True) if env_ok else ([], False)

    tokens = _tokenize_segment(segment)
    if not tokens:
        return [], False

    # Strip leading PowerShell call operator `&` (e.g. `& "C:\...\python.exe" -m pytest`)
    idx = 0
    if tokens[0] == "&":
        idx = 1
        if idx >= len(tokens):
            return [], False

    # Strip leading inline POSIX `KEY=VAL` env prefixes
    while idx < len(tokens):
        m = _INLINE_ENV_TOKEN_RE.match(tokens[idx])
        if not m:
            break
        if m.group(1).upper() in _DANGEROUS_ENV_KEYS:
            return [], False
        idx += 1

    if idx >= len(tokens):
        return [], True  # pure safe env assignments

    rest = list(tokens[idx:])
    rest[0] = _normalize_exe_name(rest[0])

    # Unwrap `conda run [-n ENV | --name ENV] [--no-capture-output] <inner cmd...>`
    if rest[0] in ("conda", "mamba", "micromamba") and len(rest) >= 3 and rest[1].lower() == "run":
        j = 2
        while j < len(rest):
            arg = rest[j]
            if arg in ("-n", "--name", "-p", "--prefix"):
                j += 2
            elif arg in ("--no-capture-output", "--live-stream"):
                j += 1
            elif arg.startswith("--cwd"):
                # Don't silently unwrap arbitrary directory escapes
                return rest, True
            elif arg.startswith("-"):
                j += 1
            else:
                break
        if j < len(rest):
            inner = list(rest[j:])
            inner[0] = _normalize_exe_name(inner[0])
            return inner, True

    return rest, True


def _segment_has_mutating_subflags(tokens: list[str]) -> bool:
    """Reject destructive sub-flags on otherwise-safe tools (`find`, `git`)."""
    if not tokens:
        return False
    head = tokens[0].lower()
    if head == "find":
        return any(t in _FIND_MUTATING_FLAGS for t in tokens[1:])
    if head == "git":
        # Block `git -c core.fsmonitor=...` / `--config-env` / `--exec-path` trampolines!
        for t in tokens[1:]:
            if t == "-c" or t.startswith(("-c", "--config-env", "--exec-path", "--git-dir", "--work-tree")):
                return True
        sub_tokens = [t for t in tokens[1:] if not t.startswith("-")]
        if not sub_tokens:
            return False
        sub = sub_tokens[0].lower()
        if sub == "branch" and any(f in ("-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C") for f in tokens[1:]):
            return True
        if sub == "tag" and any(f in ("-d", "--delete", "-a", "-s", "-f", "--force") for f in tokens[1:]):
            return True
        if sub == "config" and not any(f in ("--get", "--get-all", "--list", "-l", "--show-origin") for f in tokens[1:]):
            return True
        if sub == "remote" and any(a in ("add", "remove", "rm", "rename", "set-url", "prune") for a in sub_tokens[1:]):
            return True
        if sub == "stash" and (len(sub_tokens) < 2 or sub_tokens[1].lower() not in ("list", "show")):
            return True
    return False


def _tokens_match_prefix(tokens: list[str], prefix_str: str) -> bool:
    """Token-level prefix check (exact word boundary, never substring)."""
    pref = _tokenize_segment(prefix_str.strip())
    if not pref or len(tokens) < len(pref):
        return False
    pref_norm = [_normalize_exe_name(pref[0])] + [p.lower() for p in pref[1:]]
    cand_norm = [tokens[0].lower()] + [t.lower() for t in tokens[1 : len(pref_norm)]]
    return cand_norm == pref_norm


def command_matches_allowed(
    command: str,
    allowed_commands: Iterable[str],
    *,
    allow_safe_bins: bool = True,
) -> bool:
    """Return True iff EVERY lexical segment in `command` is safe/allowed."""
    segments, unsafe = split_shell_segments(command)
    if unsafe or not segments:
        return False

    allowed_list = [str(p or "").strip() for p in allowed_commands if str(p or "").strip()]
    saw_actionable = False

    for seg in segments:
        tokens, ok = normalize_segment(seg)
        if not ok:
            return False
        if not tokens:
            continue  # pure safe env assignment
        saw_actionable = True
        if _segment_has_mutating_subflags(tokens):
            return False
        head = tokens[0].lower()
        if allow_safe_bins and head in SAFE_BINS:
            continue
        if any(_tokens_match_prefix(tokens, pref) for pref in allowed_list):
            continue
        return False

    return saw_actionable


def is_trampoline_prefix(prefix: str) -> bool:
    """True when `prefix` is a bare single-token interpreter/dispatcher."""
    tokens = _tokenize_segment(prefix)
    if not tokens:
        return True
    if len(tokens) == 1:
        return _normalize_exe_name(tokens[0]) in TRAMPOLINE_HEADS
    # Also block `python -c`, `node -e`, `bash -c`, `pwsh -c` / `-Command`
    head = _normalize_exe_name(tokens[0])
    sub = tokens[1].lower()
    if head == "python" and sub in ("-c", "-e"):
        return True
    if head in ("node", "deno", "bun") and sub in ("-e", "--eval", "-p", "--print"):
        return True
    if head in ("bash", "sh", "zsh", "pwsh", "powershell", "cmd") and sub in ("-c", "-command", "/c", "/k"):
        return True
    return False


def extract_rememberable_bash_prefix(command: str) -> str | None:
    """Derive a conservative, normalized `bash_prefix` rule for ApprovalMemory.

    Handles Windows conda/executable paths (`& "C:\\...\\python.exe" -m pytest`),
    safe leading env vars (`$env:PYTHONUTF8="1"; pytest -q`), and trailing
    read-only `SAFE_BINS` pipes (`pytest -q | Select-Object -Last 20`), while
    refusing:
    - multiple non-SAFE_BINS actionable commands (`pytest -q; rm -rf tmp`)
    - unsafe shell syntax (`>`, `$(...)`, backticks)
    - bare trampoline interpreters (`python`, `python -c`, `git`, `bash`, `conda`).
    """
    segments, unsafe = split_shell_segments(command)
    if unsafe or not segments:
        return None

    actionable: list[list[str]] = []
    for idx, seg in enumerate(segments):
        tokens, ok = normalize_segment(seg)
        if not ok:
            return None
        if not tokens:
            continue
        # Trailing SAFE_BINS filter stages (e.g. `... | Select-Object -Last 20`) are ignored
        # when extracting the primary command prefix.
        if idx > 0 and actionable and tokens[0].lower() in SAFE_BINS and not _segment_has_mutating_subflags(tokens):
            continue
        actionable.append(tokens)

    if len(actionable) != 1:
        return None

    tokens = actionable[0]
    head = tokens[0].lower()

    if head == "python" and len(tokens) >= 3 and tokens[1] == "-m" and not tokens[2].startswith("-"):
        prefix = f"python -m {tokens[2].lower()}"
    elif head in _SUBCOMMAND_CLIS and len(tokens) >= 2 and not tokens[1].startswith("-"):
        prefix = f"{head} {tokens[1].lower()}"
    else:
        prefix = head

    if is_trampoline_prefix(prefix):
        return None
    return prefix


def command_matches_remembered_prefix(command: str, prefix: str) -> bool:
    """Check if `command` safely matches a workspace-remembered `bash_prefix`.

    Allows safe leading env assignments and trailing read-only `SAFE_BINS`
    stages, while rejecting any additional arbitrary command or file redirect.
    """
    if not prefix or is_trampoline_prefix(prefix):
        return False
    segments, unsafe = split_shell_segments(command)
    if unsafe or not segments:
        return False

    matched_primary = False
    for seg in segments:
        tokens, ok = normalize_segment(seg)
        if not ok:
            return False
        if not tokens:
            continue
        if _segment_has_mutating_subflags(tokens):
            return False
        if not matched_primary:
            if not _tokens_match_prefix(tokens, prefix):
                return False
            matched_primary = True
        else:
            # Subsequent segments may ONLY be pure SAFE_BINS filters
            if tokens[0].lower() not in SAFE_BINS:
                return False

    return matched_primary
