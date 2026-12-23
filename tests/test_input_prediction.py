"""Tests for Three-Tier Input Prediction (L1 aux & cache_fork + L2 inline AI + Web API)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

import codelet.web.server as srv_mod
from codelet.config import Config
from codelet.input_prediction import (
    clean_inline_suffix,
    clean_post_turn_prediction,
    normalize_input_prediction_config,
    predict_inline_completion,
    predict_next_input,
)
from codelet.llm.base import LLMClient, LLMResponse
from codelet.telemetry import Telemetry
from codelet.web.server import create_app


class _RecordingClient(LLMClient):
    provider_name = "stub"
    supports_input_prediction = True

    def __init__(self, reply: str = "跑一下 pytest 验证吧") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        messages,
        system,
        tools,
        model,
        max_tokens=8192,
        on_text=None,
        reasoning_effort="medium",
        tool_choice=None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": messages,
                "system": system,
                "tools": tools,
                "model": model,
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
                "tool_choice": tool_choice,
            }
        )
        return LLMResponse(
            text_blocks=[self.reply],
            usage={"input_tokens": 120, "output_tokens": 18},
        )


def test_normalize_and_clean_helpers() -> None:
    cfg = normalize_input_prediction_config({"mode": "invalid", "enabled": False, "cache_fork_max_tokens": 100})
    assert cfg["enabled"] is False
    assert cfg["mode"] == "aux"
    assert cfg["cache_fork_max_tokens"] == 8_000

    assert clean_post_turn_prediction('「提交并推送吧」') == "提交并推送吧"
    assert clean_post_turn_prediction("Suggestion: run pytest now") == "run pytest now"
    assert clean_post_turn_prediction("NONE") == ""
    assert clean_post_turn_prediction("无建议") == ""
    assert clean_post_turn_prediction("好的，我来帮你提交代码") == ""

    assert clean_inline_suffix("提交并", "推送到远端") == "推送到远端"
    assert clean_inline_suffix("提交并", "提交并推送到远端") == "推送到远端"
    assert clean_inline_suffix("帮我提交并", "提交并推送吧") == "推送吧"
    assert clean_inline_suffix("run pytest", "NONE") == ""


def test_l1_aux_mode_uses_aux_model_and_records_telemetry() -> None:
    client = _RecordingClient(reply="提交并推送吧")
    cfg = Config(model="main-model", aux_model="fast-aux")
    tel = Telemetry()

    pred, mode = asyncio.run(
        predict_next_input(
            client=client,
            config=cfg,
            telemetry=tel,
            user_text="帮我修一下测试",
            assistant_text="已修复全部 3 个失败用例，pytest 全部通过。",
            messages=[
                {"role": "user", "content": "帮我修一下测试"},
                {"role": "assistant", "content": "已修复全部 3 个失败用例，pytest 全部通过。"},
            ],
            edited_files=["codelet/tools/web_search.py"],
            ran_tests=True,
            git_dirty_count=2,
            pred_cfg={"enabled": True, "mode": "aux"},
        )
    )
    assert pred == "提交并推送吧"
    assert mode == "aux"
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "fast-aux"
    assert client.calls[0]["reasoning_effort"] == "off"
    assert client.calls[0]["max_tokens"] >= 512
    assert "帮我修一下测试" in client.calls[0]["messages"][0]["content"]
    assert len(tel.aux) == 1
    assert tel.aux[0].kind == "input_prediction"


def test_l1_cache_fork_preserves_prefix_and_falls_back_above_cap() -> None:
    client = _RecordingClient(reply="继续做下一步")
    cfg = Config(model="main-model", aux_model="fast-aux")
    tel = Telemetry()
    sys_prompt = "EXACT_SYSTEM_PROMPT_PREFIX"
    tools = [{"name": "read_file", "description": "Read a file", "input_schema": {"type": "object"}}]
    history = [
        {"role": "user", "content": "先改第一步"},
        {"role": "assistant", "content": "第一步已完成。"},
    ]

    pred, mode = asyncio.run(
        predict_next_input(
            client=client,
            config=cfg,
            telemetry=tel,
            assistant_text="第一步已完成。",
            messages=history,
            system_prompt=sys_prompt,
            tools_schema=tools,
            context_tokens=20_000,
            pred_cfg={"enabled": True, "mode": "cache_fork", "cache_fork_max_tokens": 80_000},
        )
    )
    assert pred == "继续做下一步"
    assert mode == "cache_fork"
    call = client.calls[0]
    assert call["model"] == "main-model"
    assert call["system"] == sys_prompt
    assert call["tools"] == tools  # MUST stay identical to preserve KV prompt cache
    assert call["messages"][:2] == history
    assert call["tool_choice"] == "none"
    assert call["reasoning_effort"] == "off"

    # Over token safety cap -> falls back cleanly to lightweight aux mode
    client.calls.clear()
    pred2, mode2 = asyncio.run(
        predict_next_input(
            client=client,
            config=cfg,
            telemetry=tel,
            assistant_text="第一步已完成。",
            messages=history,
            system_prompt=sys_prompt,
            tools_schema=tools,
            context_tokens=150_000,
            pred_cfg={"enabled": True, "mode": "cache_fork", "cache_fork_max_tokens": 80_000},
        )
    )
    assert pred2 == "继续做下一步"
    assert mode2 == "aux"
    assert client.calls[0]["model"] == "fast-aux"
    assert client.calls[0]["tools"] == []


def test_l2_inline_completion_guards_and_suffix_cleaning() -> None:
    client = _RecordingClient(reply="帮我提交并推送到远程")
    cfg = Config(model="main-model", aux_model="fast-aux")
    tel = Telemetry()

    # Too short or slash command -> skipped without calling LLM
    assert asyncio.run(predict_inline_completion(client=client, config=cfg, telemetry=tel, prefix="提交")) == ""
    assert asyncio.run(predict_inline_completion(client=client, config=cfg, telemetry=tel, prefix="/compact now")) == ""
    assert len(client.calls) == 0

    # Valid prefix -> strips echoed prefix, returns pure suffix, logs telemetry
    suffix = asyncio.run(
        predict_inline_completion(
            client=client,
            config=cfg,
            telemetry=tel,
            prefix="帮我提交并",
            last_assistant_text="所有测试已通过。",
            pred_cfg={"enabled": True, "inline_ai_enabled": True},
        )
    )
    assert suffix == "推送到远程"
    assert len(client.calls) == 1
    assert tel.aux[0].kind == "input_inline_predict"


def test_web_settings_and_inline_predict_api(tmp_path: Path, monkeypatch) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(srv_mod, "_user_settings_file", lambda: settings_file)

    app = create_app(auto_refresh=False)
    client = TestClient(app)

    r0 = client.get("/api/settings")
    assert r0.status_code == 200
    ip0 = r0.json()["general"]["input_prediction"]
    assert ip0["enabled"] is True
    assert ip0["mode"] == "aux"
    assert ip0["inline_ai_enabled"] is True

    # Invalid mode rejected
    r_bad = client.post("/api/settings/general", json={"input_prediction": {"mode": "bogus"}})
    assert r_bad.status_code == 400

    # Save cache_fork & toggle inline_ai_enabled off
    r1 = client.post(
        "/api/settings/general",
        json={"input_prediction": {"enabled": True, "mode": "cache_fork", "inline_ai_enabled": False}},
    )
    assert r1.status_code == 200
    ip1 = r1.json()["general"]["input_prediction"]
    assert ip1["mode"] == "cache_fork"
    assert ip1["inline_ai_enabled"] is False

    # With inline_ai_enabled=False, /api/input/predict returns empty suffix cleanly
    rp = client.post("/api/input/predict", json={"prefix": "帮我提交并推送"})
    assert rp.status_code == 200
    assert rp.json() == {"ok": True, "suffix": ""}
