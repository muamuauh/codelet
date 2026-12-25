"""Stage 4 regression tests: TurnState, extracted btw module, unified knowledge
index & prompt budget, atomic SecretStore + resolve_secret, and SW shell assets."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from codelet.agent_loop import AgentLoop
from codelet.btw import run_btw
from codelet.config import Config, PermissionMode
from codelet.experience import ExperienceLibrary
from codelet.knowledge import UnifiedKnowledgeIndex
from codelet.llm.base import LLMClient, LLMResponse
from codelet.plugins.builtin.memory import Memory, render as render_memory
from codelet.secret_store import SecretStore, redact, resolve_secret, unregister_redaction
from codelet.telemetry import Telemetry
from codelet.tools.base import ToolRegistry
from codelet.turn_state import TurnState


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "codelet" / "web" / "static"


class _FakeBtwClient(LLMClient):
    def __init__(self, reply: str = "btw answer") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        on_text = kwargs.get("on_text")
        if callable(on_text):
            on_text(self.reply)
        return LLMResponse(
            text_blocks=[self.reply],
            raw_content=[{"type": "text", "text": self.reply}],
            stop_reason="end_turn",
            usage={"input_tokens": 12, "output_tokens": 5},
        )


def test_turn_state_lifecycle_and_agent_loop_delegation():
    ts = TurnState()
    ts.last_edited_files.append("a.py")
    ts.last_ran_tests = True
    ts.checkpoint_created = True
    ts.transient_note = "keep until clear"
    ts.reset_for_turn(user_goal="fix bug", user_idx=3)
    assert ts.user_goal == "fix bug"
    assert ts.user_idx == 3
    assert ts.last_edited_files == []
    assert ts.last_ran_tests is False
    assert ts.checkpoint_created is False
    ts.clear_transient()
    assert ts.transient_note == ""
    assert ts.user_idx is None

    # AgentLoop delegates legacy attributes cleanly to `_turn_state`
    loop = AgentLoop(
        config=Config(permission_mode=PermissionMode.AUTO),
        registry=ToolRegistry(),
        client=_FakeBtwClient(),
    )
    loop.last_edited_files = ["x.py"]
    assert loop._turn_state.last_edited_files == ["x.py"]
    loop._turn_checkpoint_created = True
    assert loop._turn_state.checkpoint_created is True


@pytest.mark.asyncio
async def test_extracted_btw_module_and_agent_loop_ask_btw():
    client = _FakeBtwClient("quick answer")
    cfg = Config(model="main-model", aux_model="fast-aux")
    tel = Telemetry()
    chunks: list[str] = []

    out = await run_btw(
        client=client,
        config=cfg,
        telemetry=tel,
        context_messages=[{"role": "user", "content": "working on auth"}],
        question="what port does redis use?",
        on_text=chunks.append,
    )
    assert out == "quick answer"
    assert chunks == ["quick answer"]
    assert client.calls[0]["model"] == "fast-aux"
    assert client.calls[0]["tools"] == []
    assert any(r.kind == "btw" for r in tel.aux)

    # AgentLoop.ask_btw delegates cleanly and leaves main context untouched
    loop = AgentLoop(config=cfg, registry=ToolRegistry(), client=_FakeBtwClient("side ok"))
    loop.context.add_user_message("main msg")
    before = len(loop.context.messages)
    ans = await loop.ask_btw("quick question?")
    assert ans == "side ok"
    assert len(loop.context.messages) == before


def test_unified_knowledge_index_bridges_memory_and_experience(tmp_path):
    proj_mem = tmp_path / "proj_mem"
    user_mem = tmp_path / "user_mem"
    proj_exp = tmp_path / "proj_exp"
    user_exp = tmp_path / "user_exp"
    proj_mem.mkdir()
    user_mem.mkdir()
    proj_exp.mkdir()
    user_exp.mkdir()

    # Seed one memory file and one experience card
    m_path = proj_mem / "test-runner.md"
    m_path.write_text(
        render_memory(Memory(
            key="test-runner",
            type="project",
            description="Run pytest via conda env codelet",
            body="Always use conda env codelet with PYTHONUTF8=1.",
            source="user",
            updated="2026-12-25",
            scope="project",
            path=m_path,
        )),
        encoding="utf-8",
    )

    lib = ExperienceLibrary(project_dir=proj_exp, user_dir=user_exp)
    lib.record(
        key="win-pipe-guard",
        cue="PowerShell pipe fails inside sandbox",
        lesson="Use Python script or cmdlet instead of piping native exe in restricted sandbox",
        evidence="Observed exit code 1",
        scope="dom",
    )

    uk = UnifiedKnowledgeIndex(
        project_memory_dir=proj_mem,
        user_memory_dir=user_mem,
        project_experience_dir=proj_exp,
        user_experience_dir=user_exp,
    )
    all_items = uk.list_all()
    assert len(all_items) == 2
    stores = {e.source_store for e in all_items}
    assert stores == {"memory", "experience"}

    hits = uk.search("sandbox pipe")
    assert len(hits) == 1
    assert hits[0].key == "win-pipe-guard"

    idx = uk.render_index(max_chars=2500)
    assert "test-runner" in idx
    assert "win-pipe-guard" in idx
    assert len(idx) <= 2500


def test_secret_store_atomic_write_and_resolve_secret(tmp_path, monkeypatch):
    store = SecretStore(base_dir=tmp_path, backend="file")
    secret_val = "sk-stage4-super-secret-value"
    store.set("provider.test.api_key", secret_val)
    assert list(tmp_path.glob("*.tmp")) == []

    val, src = resolve_secret("provider.test.api_key", env_var="UNUSED_ENV", store=store)
    assert val == secret_val
    assert src == "file"
    assert redact(f"leaked={secret_val}") == "leaked=[REDACTED]"
    unregister_redaction(secret_val)

    # Fallback to environment variable when not in store
    env_secret = "sk-stage4-env-fallback-key"
    monkeypatch.setenv("CODELET_STAGE4_TEST_SECRET", env_secret)
    val2, src2 = resolve_secret("missing.key", env_var="CODELET_STAGE4_TEST_SECRET", store=store)
    assert val2 == env_secret
    assert src2 == "env"
    assert redact(f"token:{env_secret}") == "token:[REDACTED]"
    unregister_redaction(env_secret)


def test_service_worker_shell_assets_cover_all_index_scripts():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    sw = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    scripts = set(re.findall(r'src="(/static/[^"]+\.js)"', html))
    styles = set(re.findall(r'href="(/static/[^"]+\.css)"', html))
    for asset in scripts | styles:
        assert f'"{asset}"' in sw, f"Asset {asset} missing from sw.js SHELL_ASSETS"
