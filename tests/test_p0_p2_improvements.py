"""Regression & unit tests for P0-P2 improvements:
  - Native web_search tool (API backends + multi-engine fallback + redirect unwrapping)
  - Upgraded web_fetch (Markdown link preservation, bot-gate detection, stream byte cap)
  - LLM exponential retry for APIConnectionError / RemoteProtocolError
  - SubAgent environment injection, soft wall-clock timeout, and partial-progress recovery
  - Native .docx / .xlsx reading in FileReadTool + builtin office-docs skill
  - Workspace isolation for evolve/experience/memory plugins (no cross-repo leakage)
  - Upgraded StuckDetector (search-engine scrape loop & anti-bot challenge detection)
"""
from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from codelet import workspace as _ws
from codelet.autonomy.advisor import StuckDetector
from codelet.config import Config
from codelet.events import RecordingSink
from codelet.harness_surface import DEFAULT_SURFACE
from codelet.llm.base import LLMResponse, ToolCall
from codelet.llm.failures import ModelFailure
from codelet.llm.invocation import invoke_model
from codelet.plugins.base import PluginContext
from codelet.plugins.builtin.evolve import EvolvePlugin
from codelet.plugins.builtin.memory import MemoryPlugin
from codelet.skills.loader import load_skills
from codelet.subagent.runner import SubAgentSession, SubAgentSpec, _build_subagent_prompt
from codelet.tools.base import ToolRegistry
from codelet.tools.file_read import FileReadTool
from codelet.tools.web_fetch import (
    WebFetchTool,
    _TextExtractor,
    detect_bot_challenge,
)
from codelet.tools.web_search import (
    WebSearchTool,
    _build_query,
    _parse_ddg_html,
    _parse_so360_html,
    _parse_yahoo_html,
    _parse_yahoo_jp_html,
    _unwrap_redirect_url,
)


# ── P0-1: web_search & web_fetch ─────────────────────────────────────────────

def test_web_search_registered_and_protected():
    reg = ToolRegistry.default()
    tool = reg.get("web_search")
    assert tool is not None
    assert tool.read_only is True
    assert "web_search" in DEFAULT_SURFACE.protected_tools


def test_web_search_query_and_redirect_helpers():
    assert _build_query("重庆社保基数", "rlsbj.cq.gov.cn") == "site:rlsbj.cq.gov.cn 重庆社保基数"
    assert _build_query("site:cq.gov.cn 缴费基数", "cq.gov.cn") == "site:cq.gov.cn 缴费基数"

    assert _unwrap_redirect_url("//duckduckgo.com/l/?uddg=https%3A%2F%2Frlsbj.cq.gov.cn%2Fabc") == "https://rlsbj.cq.gov.cn/abc"
    assert _unwrap_redirect_url("https://r.search.yahoo.com/_ylt=abc/RU=https%3a%2f%2fwww.cqgjj.cn%2f3533.htm/RK=2/RS=xyz") == "https://www.cqgjj.cn/3533.htm"
    assert _unwrap_redirect_url("https://www.so.com/link?url=https%3A%2F%2Fwww.gov.cn%2Ftest") == "https://www.gov.cn/test"


def test_web_search_html_parsers():
    ddg_html = (
        '<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Frlsbj.cq.gov.cn%2F2026.html">'
        '重庆2026社保基数通知</a><a class="result__snippet">上限22765元，下限4553元</a></div></div>'
    )
    ddg_hits = _parse_ddg_html(ddg_html, 5)
    assert len(ddg_hits) == 1
    assert ddg_hits[0].url == "https://rlsbj.cq.gov.cn/2026.html"
    assert "22765" in ddg_hits[0].snippet

    yjp_html = (
        '<a href="https://www.cqgjj.cn/zwgk/3533.htm">国务院修改住房公积金管理条例</a>'
        '<span>2026年9月20日施行</span><a href="https://search.yahoo.co.jp/help">Help</a>'
    )
    yjp_hits = _parse_yahoo_jp_html(yjp_html, 5)
    assert len(yjp_hits) == 1
    assert yjp_hits[0].url == "https://www.cqgjj.cn/zwgk/3533.htm"

    yus_html = (
        '<div class="dd algo"><a href="https://r.search.yahoo.com/RU=https%3a%2f%2fwww.court.gov.cn%2fa.html/RK=2/RS=1">'
        '最高法劳动争议司法解释二</a><p>不缴纳社保约定无效</p></div></div>'
    )
    yus_hits = _parse_yahoo_html(yus_html, 5)
    assert len(yus_hits) == 1
    assert yus_hits[0].url == "https://www.court.gov.cn/a.html"

    so_html = (
        '<li class="res-list"><h3><a href="https://www.so.com/link?m=1" data-mdurl="https://www.cqrb.cn/news/1.html">'
        '重庆公布2025年社保缴费基数</a></h3><p class="res-desc">上限22017元、下限4404元</p></li>'
    )
    so_hits = _parse_so360_html(so_html, 5)
    assert len(so_hits) == 1
    assert so_hits[0].url == "https://www.cqrb.cn/news/1.html"


