"""WebFetch tool -- fetch a URL and return readable Markdown or text.

Async-native (overrides aexecute, no execute), so it doesn't waste a worker
thread waiting on httpx. Streams responses with a hard byte ceiling (preventing
decompression bombs / multi-GB responses), preserves clickable absolute links in
Markdown mode, detects bot/CAPTCHA challenge pages instead of dumping obfuscated
JS into context, and retries transient transport failures once.
"""
from __future__ import annotations

import asyncio
import inspect
import ipaddress
import re
import socket
import urllib.request
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx

from .base import Tool, ToolResult

MAX_OUTPUT_CHARS = 30_000
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024  # 5 MB hard stream ceiling
DEFAULT_TIMEOUT_SECONDS = 20.0
SUMMARIZE_MIN_CHARS = 1_200
SUMMARIZE_INPUT_CAP = 60_000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_BLOCKED_HOSTNAMES = frozenset({
    "localhost", "localhost.localdomain", "metadata.google.internal", "metadata",
})
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".home", ".arpa")
# RFC 2544 benchmark range widely used by Clash / Mihomo / Surge / Sing-box TUN fake-ip DNS.
_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

# Common anti-bot / CAPTCHA / interstitial signatures that waste context when returned raw.
_BOT_CHALLENGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CAPTCHA challenge", re.compile(r"安全验证码|独立验证|人机验证|行为验证|请完成验证|滑动拼图", re.I)),
    ("anti-bot verification", re.compile(r"confirm you['’]?re not a robot|unusual traffic from your|are you a human|verify you are human|select all squares containing", re.I)),
    ("Cloudflare/WAF challenge", re.compile(r"just a moment\.\.\.|checking your browser before accessing|cf-browser-verification|attention required! \| cloudflare", re.I)),
    ("automated query block", re.compile(r"appears to be sending automated queries|bots use duckduckgo too|rate limit exceeded", re.I)),
)


def detect_bot_challenge(status_code: int, text: str, raw_html: str = "") -> str | None:
    """Return a concise reason if the response looks like an anti-bot / CAPTCHA gate."""
    sample = f"{text[:3000]}\n{raw_html[:3000]}"
    if status_code in (403, 429, 503):
        for label, rx in _BOT_CHALLENGE_PATTERNS:
            if rx.search(sample):
                return f"blocked by {label} (HTTP {status_code})"
        if status_code == 429:
            return "rate limited (HTTP 429)"
    # Some engines (Baidu, DuckDuckGo) return HTTP 200/202 for CAPTCHA gates.
    # Require short visible text so normal articles mentioning "CAPTCHA" aren't flagged.
    if len(text.strip()) < 2200:
        for label, rx in _BOT_CHALLENGE_PATTERNS:
            if rx.search(sample):
                return f"gated by {label} (HTTP {status_code})"
    return None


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
    """Pulls readable text (and optionally Markdown links/headings) out of HTML."""

    SKIP_TAGS = {"script", "style", "noscript", "head", "svg", "iframe"}
    BLOCK_TAGS = {"p", "div", "section", "article", "tr", "blockquote", "pre", "hr", "br"}
    HEADING_LEVELS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####"}

    def __init__(self, *, base_url: str = "", keep_links: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._keep_links = keep_links
        self._buf: list[str] = []
        self._skip_depth = 0
        self._link_href: str | None = None
        self._link_text: list[str] = []

    def _emit(self, text: str) -> None:
        if self._link_href is not None:
            self._link_text.append(text)
        else:
            self._buf.append(text)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "a" and self._keep_links and self._link_href is None:
            attr_map = dict(attrs or ())
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                resolved = urljoin(self._base_url, href) if self._base_url else href
                if resolved.startswith(("http://", "https://")):
                    self._link_href = resolved
                    self._link_text = []
                    return
        if t in self.HEADING_LEVELS:
            self._emit(f"\n\n{self.HEADING_LEVELS[t]} ")
        elif t == "li":
            self._emit("\n- ")
        elif t in ("td", "th"):
            self._emit(" | ")
        elif t in self.BLOCK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "a" and self._link_href is not None:
            label = " ".join("".join(self._link_text).split()).strip()
            href = self._link_href
            self._link_href = None
            self._link_text = []
            if label and label != href:
                self._buf.append(f"[{label}]({href})")
            elif label:
                self._buf.append(href)
            return
        if t in self.HEADING_LEVELS or t in self.BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._emit(data)

    def text(self) -> str:
        if self._link_href is not None:
            label = " ".join("".join(self._link_text).split()).strip()
            if label:
                self._buf.append(f"[{label}]({self._link_href})")
            self._link_href = None
            self._link_text = []
        joined = "".join(self._buf)
        # Collapse horizontal whitespace while preserving line structure.
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in joined.splitlines()]
        joined = "\n".join(lines)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return joined.strip()


