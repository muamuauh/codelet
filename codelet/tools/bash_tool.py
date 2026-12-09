"""Bash tool -- shell with deny-pattern guard.

Which shell actually runs the command (`resolve_shell`):
  * Windows: PowerShell 7 (`pwsh`) when it is on PATH, else cmd.exe. cmd was
    the old default (`shell=True`) and the first eval suite paid for it: POSIX
    habits like `[ -f x ]`, heredocs and `VAR=1 cmd` all fail there, and its
    error messages arrived as mojibake. pwsh has `&&`, `||`, real quoting and
    UTF-8 output, and the model knows its syntax.
  * elsewhere: /bin/sh via `shell=True`.
  * `CODELET_SHELL=pwsh|cmd|sh` overrides the choice.

The tool keeps the name `bash` -- prompts, evals and plugins refer to it -- and
the system prompt's Environment section says which shell is really behind it.
"""
from __future__ import annotations

from .. import workspace as _ws

import base64
import locale
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from .base import Tool, ToolResult


# Commands that only read. Pure read-only pipelines (`cmd1 | cmd2`) are also
# allowed when every stage is in READ_ONLY_COMMANDS / READ_ONLY_PIPE_FILTERS
# and no mutating shell operators (`;`, `&`, `<`, `>`, `` ` ``, `$(`, `||`) appear.
READ_ONLY_COMMANDS = {"ls", "dir", "cat", "head", "tail", "wc", "find", "grep", "rg",
                      "tree", "pwd", "which", "where", "echo", "date", "stat", "file", "du",
                      # Read-only OS/network/process diagnostics
                      "tasklist", "netstat", "whoami", "hostname", "ipconfig", "uname", "ps",
                      "ss", "lsof", "nslookup", "ping",
                      # PowerShell cmdlets and their aliases that only read
                      "get-childitem", "gci", "get-content", "gc", "type", "select-string",
                      "sls", "test-path", "get-location", "gl", "resolve-path", "get-item",
                      "gi", "get-date", "write-output", "get-command", "gcm",
                      "get-process", "gps", "get-service", "gsv",
                      "get-netipaddress", "get-nettcpconnection", "test-netconnection", "tnc"}
READ_ONLY_PIPE_FILTERS = {"select-object", "select", "where-object", "where", "sort-object",
                          "sort", "format-table", "ft", "format-list", "fl", "out-string",
                          "measure-object", "measure", "group-object", "uniq", "cut", "tr"}
READ_ONLY_GIT = {"status", "diff", "log", "show", "blame", "branch", "remote", "rev-parse"}
_UNSAFE_SHELL_OPERATORS = re.compile(r"[;&<>`]|\$\(|\|\|")


# Prepended to every pwsh command: UTF-8 both ways, no progress records, and
# no ANSI colour codes (Select-String highlights matches with them).
_PWSH_PRELUDE = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                 "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                 "$ProgressPreference = 'SilentlyContinue'; "
                 "$PSStyle.OutputRendering = 'PlainText'\n")
# Appended: report failure the way a shell would. `$?` is false when the last
# statement failed -- a cmdlet error or a native command's non-zero exit -- and
# then the native exit code is passed through when there is one.
_PWSH_EPILOGUE = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }"


_SHELL_CACHE: dict[tuple[str, str, str], tuple[str, str | None]] = {}


def resolve_shell() -> tuple[str, str | None]:
    """(kind, executable) for running commands: ("pwsh", path) / ("cmd", None) / ("sh", None)."""
    choice = os.environ.get("CODELET_SHELL", "auto").strip().lower()
    cache_key = (choice, os.name, os.environ.get("PATH", ""))
    cached = _SHELL_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if choice == "pwsh" or (choice == "auto" and os.name == "nt"):
        exe = shutil.which("pwsh")
        if exe:
            res: tuple[str, str | None] = ("pwsh", exe)
            _SHELL_CACHE[cache_key] = res
            return res
    if choice == "sh" or os.name != "nt":
        res = ("sh", None)
    else:
        res = ("cmd", None)
    _SHELL_CACHE[cache_key] = res
    return res


