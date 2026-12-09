"""Per-agent workspaces: file tools, shell commands and project lookups follow
the agent's own workspace, not the process cwd -- even for concurrent turns."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from codelet import workspace as ws
from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode, SandboxConfig
from codelet.events import NullSink
from codelet.llm.base import LLMClient, LLMResponse, ToolCall
from codelet.tools.base import ToolRegistry


class _Script(LLMClient):
    """Turn 1: read notes.txt + run a shell `echo` of the cwd; turn 2: finish."""

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, **kw: Any) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            calls = [ToolCall(id="r", name="read_file", input={"path": "notes.txt"}),
                     ToolCall(id="b", name="bash", input={"command": "python -c \"import os;print(os.getcwd())\""})]
            return LLMResponse(text_blocks=[], tool_calls=calls, stop_reason="tool_use",
                               raw_content=[{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls])
        return LLMResponse(text_blocks=["done"], raw_content=[{"type": "text", "text": "done"}], stop_reason="end_turn")


def _results(agent: AgentLoop) -> dict[str, str]:
    out = {}
    for m in agent.context.messages:
        if isinstance(m["content"], list):
            for b in m["content"]:
                if b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = b["content"]
    return out


def test_resolve_and_use():
    with ws.use("C:/" if os.name == "nt" else "/tmp"):
        assert ws.resolve("x.txt").parent == ws.current()
        assert ws.resolve(Path.home()) == Path.home()
    assert ws.current() == Path(os.getcwd())


def test_concurrent_agents_stay_in_their_own_workspaces(tmp_path, monkeypatch):
    a, b, elsewhere = tmp_path / "proj_a", tmp_path / "proj_b", tmp_path / "elsewhere"
    for d, text in ((a, "notes of A"), (b, "notes of B"), (elsewhere, "WRONG")):
        d.mkdir()
        (d / "notes.txt").write_text(text, encoding="utf-8")
    monkeypatch.chdir(elsewhere)                       # the process cwd must not matter

    def mk(w: Path) -> AgentLoop:
        return AgentLoop(
            config=Config(permission_mode=PermissionMode.AUTO, sandbox=SandboxConfig(mode="off")),
            registry=ToolRegistry.default(),
            client=_Script(),
            sink=NullSink(),
            workspace=w,
        )

    agent_a, agent_b = mk(a), mk(b)

    async def both() -> None:
        await asyncio.gather(agent_a.run_async("go"), agent_b.run_async("go"))

    asyncio.run(both())
    ra, rb = _results(agent_a), _results(agent_b)
    assert "notes of A" in ra["r"] and "notes of B" in rb["r"]
    assert str(a) in ra["b"] and str(b) in rb["b"]
    assert Path(os.getcwd()) == elsewhere              # nobody chdir'ed the process


def test_agent_picks_project_files_from_its_workspace(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / ".codelet" / "skills").mkdir(parents=True)
    (proj / ".codelet" / "skills" / "proj-skill.md").write_text(
        "---\nname: proj-skill\ndescription: only in proj\n---\nbody\n", encoding="utf-8")
    (proj / "CLAUDE.md").write_text("PROJECT RULE XYZ", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    from codelet.skills.loader import load_skills

    with ws.use(proj):
        idx = load_skills()
    agent = AgentLoop(config=Config(), registry=ToolRegistry(), client=_Script(), sink=NullSink(),
                      skill_index=idx, workspace=proj)
    assert "proj-skill" in agent.skill_index.names()
    assert "PROJECT RULE XYZ" in agent.context.system_prompt
    assert str(proj) in agent.context.system_prompt
