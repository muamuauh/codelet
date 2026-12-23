"""Tests for advanced web_search backends (Exa/Perplexity), domain filtering,
Claude Code-style web_fetch lightweight model extraction, and Web Settings API."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import codelet.tools.web_fetch as wf_mod
import codelet.tools.web_search as ws_mod
import codelet.web.server as srv_mod
from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.events import NullSink
from codelet.llm.base import LLMClient, LLMResponse
from codelet.secret_store import default_store
from codelet.tools.web_fetch import WebFetchTool
from codelet.tools.web_search import (
    SearchHit,
    WebSearchTool,
    _extract_mcp_result_text,
    _parse_exa_mcp_text,
    domain_matches,
    normalize_domain_list,
    web_search_settings_view,
)
from codelet.web.server import create_app


# ── 1. Exa API, Exa zero-key MCP, and Perplexity backends ───────────────────

def test_exa_api_backend_and_domain_params(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Chongqing Social Security 2026",
                        "url": "https://rlsbj.cq.gov.cn/zwgk/2026.html",
                        "highlights": ["2026 contribution base announced."],
                    },
                    {
                        "title": "Blocked Spam Site",
                        "url": "https://spam.example.com/post",
                        "highlights": ["spam"],
                    },
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        ws_mod.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    monkeypatch.setenv("EXA_API_KEY", "exa-test-secret-key-1234")

    res = asyncio.run(
        WebSearchTool().aexecute(
            {
                "query": "chongqing social security",
                "provider": "exa",
                "allowed_domains": ["cq.gov.cn"],
                "blocked_domains": ["spam.example.com"],
            }
        )
    )
    assert not res.is_error
    assert captured["url"] == "https://api.exa.ai/search"
    assert captured["api_key"] == "exa-test-secret-key-1234"
    assert captured["body"]["includeDomains"] == ["cq.gov.cn"]
    assert captured["body"]["excludeDomains"] == ["spam.example.com"]
    assert "via exa" in res.output
    assert "rlsbj.cq.gov.cn" in res.output
    assert "spam.example.com" not in res.output


def test_exa_free_mcp_sse_parsing_and_execution(monkeypatch) -> None:
    sse_payload = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":'
        '"Title: Python 3.13 Release\\nURL: https://docs.python.org/3.13/whatsnew/\\n'
        'Text: Python 3.13 introduces free-threaded mode.\\n\\n'
        'Title: PEP Index\\nURL: https://peps.python.org/\\n'
        'Text: Official Python Enhancement Proposals."}]}}\n\n'
    )

    extracted = _extract_mcp_result_text(sse_payload, "text/event-stream")
    hits = _parse_exa_mcp_text(extracted, 5)
    assert len(hits) == 2
    assert hits[0].title == "Python 3.13 Release"
    assert hits[0].url == "https://docs.python.org/3.13/whatsnew/"
    assert "free-threaded" in hits[0].snippet

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["method"] == "tools/call"
        assert body["params"]["name"] == "web_search_exa"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse_payload)

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        ws_mod.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    res = asyncio.run(WebSearchTool().aexecute({"query": "python 3.13", "provider": "exa_free"}))
    assert not res.is_error
    assert "via exa_free" in res.output
    assert "https://docs.python.org/3.13/whatsnew/" in res.output


def test_perplexity_backend_answer_and_citations(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "Python 3.13 is the latest stable branch with JIT support."
                        }
                    }
                ],
                "citations": [
                    "https://www.python.org/downloads/",
                    "https://docs.python.org/3.13/",
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        ws_mod.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-demo-key-9876")

    res = asyncio.run(
        WebSearchTool().aexecute(
            {
                "query": "python latest",
                "provider": "perplexity",
                "allowed_domains": ["python.org"],
                "blocked_domains": ["ads.example.com"],
            }
        )
    )
    assert not res.is_error
    assert captured["auth"] == "Bearer pplx-demo-key-9876"
    assert captured["body"]["model"] == "sonar"
    assert "python.org" in captured["body"]["search_domain_filter"]
    assert "-ads.example.com" in captured["body"]["search_domain_filter"]
    assert "via perplexity" in res.output
    assert "Summary: Python 3.13" in res.output
    assert "https://www.python.org/downloads/" in res.output


# ── 2. Domain normalization and global/per-call filtering ───────────────────

def test_domain_normalization_and_matching() -> None:
    doms = normalize_domain_list("https://*.CQ.GOV.CN/path, docs.python.org:443\ncq.gov.cn; bad-entry")
    assert doms == ["cq.gov.cn", "docs.python.org"]
    assert domain_matches("rlsbj.cq.gov.cn", "cq.gov.cn")
    assert domain_matches("cq.gov.cn", "cq.gov.cn")
    assert not domain_matches("fakecq.gov.cn", "cq.gov.cn")


def test_global_blocked_domains_always_enforced_in_search_and_fetch(monkeypatch) -> None:
    monkeypatch.setattr(
        ws_mod,
        "_load_web_search_settings",
        lambda: {
            "provider": "ddg",
            "searxng_url": "",
            "timeout_seconds": 10.0,
            "fetch_summarize_enabled": True,
            "allowed_domains": [],
            "blocked_domains": ["csdn.net"],
        },
    )

    async def fake_html_engine(client, engine, query, max_results):
        return [
            SearchHit(title="Bad Blog", url="https://blog.csdn.net/article/123", snippet="copy"),
            SearchHit(title="Official Docs", url="https://docs.python.org/3/", snippet="official"),
        ]

    monkeypatch.setattr(ws_mod, "_search_html_engine", fake_html_engine)

    res = asyncio.run(WebSearchTool().aexecute({"query": "python docs", "provider": "ddg"}))
    assert not res.is_error
    assert "docs.python.org" in res.output
    assert "csdn.net" not in res.output

    # WebFetch must also block globally blocked domains in both check_permissions & aexecute.
    fetch_tool = WebFetchTool()
    monkeypatch.setattr(wf_mod, "check_ssrf_url", lambda url: None)
    perm_err = fetch_tool.check_permissions({"url": "https://blog.csdn.net/article/123"})
    assert perm_err is not None and "csdn.net" in perm_err
    fetch_res = asyncio.run(fetch_tool.aexecute({"url": "https://blog.csdn.net/article/123"}))
    assert fetch_res.is_error
    assert "csdn.net" in fetch_res.output


# ── 3. WebFetch lightweight model extraction ────────────────────────────────

def test_web_fetch_prompt_summarizer_and_fallbacks(monkeypatch) -> None:
    long_text = "Official Chongqing policy detail. " * 120  # > 1200 chars

    async def fake_fetch(url, *, timeout, max_bytes=wf_mod.MAX_DOWNLOAD_BYTES):
        return 200, url, "text/html; charset=utf-8", f"<html><body><p>{long_text}</p></body></html>", False

    monkeypatch.setattr(wf_mod, "check_ssrf_url", lambda url: None)
    monkeypatch.setattr(wf_mod, "_check_blocked_domain", lambda url: None)
    monkeypatch.setattr(wf_mod, "_fetch_with_limits", fake_fetch)
    monkeypatch.setattr(wf_mod, "_is_fetch_summarize_enabled", lambda: True)

    calls: list[tuple[str, str, int]] = []

    async def fake_summarizer(url: str, prompt: str, content: str) -> str:
        calls.append((url, prompt, len(content)))
        return "- 2026 base: 4409-22044\n- Source: [Policy](https://rlsbj.cq.gov.cn/2026)"

    tool = WebFetchTool()
    tool.set_summarizer(fake_summarizer)

    # 1) Long page + prompt triggers lightweight extraction
    res = asyncio.run(
        tool.aexecute({"url": "https://rlsbj.cq.gov.cn/2026", "prompt": "Extract 2026 base"})
    )
    assert not res.is_error
    assert len(calls) == 1
    assert "extracted via lightweight model" in res.output
    assert "4409-22044" in res.output

    # 2) Disabled via setting skips extraction
    monkeypatch.setattr(wf_mod, "_is_fetch_summarize_enabled", lambda: False)
    res_disabled = asyncio.run(
        tool.aexecute({"url": "https://rlsbj.cq.gov.cn/2026", "prompt": "Extract 2026 base"})
    )
    assert not res_disabled.is_error
    assert len(calls) == 1  # not called again
    assert "Official Chongqing policy detail." in res_disabled.output

    # 3) Summarizer failure falls back gracefully to normal Markdown output
    monkeypatch.setattr(wf_mod, "_is_fetch_summarize_enabled", lambda: True)

    async def failing_summarizer(url: str, prompt: str, content: str) -> str:
        raise RuntimeError("aux model offline")

    tool.set_summarizer(failing_summarizer)
    res_fallback = asyncio.run(
        tool.aexecute({"url": "https://rlsbj.cq.gov.cn/2026", "prompt": "Extract 2026 base"})
    )
    assert not res_fallback.is_error
    assert "Official Chongqing policy detail." in res_fallback.output


def test_agent_loop_wires_web_fetch_summarizer_and_records_aux_telemetry(monkeypatch) -> None:
    recorded_kwargs: dict[str, Any] = {}

    class StubAuxClient(LLMClient):
        provider_name = "stub"

        def chat(self, *, messages, system, tools, model, max_tokens=8192, on_text=None, reasoning_effort="medium"):
            recorded_kwargs["model"] = model
            recorded_kwargs["reasoning_effort"] = reasoning_effort
            recorded_kwargs["max_tokens"] = max_tokens
            return LLMResponse(
                text_blocks=["- Extracted key fact"],
                usage={"input_tokens": 300, "output_tokens": 40},
            )

    cfg = Config(model="main-model", aux_model="fast-aux-model")
    loop = AgentLoop(config=cfg, client=StubAuxClient(), sink=NullSink())

    wf_tool = loop.registry.get("web_fetch")
    assert wf_tool is not None
    assert getattr(wf_tool, "_summarizer", None) is not None

    out = asyncio.run(loop._summarize_web_fetch("https://example.com", "get facts", "hello " * 400))
    assert out == "- Extracted key fact"
    assert recorded_kwargs["model"] == "fast-aux-model"
    assert recorded_kwargs["reasoning_effort"] == "off"
    assert len(loop.telemetry.aux) == 1
    assert loop.telemetry.aux[0].kind == "web_fetch_extract"
    assert loop.telemetry.aux[0].input_tokens == 300
    assert loop.telemetry.aux[0].output_tokens == 40


# ── 4. Web Settings API (/api/settings/web-search & /test) ──────────────────

def test_web_search_settings_api_secure_persistence_and_test(tmp_path: Path, monkeypatch) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)
    # Clear any env vars that could interfere with source/configured checks
    for _, _, env_name in ws_mod.WEB_SEARCH_SECRET_SPECS:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    # Initial GET /api/settings includes web_search view
    r0 = client.get("/api/settings")
    assert r0.status_code == 200
    ws0 = r0.json()["web_search"]
    assert ws0["provider"] == "auto"
    assert ws0["fetch_summarize_enabled"] is True
    assert ws0["keys"]["exa_api_key"]["configured"] is False

    # Validation rejects bad provider or bad SearXNG URL
    assert client.post("/api/settings/web-search", json={"provider": "nonexistent"}).status_code == 400
    assert client.post("/api/settings/web-search", json={"searxng_url": "ftp://bad"}).status_code == 400

    # Save valid settings + secret API key
    secret_val = "exa-super-secret-value-9999"
    r1 = client.post(
        "/api/settings/web-search",
        json={
            "provider": "exa",
            "timeout_seconds": 22,
            "fetch_summarize_enabled": False,
            "allowed_domains": ["cq.gov.cn"],
            "blocked_domains": ["spam.net"],
            "keys": {"exa_api_key": secret_val},
        },
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    ws1 = body1["web_search"]
    assert ws1["provider"] == "exa"
    assert ws1["timeout_seconds"] == 22.0
    assert ws1["fetch_summarize_enabled"] is False
    assert ws1["allowed_domains"] == ["cq.gov.cn"]
    assert ws1["blocked_domains"] == ["spam.net"]
    assert ws1["keys"]["exa_api_key"]["configured"] is True
    assert ws1["keys"]["exa_api_key"]["preview"] == "exa-…9999"
    assert secret_val not in json.dumps(body1)

    # CRITICAL: settings.json must NOT contain plaintext API key
    raw_disk = settings_file.read_text(encoding="utf-8")
    assert secret_val not in raw_disk
    assert default_store().get("web_search:exa_api_key") == secret_val

    # Saving again with empty keys preserves existing secret
    r2 = client.post("/api/settings/web-search", json={"provider": "auto", "keys": {}})
    assert r2.status_code == 200
    assert r2.json()["web_search"]["keys"]["exa_api_key"]["configured"] is True

    # Clearing key removes it from secret_store
    r3 = client.post("/api/settings/web-search", json={"clear_keys": ["exa_api_key"]})
    assert r3.status_code == 200
    assert r3.json()["web_search"]["keys"]["exa_api_key"]["configured"] is False
    assert default_store().get("web_search:exa_api_key") is None

    # Test endpoint works with unsaved overrides (mocked backend)
    async def fake_exa_api(http_client, query, max_results, api_key, **kw):
        assert api_key == "unsaved-temp-key"
        return [SearchHit(title="Test Hit", url="https://docs.python.org/3/", snippet="ok")], ""

    monkeypatch.setattr(ws_mod, "_search_exa_api", fake_exa_api)
    r_test = client.post(
        "/api/settings/web-search/test",
        json={
            "provider": "exa",
            "query": "python docs",
            "keys": {"exa_api_key": "unsaved-temp-key"},
        },
    )
    assert r_test.status_code == 200
    rep = r_test.json()
    assert rep["ok"] is True
    assert rep["provider"] == "exa"
    assert isinstance(rep["latency_ms"], int)
    assert "docs.python.org" in rep["preview"]
    # Confirm unsaved key was NOT written to store
    assert default_store().get("web_search:exa_api_key") is None

    # Save DeepSeek Search API key and verify encrypted persistence
    ds_secret = "sk-deepseek-search-test-8888"
    r_ds = client.post(
        "/api/settings/web-search",
        json={"provider": "deepseek", "keys": {"deepseek_api_key": ds_secret}},
    )
    assert r_ds.status_code == 200
    ws_ds = r_ds.json()["web_search"]
    assert ws_ds["provider"] == "deepseek"
    assert ws_ds["keys"]["deepseek_api_key"]["configured"] is True
    assert ds_secret not in settings_file.read_text(encoding="utf-8")
    assert default_store().get("web_search:deepseek_api_key") == ds_secret


# ── 5. DeepSeek standalone Search & Fetch APIs ──────────────────────────────

def test_deepseek_search_backend_rerank_and_long_summary(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "rerank_score": 1.2,
                        "title": "Lower Ranked Page",
                        "url": "https://example.org/low",
                        "snippet": "short low snippet",
                        "summary": "lower summary text",
                    },
                    {
                        "rerank_score": 2.85,
                        "title": "Chongqing Official Notice 2026",
                        "url": "https://rlsbj.cq.gov.cn/zwgk/2026_notice.html",
                        "snippet": "short snippet",
                        "summary": "Detailed model-oriented summary: " + ("2026 base confirmed. " * 20),
                    },
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        ws_mod.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    monkeypatch.setenv("DEEPSEEK_SEARCH_API_KEY", "sk-ds-search-1234")

    res = asyncio.run(
        WebSearchTool().aexecute(
            {
                "query": "chongqing social security 2026",
                "provider": "deepseek",
                "allowed_domains": ["cq.gov.cn"],
            }
        )
    )
    assert not res.is_error
    assert captured["url"] == "https://api.deepseek.com/v1/tools/search"
    assert captured["auth"] == "Bearer sk-ds-search-1234"
    assert "site:cq.gov.cn" in captured["body"]["query"]
    assert captured["body"]["ori_question"] == "chongqing social security 2026"
    assert "via deepseek" in res.output
    assert "Chongqing Official Notice 2026" in res.output
    assert "Detailed model-oriented summary:" in res.output
    assert "example.org" not in res.output


def test_web_fetch_deepseek_cloud_fallback_on_antibot_and_http_error(monkeypatch) -> None:
    ds_calls: list[tuple[str, str]] = []

    async def fake_ds_fetch(url: str, *, api_key: str, timeout: float):
        ds_calls.append((url, api_key))
        return "Official Policy Page", "Clean Markdown content extracted by DeepSeek Fetch API."

    monkeypatch.setattr(wf_mod, "check_ssrf_url", lambda url: None)
    monkeypatch.setattr(wf_mod, "_check_blocked_domain", lambda url: None)
    monkeypatch.setattr(wf_mod, "_resolve_deepseek_fetch_key", lambda: "sk-ds-fetch-key")
    monkeypatch.setattr(wf_mod, "_fetch_via_deepseek", fake_ds_fetch)

    # 1) Local fetch hits Cloudflare / CAPTCHA challenge -> seamlessly falls back to DeepSeek Fetch
    async def fake_bot_gate(url, *, timeout, max_bytes=wf_mod.MAX_DOWNLOAD_BYTES):
        return 403, url, "text/html", "<html><body>Just a moment... Checking your browser before accessing</body></html>", False

    monkeypatch.setattr(wf_mod, "_fetch_with_limits", fake_bot_gate)
    res1 = asyncio.run(WebFetchTool().aexecute({"url": "https://gov.example.cn/policy"}))
    assert not res1.is_error
    assert "DeepSeek Fetch API fallback" in res1.output
    assert "# Official Policy Page" in res1.output
    assert "Clean Markdown content extracted by DeepSeek Fetch API." in res1.output
    assert len(ds_calls) == 1

    # 2) Local fetch raises ConnectError -> falls back to DeepSeek Fetch
    async def fake_conn_err(url, *, timeout, max_bytes=wf_mod.MAX_DOWNLOAD_BYTES):
        raise httpx.ConnectError("connection reset")

    monkeypatch.setattr(wf_mod, "_fetch_with_limits", fake_conn_err)
    res2 = asyncio.run(WebFetchTool().aexecute({"url": "https://gov.example.cn/policy2"}))
    assert not res2.is_error
    assert "DeepSeek Fetch API fallback" in res2.output
    assert len(ds_calls) == 2

    # 3) Blocked domain must NEVER reach DeepSeek Fetch API
    monkeypatch.setattr(wf_mod, "_check_blocked_domain", lambda url: "blocked domain 'evil.test'")
    res3 = asyncio.run(WebFetchTool().aexecute({"url": "https://evil.test/secret"}))
    assert res3.is_error
    assert len(ds_calls) == 2
