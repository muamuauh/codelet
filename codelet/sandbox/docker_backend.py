"""Hardened Docker sandbox backend with warm per-workspace container reuse.

Upgrades the legacy throwaway `docker run --rm` plugin with:
- Security hardening (`--cap-drop=ALL`, `--security-opt=no-new-privileges`,
  `--pids-limit`, `--memory`, `--cpus`)
- Read-only / workspace-write mount modes + `.git/hooks`, `.git/config`, `.env`
  read-only masking
- Optional local filtering proxy routing (`host.docker.internal`) for allowlist
  network mode, or `--network none` for offline mode
- Warm container pooling per `(workspace, mode, image, network)` so subsequent
  commands execute via `docker exec` (~30ms) instead of 1-2s cold starts.
"""
from __future__ import annotations

import atexit
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from ..config import SandboxConfig
from .base import SandboxBackend, SandboxResult, detect_sandbox_block, read_bounded_file
from .proxy import SandboxProxy

_POOL_LOCK = threading.Lock()
_WARM_CONTAINERS: dict[tuple[str, str, str, str], str] = {}


def _cleanup_warm_containers() -> None:
    with _POOL_LOCK:
        names = list(_WARM_CONTAINERS.values())
        _WARM_CONTAINERS.clear()
    for name in names:
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=5)
        except Exception:
            pass


atexit.register(_cleanup_warm_containers)


def _decode(data: bytes) -> str:
    from ..tools.bash_tool import clean_shell_output, decode_output
    return clean_shell_output(decode_output(data))


class HardenedDockerSandboxBackend(SandboxBackend):
    """Optional hardened Docker container backend (requires Docker Desktop / daemon)."""

    name = "docker"

    def is_available(self, config: SandboxConfig) -> bool:
        return shutil.which("docker") is not None

    def availability_detail(self, config: SandboxConfig) -> str:
        if shutil.which("docker") is None:
            return "docker CLI not found on PATH"
        return f"Hardened Docker ({config.normalized().docker_image}; requires Docker daemon running)"

    def _ensure_container(self, ws: Path, cfg: SandboxConfig) -> tuple[str | None, str]:
        key = (os.path.normcase(str(ws)), cfg.mode, cfg.docker_image, cfg.network)
        with _POOL_LOCK:
            existing = _WARM_CONTAINERS.get(key)
            if existing:
                chk = subprocess.run(
                    ["docker", "inspect", "-f", "{{.State.Running}}", existing],
                    capture_output=True, text=True, timeout=5,
                )
                if chk.returncode == 0 and chk.stdout.strip() == "true":
                    return existing, ""
                _WARM_CONTAINERS.pop(key, None)

            digest = hashlib.sha256("|".join(key).encode("utf-8")).hexdigest()[:12]
            cname = f"codelet-sbx-{digest}"
            # Remove any stale container with the same name
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=5)

            mount_mode = "ro" if cfg.mode == "read-only" else "rw"
            argv = [
                "docker", "run", "-d", "--rm",
                "--name", cname,
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                f"--pids-limit={cfg.max_processes}",
                f"--memory={cfg.memory_limit_mb}m",
                "--cpus=2",
                "-v", f"{ws}:/workspace:{mount_mode}",
                "-w", "/workspace",
            ]
            if cfg.network == "off":
                argv += ["--network", "none"]
            elif cfg.network == "allowlist":
                argv += ["--add-host=host.docker.internal:host-gateway"]

            if cfg.mode != "read-only":
                for sub_rel in (".git/hooks", ".git/config", ".env"):
                    sub = ws / sub_rel
                    if sub.exists():
                        argv += ["-v", f"{sub}:/workspace/{sub_rel}:ro"]

            argv += [cfg.docker_image, "sh", "-c", "sleep 3600"]
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "docker run failed").strip()
                return None, err
            _WARM_CONTAINERS[key] = cname
            return cname, ""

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
        if shutil.which("docker") is None:
            return SandboxResult(returncode=1, stdout="", stderr="Sandbox unavailable: docker not found on PATH.", backend=self.name)

        cfg = config.normalized()
        ws = cwd.resolve(strict=False)
        cname, start_err = self._ensure_container(ws, cfg)
        if not cname:
            return SandboxResult(returncode=1, stdout="", stderr=f"Docker sandbox start failed: {start_err}", backend=self.name)

        proxy: SandboxProxy | None = None
        exec_argv = ["docker", "exec", "-i", "-w", "/workspace"]
        if cfg.network == "allowlist":
            proxy = SandboxProxy(
                network_mode="allowlist",
                allowed_domains=cfg.allowed_domains,
                bind_host="0.0.0.0",
            ).start()
            for k, v in proxy.env_vars(host_override="host.docker.internal").items():
                exec_argv += ["-e", f"{k}={v}"]
        exec_argv += [cname, "sh", "-lc", command]

        try:
            with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
                proc = subprocess.Popen(exec_argv, stdout=out_f, stderr=err_f, stdin=subprocess.DEVNULL)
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
