"""Lightweight local HTTP/HTTPS CONNECT filtering proxy for sandboxed commands.

Inspired by Anthropic's `sandbox-runtime` (srt): binds purely to `127.0.0.1:0`
with zero third-party dependencies, enforces domain allowlists (or full offline
mode), blocks SSRF to loopback/private/link-local IPs, and records every blocked
host so the UI can offer a one-click allowlist/retry escalation.
"""
from __future__ import annotations

import fnmatch
import http.server
import ipaddress
import select
import socket
import socketserver
import threading
from typing import Iterable
from urllib.parse import urlparse


def _is_non_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def domain_matches(host: str, patterns: Iterable[str]) -> bool:
    """True if `host` matches any entry in `patterns` (exact or `*.example.com`)."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    for raw in patterns:
        pat = str(raw or "").strip().lower().rstrip(".")
        if not pat:
            continue
        if pat == "*":
            return True
        if pat.startswith("*."):
            suffix = pat[2:]
            if h == suffix or h.endswith("." + suffix):
                return True
        elif "*" in pat or "?" in pat:
            if fnmatch.fnmatch(h, pat):
                return True
        elif h == pat:
            return True
    return False


def _resolve_public_target(host: str, port: int) -> tuple[str | None, str | None]:
    """Resolve `host:port` and verify it does not point at a private/loopback IP."""
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in ("localhost", "localhost.localdomain", "metadata", "metadata.google.internal"):
        return None, f"blocked local host '{h}'"
    if h.endswith(".local") or h.endswith(".internal"):
        return None, f"blocked internal host '{h}'"
    # Check raw IP literal directly
    try:
        ipaddress.ip_address(h)
        if _is_non_public_ip(h):
            return None, f"blocked non-public IP '{h}'"
        return h, None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return None, f"DNS resolution failed for '{h}': {exc}"
    if not infos:
        return None, f"no DNS records for '{h}'"
    for info in infos:
        addr = info[4][0]
        if _is_non_public_ip(addr):
            return None, f"blocked non-public IP '{addr}' for '{h}'"
    return infos[0][4][0], None


class _ThreadingProxyServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, *, network_mode: str, allowed_domains: list[str]) -> None:
        self.network_mode = network_mode
        self.allowed_domains = list(allowed_domains)
        self._lock = threading.Lock()
        self._blocked_hosts: list[str] = []
        super().__init__(server_address, handler_cls)

    def record_blocked(self, host: str) -> None:
        h = (host or "").strip().lower()
        if not h:
            return
        with self._lock:
            if h not in self._blocked_hosts:
                self._blocked_hosts.append(h)

    def snapshot_blocked(self) -> list[str]:
        with self._lock:
            return list(self._blocked_hosts)


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return  # silent

    def _check_policy(self, host: str, port: int) -> tuple[str | None, str | None]:
        srv: _ThreadingProxyServer = self.server  # type: ignore[assignment]
        mode = srv.network_mode
        if mode == "off":
            srv.record_blocked(host)
            return None, f"Sandbox blocked outbound network (offline mode): {host}"
        if mode == "allowlist" and not domain_matches(host, srv.allowed_domains):
            srv.record_blocked(host)
            return None, f"Sandbox blocked outbound network to '{host}' (not in allowed_domains)"
        ip, err = _resolve_public_target(host, port)
        if err is not None:
            srv.record_blocked(host)
            return None, f"Sandbox blocked outbound network: {err}"
        return ip, None

    def _send_blocked(self, host: str, reason: str) -> None:
        body = (reason + "\n").encode("utf-8", errors="replace")
        self.send_response(403, "Forbidden (Codelet Sandbox)")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Codelet-Sandbox-Blocked", host)
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_CONNECT(self) -> None:  # noqa: N802
        raw = self.path or ""
        if ":" in raw:
            host, port_s = raw.rsplit(":", 1)
            host = host.strip("[]")
            try:
                port = int(port_s)
            except ValueError:
                port = 443
        else:
            host, port = raw.strip("[]"), 443

        ip, err = self._check_policy(host, port)
        if err is not None or ip is None:
            self._send_blocked(host, err or "blocked")
            return

        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((ip, port), timeout=15)
            self.send_response(200, "Connection Established")
            self.send_header("Proxy-Agent", "codelet-sandbox-proxy")
            self.end_headers()
            self._tunnel(self.connection, upstream)
        except OSError as exc:
            try:
                self.send_error(502, f"Bad Gateway: {exc}")
            except OSError:
                pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    @staticmethod
    def _tunnel(client_sock: socket.socket, upstream_sock: socket.socket) -> None:
        sockets = [client_sock, upstream_sock]
        client_sock.setblocking(False)
        upstream_sock.setblocking(False)
        while True:
            try:
                rlist, _, elist = select.select(sockets, [], sockets, 30.0)
            except (OSError, ValueError):
                break
            if elist or not rlist:
                break
            for s in rlist:
                other = upstream_sock if s is client_sock else client_sock
                try:
                    data = s.recv(65536)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                try:
                    other.setblocking(True)
                    other.sendall(data)
                    other.setblocking(False)
                except OSError:
                    return

    def _handle_http_forward(self) -> None:
        parsed = urlparse(self.path or "")
        host = parsed.hostname or ""
        if not host:
            host_hdr = self.headers.get("Host", "")
            host = host_hdr.split(":")[0].strip("[]")
        port = parsed.port or 80

        ip, err = self._check_policy(host, port)
        if err is not None or ip is None:
            self._send_blocked(host, err or "blocked")
            return

        req_path = parsed.path or "/"
        if parsed.query:
            req_path += "?" + parsed.query
        clen = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(clen) if clen > 0 else b""

        lines = [f"{self.command} {req_path} HTTP/1.1"]
        has_host = False
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("proxy-connection", "proxy-authorization", "connection"):
                continue
            if kl == "host":
                has_host = True
            lines.append(f"{k}: {v}")
        if not has_host:
            lines.append(f"Host: {host}" if port == 80 else f"Host: {host}:{port}")
        lines.append("Connection: close")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", errors="replace") + body

        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((ip, port), timeout=15)
            upstream.sendall(raw_req)
            while True:
                chunk = upstream.recv(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except OSError as exc:
            try:
                self.send_error(502, f"Bad Gateway: {exc}")
            except OSError:
                pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    do_GET = _handle_http_forward
    do_POST = _handle_http_forward
    do_PUT = _handle_http_forward
    do_DELETE = _handle_http_forward
    do_PATCH = _handle_http_forward
    do_HEAD = _handle_http_forward
    do_OPTIONS = _handle_http_forward


class SandboxProxy:
    """Context manager running an ephemeral local filtering proxy on `127.0.0.1:0`."""

    def __init__(
        self,
        *,
        network_mode: str = "allowlist",
        allowed_domains: list[str] | None = None,
        bind_host: str = "127.0.0.1",
    ) -> None:
        self.network_mode = network_mode
        self.allowed_domains = list(allowed_domains or [])
        self.bind_host = bind_host
        self._server: _ThreadingProxyServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1]) if self._server is not None else 0

    @property
    def url(self) -> str:
        return f"http://{self.bind_host}:{self.port}"

    def start(self) -> "SandboxProxy":
        if self._server is not None:
            return self
        self._server = _ThreadingProxyServer(
            (self.bind_host, 0),
            _ProxyHandler,
            network_mode=self.network_mode,
            allowed_domains=self.allowed_domains,
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
            name="codelet-sandbox-proxy",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=1.5)

    def blocked_hosts(self) -> list[str]:
        return self._server.snapshot_blocked() if self._server is not None else []

    def env_vars(self, *, host_override: str | None = None) -> dict[str, str]:
        u = f"http://{host_override or self.bind_host}:{self.port}"
        return {
            "HTTP_PROXY": u,
            "HTTPS_PROXY": u,
            "ALL_PROXY": u,
            "http_proxy": u,
            "https_proxy": u,
            "all_proxy": u,
            "NO_PROXY": "localhost,127.0.0.1,::1",
            "no_proxy": "localhost,127.0.0.1,::1",
        }

    def __enter__(self) -> "SandboxProxy":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