def _pwsh_argv(exe: str, command: str) -> list[str]:
    """-EncodedCommand (base64 UTF-16LE) sidesteps every quoting rule between
    Python, CreateProcess and PowerShell's own parser."""
    # A command that starts with a quoted path ("C:\\Program Files\\x.exe" -v) is a
    # string expression in PowerShell, not a call; `&` makes it a call. Habit
    # from every other shell, so fix it here rather than fail the step.
    if command.lstrip()[:1] in ("'", '"'):
        command = "& " + command.lstrip()
    script = _PWSH_PRELUDE + command + _PWSH_EPILOGUE
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # -OutputFormat Text: with redirected pipes pwsh otherwise serialises the
    # error stream as CLIXML, which the model cannot read.
    return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
            "-EncodedCommand", encoded]


def decode_output(data: bytes | None) -> str:
    """Bytes from a child process -> text the model can actually read.

    Python children (PYTHONUTF8=1) write UTF-8, but cmd.exe writes its own
    messages in the OEM code page -- cp936 on a Chinese Windows. Decoding
    everything as UTF-8 with errors="replace" turned "'rg' 不是内部或外部命令"
    into "'rg' ����ڲ�…": the model was told a command failed and not why,
    which is how the first eval suite saw the same POSIX mistakes repeat.
    Strict UTF-8 first, then the console's code pages, then UTF-8 with
    replacement as the last resort.
    """
    if not data:
        return ""
    candidates = ["utf-8"]
    if os.name == "nt":
        candidates.append("oem")
    candidates.append(locale.getpreferredencoding(False) or "utf-8")
    for enc in candidates:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


_EXCESS_BLANKS_RE = re.compile(r"\n{4,}")

# Environment variable patterns stripped from shell subprocesses so host API keys
# and brokerage/cloud credentials are never leaked to arbitrary commands.
_SECRET_ENV_RE = re.compile(
    r"(?:^|_)(?:API_KEY|APIKEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL|AUTH_KEY)(?:$|_)"
    r"|^(?:OPENAI|ANTHROPIC|GEMINI|GOOGLE_API|DEEPSEEK|MOONSHOT|ZENMUX|OPENROUTER|FUTU|MOOMOO|AWS_ACCESS|AWS_SECRET|AWS_SESSION|AZURE_CLIENT_SECRET|GCP_|GH_TOKEN|GITHUB_TOKEN|NPM_TOKEN|PYPI_TOKEN|HF_TOKEN|SLACK_)",
    re.IGNORECASE,
)


