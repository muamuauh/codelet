"""WebSearch tool -- structured web search with multi-backend fallback.

Async-native (`aexecute`) so parallel search calls fan out cleanly without
blocking worker threads.

Provider priority (when `provider="auto"`):
  1. Configured API backends (from env vars or `~/.codelet/settings.json` `web_search`):
     - `bocha`   (BOCHA_API_KEY)   -- strong Chinese gov/policy/news search
     - `tavily`  (TAVILY_API_KEY)  -- AI-optimized structured search + summary
     - `serper`  (SERPER_API_KEY)  -- Google SERP JSON API
     - `brave`   (BRAVE_API_KEY)   -- Brave Search JSON API
     - `searxng` (SEARXNG_URL)     -- self-hosted SearXNG JSON endpoint
  2. Built-in zero-config HTML fallback chain (when no API key is configured):
     - `ddg`      (DuckDuckGo HTML)
     - `yahoo_jp` (Yahoo Japan lightweight SERP -- clean real hrefs, good CJK)
     - `yahoo`    (Yahoo US SERP -- unwraps RU redirect URLs)
     - `so360`    (360 Search -- good mainland Chinese coverage, strips hotlists)

Every fallback engine validates against anti-bot / CAPTCHA pages and moves on
automatically inside a single tool call, returning clean `{title, url, snippet}`
Markdown entries with real, clickable URLs.
"""
from __future__ import annotations

import html as html_lib
import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import httpx

from .base import Tool, ToolResult
from .web_fetch import DEFAULT_HEADERS, detect_bot_challenge

DEFAULT_MAX_RESULTS = 6
MAX_RESULTS_CAP = 12
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_SNIPPET_CHARS = 320


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    snippet: str = ""


def _clean_text(text: str, limit: int = MAX_SNIPPET_CHARS) -> str:
    s = re.sub(r"<[^>]+>", " ", text or "")
    s = html_lib.unescape(s)
    s = " ".join(s.split()).strip()
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _unwrap_redirect_url(href: str) -> str:
    """Resolve common search-engine click-tracker redirect wrappers to real URLs."""
    u = html_lib.unescape((href or "").strip())
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    # DuckDuckGo redirect: //duckduckgo.com/l/?uddg=https%3A%2F%2F...
    if "duckduckgo.com/l/" in u:
        qs = parse_qs(urlparse(u).query)
        target = (qs.get("uddg") or [""])[0]
        if target:
            u = unquote(target)
    # Yahoo redirect: https://r.search.yahoo.com/.../RU=https%3a%2f%2f.../RK=2/...
    m_ru = re.search(r"/RU=([^/]+)/R[A-Z]=", u)
    if m_ru:
        try:
            u = unquote(m_ru.group(1))
        except Exception:
            pass
    # 360 redirect: https://www.so.com/link?m=... or url=...
    if "so.com/link" in u:
        qs = parse_qs(urlparse(u).query)
        for k in ("url", "u"):
            if qs.get(k):
                u = unquote(qs[k][0])
                break
    return u if u.startswith(("http://", "https://")) else ""


def _load_web_search_settings() -> dict[str, Any]:
    """Read optional `web_search` config block from layered settings.json."""
    try:
        from ..settings import load_settings
        data = load_settings()
        ws = data.get("web_search")
        return dict(ws) if isinstance(ws, dict) else {}
    except Exception:
        return {}


def _resolve_credential(env_name: str, cfg: dict[str, Any], cfg_key: str) -> str:
    val = (os.environ.get(env_name) or "").strip()
    if val:
        return val
    raw = cfg.get(cfg_key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    try:
        from ..secret_store import default_store
        stored = default_store().get(f"web_search:{cfg_key}")
        if stored:
            return stored.strip()
    except Exception:
        pass
    return ""


def _build_query(query: str, domain: str | None) -> str:
    q = (query or "").strip()
    dom = (domain or "").strip().lower()
    if dom:
        dom = re.sub(r"^https?://", "", dom).split("/")[0].strip()
        if dom and f"site:{dom}" not in q.lower():
            q = f"site:{dom} {q}"
    return q


def _dedupe_hits(hits: list[SearchHit], limit: int) -> list[SearchHit]:
    seen: set[str] = set()
    out: list[SearchHit] = []
    for h in hits:
        url = (h.url or "").strip()
        title = _clean_text(h.title, limit=180)
        if not url or not title:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(SearchHit(title=title, url=url, snippet=_clean_text(h.snippet)))
        if len(out) >= limit:
            break
    return out


# ── API providers ────────────────────────────────────────────────────────────

async def _search_bocha(
    client: httpx.AsyncClient, query: str, max_results: int, api_key: str,
) -> tuple[list[SearchHit], str]:
    resp = await client.post(
        "https://api.bochaai.com/v1/web-search",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"query": query, "summary": True, "count": max_results},
    )
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else {}
    pages = ((data or {}).get("webPages") or {}).get("value") or []
    hits = [
        SearchHit(
            title=str(p.get("name") or ""),
            url=str(p.get("url") or ""),
            snippet=str(p.get("summary") or p.get("snippet") or ""),
        )
        for p in pages
        if isinstance(p, dict)
    ]
    return _dedupe_hits(hits, max_results), ""


