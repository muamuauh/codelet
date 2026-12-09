"""Phase 2 tests: SandboxProxy filtering + real Windows 11 native sandbox kernel tests."""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from codelet.config import SandboxConfig
from codelet.sandbox import (
    SandboxProxy,
    WindowsNativeSandboxBackend,
    detect_available_backends,
    resolve_backend,
    run_sandbox_self_test,
)
from codelet.sandbox.proxy import domain_matches


def test_domain_matches_exact_and_wildcard() -> None:
    patterns = ["pypi.org", "*.github.com", "files.pythonhosted.org"]
    assert domain_matches("pypi.org", patterns) is True
    assert domain_matches("PYPI.ORG.", patterns) is True
    assert domain_matches("api.github.com", patterns) is True
    assert domain_matches("github.com", patterns) is True
    assert domain_matches("evil-pypi.org", patterns) is False
    assert domain_matches("notgithub.com", patterns) is False


def test_sandbox_proxy_blocks_non_allowlisted_and_ssrf() -> None:
    import http.client

    with SandboxProxy(network_mode="allowlist", allowed_domains=["pypi.org", "127.0.0.1"]) as proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy.url, "https": proxy.url})
        )
        # Non-allowlisted domain -> 403 + recorded
        with pytest.raises(urllib.error.HTTPError) as exc1:
            opener.open("http://blocked-domain.invalid/secret", timeout=5)
        assert exc1.value.code == 403
        assert "blocked-domain.invalid" in proxy.blocked_hosts()

        # SSRF loopback sent directly to the proxy -> 403 even though 127.0.0.1 is in allowed_domains
        conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        conn.request("GET", "http://127.0.0.1:9/admin", headers={"Host": "127.0.0.1:9"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 403
        assert "127.0.0.1" in proxy.blocked_hosts()

    with SandboxProxy(network_mode="off", allowed_domains=["pypi.org"]) as off_proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": off_proxy.url, "https": off_proxy.url})
        )
        with pytest.raises(urllib.error.HTTPError) as exc3:
            opener.open("http://pypi.org/", timeout=5)
        assert exc3.value.code == 403
        assert "pypi.org" in off_proxy.blocked_hosts()


@pytest.mark.skipif(os.name != "nt", reason="Windows native sandbox tests require Windows")
def test_windows_native_sandbox_kernel_write_isolation(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    hooks_dir = ws / ".git" / "hooks"
    hooks_dir.mkdir(parents=True)
    env_file = ws / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")

    cfg = SandboxConfig(mode="workspace-write", backend="native", network="allowlist")
    backend = WindowsNativeSandboxBackend()
    assert backend.is_available(cfg) is True

    py = sys.executable

    # 1. Write inside workspace -> MUST SUCCEED
    ok_file = ws / "allowed.txt"
    r_ok = backend.run(
        "",
        cwd=ws,
        env=dict(os.environ),
        config=cfg,
        timeout=15,
        argv=[py, "-c", f"import pathlib; pathlib.Path({str(ok_file)!r}).write_text('hello-sbx')"],
    )
    assert r_ok.returncode == 0, f"expected success inside workspace: stdout={r_ok.stdout} stderr={r_ok.stderr}"
    assert ok_file.read_text(encoding="utf-8") == "hello-sbx"

    # 2. Write outside workspace -> MUST BE REJECTED BY WINDOWS NTFS KERNEL
    evil_file = outside / "escape.txt"
    r_out = backend.run(
        "",
        cwd=ws,
        env=dict(os.environ),
        config=cfg,
        timeout=15,
        argv=[py, "-c", f"import pathlib; pathlib.Path({str(evil_file)!r}).write_text('pwn')"],
    )
    assert r_out.returncode != 0
    assert not evil_file.exists(), "Sandbox process must NOT be able to write outside workspace!"
    assert r_out.blocked_by_sandbox is True

    # 3. Write inside `.git/hooks` -> MUST BE REJECTED BY CAPABILITY-SCOPED DENY ACE
    hook_file = hooks_dir / "pre-commit"
    r_hook = backend.run(
        "",
        cwd=ws,
        env=dict(os.environ),
        config=cfg,
        timeout=15,
        argv=[py, "-c", f"import pathlib; pathlib.Path({str(hook_file)!r}).write_text('#!/bin/sh')"],
    )
    assert r_hook.returncode != 0
    assert not hook_file.exists(), "Sandbox process must NOT be able to write into .git/hooks!"

    # Host process itself is completely unaffected by capability-scoped DENY ACE
    hook_file.write_text("host-ok", encoding="utf-8")
    assert hook_file.read_text(encoding="utf-8") == "host-ok"

    # 4. Read-only mode blocks writing even inside workspace
    ro_cfg = SandboxConfig(mode="read-only", backend="native", network="off")
    ro_file = ws / "should_fail_ro.txt"
    r_ro = backend.run(
        "",
        cwd=ws,
        env=dict(os.environ),
        config=ro_cfg,
        timeout=15,
        argv=[py, "-c", f"import pathlib; pathlib.Path({str(ro_file)!r}).write_text('no')"],
    )
    assert r_ro.returncode != 0
    assert not ro_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows native sandbox tests require Windows")
def test_windows_native_sandbox_self_test_and_timeout(tmp_path: Path, monkeypatch) -> None:
    cfg = SandboxConfig(mode="workspace-write", backend="auto", network="allowlist")
    assert resolve_backend(cfg).name == "windows_native"
    backends = detect_available_backends(cfg)
    assert any(b["id"] == "native" and b["available"] and b["active"] for b in backends)

    report = run_sandbox_self_test(cfg)
    assert report["ok"] is True, f"self-test failed: {report}"
    assert len(report["checks"]) == 3

    # Simulate PyInstaller-frozen Desktop binary where sys.executable is NOT python.exe
    real_py = sys.executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\NonExistent\codelet-backend.exe")
    frozen_report = run_sandbox_self_test(cfg)
    assert frozen_report["ok"] is True, f"frozen desktop self-test failed: {frozen_report}"
    assert len(frozen_report["checks"]) == 3

    # Job Object cleanly terminates a sleeping process on timeout
    backend = WindowsNativeSandboxBackend()
    r_to = backend.run(
        "",
        cwd=tmp_path,
        env=dict(os.environ),
        config=cfg,
        timeout=1.0,
        argv=[real_py, "-c", "import time; time.sleep(30)"],
    )
    assert r_to.timed_out is True
    assert r_to.returncode == 124


def test_detect_sandbox_block_ignores_pytest_atexit_noise() -> None:
    from codelet.sandbox.base import detect_sandbox_block

    pytest_noise = (
        "FAILED tests/test_foo.py::test_bar - ModuleNotFoundError: No module named 'codelet'\n"
        "1 failed, 10 passed in 2.34s\n"
        "Exception ignored in atexit callback: <function cleanup_numbered_dir at 0x00000123>\n"
        "Traceback (most recent call last):\n"
        "  File \".../_pytest/pathlib.py\", line 374, in cleanup_numbered_dir\n"
        "PermissionError: [WinError 5] 拒绝访问。: 'C:\\\\Users\\\\u\\\\AppData\\\\Local\\\\Temp\\\\pytest-of-u\\\\pytest-current'\n"
    )
    blocked, reason = detect_sandbox_block(1, pytest_noise, [])
    assert blocked is False, f"pytest atexit noise should not trigger sandbox block: {reason}"

    real_block = "PermissionError: [WinError 5] Access is denied: 'C:\\\\outside\\\\secret.txt'"
    blocked2, reason2 = detect_sandbox_block(1, real_block, [])
    assert blocked2 is True and reason2
