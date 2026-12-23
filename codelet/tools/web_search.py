"""WebSearch tool -- structured web search with multi-backend fallback.

Async-native (`aexecute`) so parallel search calls fan out cleanly without
blocking worker threads.

Provider priority (when `provider="auto"`):
  1. Configured API backends (from env vars, `~/.codelet/settings.json` `web_search`,
     or encrypted `secret_store` under `web_search:<field>`):
     - `bocha`      (BOCHA_API_KEY)      -- strong Chinese gov/policy/news search
     - `tavily`     (TAVILY_API_KEY)     -- AI-optimized structured search + summary
     - `perplexity` (PERPLEXITY_API_KEY) -- Perplexity Sonar search + citations
     - `exa`        (EXA_API_KEY)        -- Exa neural/semantic search API
     - `serper`     (SERPER_API_KEY)     -- Google SERP JSON API
     - `brave`      (BRAVE_API_KEY)      -- Brave Search JSON API
     - `searxng`    (SEARXNG_URL)        -- self-hosted SearXNG JSON endpoint
  2. Built-in zero-config fallback chain (when no API key is configured):
     - `exa_free` (Exa hosted MCP HTTP endpoint -- zero-key structured search)
     - `ddg`      (DuckDuckGo HTML)
     - `yahoo_jp` (Yahoo Japan lightweight SERP -- clean real hrefs, good CJK)
     - `yahoo`    (Yahoo US SERP -- unwraps RU redirect URLs)
     - `so360`    (360 Search -- good mainland Chinese coverage, strips hotlists)

Supports global and per-call `allowed_domains` / `blocked_domains` filtering.
Every fallback engine validates against anti-bot / CAPTCHA pages and moves on
automatically inside a single tool call, returning clean `{title, url, snippet}`
Markdown entries with real, clickable URLs.
"""
from __future__ import annotations

import html as html_lib
import json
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
MAX_DEEPSEEK_SUMMARY_CHARS = 700

# Ordered tuple of supported providers (used by schema, settings UI, and server validation).
WEB_SEARCH_PROVIDERS: tuple[str, ...] = (
    "auto",
    "deepseek",
    "bocha",
    "tavily",
    "perplexity",
    "exa",
    "serper",
    "brave",
    "searxng",
    "exa_free",
    "ddg",
    "yahoo_jp",
    "yahoo",
    "so360",
)

# (provider_id, config_field_name, env_var_name)
WEB_SEARCH_SECRET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("deepseek", "deepseek_api_key", "DEEPSEEK_SEARCH_API_KEY"),
    ("bocha", "bocha_api_key", "BOCHA_API_KEY"),
    ("tavily", "tavily_api_key", "TAVILY_API_KEY"),
    ("perplexity", "perplexity_api_key", "PERPLEXITY_API_KEY"),
    ("exa", "exa_api_key", "EXA_API_KEY"),
    ("serper", "serper_api_key", "SERPER_API_KEY"),
    ("brave", "brave_api_key", "BRAVE_API_KEY"),
)

WEB_SEARCH_SECRET_KEYS: tuple[str, ...] = tuple(k for _, k, _ in WEB_SEARCH_SECRET_SPECS)

_API_PROVIDER_ORDER: tuple[str, ...] = (
    "deepseek", "bocha", "tavily", "perplexity", "exa", "serper", "brave", "searxng",
)
_FALLBACK_PROVIDER_ORDER: tuple[str, ...] = (
    "exa_free", "ddg", "yahoo_jp", "yahoo", "so360",
)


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


def _mask_secret(value: str) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}…{s[-4:]}"