async def _search_tavily(
    client: httpx.AsyncClient, query: str, max_results: int, api_key: str,
) -> tuple[list[SearchHit], str]:
    resp = await client.post(
        "https://api.tavily.com/search",
        headers={"Content-Type": "application/json"},
        json={
            "api_key": api_key,
            "query": query,
            "max_results": max_results,
            "include_answer": True,
            "search_depth": "basic",
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    answer = str(payload.get("answer") or "").strip() if isinstance(payload, dict) else ""
    results = payload.get("results") or [] if isinstance(payload, dict) else []
    hits = [
        SearchHit(
            title=str(r.get("title") or ""),
            url=str(r.get("url") or ""),
            snippet=str(r.get("content") or ""),
        )
        for r in results
        if isinstance(r, dict)
    ]
    return _dedupe_hits(hits, max_results), answer


async def _search_serper(
    client: httpx.AsyncClient, query: str, max_results: int, api_key: str,
) -> tuple[list[SearchHit], str]:
    resp = await client.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
        json={"q": query, "num": max_results, "hl": "zh-cn"},
    )
    resp.raise_for_status()
    payload = resp.json()
    answer = ""
    if isinstance(payload, dict):
        ab = payload.get("answerBox")
        if isinstance(ab, dict):
            answer = str(ab.get("answer") or ab.get("snippet") or "").strip()
    organic = payload.get("organic") or [] if isinstance(payload, dict) else []
    hits = [
        SearchHit(
            title=str(r.get("title") or ""),
            url=str(r.get("link") or ""),
            snippet=str(r.get("snippet") or ""),
        )
        for r in organic
        if isinstance(r, dict)
    ]
    return _dedupe_hits(hits, max_results), answer


async def _search_brave(
    client: httpx.AsyncClient, query: str, max_results: int, api_key: str,
) -> tuple[list[SearchHit], str]:
    resp = await client.get(
        "https://api.search.brave.com/res/v1/web/search",
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
        params={"q": query, "count": max_results},
    )
    resp.raise_for_status()
    payload = resp.json()
    results = ((payload.get("web") or {}).get("results") or []) if isinstance(payload, dict) else []
    hits = [
        SearchHit(
            title=str(r.get("title") or ""),
            url=str(r.get("url") or ""),
            snippet=str(r.get("description") or ""),
        )
        for r in results
        if isinstance(r, dict)
    ]
    return _dedupe_hits(hits, max_results), ""


async def _search_searxng(
    client: httpx.AsyncClient, query: str, max_results: int, base_url: str,
) -> tuple[list[SearchHit], str]:
    base = base_url.rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid searxng_url: {base_url!r}")
    resp = await client.get(
        f"{base}/search",
        params={"q": query, "format": "json"},
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("results") or [] if isinstance(payload, dict) else []
    hits = [
        SearchHit(
            title=str(r.get("title") or ""),
            url=str(r.get("url") or ""),
            snippet=str(r.get("content") or ""),
        )
        for r in results
        if isinstance(r, dict)
    ]
    return _dedupe_hits(hits, max_results), ""


# ── Zero-config HTML fallback parsers ────────────────────────────────────────

def _parse_ddg_html(raw: str, max_results: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    blocks = re.findall(r'<div class="result[^"]*"[^>]*>(.*?)</div>\s*</div>', raw, re.S)
    if not blocks:
        # Lighter anchor scan for DDG HTML variants
        for href, title in re.findall(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', raw, re.S
        ):
            url = _unwrap_redirect_url(href)
            if url:
                hits.append(SearchHit(title=title, url=url))
        return _dedupe_hits(hits, max_results)
    for b in blocks:
        m_a = re.search(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m_a:
            continue
        url = _unwrap_redirect_url(m_a.group(1))
        if not url:
            continue
        m_s = re.search(r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>', b, re.S)
        hits.append(SearchHit(title=m_a.group(2), url=url, snippet=m_s.group(1) if m_s else ""))
    return _dedupe_hits(hits, max_results)


def _parse_yahoo_jp_html(raw: str, max_results: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    for m in re.finditer(
        r'<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', raw, re.S
    ):
        href = _unwrap_redirect_url(m.group(1))
        if not href:
            continue
        host = (urlparse(href).hostname or "").lower()
        if any(skip in host for skip in ("yahoo.co.jp", "yahoo.com", "yimg.jp", "lycorp.co.jp")):
            continue
        title = _clean_text(m.group(2), limit=160)
        if len(title) < 4:
            continue
        # Grab nearby text after the link as snippet
        tail = raw[m.end() : m.end() + 900]
        tail_cut = tail.split("<a ", 1)[0]
        snippet = _clean_text(tail_cut)
        hits.append(SearchHit(title=title, url=href, snippet=snippet))
    return _dedupe_hits(hits, max_results)


def _parse_yahoo_html(raw: str, max_results: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    # Yahoo SERP wraps each organic result in <div class="dd algo ...">
    blocks = re.findall(r'<div[^>]*class="[^"]*\balgo\b[^"]*"[^>]*>(.*?)</div>\s*</div>', raw, re.S)
    search_pool = blocks if blocks else [raw]
    for b in search_pool:
        for m in re.finditer(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S):
            url = _unwrap_redirect_url(m.group(1))
            if not url:
                continue
            host = (urlparse(url).hostname or "").lower()
            if any(skip in host for skip in ("yahoo.com", "yimg.com", "bing.com")):
                continue
            title = _clean_text(m.group(2), limit=160)
            if len(title) < 4:
                continue
            m_p = re.search(r"<p[^>]*>(.*?)</p>", b[m.end() : m.end() + 1200], re.S)
            snippet = m_p.group(1) if m_p else ""
            hits.append(SearchHit(title=title, url=url, snippet=snippet))
            if blocks:
                break
    return _dedupe_hits(hits, max_results)


def _parse_so360_html(raw: str, max_results: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    for li in re.findall(r'<li[^>]*class="[^"]*res-list[^"]*"[^>]*>(.*?)</li>', raw, re.S):
        m_a = re.search(r'<h3[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', li, re.S)
        if not m_a:
            continue
        # 360 sometimes puts the real URL in data-mdurl or href
        m_real = re.search(r'data-mdurl="(https?://[^"]+)"', li)
        url = _unwrap_redirect_url(m_real.group(1) if m_real else m_a.group(1))
        if not url:
            continue
        m_p = re.search(r'<p[^>]*class="[^"]*res-desc[^"]*"[^>]*>(.*?)</p>', li, re.S)
        if not m_p:
            m_p = re.search(r'<div[^>]*class="[^"]*res-comm-con[^"]*"[^>]*>(.*?)</div>', li, re.S)
        hits.append(SearchHit(title=m_a.group(2), url=url, snippet=m_p.group(1) if m_p else ""))
    return _dedupe_hits(hits, max_results)


async def _search_html_engine(
    client: httpx.AsyncClient,
    engine: str,
    query: str,
    max_results: int,
) -> list[SearchHit]:
    q_enc = quote_plus(query)
    if engine == "ddg":
        url = f"https://html.duckduckgo.com/html/?q={q_enc}"
        parser = _parse_ddg_html
    elif engine == "yahoo_jp":
        url = f"https://search.yahoo.co.jp/search?p={q_enc}"
        parser = _parse_yahoo_jp_html
    elif engine == "yahoo":
        url = f"https://search.yahoo.com/search?p={q_enc}"
        parser = _parse_yahoo_html
    elif engine == "so360":
        url = f"https://www.so.com/s?q={q_enc}"
        parser = _parse_so360_html
    else:
        raise ValueError(f"unknown engine: {engine}")

    resp = await client.get(url, headers=DEFAULT_HEADERS)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}")
    raw = resp.text
    gate = detect_bot_challenge(resp.status_code, _clean_text(raw[:4000], limit=4000), raw)
    if gate is not None:
        raise RuntimeError(gate)
    hits = parser(raw, max_results)
    if not hits:
        raise RuntimeError("0 parseable results")
    return hits


def _format_results(
    query: str,
    provider: str,
    hits: list[SearchHit],
    answer: str = "",
) -> str:
    lines = [f"Search results for: {query} (via {provider}, {len(hits)} hit(s))"]
    if answer:
        lines.append(f"\nSummary: {answer}")
    lines.append("")
    for idx, h in enumerate(hits, start=1):
        lines.append(f"{idx}. [{h.title}]({h.url})")
        if h.snippet:
            lines.append(f"   {h.snippet}")
    return "\n".join(lines).strip()


class WebSearchTool(Tool):
    read_only = True

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return (
            "Search the web and return structured results (title, full URL, snippet). "
            "ALWAYS prefer `web_search` over scraping search engines with `web_fetch`. "
            "Supports optional `domain` filtering (e.g. 'cq.gov.cn') and automatically "
            "uses configured search APIs (Bocha/Tavily/Serper/Brave/SearXNG) or falls "
            "back across built-in search engines."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query keywords.",
                },
                "max_results": {
                    "type": "integer",
                    "description": f"Max results to return (1-{MAX_RESULTS_CAP}, default {DEFAULT_MAX_RESULTS}).",
                },
                "domain": {
                    "type": "string",
                    "description": "Optional domain filter (e.g. 'rlsbj.cq.gov.cn' or 'docs.python.org').",
                },
                "provider": {
                    "type": "string",
                    "enum": ["auto", "bocha", "tavily", "serper", "brave", "searxng", "ddg", "yahoo_jp", "yahoo", "so360"],
                    "description": "Optional backend override (default 'auto').",
                },
            },
            "required": ["query"],
        }

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        raw_query = str(params.get("query") or "").strip()
        if not raw_query:
            return ToolResult(output="Error: 'query' is required.", is_error=True)

        domain = str(params.get("domain") or "").strip() or None
        query = _build_query(raw_query, domain)
        try:
            max_results = max(1, min(MAX_RESULTS_CAP, int(params.get("max_results") or DEFAULT_MAX_RESULTS)))
        except (TypeError, ValueError):
            max_results = DEFAULT_MAX_RESULTS

        cfg = _load_web_search_settings()
        req_provider = str(params.get("provider") or cfg.get("provider") or "auto").strip().lower()
        timeout = float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)

        # Build ordered candidate list
        api_creds = {
            "bocha": _resolve_credential("BOCHA_API_KEY", cfg, "bocha_api_key"),
            "tavily": _resolve_credential("TAVILY_API_KEY", cfg, "tavily_api_key"),
            "serper": _resolve_credential("SERPER_API_KEY", cfg, "serper_api_key"),
            "brave": _resolve_credential("BRAVE_API_KEY", cfg, "brave_api_key"),
            "searxng": _resolve_credential("SEARXNG_URL", cfg, "searxng_url"),
        }
        fallback_order = ("ddg", "yahoo_jp", "yahoo", "so360")

        if req_provider != "auto":
            candidates = [req_provider]
        else:
            candidates = [p for p in ("bocha", "tavily", "serper", "brave", "searxng") if api_creds.get(p)]
            candidates.extend(fallback_order)

        errors: list[str] = []
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            for prov in candidates:
                try:
                    if prov == "bocha":
                        if not api_creds["bocha"]:
                            errors.append("bocha: BOCHA_API_KEY not configured")
                            continue
                        hits, answer = await _search_bocha(client, query, max_results, api_creds["bocha"])
                    elif prov == "tavily":
                        if not api_creds["tavily"]:
                            errors.append("tavily: TAVILY_API_KEY not configured")
                            continue
                        hits, answer = await _search_tavily(client, query, max_results, api_creds["tavily"])
                    elif prov == "serper":
                        if not api_creds["serper"]:
                            errors.append("serper: SERPER_API_KEY not configured")
                            continue
                        hits, answer = await _search_serper(client, query, max_results, api_creds["serper"])
                    elif prov == "brave":
                        if not api_creds["brave"]:
                            errors.append("brave: BRAVE_API_KEY not configured")
                            continue
                        hits, answer = await _search_brave(client, query, max_results, api_creds["brave"])
                    elif prov == "searxng":
                        if not api_creds["searxng"]:
                            errors.append("searxng: SEARXNG_URL not configured")
                            continue
                        hits, answer = await _search_searxng(client, query, max_results, api_creds["searxng"])
                    elif prov in fallback_order:
                        hits = await _search_html_engine(client, prov, query, max_results)
                        answer = ""
                    else:
                        errors.append(f"{prov}: unsupported provider")
                        continue

                    if hits:
                        return ToolResult(output=_format_results(query, prov, hits, answer))
                    errors.append(f"{prov}: no results")
                except Exception as exc:
                    errors.append(f"{prov}: {type(exc).__name__}: {exc}")

        summary_err = "; ".join(errors[-5:])
        return ToolResult(
            output=(
                f"Error: web_search failed across all tried backends ({summary_err}). "
                "Tip: configure a dedicated search API key (BOCHA_API_KEY, TAVILY_API_KEY, "
                "SERPER_API_KEY, BRAVE_API_KEY, or SEARXNG_URL) in environment or settings.json `web_search`."
            ),
            is_error=True,
        )