@pytest.mark.asyncio
async def test_web_search_falls_back_past_captcha(monkeypatch):
    monkeypatch.delenv("BOCHA_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)
    monkeypatch.setattr("codelet.tools.web_search._load_web_search_settings", lambda: {})
    monkeypatch.setattr("codelet.tools.web_search._resolve_credential", lambda *a, **k: "")

    called_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, text: str):
            self.status_code = status_code
            self.text = text

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url: str, **kwargs):
            called_urls.append(url)
            if "duckduckgo.com" in url:
                return _FakeResp(202, "<html><body>Bots use DuckDuckGo too. Select all squares containing a duck.</body></html>")
            if "yahoo.co.jp" in url:
                return _FakeResp(
                    200,
                    '<a href="https://rlsbj.cq.gov.cn/2026.html">重庆2026社保缴费基数通知</a><span>上限22765元</span>',
                )
            return _FakeResp(500, "")

    monkeypatch.setattr("codelet.tools.web_search.httpx.AsyncClient", _FakeClient)
    res = await WebSearchTool().aexecute({"query": "重庆 2026 社保基数"})
    assert not res.is_error
    assert "via yahoo_jp" in res.output
    assert "https://rlsbj.cq.gov.cn/2026.html" in res.output
    assert len(called_urls) == 2


def test_web_fetch_markdown_preserves_links_and_bot_detection():
    html = (
        "<html><body><h1>政策公告</h1>"
        "<p>详见 <a href='/zwgk/3533.htm'>住房公积金条例修订</a> 与 "
        "<a href='javascript:void(0)'>忽略脚本</a>。</p></body></html>"
    )
    ext_md = _TextExtractor(base_url="https://www.cqgjj.cn/info/list", keep_links=True)
    ext_md.feed(html)
    md = ext_md.text()
    assert "# 政策公告" in md
    assert "[住房公积金条例修订](https://www.cqgjj.cn/zwgk/3533.htm)" in md
    assert "javascript:void" not in md

    ext_txt = _TextExtractor(base_url="https://www.cqgjj.cn/info/list", keep_links=False)
    ext_txt.feed(html)
    assert "https://www.cqgjj.cn/zwgk/3533.htm" not in ext_txt.text()

    assert detect_bot_challenge(200, "安全验证码 - 独立验证") is not None
    assert detect_bot_challenge(403, "Confirm you're not a robot") is not None
    assert detect_bot_challenge(429, "slow down") is not None
    assert detect_bot_challenge(200, "这是一篇正常的长文章，讨论网站如何部署安全验证码机制。" + "正文内容。" * 600) is None


@pytest.mark.asyncio
async def test_web_fetch_caps_download_and_blocks_captcha(monkeypatch):
    monkeypatch.setattr("codelet.tools.web_fetch.check_ssrf_url", lambda url: None)

    async def _fake_fetch_captcha(url, *, timeout, max_bytes=1024):
        return 200, url, "text/html; charset=utf-8", "<html><title>安全验证码-独立验证</title><body>请完成验证</body></html>", False

    monkeypatch.setattr("codelet.tools.web_fetch._fetch_with_limits", _fake_fetch_captcha)
    res_gate = await WebFetchTool().aexecute({"url": "https://www.baidu.com/s?wd=test"})
    assert res_gate.is_error
    assert "web_search" in res_gate.output

    async def _fake_fetch_capped(url, *, timeout, max_bytes=1024):
        return 200, url, "text/html; charset=utf-8", "<html><body><a href='/doc'>公告全文</a></body></html>", True

    monkeypatch.setattr("codelet.tools.web_fetch._fetch_with_limits", _fake_fetch_capped)
    res_ok = await WebFetchTool().aexecute({"url": "https://www.cqgjj.cn/"})
    assert not res_ok.is_error
    assert "[公告全文](https://www.cqgjj.cn/doc)" in res_ok.output
    assert "download capped" in res_ok.output


