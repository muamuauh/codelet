"""Unit tests for the 6 core tools (P1)."""
from __future__ import annotations

from pathlib import Path

import pytest

from codelet.tools.base import Tool, ToolRegistry, ToolResult
from codelet.tools.bash_tool import BashTool
from codelet.tools.file_edit import FileEditTool
from codelet.tools.file_read import FileReadTool
from codelet.tools.file_write import FileWriteTool
from codelet.tools.glob_tool import GlobTool
from codelet.tools.grep_tool import GrepTool


# ---------- Registry ----------

def test_default_registry_has_eight_tools():
    reg = ToolRegistry.default()
    expected = {
        "bash", "read_file", "write_file", "edit_file",
        "glob", "grep", "web_fetch", "web_search",
    }
    assert set(reg.names()) == expected


def test_api_schemas_match_tools():
    reg = ToolRegistry.default()
    schemas = reg.api_schemas()
    assert len(schemas) == 8
    for s in schemas:
        assert {"name", "description", "input_schema"} <= s.keys()


# ---------- Bash ----------

def test_bash_blocks_dangerous_pattern():
    tool = BashTool()
    denial = tool.check_permissions({"command": "rm -rf /"})
    assert denial is not None
    assert "dangerous" in denial.lower()


def test_bash_allows_safe_command():
    tool = BashTool()
    assert tool.check_permissions({"command": "echo hello"}) is None


def test_bash_executes_echo():
    tool = BashTool()
    result = tool.execute({"command": "echo hello-mini"})
    assert not result.is_error
    assert "hello-mini" in result.output


def test_bash_empty_command():
    result = BashTool().execute({"command": "  "})
    assert result.is_error


# ---------- FileRead / Write / Edit ----------

def test_read_write_edit_round_trip(tmp_path: Path):
    f = tmp_path / "demo.txt"

    write = FileWriteTool().execute({"path": str(f), "content": "alpha\nbeta\ngamma\n"})
    assert not write.is_error
    assert f.read_text() == "alpha\nbeta\ngamma\n"

    read = FileReadTool().execute({"path": str(f)})
    assert "alpha" in read.output and "beta" in read.output

    edit = FileEditTool().execute({
        "path": str(f),
        "old_string": "beta",
        "new_string": "BETA",
    })
    assert not edit.is_error
    assert "BETA" in f.read_text()


def test_read_missing_file(tmp_path: Path):
    result = FileReadTool().execute({"path": str(tmp_path / "nope")})
    assert result.is_error


def test_edit_requires_unique_match(tmp_path: Path):
    f = tmp_path / "dup.txt"
    f.write_text("foo\nfoo\n")
    result = FileEditTool().execute({"path": str(f), "old_string": "foo", "new_string": "bar"})
    assert result.is_error
    assert "unique" in result.output.lower()


# ---------- Glob / Grep ----------

def test_glob_finds_python_file(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.py").write_text("y = 2\n")

    result = GlobTool().execute({"pattern": "*.py", "directory": str(tmp_path)})
    assert not result.is_error
    assert "a.py" in result.output
    assert "b.py" in result.output


def test_grep_finds_pattern(tmp_path: Path):
    f = tmp_path / "log.txt"
    f.write_text("nothing\nERROR: boom\nok\n")
    result = GrepTool().execute({"pattern": r"ERROR", "path": str(tmp_path)})
    assert not result.is_error
    assert "boom" in result.output


def test_file_read_utf8_chinese_and_default_pagination(tmp_path: Path):
    from codelet.tools.file_read import DEFAULT_READ_LINES

    # UTF-8 Chinese text (with BOM) must never turn into mojibake on Windows
    zh_file = tmp_path / "cn.md"
    zh_file.write_bytes("中文标题：上下文优化方案\n第二行测试\n".encode("utf-8-sig"))
    r = FileReadTool().execute({"path": str(zh_file)})
    assert not r.is_error
    assert "中文标题：上下文优化方案" in r.output
    assert "\ufeff" not in r.output

    # Large file without explicit `limit` defaults to DEFAULT_READ_LINES + pagination hint
    big = tmp_path / "big.txt"
    big.write_text("\n".join(f"line-{i}" for i in range(1, DEFAULT_READ_LINES + 120)) + "\n", encoding="utf-8")
    r_big = FileReadTool().execute({"path": str(big)})
    assert not r_big.is_error
    assert f"line-{DEFAULT_READ_LINES}" in r_big.output
    assert f"line-{DEFAULT_READ_LINES + 1}" not in r_big.output
    assert f"offset={DEFAULT_READ_LINES + 1}" in r_big.output

    # Explicit offset + limit reads the next slice cleanly
    r_next = FileReadTool().execute({"path": str(big), "offset": DEFAULT_READ_LINES + 1, "limit": 20})
    assert f"line-{DEFAULT_READ_LINES + 1}" in r_next.output
    assert f"line-{DEFAULT_READ_LINES + 20}" in r_next.output


def test_clean_shell_output_and_bash_tail_biased_cap():
    from codelet.agent_loop import AgentLoop
    from codelet.config import Config
    from codelet.llm.base import LLMClient, LLMResponse
    from codelet.tools.bash_tool import clean_shell_output

    raw = "downloading 10%\rdownloading 50%\rdownloading 100%\r\n\r\n\r\n\r\n\r\nDONE"
    cleaned = clean_shell_output(raw)
    assert cleaned == "downloading 100%\n\n\nDONE"

    class _Dummy(LLMClient):
        def chat(self, **kw):
            return LLMResponse()

    agent = AgentLoop(config=Config(max_output_chars=1_000), client=_Dummy())
    big_log = ("H" * 2_000) + ("T" * 2_000)
    capped = agent._cap_output("call-1", big_log, tool_name="bash")
    # 25% head (250 H's) + 75% tail (750 T's)
    assert capped.startswith("H" * 250 + "\n\n[...")
    assert capped.endswith("T" * 750)
