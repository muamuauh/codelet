"""Windows optional strong Linux isolation via WSL2 + bubblewrap (no Docker Desktop)."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..config import SandboxConfig
from .base import SandboxBackend, SandboxResult, detect_sandbox_block, read_bounded_file
from .proxy import SandboxProxy

_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def _win_to_wsl_path(p: Path) -> str:
    s = str(p.resolve(strict=False))
    m = _DRIVE_RE.match(s)
    if not m:
        return s.replace("\\", "/")
    drive = m.group(1).lower()
    rest = m.group(2).replace("\\", "/")
    return f"/mnt/{drive}/{rest}"


def _decode(data: bytes) -> str:
    from ..tools.bash_tool import clean_shell_output, decode_output
    return clean_shell_output(decode_output(data))


class WslBwrapSandboxBackend(SandboxBackend):
    """Runs commands inside WSL2 + `bwrap` (real Linux namespaces & kernel network cutoff, no Docker)."""

    name = "wsl_bwrap"

    def __init__(self) -> None:
        self._probe_cache: dict[str, tuple[bool, str]] = {}

    def _probe(self, distro: str) -> tuple[bool, str]:
        if distro in self._probe_cache:
            return self._probe_cache[distro]
        if os.name != "nt" or shutil.which("wsl") is None:
            res = (False, "Windows WSL2 only")
            self._probe_cache[distro] = res
            return res
        try:
            proc = subprocess.run(
                ["wsl", "-d", distro, "--", "sh", "-c", "command -v bwrap"],
                capture_output=True,
                text=True, errors="replace",
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                res = (True, f"WSL2 ({distro}) + bubblewrap (no Docker Desktop)")
            else:
                res = (False, f"WSL2 ({distro}) missing `bwrap` (run `sudo apt install bubblewrap` in WSL)")
        except Exception as exc:
            res = (False, f"WSL2 probe failed: {exc}")
        self._probe_cache[distro] = res
        return res

    def is_available(self, config: SandboxConfig) -> bool:
        return self._probe(config.normalized().wsl_distro)[0]

    def availability_detail(self, config: SandboxConfig) -> str:
        return self._probe(config.normalized().wsl_distro)[1]

    def run(
        self,
        command: str,
        *,
        cwd: Path,
        env: dict[str, str],
        config: SandboxConfig,
        timeout: float = 120.0,
        shell_kind: str = "sh",
        shell_exe: str | None = None,
        argv: list[str] | None = None,
    ) -> SandboxResult:
        cfg = config.normalized()
        ok, detail = self._probe(cfg.wsl_distro)
        if not ok:
            return SandboxResult(returncode=1, stdout="", stderr=f"WSL bwrap unavailable: {detail}", backend=self.name)

        ws = cwd.resolve(strict=False)
        wsl_ws = _win_to_wsl_path(ws)

        bwrap_parts = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--die-with-parent",
        ]
        if cfg.network == "off":
            bwrap_parts.append("--unshare-net")
        if cfg.mode != "read-only":
            bwrap_parts += ["--bind", wsl_ws, wsl_ws]
            for extra in cfg.extra_writable_dirs:
                ep = Path(extra).expanduser().resolve(strict=False)
                if ep.exists():
                    ew = _win_to_wsl_path(ep)
                    bwrap_parts += ["--bind", ew, ew]
            for sub in (ws / ".git" / "hooks", ws / ".git" / "config", ws / ".env"):
                if sub.exists():
                    sw = _win_to_wsl_path(sub)
                    bwrap_parts += ["--ro-bind", sw, sw]

        proxy: SandboxProxy | None = None
        env_prefix: list[str] = []
        if cfg.network == "allowlist":
            proxy = SandboxProxy(network_mode="allowlist", allowed_domains=cfg.allowed_domains).start()
            for k, v in proxy.env_vars().items():
                env_prefix.append(f"{k}={shlex.quote(v)}")

        bwrap_parts += ["--chdir", wsl_ws, "--", "bash", "-lc", command]
        inner = (" ".join(env_prefix) + " " if env_prefix else "") + " ".join(shlex.quote(x) for x in bwrap_parts)
        wsl_argv = ["wsl", "-d", cfg.wsl_distro, "--", "sh", "-c", inner]

        try:
            with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
                proc = subprocess.Popen(
                    wsl_argv,
                    stdout=out_f,
                    stderr=err_f,
                    stdin=subprocess.DEVNULL,
                )
                timed_out = False
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                stdout = _decode(read_bounded_file(out_f))
                stderr = _decode(read_bounded_file(err_f))
                rc = 124 if timed_out else int(proc.returncode or 0)
            blocked_hosts = proxy.blocked_hosts() if proxy is not None else []
        finally:
            if proxy is not None:
                proxy.stop()

        combined = (stdout or "") + ("\n" + stderr if stderr else "")
        blocked, reason = detect_sandbox_block(rc, combined, blocked_hosts)
        return SandboxResult(
            returncode=rc,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            backend=self.name,
            blocked_by_sandbox=blocked,
            blocked_reason=reason,
            blocked_hosts=blocked_hosts,
        )