# ── P0-2: LLM retry & SubAgent resilience ────────────────────────────────────

class _APIConnectionError(Exception):
    pass


_APIConnectionError.__name__ = "APIConnectionError"


def test_model_failure_retries_connection_drops_but_not_ambiguous_read_timeout():
    assert ModelFailure(_APIConnectionError("Connection error.")).retry_delay == 1.0
    assert ModelFailure(httpx.RemoteProtocolError("peer closed")).retry_delay == 1.0
    assert ModelFailure(ConnectionResetError("reset")).retry_delay == 1.0
    # Must NOT retry if partial text was already emitted, or on ReadTimeout.
    assert ModelFailure(_APIConnectionError("Connection error."), emitted=True).retry_delay is None
    assert ModelFailure(httpx.ReadTimeout("ambiguous")).retry_delay is None


@pytest.mark.asyncio
async def test_invoke_model_retries_up_to_three_times_with_backoff(monkeypatch):
    sleeps: list[float] = []

    async def _fake_sleep(d: float) -> None:
        sleeps.append(d)

    monkeypatch.setattr("codelet.llm.invocation.asyncio.sleep", _fake_sleep)
    attempts = 0

    def chat(*callbacks):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise _APIConnectionError("Connection error.")
        return LLMResponse(text_blocks=["recovered"])

    sink = RecordingSink()
    resp, _ = await invoke_model(chat, sink, streaming=False, wait_first=lambda q: q.get())
    assert resp.text_blocks == ["recovered"]
    assert attempts == 3
    assert sleeps == [1.0, 2.0]


def test_subagent_prompt_includes_environment_section():
    prompt = _build_subagent_prompt(
        agent_type="researcher",
        registry=ToolRegistry.default(),
        skill_index=None,
    )
    assert "## Environment" in prompt
    assert "OS / shell:" in prompt
    assert "web_search" in prompt


@pytest.mark.asyncio
async def test_subagent_recovers_partial_findings_on_api_error_and_timeout(monkeypatch):
    monkeypatch.setattr("codelet.llm.invocation.asyncio.sleep", lambda _: asyncio.sleep(0))

    # 1) Fails mid-run with APIConnectionError after 1 successful tool round -> recovers findings!
    turn = {"n": 0}

    class _FlakyClient:
        def chat(self, *, messages, system, tools, **kwargs):
            turn["n"] += 1
            if turn["n"] == 1:
                tc = ToolCall(id="c1", name="echo_tool", input={"q": "cq"})
                return LLMResponse(
                    text_blocks=["已查到重庆2026社保基数上限22765元"],
                    tool_calls=[tc],
                    raw_content=[
                        {"type": "text", "text": "已查到重庆2026社保基数上限22765元"},
                        {"type": "tool_use", "id": "c1", "name": "echo_tool", "input": {"q": "cq"}},
                    ],
                )
            raise _APIConnectionError("Connection error.")

    from codelet.tools.base import Tool, ToolResult

    class _EchoTool(Tool):
        read_only = True
        name = "echo_tool"
        description = "echo"
        input_schema = {"type": "object", "properties": {"q": {"type": "string"}}}

        def execute(self, params):
            return ToolResult(output="渝人社规〔2026〕18号：上限22765元，下限4553元，链接 https://rlsbj.cq.gov.cn/18.html")

    reg = ToolRegistry()
    reg.register(_EchoTool())
    sess = SubAgentSession(
        parent_config=Config(subagent_max_turns=5, subagent_timeout_seconds=30.0),
        parent_registry=reg,
        client=_FlakyClient(),
        parent_depth=0,
    )
    res = await sess.run(SubAgentSpec(description="cq research", prompt="查重庆基数"))
    assert res.error is not None
    assert "22765" in res.summary
    assert "https://rlsbj.cq.gov.cn/18.html" in res.summary

    # 2) Soft wall-clock timeout -> returns gracefully instead of hanging forever.
    class _SlowClient:
        def chat(self, *, messages, system, tools, **kwargs):
            import time
            time.sleep(0.4)
            return LLMResponse(text_blocks=["late"])

    sess_to = SubAgentSession(
        parent_config=Config(subagent_max_turns=5, subagent_timeout_seconds=0.05),
        parent_registry=reg,
        client=_SlowClient(),
        parent_depth=0,
    )
    res_to = await sess_to.run(SubAgentSpec(description="slow", prompt="hi", timeout_seconds=0.05))
    assert res_to.timed_out is True
    assert "timeout" in res_to.summary.lower()


