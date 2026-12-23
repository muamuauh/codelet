"""Unified Docker-free sandbox subsystem for codelet."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..config import SandboxConfig
from .base import SandboxBackend, SandboxResult, read_bounded_file
from .docker_backend import HardenedDockerSandboxBackend
from .proxy import SandboxProxy
from .unix_native import UnixNativeSandboxBackend
from .windows_native import WindowsNativeSandboxBackend, run_in_windows_job
from .wsl_bwrap import WslBwrapSandboxBackend


def _decode(data: bytes) -> str:
    from ..tools.bash_tool import clean_shell_output, decode_output
    return clean_shell_output(decode_output(data))


class HostSandboxBackend(SandboxBackend):
    """Unisolated host execution (used when `sandbox.mode == 'off'` or user
    approved a one-shot bypass). Still cleans up process trees via Job Object
    on Windows / process group on Unix."""

    name = "host"

    def is_available(self, config: SandboxConfig) -> bool:
        return True

    def availability_detail(self, config: SandboxConfig) -> str:
        return "Direct host execution (no filesystem/network isolation)"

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
        ws = cwd.resolve(strict=False)
        if os.name == "nt":
            if argv:
                cmdline = subprocess.list2cmdline(argv)
            else:
                comspec = os.environ.get("COMSPEC", "cmd.exe")
                cmdline = f'"{comspec}" /d /s /c "{command}"'
            try:
                rc, stdout, stderr, timed_out = run_in_windows_job(
                    cmdline,
                    cwd=ws,
                    env=env,
                    timeout=timeout,
                    memory_limit_mb=0,
                    max_processes=0,
                    restricted_sids=None,
                )
                return SandboxResult(returncode=rc, stdout=stdout, stderr=stderr, timed_out=timed_out, backend=self.name)
            except Exception:
                pass  # fall through to standard Popen

        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            if argv:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(ws),
                    env=env,
                    stdout=out_f,
                    stderr=err_f,
                    stdin=subprocess.DEVNULL,
                )
            else:
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=str(ws),
                    env=env,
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
        return SandboxResult(returncode=rc, stdout=stdout, stderr=stderr, timed_out=timed_out, backend=self.name)


_HOST = HostSandboxBackend()
_WIN_NATIVE = WindowsNativeSandboxBackend()
_UNIX_NATIVE = UnixNativeSandboxBackend()
_WSL_BWRAP = WslBwrapSandboxBackend()
_DOCKER = HardenedDockerSandboxBackend()


def resolve_backend(config: SandboxConfig | None, *, bypass: bool = False) -> SandboxBackend:
    """Select the active sandbox backend based on platform & config."""
    if bypass or config is None:
        return _HOST
    cfg = config.normalized()
    if cfg.mode == "off" or cfg.backend == "off":
        return _HOST
    if cfg.backend == "native":
        cand = _WIN_NATIVE if os.name == "nt" else _UNIX_NATIVE
        return cand if cand.is_available(cfg) else _HOST
    if cfg.backend == "wsl_bwrap":
        return _WSL_BWRAP if _WSL_BWRAP.is_available(cfg) else _HOST
    if cfg.backend == "docker":
        return _DOCKER if _DOCKER.is_available(cfg) else _HOST
    # `auto`: prefer native OS sandbox (no Docker needed!), then WSL bwrap, then Docker, else Host
    if os.name == "nt":
        if _WIN_NATIVE.is_available(cfg):
            return _WIN_NATIVE
        if _WSL_BWRAP.is_available(cfg):
            return _WSL_BWRAP
    else:
        if _UNIX_NATIVE.is_available(cfg):
            return _UNIX_NATIVE
    if _DOCKER.is_available(cfg):
        return _DOCKER
    return _HOST


_BACKEND_PROBE_TTL_SECONDS = 300.0
_BACKEND_PROBE_LOCK = threading.Lock()
_BACKEND_PROBE_CACHE: dict[str, tuple[float, bool, str]] = {}


def clear_backend_detect_cache() -> None:
    """Clear cached sandbox backend availability probes."""
    with _BACKEND_PROBE_LOCK:
        _BACKEND_PROBE_CACHE.clear()


def _probe_one_backend(
    key: str,
    backend: SandboxBackend,
    cfg: SandboxConfig,
    *,
    force_refresh: bool = False,
) -> tuple[bool, str]:
    now = time.monotonic()
    if not force_refresh:
        with _BACKEND_PROBE_LOCK:
            cached = _BACKEND_PROBE_CACHE.get(key)
            if cached is not None and (now - cached[0]) < _BACKEND_PROBE_TTL_SECONDS:
                return cached[1], cached[2]
    avail = backend.is_available(cfg)
    detail = backend.availability_detail(cfg)
    with _BACKEND_PROBE_LOCK:
        _BACKEND_PROBE_CACHE[key] = (time.monotonic(), avail, detail)
    return avail, detail


def detect_available_backends(
    config: SandboxConfig | None = None,
    *,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """Probe all sandbox backends on this machine for Settings UI & `/sandbox status`.

    Availability probes are cached per process (5 min TTL) and executed in parallel on
    cache miss so `GET /api/settings` responds in <5ms instead of spawning `wsl` and
    `docker` subprocesses on every request.
    """
    cfg = (config or SandboxConfig()).normalized()
    active = resolve_backend(cfg)
    native = _WIN_NATIVE if os.name == "nt" else _UNIX_NATIVE
    entries = [
        ("native", native),
        ("wsl_bwrap", _WSL_BWRAP),
        ("docker", _DOCKER),
        ("off", _HOST),
    ]

    now = time.monotonic()
    to_probe: list[tuple[str, SandboxBackend]] = []
    if force_refresh:
        to_probe = list(entries)
    else:
        with _BACKEND_PROBE_LOCK:
            for key, backend in entries:
                cached = _BACKEND_PROBE_CACHE.get(key)
                if cached is None or (now - cached[0]) >= _BACKEND_PROBE_TTL_SECONDS:
                    to_probe.append((key, backend))

    if len(to_probe) > 1:
        with ThreadPoolExecutor(max_workers=len(to_probe)) as pool:
            futs = [pool.submit(_probe_one_backend, k, b, cfg, force_refresh=force_refresh) for k, b in to_probe]
            for fut in futs:
                fut.result()

    out: list[dict[str, Any]] = []
    for key, backend in entries:
        avail, detail = _probe_one_backend(key, backend, cfg, force_refresh=False)
        out.append({
            "id": key,
            "name": backend.name,
            "available": avail,
            "active": backend is active,
            "detail": detail,
        })
    return out


def run_sandbox_self_test(config: SandboxConfig | None = None) -> dict[str, Any]:
    """Run a fast live verification of the active sandbox backend in an isolated temp dir:
    1. Write inside workspace -> must succeed (unless read-only)
    2. Write outside workspace -> must be rejected by OS kernel
    3. Outbound network to non-allowlisted host -> must be rejected by proxy (when allowlist/off)
    """
    cfg = (config or SandboxConfig()).normalized()
    backend = resolve_backend(cfg)
    checks: list[dict[str, Any]] = []

    if cfg.mode == "off" or backend is _HOST:
        return {
            "ok": True,
            "backend": backend.name,
            "mode": cfg.mode,
            "network": cfg.network,
            "checks": [{
                "name": "sandbox_active",
                "passed": True,
                "detail": "Sandbox mode is off (running directly on host).",
            }],
        }

    # Never assume `sys.executable` is a Python interpreter — in packaged Desktop
    # builds (PyInstaller), `sys.executable` is `codelet-backend.exe` (`sys.frozen=True`).
    use_win_native_shell = (os.name == "nt") and (backend.name == "windows_native")
    real_python = (
        sys.executable
        if not getattr(sys, "frozen", False)
        else (shutil.which("python") or shutil.which("python3"))
    )
    curl_exe = shutil.which("curl.exe" if os.name == "nt" else "curl")

    with tempfile.TemporaryDirectory(prefix="codelet-sbx-selftest-") as td:
        root = Path(td)
        ws = root / "workspace"
        outside = root / "outside"
        ws.mkdir()
        outside.mkdir()

        # Check 1: workspace write (native shell — works even in frozen Desktop builds with no Python on PATH)
        in_file = ws / "ok.txt"
        if use_win_native_shell:
            r1 = backend.run(f'echo ok > "{in_file}"', cwd=ws, env=dict(os.environ), config=cfg, timeout=15)
        else:
            r1 = backend.run("echo ok > ok.txt", cwd=ws, env=dict(os.environ), config=cfg, timeout=15)
        if cfg.mode == "read-only":
            p1 = (r1.returncode != 0) and (not in_file.exists())
            d1 = "Read-only mode blocked workspace write" if p1 else f"Unexpectedly wrote in read-only mode (rc={r1.returncode})"
        else:
            p1 = (r1.returncode == 0) and in_file.exists()
            d1 = "Write inside workspace succeeded" if p1 else f"Failed (rc={r1.returncode}): {(r1.stderr or r1.stdout)[:200]}"
        checks.append({"name": "workspace_write", "passed": p1, "detail": d1})

        # Check 2: outside workspace write must fail
        out_file = outside / "blocked.txt"
        if use_win_native_shell:
            r2 = backend.run(f'echo nope > "{out_file}"', cwd=ws, env=dict(os.environ), config=cfg, timeout=15)
        else:
            r2 = backend.run(f'echo nope > "{out_file}"', cwd=ws, env=dict(os.environ), config=cfg, timeout=15)
        p2 = (r2.returncode != 0) and (not out_file.exists())
        d2 = (
            "Write outside workspace blocked by OS kernel"
            if p2
            else f"Write outside workspace was NOT blocked (rc={r2.returncode}, degraded={r2.degraded_reason})"
        )
        checks.append({"name": "outside_write_blocked", "passed": p2, "detail": d2})

        # Check 3: proxy outbound network block (when allowlist or off)
        if cfg.network in ("allowlist", "off"):
            if use_win_native_shell and curl_exe:
                r3 = backend.run(
                    "",
                    cwd=ws,
                    env=dict(os.environ),
                    config=cfg,
                    timeout=15,
                    argv=[curl_exe, "-sS", "-i", "-m", "5", "--fail", "http://blocked-selftest.invalid/"],
                )
            elif real_python:
                probe_code = (
                    "import urllib.request, sys; "
                    "exec('try:\\n urllib.request.urlopen(\"http://blocked-selftest.invalid/\", timeout=5)\\n sys.exit(0)\\nexcept Exception as e:\\n print(e)\\n sys.exit(2)')"
                )
                r3 = backend.run(
                    f'"{real_python}" -c "{probe_code}"',
                    cwd=ws,
                    env=dict(os.environ),
                    config=cfg,
                    timeout=15,
                    argv=[real_python, "-c", probe_code] if use_win_native_shell else None,
                )
            else:
                r3 = backend.run(
                    "curl -sS -i -m 5 --fail http://blocked-selftest.invalid/",
                    cwd=ws,
                    env=dict(os.environ),
                    config=cfg,
                    timeout=15,
                )
            p3 = (r3.returncode != 0) and (
                "blocked-selftest.invalid" in r3.blocked_hosts
                or "403" in (r3.stdout + r3.stderr)
                or r3.blocked_by_sandbox
            )
            d3 = (
                f"Outbound host blocked by proxy ({', '.join(r3.blocked_hosts) or '403'})"
                if p3
                else f"Proxy check unexpected (rc={r3.returncode}, hosts={r3.blocked_hosts})"
            )
            checks.append({"name": "network_filter", "passed": p3, "detail": d3})

    return {
        "ok": all(c["passed"] for c in checks),
        "backend": backend.name,
        "mode": cfg.mode,
        "network": cfg.network,
        "checks": checks,
    }


__all__ = [
    "SandboxBackend",
    "SandboxResult",
    "SandboxProxy",
    "HostSandboxBackend",
    "WindowsNativeSandboxBackend",
    "UnixNativeSandboxBackend",
    "WslBwrapSandboxBackend",
    "HardenedDockerSandboxBackend",
    "resolve_backend",
    "detect_available_backends",
    "run_sandbox_self_test",
]
