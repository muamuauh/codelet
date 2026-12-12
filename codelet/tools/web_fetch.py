"""WebFetch tool -- fetch a URL and return readable text.

Async-native (overrides aexecute, no execute), so it doesn't waste a worker
thread waiting on httpx. Strips scripts/styles, collapses whitespace, and
truncates to MAX_OUTPUT_CHARS.
"""
from __future__ import annotations

import ipaddress
import re
import socket
import urllib.request
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from .base import Tool, ToolResult

MAX_OUTPUT_CHARS = 30_000
DEFAULT_TIMEOUT_SECONDS = 20.0
USER_AGENT = "codelet/0.1 (+https://github.com/gjq00/my-codelet)"

_BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "metadata.google.internal", "metadata",
})
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".home", ".arpa")
# RFC 2544 benchmark range widely used by Clash / Mihomo / Surge / Sing-box TUN fake-ip DNS.
_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_public_fqdn(host: str) -> bool:
    """True if `host` looks like an external domain name (not an IP literal,
    not a single-label LAN hostname, and not a blocked/internal suffix)."""
    if not host or "." not in host:
        return False
    if host in _BLOCKED_HOSTNAMES or any(host.endswith(s) for s in _INTERNAL_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _has_http_proxy_for(scheme: str, host: str) -> bool:
    """True when httpx (trust_env=True) will hand `host` to an upstream HTTP/SOCKS
    proxy rather than resolving DNS locally."""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return False
    if not proxies:
        return False
    if not (proxies.get(scheme) or proxies.get("all")):
        return False
    try:
        if urllib.request.proxy_bypass(host):
            return False
    except Exception:
        pass
    return True


def check_ssrf_url(url: str) -> str | None:
    """Return a denial reason if `url` targets loopback, private, link-local, or
    cloud metadata hosts (SSRF guard); otherwise None.

    Allows external FQDN hostnames that resolve into 198.18.0.0/15 (Clash/Mihomo
    TUN fake-ip pool) or route through a configured upstream HTTP proxy, while
    still strictly blocking raw IP literals and all real private/loopback/metadata
    ranges (RFC 1918, 127/8, 169.254/16, ::1, fc00::/7, fe80::/10).
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return "invalid URL"
    if parsed.scheme not in ("http", "https"):
        return "url must start with http:// or https://"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "url must include a hostname"
    if host in _BLOCKED_HOSTNAMES or any(host.endswith(s) for s in _INTERNAL_SUFFIXES):
        return f"blocked local/internal host '{host}' (SSRF protection)"

    def _check_ip(ip_str: str, *, allow_tun_fake_ip: bool = False) -> str | None:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return None
        if allow_tun_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _TUN_FAKE_IP_NET:
            return None
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return f"blocked non-public IP '{ip}' for host '{host}' (SSRF protection)"
        return None

    # Direct IP literal check first (works offline and always blocks 198.18.x.x literals too)
    direct = _check_ip(host, allow_tun_fake_ip=False)
    if direct is not None:
        return direct

    is_fqdn = _is_public_fqdn(host)
    # When an upstream HTTP proxy handles this external hostname, local DNS may return
    # fake/polluted IPs or fail entirely; the upstream proxy resolves the domain itself.
    if is_fqdn and _has_http_proxy_for(parsed.scheme, host):
        return None

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        # Let httpx surface DNS failure naturally rather than mislabeling it as SSRF.
        return None
    for info in infos:
        addr = info[4][0]
        denial = _check_ip(addr, allow_tun_fake_ip=is_fqdn)
        if denial is not None:
            return denial
    return None


class _TextExtractor(HTMLParser):
    """Pulls visible text out of HTML, dropping script/style/noscript."""

    SKIP_TAGS = {"script", "style", "noscript", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._buf: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag.lower() in self.SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._buf.append(data)

    def text(self) -> str:
        joined = "".join(self._buf)
        # Collapse whitespace runs (newlines preserved as single newlines).
        joined = re.sub(r"[ \t\r\f\v]+", " ", joined)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return joined.strip()


class WebFetchTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "web_fetch"

    @property
    def description(self) -> str:
        return (
            "Fetch a URL and return the page text (HTML stripped to readable "
            "content; JSON / plain text returned as-is). Use for reading docs, "
            "API reference pages, or any web resource. Output capped at "
            f"~{MAX_OUTPUT_CHARS} characters."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute URL (http/https)."},
                "timeout_seconds": {
                    "type": "number",
                    "description": f"Request timeout. Default {DEFAULT_TIMEOUT_SECONDS}s.",
                },
            },
            "required": ["url"],
        }

    def check_permissions(self, params: dict[str, Any]) -> str | None:
        url = (params.get("url") or "").strip()
        if not url:
            return "url is required"
        return check_ssrf_url(url)

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        url = params["url"].strip()
        denial = check_ssrf_url(url)
        if denial is not None:
            return ToolResult(output=f"Permission denied: {denial}", is_error=True)
        timeout = float(params.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)

        async def _guard_redirect(request: httpx.Request) -> None:
            err = check_ssrf_url(str(request.url))
            if err is not None:
                raise httpx.RequestError(f"Blocked redirect target: {err}", request=request)

        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
                event_hooks={"request": [_guard_redirect]},
            ) as client:
                response = await client.get(url)
        except httpx.TimeoutException:
            return ToolResult(output=f"Error: timeout after {timeout}s fetching {url}", is_error=True)
        except httpx.HTTPError as exc:
            return ToolResult(output=f"Error: {type(exc).__name__}: {exc}", is_error=True)

        ct = response.headers.get("content-type", "").lower()
        body = response.text

        if "html" in ct:
            extractor = _TextExtractor()
            try:
                extractor.feed(body)
            except Exception:
                pass
            body = extractor.text() or body

        if len(body) > MAX_OUTPUT_CHARS:
            body = body[:MAX_OUTPUT_CHARS] + f"\n... (truncated; full size {len(body)} chars)"

        header = f"[{response.status_code}] {url}\nContent-Type: {ct or '?'}\n\n"
        is_error = response.status_code >= 400
        return ToolResult(output=header + body, is_error=is_error)