def _decode_response_bytes(raw: bytes, content_type: str, fallback_encoding: str | None) -> str:
    m = re.search(r"charset=([A-Za-z0-9._-]+)", content_type or "", re.I)
    encodings: list[str] = []
    if m:
        encodings.append(m.group(1).strip())
    if fallback_encoding:
        encodings.append(fallback_encoding)
    encodings.extend(["utf-8", "gb18030", "latin-1"])
    seen: set[str] = set()
    for enc in encodings:
        low = enc.lower()
        if low in seen:
            continue
        seen.add(low)
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


async def _fetch_with_limits(
    url: str,
    *,
    timeout: float,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> tuple[int, str, str, str, bool]:
    """Fetch `url` with redirect SSRF guard, 1 transient retry, and hard byte cap.

    Returns (status_code, final_url, content_type, decoded_body, bytes_truncated).
    """
    async def _guard_redirect(request: httpx.Request) -> None:
        err = check_ssrf_url(str(request.url))
        if err is not None:
            raise httpx.RequestError(f"Blocked redirect target: {err}", request=request)

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=timeout,
                headers=DEFAULT_HEADERS,
                event_hooks={"request": [_guard_redirect]},
            ) as client:
                async with client.stream("GET", url) as response:
                    chunks: list[bytes] = []
                    total = 0
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        if not chunk:
                            continue
                        remaining = max_bytes - total
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            total += remaining
                            truncated = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    raw = b"".join(chunks)
                    ct = response.headers.get("content-type", "").lower()
                    body = _decode_response_bytes(raw, ct, response.encoding)
                    return response.status_code, str(response.url), ct, body, truncated
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ConnectTimeout) as exc:
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.8)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _check_blocked_domain(url: str) -> str | None:
    """Return a denial reason if `url` matches configured `web_search.blocked_domains`."""
    try:
        from .web_search import _load_web_search_settings, is_url_blocked_by_domains
        cfg = _load_web_search_settings()
        blocked = cfg.get("blocked_domains") or []
        matched = is_url_blocked_by_domains(url, blocked)
        if matched:
            return f"blocked domain '{matched}' (configured in web_search.blocked_domains)"
    except Exception:
        pass
    return None


def _is_fetch_summarize_enabled() -> bool:
    try:
        from .web_search import _load_web_search_settings
        cfg = _load_web_search_settings()
        return bool(cfg.get("fetch_summarize_enabled", True))
    except Exception:
        return True


def _resolve_deepseek_fetch_key() -> str:
    try:
        from .web_search import resolve_deepseek_search_key
        return resolve_deepseek_search_key()
    except Exception:
        return ""