def scrub_env(
    base_env: dict[str, str] | None = None,
    *,
    passthrough: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[str, str]:
    """Return a copy of `base_env` (default `os.environ`) with secret/credential
    variables stripped unless explicitly listed in `passthrough`."""
    src = os.environ if base_env is None else base_env
    allow = {k.upper() for k in (passthrough or ())}
    cleaned: dict[str, str] = {}
    for k, v in src.items():
        if k.upper() in allow:
            cleaned[k] = v
            continue
        if _SECRET_ENV_RE.search(k):
            continue
        cleaned[k] = v
    return cleaned


def clean_shell_output(text: str) -> str:
    """Reduce noisy terminal artifacts (carriage-return progress bars and runs
    of blank lines) before sending command output to the model."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n")
    if "\r" in text:
        cleaned_lines = [line.rsplit("\r", 1)[-1] for line in text.split("\n")]
        text = "\n".join(cleaned_lines)
    text = _EXCESS_BLANKS_RE.sub("\n\n\n", text)
    return text


def _is_read_only_stage(stage: str, *, allow_filters: bool = False) -> bool:
    try:
        argv = shlex.split(stage, posix=True)
    except ValueError:
        return False
    if not argv:
        return False
    head = argv[0].lower()
    if head == "git":
        sub = [a for a in argv[1:] if not a.startswith("-")]
        return bool(sub) and sub[0] in READ_ONLY_GIT and "-D" not in argv and "-d" not in argv
    if head == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-fprint") for a in argv)
    if head in READ_ONLY_COMMANDS:
        return True
    return allow_filters and head in READ_ONLY_PIPE_FILTERS


def is_read_only_command(command: str) -> bool:
    if not command.strip() or _UNSAFE_SHELL_OPERATORS.search(command):
        return False
    stages = [s.strip() for s in command.split("|")]
    if any(not s for s in stages):
        return False
    return _is_read_only_stage(stages[0], allow_filters=False) and all(
        _is_read_only_stage(s, allow_filters=True) for s in stages[1:]
    )


class BashTool(Tool):
    def is_read_only(self, params: dict[str, Any]) -> bool:
        return is_read_only_command(str(params.get("command", "")))

    DANGEROUS_PATTERNS = [
        "rm -rf /", "rm -rf ~", "sudo rm",
        "git push --force", "git reset --hard",
        "> /dev/sda", "mkfs", "dd if=",
        ":(){ :|:& };:",
        "format c:", "del /f /s /q c:\\",
        "remove-item -recurse -force c:\\", "remove-item -recurse -force /",
        "format-volume", "stop-computer", "restart-computer",
    ]

    @property
    def name(self) -> str:
        return "bash"

    @property
    def description(self) -> str:
        kind, _ = resolve_shell()
        where = {"pwsh": " Commands run in PowerShell 7 (pwsh) -- use PowerShell syntax.",
                 "cmd": " Commands run in cmd.exe.",
                 "sh": ""}[kind]
        return (
            "Execute a shell command. Use for running scripts, installing packages, "
            "git operations, and CLI queries. Commands run in the current working directory. "
            "Prefer dedicated read-only tools (grep, glob, read_file) instead of running "
            "rg/grep/Select-String/cat in bash, and keep independent CLI checks in separate "
            "commands rather than chaining them."
            + where
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to execute."},
            },
            "required": ["command"],
        }

    def check_permissions(self, params: dict[str, Any]) -> str | None:
        cmd = params.get("command", "").lower()
        for pattern in self.DANGEROUS_PATTERNS:
            if pattern in cmd:
                return f"Blocked: command matches dangerous pattern '{pattern}'"
        return None

    def execute(self, params: dict[str, Any]) -> ToolResult:
        command = params.get("command", "")
        if not command.strip():
            return ToolResult(output="Error: empty command", is_error=True)
        try:
            kind, exe = resolve_shell()
            child_env = scrub_env()
            # Use OS temp files instead of pipes for stdout/stderr so that on Windows
            # a detached background grandchild (e.g. `Start-Process`) inheriting handles
            # never blocks `communicate()` after the shell exits or times out.
            with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
                if kind == "pwsh":
                    proc = subprocess.Popen(
                        _pwsh_argv(exe, command),
                        cwd=str(_ws.current()),
                        env=child_env,
                        stdout=out_f,
                        stderr=err_f,
                        stdin=subprocess.DEVNULL,
                    )
                else:
                    proc = subprocess.Popen(
                        command,
                        shell=True,
                        cwd=str(_ws.current()),
                        env=child_env,
                        stdout=out_f,
                        stderr=err_f,
                        stdin=subprocess.DEVNULL,
                    )
                timed_out = False
                try:
                    proc.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                def _read_bounded(fh, max_bytes: int = 240_000) -> bytes:
                    try:
                        size = os.fstat(fh.fileno()).st_size
                    except OSError:
                        size = 0
                    if size > max_bytes:
                        head_n = 48_000
                        tail_n = max_bytes - head_n
                        fh.seek(0)
                        head = fh.read(head_n)
                        fh.seek(max(0, size - tail_n))
                        tail = fh.read(tail_n)
                        marker = f"\n... ({size - max_bytes} bytes omitted in bash memory guard) ...\n".encode("utf-8")
                        return head + marker + tail
                    fh.seek(0)
                    return fh.read()

                stdout = clean_shell_output(decode_output(_read_bounded(out_f)))
                stderr = clean_shell_output(decode_output(_read_bounded(err_f)))

            parts: list[str] = []
            if stdout:
                parts.append(stdout)
            if stderr:
                parts.append(f"STDERR:\n{stderr}")
            output = "\n".join(parts) or "(no output)"
            if timed_out:
                tail = output[-4_000:] if output != "(no output)" else ""
                msg = "Error: command timed out after 120s"
                if tail:
                    msg += f"\n\nPartial output (tail):\n{tail}"
                return ToolResult(output=msg, is_error=True)
            # Memory backstop only; AgentLoop's L0 `_cap_output` handles normal
            # capping + spilling full output to a temp file. Keep head + tail so
            # errors/summaries at the bottom survive even massive logs.
            if len(output) > 200_000:
                output = (
                    output[:40_000]
                    + f"\n... ({len(output) - 200_000} chars omitted in bash memory guard) ...\n"
                    + output[-160_000:]
                )
            return ToolResult(output=output, is_error=proc.returncode != 0)
        except Exception as exc:
            return ToolResult(output=f"Error: {exc}", is_error=True)
