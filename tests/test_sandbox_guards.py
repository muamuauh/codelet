"""Phase 1 tests: app-layer path boundaries, sensitive-file blocklist,
PermissionGate bypass hardening, env scrubbing, and web_fetch SSRF guard."""
from __future__ import annotations

from pathlib import Path

from codelet import workspace as _ws
from codelet.config import Config, PermissionMode, SandboxConfig
from codelet.permissions import PermissionGate
from codelet.tools.bash_tool import BashTool, scrub_env
from codelet.tools.file_edit import FileEditTool
from codelet.tools.file_read import FileReadTool
from codelet.tools.file_write import FileWriteTool
from codelet.tools.web_fetch import WebFetchTool, check_ssrf_url


def test_workspace_blocks_outside_writes_and_reads(tmp_path: Path) -> None:
    ws = tmp_path / "proj_a"
    other = tmp_path / "proj_b"
    ws.mkdir()
    other.mkdir()
    (ws / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (other / "secret.py").write_text("y = 2\n", encoding="utf-8")

    cfg = Config(permission_mode=PermissionMode.AUTO, sandbox=SandboxConfig(mode="workspace-write"))
    gate = PermissionGate(cfg)

    with _ws.use(ws):
        # Inside workspace: allowed
        assert gate.check(FileReadTool(), {"path": "ok.py"}) is None
        assert gate.check(FileWriteTool(), {"path": "new.py", "content": "1"}) is None
        assert gate.check(FileEditTool(), {"path": "ok.py", "old_string": "1", "new_string": "2"}) is None

        # Outside workspace via absolute path or `../` traversal: blocked
        for target in (str(other / "secret.py"), "../proj_b/secret.py"):
            r_read = gate.check(FileReadTool(), {"path": target})
            assert r_read is not None and r_read.is_error and "outside workspace" in r_read.output
            r_write = gate.check(FileWriteTool(), {"path": target, "content": "pwn"})
            assert r_write is not None and r_write.is_error and "outside workspace" in r_write.output

        # Explicit extra_writable_dirs / extra_readable_dirs unblocks target
        cfg2 = Config(
            permission_mode=PermissionMode.AUTO,
            sandbox=SandboxConfig(mode="workspace-write", extra_readable_dirs=[str(other)]),
        )
        gate2 = PermissionGate(cfg2)
        assert gate2.check(FileReadTool(), {"path": str(other / "secret.py")}) is None
        assert gate2.check(FileWriteTool(), {"path": str(other / "secret.py"), "content": "x"}) is not None


def test_sensitive_paths_blocked_even_in_workspace_and_auto_mode(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (ws / ".env.example").write_text("API_KEY=changeme\n", encoding="utf-8")
    (ws / "secrets.dpapi.json").write_text("{}", encoding="utf-8")

    # Even with sandbox.mode == "off" and AUTO mode, sensitive credentials stay blocked
    cfg = Config(permission_mode=PermissionMode.AUTO, sandbox=SandboxConfig(mode="off"))
    gate = PermissionGate(cfg)

    with _ws.use(ws):
        assert gate.check(FileReadTool(), {"path": ".env"}) is not None
        assert gate.check(FileWriteTool(), {"path": ".env", "content": "x"}) is not None
        assert gate.check(FileReadTool(), {"path": ".env.example"}) is None  # template allowed
        assert gate.check(FileReadTool(), {"path": "secrets.dpapi.json"}) is not None
        assert gate.check(FileWriteTool(), {"path": ".git/hooks/pre-commit", "content": "evil"}) is not None
        assert gate.check(FileWriteTool(), {"path": ".git/config", "content": "evil"}) is not None


def test_read_only_sandbox_blocks_all_file_writes(tmp_path: Path) -> None:
    ws = tmp_path / "ro"
    ws.mkdir()
    cfg = Config(permission_mode=PermissionMode.AUTO, sandbox=SandboxConfig(mode="read-only"))
    gate = PermissionGate(cfg)
    with _ws.use(ws):
        r = gate.check(FileWriteTool(), {"path": "a.txt", "content": "hi"})
        assert r is not None and r.is_error and "read-only" in r.output


def test_permission_gate_compound_command_and_custom_denied_patterns() -> None:
    cfg = Config(
        permission_mode=PermissionMode.NORMAL,
        denied_patterns=["rm -rf /", "unlock_trade"],
    )
    gate = PermissionGate(cfg)
    bash = BashTool()

    # Compound shell operators must NEVER bypass NORMAL confirmation via prefix match
    assert gate.needs_bash_confirmation(bash, {"command": "ls"}) is False
    assert gate.needs_bash_confirmation(bash, {"command": "ls -la"}) is False
    assert gate.needs_bash_confirmation(bash, {"command": "ls && rm -rf build"}) is True
    assert gate.needs_bash_confirmation(bash, {"command": "echo hi > evil.txt"}) is True
    assert gate.needs_bash_confirmation(bash, {"command": "ls; whoami"}) is True
    # Arbitrary interpreters are no longer unconditionally auto-approved
    assert gate.needs_bash_confirmation(bash, {"command": "python -c 'import os'"}) is True

    # Custom config.denied_patterns enforced even in AUTO mode
    gate_auto = PermissionGate(Config(permission_mode=PermissionMode.AUTO, denied_patterns=["unlock_trade"]))
    blocked = gate_auto.check(bash, {"command": "python -c 'ctx.unlock_trade()'"})
    assert blocked is not None and blocked.is_error and "unlock_trade" in blocked.output


def test_scrub_env_strips_secrets_keeps_runtime_vars() -> None:
    raw = {
        "PATH": "C:\\Windows\\System32",
        "CONDA_DEFAULT_ENV": "codelet",
        "PYTHONUTF8": "1",
        "OPENAI_API_KEY": "sk-123",
        "ANTHROPIC_API_KEY": "sk-ant-123",
        "MY_CUSTOM_TOKEN": "tok",
        "DB_PASSWORD": "pw",
        "FUTU_TRADE_PWD": "123456",
        "KEEP_ME_TOKEN": "explicitly-allowed",
    }
    cleaned = scrub_env(raw, passthrough=["KEEP_ME_TOKEN"])
    assert cleaned["PATH"] == "C:\\Windows\\System32"
    assert cleaned["CONDA_DEFAULT_ENV"] == "codelet"
    assert cleaned["PYTHONUTF8"] == "1"
    assert cleaned["KEEP_ME_TOKEN"] == "explicitly-allowed"
    for leaked in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "MY_CUSTOM_TOKEN", "DB_PASSWORD", "FUTU_TRADE_PWD"):
        assert leaked not in cleaned


def test_web_fetch_ssrf_blocks_loopback_private_and_metadata() -> None:
    tool = WebFetchTool()
    for bad in (
        "http://127.0.0.1:8080/admin",
        "http://localhost:3000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.1/",
        "http://198.18.0.98/",
        "http://[::1]/",
        "http://service.internal/api",
        "http://printer.lan/",
        "file:///etc/passwd",
    ):
        denial = tool.check_permissions({"url": bad})
        assert denial is not None, f"expected SSRF block for {bad}"

    assert check_ssrf_url("https://93.184.216.34/docs") is None


def test_ssrf_allows_tun_fake_ip_and_upstream_proxy_for_public_fqdn(monkeypatch) -> None:
    import socket
    from codelet.tools import web_fetch as wf
    from codelet.sandbox import proxy as sproxy

    # Simulate direct TUN mode (no HTTP_PROXY, local DNS returns Clash fake-ip 198.18.0.x)
    monkeypatch.setattr(wf, "_has_http_proxy_for", lambda scheme, host: False)

    def _fake_getaddrinfo(host, port, type=0):
        mapping = {
            "docs.moomoo.com": "198.18.0.101",
            "intranet": "198.18.0.50",
            "evil.example.com": "127.0.0.1",
            "lan.example.com": "192.168.1.20",
            "meta.example.com": "169.254.169.254",
        }
        ip = mapping.get(host, "93.184.216.34")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 443)))]

    monkeypatch.setattr(wf.socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(sproxy.socket, "getaddrinfo", _fake_getaddrinfo)

    # Public FQDN resolving to Clash TUN fake-ip (198.18.0.0/15) is allowed
    assert wf.check_ssrf_url("https://docs.moomoo.com/en") is None
    ip, err = sproxy._resolve_public_target("docs.moomoo.com", 443)
    assert err is None and ip == "198.18.0.101"

    # Single-label host or raw 198.18.x.x literal or real private/loopback/metadata stay blocked
    assert wf.check_ssrf_url("http://198.18.0.101/") is not None
    assert wf.check_ssrf_url("http://intranet/") is not None
    assert wf.check_ssrf_url("https://evil.example.com/") is not None
    assert wf.check_ssrf_url("https://lan.example.com/") is not None
    assert wf.check_ssrf_url("https://meta.example.com/") is not None

    assert sproxy._resolve_public_target("198.18.0.101", 443)[1] is not None
    assert sproxy._resolve_public_target("intranet", 80)[1] is not None
    assert sproxy._resolve_public_target("evil.example.com", 443)[1] is not None

    # When an upstream HTTP proxy is configured, public FQDNs skip local DNS check,
    # while explicit private IP literals and local/internal hosts remain blocked.
    monkeypatch.setattr(wf, "_has_http_proxy_for", lambda scheme, host: True)
    assert wf.check_ssrf_url("https://evil.example.com/") is None
    assert wf.check_ssrf_url("http://127.0.0.1/") is not None
    assert wf.check_ssrf_url("http://198.18.0.98/") is not None
    assert wf.check_ssrf_url("http://localhost:8080/") is not None
    assert wf.check_ssrf_url("http://service.internal/") is not None