async def _fetch_via_deepseek(url: str, *, api_key: str, timeout: float) -> tuple[str, str] | None:
    """Fallback to DeepSeek Fetch API (`POST https://api.deepseek.com/v1/tools/fetch`).

    Returns `(title, markdown_content)` on success or None if unavailable/empty.
    """
    if not api_key or len(url) > 8192:
        return None
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        return None
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.post(
                "https://api.deepseek.com/v1/tools/fetch",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={"url": url},
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            content = str(payload.get("content") or "").strip()
            if not content:
                return None
            title = str(payload.get("title") or "").strip()
            return title, content
    except Exception:
        return None


class WebFetchTool(Tool):
    read_only = True

    def __init__(self) -> None:
        self._summarizer: Callable[[str, str, str], Any] | None = None

    def set_summarizer(self, fn: Callable[[str, str, str], Any] | None) -> None:
        """Bind an optional lightweight-model extractor `(url, prompt, content) -> str | None`."""
        self._summarizer = fn

    @property
    def name(self) -> str:
        return "web_fetch"

    @property
    def description(self) -> str:
        return (
            "Fetch a URL and return readable Markdown (preserving absolute links) "
            "or plain text. Use for reading specific web pages, docs, or API "
            "references -- use `web_search` instead for searching the web. "
            "Pass optional `prompt` on long pages to extract only relevant facts "
            "and URLs via a lightweight model instead of dumping full page text. "
            f"Download capped at {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB, "
            f"output capped at ~{MAX_OUTPUT_CHARS} characters."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Absolute URL (http/https)."},
                "prompt": {
                    "type": "string",
                    "description": (
                        "Optional extraction focus (e.g. 'Extract 2026 contribution base, rates, "
                        "effective date, and official notice links'). When provided on long pages, "
                        "a lightweight model extracts only relevant facts and URLs to keep context lean."
                    ),
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "text", "raw"],
                    "description": "Output format for HTML pages: 'markdown' (default, keeps links & headings), 'text' (plain text), or 'raw' (unstripped).",
                },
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
        ssrf = check_ssrf_url(url)
        if ssrf is not None:
            return ssrf
        return _check_blocked_domain(url)

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        url = params["url"].strip()
        denial = check_ssrf_url(url) or _check_blocked_domain(url)
        if denial is not None:
            return ToolResult(output=f"Permission denied: {denial}", is_error=True)
        timeout = float(params.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        fmt = str(params.get("format") or "markdown").strip().lower()
        if fmt not in ("markdown", "text", "raw"):
            fmt = "markdown"
        prompt = str(params.get("prompt") or "").strip()

        notes: list[str] = []
        status_code = 0
        final_url = url
        ct = ""
        raw_body = ""
        bytes_truncated = False
        body = ""
        local_error: str | None = None
        gate_error: str | None = None

        try:
            status_code, final_url, ct, raw_body, bytes_truncated = await _fetch_with_limits(
                url, timeout=timeout,
            )
        except httpx.TimeoutException:
            local_error = f"Error: timeout after {timeout}s fetching {url}"
        except httpx.HTTPError as exc:
            local_error = f"Error: {type(exc).__name__}: {exc}"

        if local_error is None:
            # Also enforce blocked_domains against the post-redirect final URL.
            final_denial = _check_blocked_domain(final_url or url)
            if final_denial is not None:
                return ToolResult(output=f"Permission denied: {final_denial}", is_error=True)

            body = raw_body
            if "html" in ct and fmt != "raw":
                extractor = _TextExtractor(base_url=final_url or url, keep_links=(fmt == "markdown"))
                try:
                    extractor.feed(raw_body)
                except Exception:
                    pass
                extracted = extractor.text()
                if extracted:
                    body = extracted

            # Detect anti-bot / CAPTCHA pages so obfuscated HTML/JS doesn't pollute context.
            if "html" in ct:
                gate_error = detect_bot_challenge(status_code, body, raw_body)

        # Cloud fallback via DeepSeek Fetch API when local direct fetch fails, hits anti-bot/403/429/503,
        # or receives an empty JS/SPA shell (only when fmt != 'raw' and DeepSeek Search API key is configured).
        need_ds_fallback = fmt != "raw" and (
            local_error is not None
            or gate_error is not None
            or status_code in (403, 429, 503)
            or (status_code == 200 and "html" in ct and len(body.strip()) < 160)
        )
        used_ds_fallback = False
        if need_ds_fallback:
            ds_key = _resolve_deepseek_fetch_key()
            if ds_key:
                ds_res = await _fetch_via_deepseek(final_url or url, api_key=ds_key, timeout=timeout)
                if ds_res is not None:
                    ds_title, ds_md = ds_res
                    body = f"# {ds_title}\n\n{ds_md}" if (ds_title and not ds_md.lstrip().startswith("#")) else ds_md
                    status_code = 200
                    ct = "text/markdown"
                    local_error = None
                    gate_error = None
                    bytes_truncated = False
                    used_ds_fallback = True
                    notes.append("fetched via DeepSeek Fetch API fallback")

        if local_error is not None:
            return ToolResult(output=local_error, is_error=True)

        if gate_error is not None:
            return ToolResult(
                output=(
                    f"[{status_code}] {final_url or url}\n"
                    f"Error: page is {gate_error}. Do not retry the same endpoint; "
                    "use `web_search` or try an alternative authoritative source."
                ),
                is_error=True,
            )

        if bytes_truncated and not used_ds_fallback:
            notes.append(f"response download capped at {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB")

        # Claude Code-style lightweight model extraction when `prompt` is given on long pages.
        if (
            prompt
            and status_code < 400
            and fmt != "raw"
            and len(body) >= SUMMARIZE_MIN_CHARS
            and self._summarizer is not None
            and _is_fetch_summarize_enabled()
        ):
            orig_len = len(body)
            try:
                res = self._summarizer(final_url or url, prompt, body[:SUMMARIZE_INPUT_CAP])
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, str) and res.strip():
                    body = res.strip()
                    notes.append(
                        f"extracted via lightweight model for prompt ({orig_len} -> {len(body)} chars)"
                    )
            except Exception:
                # Graceful fallback: return normal Markdown output if extraction fails.
                pass

        if len(body) > MAX_OUTPUT_CHARS:
            body = body[:MAX_OUTPUT_CHARS] + f"\n... (truncated; full size {len(body)} chars)"

        note_line = f"Note: {'; '.join(notes)}\n" if notes else ""
        header = f"[{status_code}] {final_url or url}\nContent-Type: {ct or '?'}\n{note_line}\n"
        is_error = status_code >= 400
        return ToolResult(output=header + body, is_error=is_error)