def normalize_domain(raw: str) -> str:
    """Normalize a domain entry (strips scheme, wildcard prefix, path, port)."""
    s = (raw or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    s = s.split(":", 1)[0].strip()
    while s.startswith("*."):
        s = s[2:]
    s = s.strip(".")
    if not s or " " in s or "." not in s:
        return ""
    return s


def normalize_domain_list(raw: Any) -> list[str]:
    """Parse a list or delimiter-separated string into deduplicated normalized domains."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = re.split(r"[\n,;]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        dom = normalize_domain(item)
        if dom and dom not in seen:
            seen.add(dom)
            out.append(dom)
    return out


def domain_matches(host: str, pattern: str) -> bool:
    """Return True when `host` equals `pattern` or is a subdomain of `pattern`."""
    h = (host or "").strip().lower().rstrip(".")
    p = normalize_domain(pattern)
    if not h or not p:
        return False
    return h == p or h.endswith("." + p)


def is_url_blocked_by_domains(url: str, blocked_domains: list[str]) -> str | None:
    """Return the matched blocked domain rule if `url` is blocked, else None."""
    if not blocked_domains:
        return None
    host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    for pat in blocked_domains:
        if domain_matches(host, pat):
            return pat
    return None


def is_url_allowed_by_domains(url: str, allowed_domains: list[str]) -> bool:
    """Return True when `allowed_domains` is empty or `url`'s host matches one."""
    if not allowed_domains:
        return True
    host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(domain_matches(host, pat) for pat in allowed_domains)


def normalize_web_search_config(raw: Any) -> dict[str, Any]:
    """Return a clean normalized web_search settings dict (non-secret fields)."""
    src = raw if isinstance(raw, dict) else {}
    prov = str(src.get("provider") or "auto").strip().lower()
    if prov not in WEB_SEARCH_PROVIDERS:
        prov = "auto"
    try:
        timeout = float(src.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(3.0, min(60.0, timeout))

    searxng_url = str(src.get("searxng_url") or "").strip()
    fetch_summarize = src.get("fetch_summarize_enabled")
    if fetch_summarize is None:
        fetch_summarize_enabled = True
    else:
        fetch_summarize_enabled = bool(fetch_summarize)

    out: dict[str, Any] = {
        "provider": prov,
        "searxng_url": searxng_url,
        "timeout_seconds": timeout,
        "fetch_summarize_enabled": fetch_summarize_enabled,
        "allowed_domains": normalize_domain_list(src.get("allowed_domains")),
        "blocked_domains": normalize_domain_list(src.get("blocked_domains")),
    }
    # Preserve any legacy inline secret keys in-memory for resolution only (never echoed raw).
    for key in WEB_SEARCH_SECRET_KEYS:
        val = src.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    return out


def _load_web_search_settings() -> dict[str, Any]:
    """Read optional `web_search` config block from layered settings.json."""
    try:
        from ..settings import load_settings
        data = load_settings()
        return normalize_web_search_config(data.get("web_search"))
    except Exception:
        return normalize_web_search_config(None)


def _resolve_credential_with_source(
    env_name: str,
    cfg: dict[str, Any],
    cfg_key: str,
    override_val: str | None = None,
    cleared: bool = False,
) -> tuple[str, str]:
    """Resolve credential value and source ('override' | 'env' | 'settings' | 'store' | '')."""
    if isinstance(override_val, str) and override_val.strip():
        return override_val.strip(), "override"
    if cleared:
        return "", ""
    env_val = (os.environ.get(env_name) or "").strip()
    if env_val:
        return env_val, "env"
    raw = cfg.get(cfg_key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), "settings"
    try:
        from ..secret_store import default_store
        stored = default_store().get(f"web_search:{cfg_key}")
        if stored and stored.strip():
            return stored.strip(), "store"
    except Exception:
        pass
    return "", ""


def _resolve_credential(env_name: str, cfg: dict[str, Any], cfg_key: str) -> str:
    return _resolve_credential_with_source(env_name, cfg, cfg_key)[0]


def resolve_deepseek_search_key(cfg: dict[str, Any] | None = None) -> str:
    """Resolve DeepSeek Search/Fetch API key from env, settings, or secret_store."""
    c = normalize_web_search_config(cfg) if cfg is not None else _load_web_search_settings()
    return _resolve_credential("DEEPSEEK_SEARCH_API_KEY", c, "deepseek_api_key")


def web_search_settings_view(raw_cfg: Any = None) -> dict[str, Any]:
    """Build a UI-safe settings view (secret keys are masked, never exposed)."""
    cfg = normalize_web_search_config(raw_cfg)
    keys_view: dict[str, dict[str, Any]] = {}
    configured_providers: list[str] = []

    for prov, cfg_key, env_name in WEB_SEARCH_SECRET_SPECS:
        val, source = _resolve_credential_with_source(env_name, cfg, cfg_key)
        keys_view[cfg_key] = {
            "configured": bool(val),
            "preview": _mask_secret(val) if val else "",
            "source": source,
            "env": env_name,
        }
        if val:
            configured_providers.append(prov)

    searxng_val, searxng_source = _resolve_credential_with_source("SEARXNG_URL", cfg, "searxng_url")
    if searxng_val:
        configured_providers.append("searxng")

    return {
        "provider": cfg["provider"],
        "searxng_url": searxng_val if searxng_source == "settings" else cfg["searxng_url"],
        "searxng_configured": bool(searxng_val),
        "searxng_source": searxng_source,
        "timeout_seconds": cfg["timeout_seconds"],
        "fetch_summarize_enabled": cfg["fetch_summarize_enabled"],
        "allowed_domains": list(cfg["allowed_domains"]),
        "blocked_domains": list(cfg["blocked_domains"]),
        "keys": keys_view,
        "configured_providers": configured_providers,
        "providers": list(WEB_SEARCH_PROVIDERS),
    }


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


def _build_query(query: str, domain: str | None) -> str:
    q = (query or "").strip()
    dom = normalize_domain(domain or "")
    if dom and f"site:{dom}" not in q.lower():
        q = f"site:{dom} {q}"
    return q


def _query_with_domain_hints(
    query: str,
    allowed_domains: list[str],
    blocked_domains: list[str],
) -> str:
    """Attach lightweight `site:` / `-site:` hints for engines without native filters."""
    q = (query or "").strip()
    low = q.lower()
    if len(allowed_domains) == 1 and f"site:{allowed_domains[0]}" not in low:
        q = f"site:{allowed_domains[0]} {q}"
    elif 2 <= len(allowed_domains) <= 3 and "site:" not in low:
        clause = " OR ".join(f"site:{d}" for d in allowed_domains)
        q = f"({clause}) {q}"
    for dom in blocked_domains[:3]:
        if f"-site:{dom}" not in low:
            q = f"{q} -site:{dom}"
    return q


def _dedupe_hits(hits: list[SearchHit], limit: int, *, snippet_limit: int = MAX_SNIPPET_CHARS) -> list[SearchHit]:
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
        out.append(SearchHit(title=title, url=url, snippet=_clean_text(h.snippet, limit=snippet_limit)))
        if len(out) >= limit:
            break
    return out


def _filter_hits_by_domains(
    hits: list[SearchHit],
    allowed_domains: list[str],
    blocked_domains: list[str],
    limit: int,
) -> list[SearchHit]:
    if not allowed_domains and not blocked_domains:
        return hits[:limit]
    filtered: list[SearchHit] = []
    for h in hits:
        if is_url_blocked_by_domains(h.url, blocked_domains):
            continue
        if not is_url_allowed_by_domains(h.url, allowed_domains):
            continue
        filtered.append(h)
        if len(filtered) >= limit:
            break
    return filtered


# ── API providers ────────────────────────────────────────────────────────────

async def _search_deepseek(
    client: httpx.AsyncClient,
    query: str,
    max_results: int,
    api_key: str,
    *,
    ori_question: str = "",
) -> tuple[list[SearchHit], str]:
    """DeepSeek standalone Search API (`POST https://api.deepseek.com/v1/tools/search`)."""
    body: dict[str, Any] = {
        "query": query,
        "count": max(1, min(50, int(max_results))),
        "need_content": False,
    }
    if ori_question:
        body["ori_question"] = ori_question[:2000]
    resp = await client.post(
        "https://api.deepseek.com/v1/tools/search",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=body,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("results") or [] if isinstance(payload, dict) else []
    # Keep results ordered by descending rerank_score when provided.
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        try:
            score = float(item.get("rerank_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        scored.append((score, -idx, item))
    scored.sort(reverse=True)

    hits: list[SearchHit] = []
    for _, _, r in scored:
        url = str(r.get("url") or "").strip()
        if not url:
            continue
        title = str(r.get("title") or "").strip() or (urlparse(url).hostname or url)
        # Prefer model-oriented `summary` (600-800 chars) over short UI `snippet`.
        snippet = str(r.get("summary") or r.get("snippet") or r.get("content") or "")
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
    return _dedupe_hits(hits, max_results, snippet_limit=MAX_DEEPSEEK_SUMMARY_CHARS), ""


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
    client: httpx.AsyncClient,
    query: str,
    max_results: int,
    api_key: str,
    *,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> tuple[list[SearchHit], str]:
    body: dict[str, Any] = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "include_answer": True,
        "search_depth": "basic",
    }
    if allowed_domains:
        body["include_domains"] = list(allowed_domains)
    if blocked_domains:
        body["exclude_domains"] = list(blocked_domains)
    resp = await client.post(
        "https://api.tavily.com/search",
        headers={"Content-Type": "application/json"},
        json=body,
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


async def _search_perplexity(
    client: httpx.AsyncClient,
    query: str,
    max_results: int,
    api_key: str,
    *,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> tuple[list[SearchHit], str]:
    body: dict[str, Any] = {
        "model": "sonar",
        "messages": [
            {
                "role": "system",
                "content": "Be concise and factual. Cite authoritative sources directly.",
            },
            {"role": "user", "content": query},
        ],
        "max_tokens": 800,
    }
    domain_filter: list[str] = []
    if allowed_domains:
        domain_filter.extend(allowed_domains[:10])
    if blocked_domains:
        domain_filter.extend(f"-{d}" for d in blocked_domains[:10])
    if domain_filter:
        body["search_domain_filter"] = domain_filter[:20]

    resp = await client.post(
        "https://api.perplexity.ai/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=body,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        return [], ""

    answer = ""
    choices = payload.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            answer = str(msg.get("content") or "").strip()

    hits: list[SearchHit] = []
    # Newer Perplexity responses include structured `search_results`
    search_results = payload.get("search_results") or []
    if isinstance(search_results, list):
        for r in search_results:
            if not isinstance(r, dict):
                continue
            url = str(r.get("url") or "").strip()
            if not url:
                continue
            title = str(r.get("title") or "").strip() or (urlparse(url).hostname or url)
            snippet = str(r.get("snippet") or r.get("date") or "").strip()
            hits.append(SearchHit(title=title, url=url, snippet=snippet))

    # Standard Perplexity `citations` array of URLs
    citations = payload.get("citations") or []
    if isinstance(citations, list):
        for c in citations:
            url = str(c or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            parsed = urlparse(url)
            label = (parsed.hostname or url) + (parsed.path.rstrip("/")[:60] if parsed.path and parsed.path != "/" else "")
            hits.append(SearchHit(title=label, url=url, snippet=""))

    return _dedupe_hits(hits, max_results), answer


async def _search_exa_api(
    client: httpx.AsyncClient,
    query: str,
    max_results: int,
    api_key: str,
    *,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> tuple[list[SearchHit], str]:
    body: dict[str, Any] = {
        "query": query,
        "numResults": max_results,
        "type": "auto",
        "contents": {
            "highlights": {"numSentences": 3, "highlightsPerUrl": 1},
        },
    }
    if allowed_domains:
        body["includeDomains"] = list(allowed_domains)
    if blocked_domains:
        body["excludeDomains"] = list(blocked_domains)

    resp = await client.post(
        "https://api.exa.ai/search",
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        json=body,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("results") or [] if isinstance(payload, dict) else []
    hits: list[SearchHit] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or "").strip()
        if not url:
            continue
        title = str(r.get("title") or "").strip() or (urlparse(url).hostname or url)
        highlights = r.get("highlights")
        if isinstance(highlights, list) and highlights:
            snippet = " ".join(str(x) for x in highlights if x)
        else:
            snippet = str(r.get("summary") or r.get("text") or "")
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
    return _dedupe_hits(hits, max_results), ""


def _parse_exa_mcp_text(text: str, max_results: int) -> list[SearchHit]:
    """Parse Exa MCP `web_search_exa` text output into structured SearchHits."""
    raw = (text or "").strip()
    if not raw:
        return []

    # 1. JSON array or object with results
    if raw.startswith(("{", "[")):
        try:
            obj = json.loads(raw)
            items = obj if isinstance(obj, list) else (obj.get("results") if isinstance(obj, dict) else None)
            if isinstance(items, list):
                hits = [
                    SearchHit(
                        title=str(r.get("title") or (urlparse(str(r.get("url") or "")).hostname or "")),
                        url=str(r.get("url") or ""),
                        snippet=str(r.get("text") or r.get("snippet") or r.get("summary") or ""),
                    )
                    for r in items
                    if isinstance(r, dict) and r.get("url")
                ]
                if hits:
                    return _dedupe_hits(hits, max_results)
        except Exception:
            pass

    # 2. Exa MCP standard block format:
    #    Title: ...
    #    Author: ...
    #    Published Date: ...
    #    URL: https://...
    #    Text: ...
    hits: list[SearchHit] = []
    blocks = re.split(r"(?m)^(?=Title:\s*)", raw)
    for blk in blocks:
        m_url = re.search(r"(?mi)^URL:\s*(https?://\S+)", blk)
        if not m_url:
            continue
        url = m_url.group(1).strip().rstrip(".,;)")
        m_title = re.search(r"(?mi)^Title:\s*(.+)$", blk)
        title = m_title.group(1).strip() if m_title else (urlparse(url).hostname or url)
        m_text = re.search(r"(?mis)^(?:Text|Highlights):\s*(.+)$", blk)
        snippet = m_text.group(1).strip() if m_text else ""
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
    if hits:
        return _dedupe_hits(hits, max_results)

    # 3. Markdown links fallback: [Title](https://...)
    for m in re.finditer(r"\[([^\]]{2,180})\]\((https?://[^)\s]+)\)", raw):
        tail = raw[m.end() : m.end() + 400].split("\n\n", 1)[0]
        hits.append(SearchHit(title=m.group(1), url=m.group(2), snippet=tail))
    return _dedupe_hits(hits, max_results)


def _extract_mcp_result_text(raw_body: str, content_type: str) -> str:
    """Extract text content from JSON-RPC or SSE (`text/event-stream`) MCP response."""
    payloads: list[dict[str, Any]] = []
    if "event-stream" in (content_type or "").lower() or "data:" in raw_body[:200]:
        for line in raw_body.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            body_part = s[5:].strip()
            if not body_part or body_part == "[DONE]":
                continue
            try:
                obj = json.loads(body_part)
                if isinstance(obj, dict):
                    payloads.append(obj)
            except Exception:
                continue
    else:
        try:
            obj = json.loads(raw_body)
            if isinstance(obj, dict):
                payloads.append(obj)
        except Exception:
            return raw_body

    parts: list[str] = []
    for obj in payloads:
        if obj.get("error"):
            err = obj["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP error: {msg}")
        res = obj.get("result")
        if not isinstance(res, dict):
            continue
        if res.get("isError"):
            content = res.get("content") or []
            err_txt = " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
            raise RuntimeError(f"MCP tool error: {err_txt[:200]}")
        for c in res.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                parts.append(str(c["text"]))
    return "\n\n".join(parts).strip()


async def _search_exa_free_mcp(
    client: httpx.AsyncClient,
    query: str,
    max_results: int,
) -> tuple[list[SearchHit], str]:
    """Zero-key Exa hosted MCP HTTP endpoint (OpenCode-style fallback)."""
    resp = await client.post(
        "https://mcp.exa.ai/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "web_search_exa",
                "arguments": {
                    "query": query,
                    "numResults": max_results,
                },
            },
        },
    )
    resp.raise_for_status()
    ct = resp.headers.get("content-type", "")
    text = _extract_mcp_result_text(resp.text, ct)
    hits = _parse_exa_mcp_text(text, max_results)
    return hits, ""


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
        tail = raw[m.end() : m.end() + 900]
        tail_cut = tail.split("<a ", 1)[0]
        snippet = _clean_text(tail_cut)
        hits.append(SearchHit(title=title, url=href, snippet=snippet))
    return _dedupe_hits(hits, max_results)


def _parse_yahoo_html(raw: str, max_results: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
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
    if hits:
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
            "Supports `domain` / `allowed_domains` / `blocked_domains` filtering and "
            "automatically uses configured search APIs (DeepSeek/Bocha/Tavily/Perplexity/Exa/"
            "Serper/Brave/SearXNG) or falls back across zero-key engines (Exa MCP, DDG, Yahoo, 360)."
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
                    "description": "Optional single domain filter (e.g. 'rlsbj.cq.gov.cn' or 'docs.python.org').",
                },
                "allowed_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of allowed domains; results are restricted to these domains and their subdomains.",
                },
                "blocked_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to exclude from results (merged with global blocked_domains).",
                },
                "provider": {
                    "type": "string",
                    "enum": list(WEB_SEARCH_PROVIDERS),
                    "description": "Optional backend override (default 'auto').",
                },
            },
            "required": ["query"],
        }

    async def execute_with_details(
        self,
        params: dict[str, Any],
        *,
        config_override: dict[str, Any] | None = None,
    ) -> tuple[ToolResult, str]:
        """Run search and return `(ToolResult, chosen_provider)` (used by UI test endpoint)."""
        raw_query = str(params.get("query") or "").strip()
        if not raw_query:
            return ToolResult(output="Error: 'query' is required.", is_error=True), ""

        try:
            max_results = max(1, min(MAX_RESULTS_CAP, int(params.get("max_results") or DEFAULT_MAX_RESULTS)))
        except (TypeError, ValueError):
            max_results = DEFAULT_MAX_RESULTS

        cfg = _load_web_search_settings()
        override = config_override if isinstance(config_override, dict) else {}
        if override:
            merged = dict(cfg)
            for k in ("provider", "searxng_url", "timeout_seconds", "fetch_summarize_enabled", "allowed_domains", "blocked_domains"):
                if k in override and override[k] is not None:
                    merged[k] = override[k]
            cfg = normalize_web_search_config(merged)

        # Merge domain filters: global blocked_domains are always enforced.
        call_allowed = normalize_domain_list(params.get("allowed_domains"))
        single_dom = normalize_domain(str(params.get("domain") or ""))
        if single_dom and single_dom not in call_allowed:
            call_allowed.insert(0, single_dom)
        effective_allowed = call_allowed if call_allowed else list(cfg.get("allowed_domains") or [])

        call_blocked = normalize_domain_list(params.get("blocked_domains"))
        effective_blocked = normalize_domain_list(list(cfg.get("blocked_domains") or []) + call_blocked)

        # Base query (with single `domain` if explicitly requested) and hinted query for non-native engines.
        base_query = _build_query(raw_query, single_dom or None)
        hinted_query = _query_with_domain_hints(raw_query, effective_allowed, effective_blocked)

        req_provider = str(params.get("provider") or cfg.get("provider") or "auto").strip().lower()
        if req_provider not in WEB_SEARCH_PROVIDERS:
            req_provider = "auto"
        timeout = float(cfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)

        override_keys = override.get("keys") if isinstance(override.get("keys"), dict) else {}
        cleared_keys = set(override.get("clear_keys") or [])

        api_creds: dict[str, str] = {}
        for prov, cfg_key, env_name in WEB_SEARCH_SECRET_SPECS:
            ov_val = override_keys.get(cfg_key) if isinstance(override_keys.get(cfg_key), str) else None
            api_creds[prov] = _resolve_credential_with_source(
                env_name, cfg, cfg_key, override_val=ov_val, cleared=(cfg_key in cleared_keys),
            )[0]
        searx_ov = override.get("searxng_url") if isinstance(override.get("searxng_url"), str) else None
        api_creds["searxng"] = _resolve_credential_with_source(
            "SEARXNG_URL", cfg, "searxng_url", override_val=searx_ov,
        )[0]

        if req_provider != "auto":
            candidates = [req_provider]
        else:
            candidates = [p for p in _API_PROVIDER_ORDER if api_creds.get(p)]
            candidates.extend(_FALLBACK_PROVIDER_ORDER)

        # Request a few extra items when domain filtering is active so post-filtering still fills `max_results`.
        fetch_limit = min(MAX_RESULTS_CAP, max_results + 4) if (effective_allowed or effective_blocked) else max_results

        errors: list[str] = []
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            for prov in candidates:
                try:
                    if prov == "deepseek":
                        if not api_creds["deepseek"]:
                            errors.append("deepseek: DEEPSEEK_SEARCH_API_KEY not configured")
                            continue
                        hits, answer = await _search_deepseek(
                            client, hinted_query, fetch_limit, api_creds["deepseek"],
                            ori_question=raw_query,
                        )
                    elif prov == "bocha":
                        if not api_creds["bocha"]:
                            errors.append("bocha: BOCHA_API_KEY not configured")
                            continue
                        hits, answer = await _search_bocha(client, hinted_query, fetch_limit, api_creds["bocha"])
                    elif prov == "tavily":
                        if not api_creds["tavily"]:
                            errors.append("tavily: TAVILY_API_KEY not configured")
                            continue
                        hits, answer = await _search_tavily(
                            client, raw_query, fetch_limit, api_creds["tavily"],
                            allowed_domains=effective_allowed, blocked_domains=effective_blocked,
                        )
                    elif prov == "perplexity":
                        if not api_creds["perplexity"]:
                            errors.append("perplexity: PERPLEXITY_API_KEY not configured")
                            continue
                        hits, answer = await _search_perplexity(
                            client, raw_query, fetch_limit, api_creds["perplexity"],
                            allowed_domains=effective_allowed, blocked_domains=effective_blocked,
                        )
                    elif prov == "exa":
                        if not api_creds["exa"]:
                            errors.append("exa: EXA_API_KEY not configured")
                            continue
                        hits, answer = await _search_exa_api(
                            client, raw_query, fetch_limit, api_creds["exa"],
                            allowed_domains=effective_allowed, blocked_domains=effective_blocked,
                        )
                    elif prov == "serper":
                        if not api_creds["serper"]:
                            errors.append("serper: SERPER_API_KEY not configured")
                            continue
                        hits, answer = await _search_serper(client, hinted_query, fetch_limit, api_creds["serper"])
                    elif prov == "brave":
                        if not api_creds["brave"]:
                            errors.append("brave: BRAVE_API_KEY not configured")
                            continue
                        hits, answer = await _search_brave(client, hinted_query, fetch_limit, api_creds["brave"])
                    elif prov == "searxng":
                        if not api_creds["searxng"]:
                            errors.append("searxng: SEARXNG_URL not configured")
                            continue
                        hits, answer = await _search_searxng(client, hinted_query, fetch_limit, api_creds["searxng"])
                    elif prov == "exa_free":
                        hits, answer = await _search_exa_free_mcp(client, hinted_query, fetch_limit)
                    elif prov in _FALLBACK_PROVIDER_ORDER:
                        hits = await _search_html_engine(client, prov, hinted_query, fetch_limit)
                        answer = ""
                    else:
                        errors.append(f"{prov}: unsupported provider")
                        continue

                    raw_count = len(hits)
                    hits = _filter_hits_by_domains(hits, effective_allowed, effective_blocked, max_results)
                    if hits or answer:
                        display_q = base_query if single_dom else raw_query
                        return ToolResult(output=_format_results(display_q, prov, hits, answer)), prov
                    if raw_count > 0 and (effective_allowed or effective_blocked):
                        errors.append(f"{prov}: {raw_count} hit(s) filtered out by domain rules")
                    else:
                        errors.append(f"{prov}: no results")
                except Exception as exc:
                    errors.append(f"{prov}: {type(exc).__name__}: {exc}")

        summary_err = "; ".join(errors[-5:])
        return (
            ToolResult(
                output=(
                    f"Error: web_search failed across all tried backends ({summary_err}). "
                    "Tip: configure a dedicated search API key (DeepSeek, Bocha, Tavily, Perplexity, "
                    "Exa, Serper, Brave, or SearXNG) in Settings -> Web Search."
                ),
                is_error=True,
            ),
            "",
        )

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        res, _ = await self.execute_with_details(params)
        return res
