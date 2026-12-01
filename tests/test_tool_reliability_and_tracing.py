"""Regression tests for tool reliability fixes and failure-attribution tracing."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

from rich.console import Console

from codelet.config import Config
from codelet.llm.base import LLMClient, LLMResponse
from codelet.plugins.builtin.memory import MAX_DESCRIPTION, MemoryStore, MemoryTool
from codelet.subagent.runner import SubAgentSession, SubAgentSpec
from codelet.tools.base import ToolRegistry
from codelet.tools.bash_tool import is_read_only_command
from codelet.tools.file_edit import FileEditTool
from codelet.trajectory import (
    Trajectory,
    classify_tool_error,
    record_tool_failure,
)
from evals.trajectory_metrics import aggregate, metrics, summarize_tool_errors_log


class _UnicodeClient(LLMClient):
    provider_name = "abstract"

    def chat(self, *, messages, system, tools, model, max_tokens=8192, **kw) -> LLMResponse:
        return LLMResponse(text_blocks=["结果包含非法替代符 \ufffd 和 emoji 🚀"])


class _StrictGbkStream(io.StringIO):
    """Simulates a Windows GBK stdout pipe that blows up on \\ufffd or emoji."""

    def write(self, s: str) -> int:
        s.encode("gbk")  # raises UnicodeEncodeError on \ufffd / emoji
        return super().write(s)


def test_subagent_does_not_crash_on_gbk_console_with_replacement_char():
    # Regression: previously SubAgentSession defaulted to RichSink(self._console),
    # crashing with UnicodeEncodeError ('gbk' codec can't encode '\ufffd').
    strict_console = Console(file=_StrictGbkStream(), force_terminal=False)
    session = SubAgentSession(
        parent_config=Config(stream=False),
        parent_registry=ToolRegistry(),
        client=_UnicodeClient(),
        parent_depth=0,
        console=strict_console,
    )
    res = asyncio.run(session.run(SubAgentSpec(prompt="check", description="check", agent_type="explore")))
    assert "\ufffd" in res.summary
    assert "🚀" in res.summary


def test_memory_soft_trims_slight_description_overrun(tmp_path: Path):
    store = MemoryStore({"project": tmp_path / "proj", "user": tmp_path / "user"})
    tool = MemoryTool(store)

    desc_165 = "User decided that all plugin settings should be managed via the settings UI rather than editing dotenv files manually except for hard safety account locks"
    assert MAX_DESCRIPTION < len(desc_165) <= MAX_DESCRIPTION + 40

    res = tool.execute({
        "action": "write",
        "key": "settings-policy",
        "type": "feedback",
        "description": desc_165,
        "content": "Full rationale lives here.",
    })
    assert not res.is_error
    saved = store.find("settings-policy")
    assert saved is not None
    assert len(saved.description) <= MAX_DESCRIPTION
    assert saved.description.endswith("…")


def test_edit_file_returns_closest_match_hint_on_miss(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "sample.py"
    target.write_text(
        "def compute(x):\n"
        "    total = x + 1\n"
        "    return total * 2\n",
        encoding="utf-8",
    )
    res = FileEditTool().execute({
        "path": "sample.py",
        "old_string": "def compute(x):\n    total = x + 2\n    return total * 2",
        "new_string": "def compute(x):\n    return x * 3",
    })
    assert res.is_error
    assert "old_string not found in file" in res.output
    assert "Closest match (lines 1-3" in res.output
    assert "total = x + 1" in res.output


def test_bash_read_only_allows_safe_pipelines_and_blocks_mutations():
    assert is_read_only_command("Get-Command conda | Select-Object -First 5") is True
    assert is_read_only_command("rg -n foo src | head -n 20") is True
    assert is_read_only_command("git status --short | wc -l") is True

    assert is_read_only_command("cat a.txt > b.txt") is False
    assert is_read_only_command("ls; rm -rf tmp") is False
    assert is_read_only_command("rg foo src | rm -rf tmp") is False
    assert is_read_only_command("ls && echo done") is False
    assert is_read_only_command("echo $(whoami)") is False


def test_tool_error_classification_logging_and_summary(tmp_path: Path):
    assert classify_tool_error("task", "error", "Tool raised: 'gbk' codec can't encode") == "tool_exception"
    assert classify_tool_error("edit_file", "error", "Error: old_string not found in file") == "edit_mismatch"
    assert classify_tool_error("bash", "error", "Error: command timed out after 120s") == "timeout"
    assert classify_tool_error("bash", "error", "STDERR:\nParserError: unexpected token") == "env"
    assert classify_tool_error("bash", "readonly_blocked", "Blocked: read-only") == "readonly_blocked"
    assert classify_tool_error("memory", "error", "Error: description is 200 chars; keep it under 150") == "validation"

    log_file = tmp_path / "tool_errors.jsonl"
    row = record_tool_failure(
        tool="task",
        outcome="error",
        output="Tool raised: crash with sk-1234567890abcdefghijklmnop",
        tool_input={"prompt": "test"},
        latency_ms=12.5,
        model="test-model",
        workspace=str(tmp_path),
        agent="main",
        log_path=log_file,
    )
    assert row is not None
    assert "[REDACTED]" in row["output"]
    assert row["error_kind"] == "tool_exception"

    record_tool_failure(
        tool="edit_file",
        outcome="error",
        output="Error: old_string not found in file",
        tool_input={"path": "a.py"},
        log_path=log_file,
    )

    summary = summarize_tool_errors_log(log_file)
    assert summary["total"] == 2
    assert summary["by_tool"] == {"task": 1, "edit_file": 1}
    assert summary["by_kind"] == {"tool_exception": 1, "edit_mismatch": 1}


def test_trajectory_metrics_surfaces_per_tool_and_subagent_failures(tmp_path: Path):
    t = Trajectory(tmp_path / "run.jsonl")
    t.next_step()
    t.record("llm_call", latency_ms=100, stop_reason="tool_use", usage={"input_tokens": 100, "output_tokens": 20})
    t.record("tool_call", tool_use_id="1", name="edit_file", input={"path": "a.py"},
             outcome="error", is_error=True, output="Error: old_string not found in file", latency_ms=5)
    t.record("tool_call", tool_use_id="2", name="bash", input={"command": "pytest -q"},
             outcome="error", is_error=True, output="1 failed", latency_ms=10)

    sub = t.child("sub1:explore")
    sub.next_step()
    sub.record("tool_call", tool_use_id="3", name="read_file", input={"path": "missing.py"},
               outcome="error", is_error=True, output="Error: file not found", latency_ms=2)

    m = metrics(t.events, agent="main")
    # pytest repro failure is excluded from errors_by_tool; edit_file miss is counted
    assert m["errors_by_tool"] == {"edit_file": 1}
    assert m["error_taxonomy"] == {"edit_mismatch": 1}
    # Subagent failure is surfaced even under default agent="main"
    assert m["subagent_tool_errors"] == {"read_file": 1}

    agg = aggregate([m])
    assert agg["errors_by_tool"] == {"edit_file": 1}
    assert agg["error_taxonomy"] == {"edit_mismatch": 1}
    assert agg["subagent_tool_errors"] == {"read_file": 1}