# ── P1-3: Native .docx / .xlsx read_file & builtin office-docs skill ─────────

def _make_sample_docx(path: Path) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<w:body>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>2.4 重庆专项</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>参考官方链接：</w:t></w:r>'
        '<w:hyperlink r:id="rId9"><w:r><w:t>重庆公积金</w:t></w:r></w:hyperlink></w:p>'
        '<w:tbl>'
        '<w:tr><w:tc><w:p><w:r><w:t>险种</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>比例</w:t></w:r></w:p></w:tc></w:tr>'
        '<w:tr><w:tc><w:p><w:r><w:t>养老保险</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>16%</w:t></w:r></w:p></w:tc></w:tr>'
        '</w:tbl>'
        '</w:body></w:document>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
        'Target="https://www.cqgjj.cn" TargetMode="External"/>'
        '</Relationships>'
    )
    comments_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment w:id="0" w:author="Reviewer"><w:p><w:r><w:t>核实2026基数</w:t></w:r></w:p></w:comment>'
        '</w:comments>'
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", doc_xml)
        z.writestr("word/_rels/document.xml.rels", rels_xml)
        z.writestr("word/comments.xml", comments_xml)


def _make_sample_xlsx(path: Path) -> None:
    wb = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="重庆" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    ss = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<si><t>文号</t></si><si><t>渝人社发〔2021〕67号</t></si></sst>'
    )
    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>序号</t></is></c><c r="C1" t="s"><v>0</v></c></row>'
        '<row r="2"><c r="A2"><v>1</v></c><c r="C2" t="s"><v>1</v></c></row>'
        '</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/sharedStrings.xml", ss)
        z.writestr("xl/worksheets/sheet1.xml", sheet1)


def test_file_read_natively_parses_docx_and_xlsx(tmp_path):
    docx_path = tmp_path / "draft.docx"
    xlsx_path = tmp_path / "laws.xlsx"
    _make_sample_docx(docx_path)
    _make_sample_xlsx(xlsx_path)

    reader = FileReadTool()
    with _ws.use(tmp_path):
        res_docx = reader.execute({"path": "draft.docx"})
        assert not res_docx.is_error
        assert "# 2.4 重庆专项" in res_docx.output
        assert "[重庆公积金](https://www.cqgjj.cn)" in res_docx.output
        assert "| 养老保险 | 16% |" in res_docx.output
        assert "核实2026基数" in res_docx.output

        res_xlsx = reader.execute({"path": "laws.xlsx"})
        assert not res_xlsx.is_error
        assert "## Sheet: 重庆" in res_xlsx.output
        # Column B was empty -> preserved column alignment for Column C
        assert "| 1 |  | 渝人社发〔2021〕67号 |" in res_xlsx.output


def test_builtin_office_docs_skill_discovered(tmp_path):
    idx = load_skills(project_dir=tmp_path, user_dir=tmp_path / "u")
    skill = idx.get("office-docs")
    assert skill is not None
    assert "read_file" in skill.body
    assert "web_search" in skill.body


# ── P1-4 & P2-5: Workspace isolation & upgraded StuckDetector ────────────────

