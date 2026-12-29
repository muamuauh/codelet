"""Smoke-test the PyInstaller-packaged `codelet-backend` executable.

Verifies that the frozen sidecar boots cleanly without missing hidden imports,
serves `/api/health`, serves bundled static assets at `/`, and accepts
authenticated desktop API requests before shutting down cleanly.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EXE = ROOT / "desktop" / "backend-dist" / "codelet-backend" / (
    "codelet-backend.exe" if sys.platform == "win32" else "codelet-backend"
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_opener() -> urllib.request.OpenerDirector:
    # Never route localhost probes through a corporate/local HTTP proxy, and keep
    # cookies across the `/?desktop_token=...` -> `/` redirect just like Electron.
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(jar),
    )


def _http_get(
    opener: urllib.request.OpenerDirector,
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 2.0,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        return int(resp.status), resp.read()


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def smoke_test(exe: Path, timeout_s: float = 30.0) -> None:
    if not exe.is_file():
        raise FileNotFoundError(f"Packaged backend executable not found: {exe}")

    port = _find_free_port()
    token = secrets.token_hex(16)
    base_url = f"http://127.0.0.1:{port}"
    opener = _make_opener()

    with tempfile.TemporaryDirectory(prefix="codelet-smoke-") as tmp_dir:
        log_path = Path(tmp_dir) / "backend.log"
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["CODELET_DESKTOP_TOKEN"] = token

        cmd = [
            str(exe),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-open",
            "--workspace",
            tmp_dir,
        ]
        t0 = time.monotonic()
        with log_path.open("wb") as log_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=tmp_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = t0 + timeout_s
                health_data: dict | None = None
                while time.monotonic() < deadline:
                    rc = proc.poll()
                    if rc is not None:
                        log_fp.flush()
                        logs = log_path.read_text(encoding="utf-8", errors="replace")
                        raise RuntimeError(
                            f"Backend exited prematurely with code {rc}.\n--- output ---\n{logs}"
                        )
                    try:
                        status, body = _http_get(opener, f"{base_url}/api/health", timeout=1.5)
                        if status == 200:
                            health_data = json.loads(body.decode("utf-8"))
                            if health_data.get("ok") is True:
                                break
                    except (urllib.error.URLError, OSError, ValueError):
                        pass
                    time.sleep(0.15)
                else:
                    log_fp.flush()
                    logs = log_path.read_text(encoding="utf-8", errors="replace")
                    raise TimeoutError(
                        f"Timed out after {timeout_s:.1f}s waiting for {base_url}/api/health.\n"
                        f"--- output ---\n{logs}"
                    )

                boot_ms = (time.monotonic() - t0) * 1000.0

                # Verify desktop token cookie exchange + bundled static HTML serving.
                status, html = _http_get(opener, f"{base_url}/?desktop_token={token}", timeout=3.0)
                if status != 200 or b"<html" not in html.lower():
                    raise RuntimeError(f"Unexpected response from GET /?desktop_token=...: status={status}, len={len(html)}")

                # Verify authenticated API route works end-to-end (allow extra time for cold sandbox backend probes).
                status, settings_raw = _http_get(
                    opener,
                    f"{base_url}/api/settings",
                    headers={"X-Codelet-Token": token},
                    timeout=15.0,
                )
                if status != 200:
                    raise RuntimeError(f"Unexpected response from GET /api/settings: status={status}")
                json.loads(settings_raw.decode("utf-8"))

                print(
                    f"smoke-backend OK: {exe.name} booted in {boot_ms:.0f}ms "
                    f"(version={health_data.get('version')}, /api/health + / + /api/settings verified)"
                )
            finally:
                _terminate_tree(proc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test the PyInstaller codelet-backend binary.")
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE, help="Path to codelet-backend executable")
    parser.add_argument("--timeout", type=float, default=30.0, help="Startup timeout in seconds")
    args = parser.parse_args()
    smoke_test(args.exe, timeout_s=args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
