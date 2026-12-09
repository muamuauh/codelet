"""Unix native sandbox backends: Linux `bwrap` (bubblewrap) and macOS `sandbox-exec` (Seatbelt)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..config import SandboxConfig
from .base import SandboxBackend, SandboxResult, detect_sandbox_block, read_bounded_file
from .proxy import SandboxProxy


def _decode(data: bytes) -> str:
    from ..tools.bash_tool import clean_shell_output, decode_output
    return clean_shell_output(decode_output(data))


class UnixNativeSandboxBackend(SandboxBackend):
    """Uses `bwrap` on Linux and `sandbox-exec` (Seatbelt) on macOS."""

    name = "unix_native"

    def _kind(self) -> str | None:
        if sys.platform.startswith("linux") and shutil.which("bwrap"):
            return "bwrap"
        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            return "seatbelt"
        return None

    def is_available(self, config: SandboxConfig) -> bool:
        return self._kind() is not None

    def availability_detail(self, config: SandboxConfig) -> str:
        k = self._kind()
        if k == "bwrap":
            return "Linux bubblewrap (bwrap) namespace isolation"
        if k == "seatbelt":
            return "macOS Seatbelt (sandbox-exec) profile isolation"
        if sys.platform.startswith("linux"):
            return "install `bubblewrap` (`bwrap`) to enable native Linux sandbox"
        if sys.platform == "darwin":
            return "`sandbox-exec` not found"
        return "Linux / macOS only"

    def _build_bwrap_argv(self, command: str, ws: Path, cfg: SandboxConfig) -> list[str]:
        argv = [
            "bwrap",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--die-with-parent",
        ]
        if cfg.network == "off":
            argv.append("--unshare-net")
        if cfg.mode != "read-only":
            argv += ["--bind", str(ws), str(ws)]
            for extra in cfg.extra_writable_dirs:
                ep = Path(extra).expanduser().resolve(strict=False)
                if ep.exists():
                    argv += ["--bind", str(ep), str(ep)]
            # Re-protect escape-prone paths inside workspace as read-only
            for sub in (ws / ".git" / "hooks", ws / ".git" / "config", ws / ".env"):
                if sub.exists():
                    argv += ["--ro-bind", str(sub), str(sub)]
        argv += ["--chdir", str(ws), "--", "/bin/sh", "-c", command]
        return argv

    def _build_seatbelt_argv(self, command: str, ws: Path, cfg: SandboxConfig) -> list[str]:
        def _esc(p: Path) -> str:
            return str(p).replace("\\", "\\\\").replace('"', '\\"')

        lines = [
            "(version 1)",
            "(allow default)",
            "(deny file-write*)",
            '(allow file-write* (subpath "/tmp") (subpath "/private/tmp") (subpath "/dev"))',
        ]
        if cfg.mode != "read-only":
            lines.append(f'(allow file-write* (subpath "{_esc(ws)}"))')
            for extra in cfg.extra_writable_dirs:
                ep = Path(extra).expanduser().resolve(strict=False)
                if ep.exists():
                    lines.append(f'(allow file-write* (subpath "{_esc(ep)}"))')
            for sub in (ws / ".git" / "hooks", ws / ".git" / "config", ws / ".env"):
                lines.append(f'(deny file-write* (subpath "{_esc(sub)}"))')
        if cfg.network == "off":
            lines.append("(deny network-outbound)")
        profile = "\n".join(lines)
        return ["sandbox-exec", "-p", profile, "/bin/sh", "-c", command]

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
        ws = cwd.resolve(strict=False)
        kind = self._kind()
        if kind is None:
            return SandboxResult(
                returncode=1,
                stdout="",
                stderr="Unix native sandbox unavailable (requires `bwrap` on Linux or `sandbox-exec` on macOS).",
                backend=self.name,
            )

        child_env = dict(env)
        child_env["CODELET_SANDBOX"] = f"{kind}:{cfg.mode}"
        proxy: SandboxProxy | None = None
        if cfg.network == "allowlist":
            proxy = SandboxProxy(network_mode="allowlist", allowed_domains=cfg.allowed_domains).start()
            child_env.update(proxy.env_vars())

        run_argv = self._build_bwrap_argv(command, ws, cfg) if kind == "bwrap" else self._build_seatbelt_argv(command, ws, cfg)

        try:
            with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
                proc = subprocess.Popen(
                    run_argv,
                    cwd=str(ws),
                    env=child_env,
                    stdout=out_f,
                    stderr=err_f,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                timed_out = False
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(proc.pid, 9)
                    except OSError:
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
            backend=kind,
            blocked_by_sandbox=blocked,
            blocked_reason=reason,
            blocked_hosts=blocked_hosts,
        )