def test_evolve_and_memory_plugins_isolate_by_active_workspace(tmp_path, monkeypatch):
    repo_a = tmp_path / "quant-agent"
    repo_b = tmp_path / "shebao-report"
    user_exp = tmp_path / "user_exp"
    user_mem = tmp_path / "user_mem"
    for d in (
        repo_a / ".codelet" / "evolved",
        repo_a / ".codelet" / "experience",
        repo_a / ".codelet" / "memory",
        repo_b,
        user_exp,
        user_mem,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Plant project-scoped evolved tool, dom experience, and project memory in repo_a.
    (repo_a / ".codelet" / "evolved" / "qtagent_only.py").write_text(
        "from codelet.tools.base import Tool, ToolResult\n"
        "class QTool(Tool):\n"
        "    name = 'qtagent_only'\n"
        "    description = 'only for quant-agent'\n"
        "    input_schema = {'type': 'object', 'properties': {}}\n"
        "    def execute(self, params): return ToolResult(output='ok')\n"
        "class _P:\n"
        "    name = 'evolved:qtagent_only'\n"
        "    def setup(self, ctx): ctx.register_tool(QTool())\n"
        "PLUGIN = _P()\n",
        encoding="utf-8",
    )
    (repo_a / ".codelet" / "experience" / "quant-only.md").write_text(
        "---\nkey: quant-only\nscope: dom\ncategory: coding\nconfidence: high\ncue: quant-agent only cue\nupdated: 2026-12-22\n---\n\n## Lesson\nUse qtf.\n\n## Evidence\ntest\n",
        encoding="utf-8",
    )
    (repo_a / ".codelet" / "memory" / "quant-mem.md").write_text(
        "---\nkey: quant-mem\ntype: project\ndescription: quant-agent private memory\n---\nsecret quant note\n",
        encoding="utf-8",
    )

    # Simulate process startup cwd = repo_a, while active session workspace = repo_b.
    monkeypatch.chdir(repo_a)
    with _ws.use(repo_b):
        reg_b = ToolRegistry()
        ctx_b = PluginContext(
            registry=reg_b,
            config={"user_experience_dir": str(user_exp), "user_dir": str(user_mem)},
            host=SimpleNamespace(workspace=str(repo_b)),
        )
        EvolvePlugin().setup(ctx_b)
        MemoryPlugin().setup(ctx_b)
        assert reg_b.get("qtagent_only") is None
        joined_prompts = "\n".join(ctx_b.prompt_sections)
        assert "quant-only" not in joined_prompts
        assert "quant-mem" not in joined_prompts

    # In repo_a workspace, repo_a's own tools/experience/memory DO load.
    with _ws.use(repo_a):
        reg_a = ToolRegistry()
        ctx_a = PluginContext(
            registry=reg_a,
            config={"user_experience_dir": str(user_exp), "user_dir": str(user_mem)},
            host=SimpleNamespace(workspace=str(repo_a)),
        )
        EvolvePlugin().setup(ctx_a)
        MemoryPlugin().setup(ctx_a)
        assert reg_a.get("qtagent_only") is not None
        joined_prompts_a = "\n".join(ctx_a.prompt_sections)
        assert "quant-only" in joined_prompts_a
        assert "quant-mem" in joined_prompts_a


def test_stuck_detector_catches_search_scraping_and_anti_bot_loops():
    det = StuckDetector(threshold=3)

    # 1) Two consecutive search-engine scrapes trigger immediate intervention even if HTTP 200.
    assert det.observe("web_fetch", {"url": "https://www.bing.com/search?q=a"}, is_error=False) is None
    hit = det.observe("web_fetch", {"url": "https://www.so.com/s?q=b"}, is_error=False)
    assert hit is not None
    assert hit["kind"] == "search_scrape_loop"
    assert "web_search" in hit["directive"]

    # 2) Three anti-bot/CAPTCHA outputs in a row trigger anti_bot_loop even when is_error=False.
    det.reset(threshold=3)
    assert det.observe("web_fetch", {"url": "https://example.com/1"}, is_error=False, output_text="安全验证码-独立验证") is None
    assert det.observe("web_fetch", {"url": "https://example.com/2"}, is_error=False, output_text="Confirm you're not a robot") is None
    hit2 = det.observe("web_fetch", {"url": "https://example.com/3"}, is_error=False, output_text="unusual traffic from your network")
    assert hit2 is not None
    assert hit2["kind"] == "anti_bot_loop"
