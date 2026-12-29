"""Core sandbox backend abstractions, result types, and block detection."""
from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from ..config import SandboxConfig


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    backend: str = "host"
    blocked_by_sandbox: bool = False
    blocked_reason: str = ""
    blocked_hosts: list[str] = field(default_factory=list)
    degraded_reason: str = ""


_SANDBOX_BLOCK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"access is denied|拒绝访问|unauthorizedaccessexception|winerror 5\b", re.IGNORECASE),
     "Windows NTFS access denied (write outside workspace or protected path)"),
    (re.compile(r"permissionerror:\s*\[errno 13\]|permission denied|read-only file system|operation not permitted", re.IGNORECASE),
     "Filesystem write denied by sandbox policy"),
    (re.compile(r"sandbox blocked outbound network|403\s+.*codelet.*sandbox", re.IGNORECASE),
     "Outbound network blocked by sandbox domain allowlist"),
)


_PYTEST_ATEXIT_NOISE_RE = re.compile(
    r"Exception ignored in atexit callback:.*?cleanup_numbered_dir[\s\S]*?(?:PermissionError|WinError 5)[^\n]*",
    re.IGNORECASE,
)
_ASSERTION_LINE_RE = re.compile(r"^\s*(?:E\s+|>\s+assert\b|AssertionError:)", re.IGNORECASE)


def detect_sandbox_block(
    returncode: int,
    output: str,
    blocked_hosts: list[str] | None = None,
) -> tuple[bool, str]:
    """Heuristically detect whether a non-zero command failure was caused by the
    sandbox boundary (NTFS write denial or outbound proxy block)."""
    hosts = [h for h in (blocked_hosts or []) if h]
    if hosts:
        uniq = list(dict.fromkeys(hosts))
        return True, f"Outbound network blocked for: {', '.join(uniq[:5])}"
    if returncode == 0:
        return False, ""
    cleaned = _PYTEST_ATEXIT_NOISE_RE.sub("", output or "")
    # Ignore pytest assertion lines (e.g. `assert "Permission denied" in r.output`)
    # so expected permission-test failures never trigger spurious sandbox retry popups.
    filtered = "\n".join(
        ln for ln in cleaned.splitlines()
        if not _ASSERTION_LINE_RE.match(ln)
    )
    for rx, label in _SANDBOX_BLOCK_PATTERNS:
        if rx.search(filtered):
            return True, label
    return False, ""


def read_bounded_file(fh: BinaryIO, max_bytes: int = 240_000) -> bytes:
    """Read a temp file keeping head + tail so giant outputs never exhaust RAM."""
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
        marker = f"\n... ({size - max_bytes} bytes omitted in sandbox memory guard) ...\n".encode("utf-8")
        return head + marker + tail
    fh.seek(0)
    return fh.read()


class SandboxBackend(ABC):
    """Pluggable command execution isolation backend."""

    name: str = "base"

    @abstractmethod
    def is_available(self, config: SandboxConfig) -> bool:
        """True if this backend can execute on the current host."""

    def availability_detail(self, config: SandboxConfig) -> str:
        return "available" if self.is_available(config) else "unavailable"

    @abstractmethod
    def run(
        self,
        command: str,
        *,
        cwd: Path,
        env: dict[str, str],
        config: SandboxConfig,
        timeout: float = 120.0,
        shell_kind: str = "pwsh",
        shell_exe: str | None = None,
        argv: list[str] | None = None,
    ) -> SandboxResult:
        """Execute a command under the configured sandbox policy."""
