"""P1 System-1 (Jev) DecisionClient, wiring, and Settings API tests."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from codelet.agent_loop import AgentLoop
from codelet.config import Config, PermissionMode
from codelet.llm.base import LLMClient, LLMResponse
from codelet.llm.decision import (
    DecisionClient,
    DecisionResult,
    normalize_decision_config,
    resolve_decision_credentials,
)
from codelet.permissions import PermissionGate
from codelet.plugins.base import PluginContext
from codelet.plugins.builtin.router import RouterPlugin
from codelet.tools.bash_tool import BashTool
from codelet.tools.base import ToolRegistry


def _mock_http(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_systemone_native_protocol_choice_and_noul():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), json.loads(req.content.decode())))
        return httpx.Response(200, json={
            "model": "jev-1.14",
            "answers": {
                "q": {
                    "type": "choice",
                    "choice": "question",
                    "confidence": 0.94,
                    "probabilities": {"question": 0.94, "edit": 0.06},
                }
            },
        })

    dc = DecisionClient(
        base_url="https://api.typesafe.ai/v1",
        api_key="ts-key",
        model="jev-latest",
        protocol="systemone",
        http_client=_mock_http(handler),
    )
    res = dc.choose("Explain foo()", "Classify", {"question": "ask", "edit": "change"})
    assert res is not None
    assert res.protocol == "systemone"
    assert res.value == "question"
    assert res.confidence == 0.94
    assert seen[0][0] == "https://api.typesafe.ai/v1/systemone"


def test_openai_chat_relay_auto_detection():
    urls = []

    def handler(req: httpx.Request) -> httpx.Response:
        urls.append(str(req.url))
        if str(req.url).endswith("/systemone"):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={
            "choices": [{
                "message": {
                    "content": json.dumps({"q": {"value": "plan", "confidence": 0.91}})
                }
            }]
        })

    dc = DecisionClient(
        base_url="https://relay.example.com/v1",
        api_key="rk",
        model="typesafe/jev-1.14",
        protocol="auto",
        http_client=_mock_http(handler),
    )
    res = dc.choose("design a cache", "Classify", {"plan": "design", "edit": "code"})
    assert res is not None
    assert res.protocol == "openai_chat"
    assert res.value == "plan"
    assert res.confidence == 0.91
    assert dc._detected_protocol == "openai_chat"

    # Subsequent call goes straight to cached detected protocol.
    urls.clear()
    res2 = dc.choose("design again", "Classify", {"plan": "design", "edit": "code"})
    assert res2 is not None
    assert urls == ["https://relay.example.com/v1/chat/completions"]


def test_resolve_decision_credentials_reuses_profile():
    settings = {
        "profile": "zenmux",
        "profiles": {
            "zenmux": {
                "provider": "openai",
                "base_url": "https://zenmux.ai/api/v1",
                "api_key": "zm-secret-123",
            }
        },
    }
    cfg = normalize_decision_config({"enabled": True, "source": "profile", "profile_name": "zenmux"})
    url, key = resolve_decision_credentials(cfg, settings)
    assert url == "https://zenmux.ai/api/v1"
    assert key == "zm-secret-123"


class _StubDecision:
    def __init__(self, value: Any, confidence: float = 0.95, features: dict[str, bool] | None = None):
        self._value = value
        self._confidence = confidence
        self.confidence_threshold = 0.80
        self.features = features or {
            "intent_router": True,
            "dynamic_effort": True,
            "safe_readonly_bash": True,
        }
        self.calls = 0

    def feature_enabled(self, name: str) -> bool:
        return bool(self.features.get(name, False))

    def choose(self, state: str, instructions: str, criteria: dict[str, str]) -> DecisionResult:
        self.calls += 1
        return DecisionResult(value=self._value, confidence=self._confidence, protocol="systemone", latency_ms=15.0)


def test_permission_gate_normal_mode_safe_readonly_with_jev():
    bash = BashTool()
    cfg = Config(permission_mode=PermissionMode.NORMAL)

    # Without Jev: arbitrary python one-liner (not statically whitelisted) asks for confirmation.
    cmd = "python -c \"import pathlib; print(len(list(pathlib.Path('.').glob('*.py'))))\""
    gate_plain = PermissionGate(cfg)
    assert gate_plain.needs_bash_confirmation(bash, {"command": cmd}) is True

    # With high-confidence Jev safe_readonly verdict: auto-allowed.
    dc = _StubDecision("safe_readonly", confidence=0.96)
    gate_jev = PermissionGate(cfg, decision_client=dc)
    assert gate_jev.needs_bash_confirmation(bash, {"command": cmd}) is False
    assert dc.calls == 1

    # Low-confidence verdict still asks for confirmation.
    dc_low = _StubDecision("safe_readonly", confidence=0.82)
    gate_low = PermissionGate(cfg, decision_client=dc_low)
    assert gate_low.needs_bash_confirmation(bash, {"command": cmd}) is True


def test_router_uses_jev_for_grey_zone():
    class _Host:
        decision_client = _StubDecision("question", confidence=0.92)

    # Default mode: grey-zone question routes to soft advisory (non-blocking).
    ctx = PluginContext(ToolRegistry(), {}, host=_Host())
    RouterPlugin().setup(ctx)
    decide = ctx.turn_policies[0]
    policy = asyncio.run(decide("take a look at module alpha and tell me your thoughts"))
    assert policy is not None
    assert policy.label == "question"
    assert policy.read_only is False
    assert "Advisory:" in policy.note

    # Opt-in strict_question=True hard-locks questions as read-only.
    ctx_strict = PluginContext(ToolRegistry(), {"strict_question": True}, host=_Host())
    RouterPlugin().setup(ctx_strict)
    policy_strict = asyncio.run(ctx_strict.turn_policies[0]("take a look at module alpha and tell me your thoughts"))
    assert policy_strict is not None
    assert policy_strict.label == "question"
    assert policy_strict.read_only is True


def test_agent_loop_dynamic_effort_routing_preserves_model():
    captured: list[dict[str, Any]] = []

    class _EffortClient(LLMClient):
        def chat(self, *, messages, system, tools, model, max_tokens=8192, on_text=None, reasoning_effort=None):
            captured.append({"model": model, "reasoning_effort": reasoning_effort})
            return LLMResponse(
                text_blocks=["done"],
                raw_content=[{"type": "text", "text": "done"}],
                stop_reason="end_turn",
                usage={"input_tokens": 20, "output_tokens": 5},
            )

    cfg = Config(model="main-model", reasoning_effort="auto")
    loop = AgentLoop(cfg, client=_EffortClient())
    loop.decision_client = _StubDecision("simple", confidence=0.93)
    loop.run("what is 2+2?")
    assert captured[0]["model"] == "main-model"
    assert captured[0]["reasoning_effort"] == "low"


def test_zenmux_anthropic_base_url_normalizes_to_systemone_first():
    from codelet.llm.decision import _systemone_url

    assert _systemone_url("https://zenmux.ai/api/anthropic") == "https://zenmux.ai/api/v1/systemone"
    assert _systemone_url("https://zenmux.ai/api/anthropic/v1") == "https://zenmux.ai/api/v1/systemone"
    assert _systemone_url("https://zenmux.ai/api/v1") == "https://zenmux.ai/api/v1/systemone"
    assert _systemone_url("https://zenmux.ai") == "https://zenmux.ai/api/v1/systemone"

    seen_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        assert str(req.url) == "https://zenmux.ai/api/v1/systemone"
        return httpx.Response(200, json={
            "model": "typesafe/jev-1.14",
            "answers": {
                "q": {
                    "type": "choice",
                    "choice": "question",
                    "confidence": 0.97,
                    "probabilities": {"question": 0.97, "edit": 0.03},
                }
            },
        })

    dc = DecisionClient(
        base_url="https://zenmux.ai/api/anthropic",
        api_key="zm-key",
        model="typesafe/jev-1.14",
        protocol="auto",
        http_client=_mock_http(handler),
    )
    probe = dc.test_connection()
    assert probe["ok"] is True
    assert probe["protocol"] == "systemone"
    assert probe["url"] == "https://zenmux.ai/api/v1/systemone"
    assert seen_urls == ["https://zenmux.ai/api/v1/systemone"]


def test_decision_client_test_connection_surfaces_real_http_error():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    dc = DecisionClient(
        base_url="https://zenmux.ai/api/anthropic",
        api_key="bad-key",
        model="typesafe/jev-1.14",
        protocol="systemone",
        http_client=_mock_http(handler),
    )
    probe = dc.test_connection()
    assert probe["ok"] is False
    assert "https://zenmux.ai/api/v1/systemone" in probe["error"]
    assert "HTTP 401" in probe["error"]
    assert "invalid api key" in probe["error"]


def test_decision_client_usage_sink_and_agent_loop_telemetry():
    events: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        if "FAIL" in body.get("state", ""):
            return httpx.Response(503, json={"error": "upstream unavailable"})
        return httpx.Response(200, json={
            "model": "typesafe/jev-1.14",
            "usage": {"prompt_tokens": 42, "completion_tokens": 3, "cost": 0.00005},
            "answers": {
                "q": {
                    "type": "choice",
                    "choice": "edit",
                    "confidence": 0.91,
                    "probabilities": {"edit": 0.91, "question": 0.09},
                }
            },
        })

    dc = DecisionClient(
        base_url="https://zenmux.ai/api/v1",
        api_key="zm-key",
        model="typesafe/jev-1.14",
        protocol="systemone",
        http_client=_mock_http(handler),
        usage_sink=events.append,
    )
    ok_res = dc.choose("fix bug", "Classify", {"edit": "edit", "question": "q"}, tag="intent_router")
    assert ok_res is not None and ok_res.value == "edit"
    fail_res = dc.choose("FAIL", "Classify", {"edit": "edit", "question": "q"}, tag="intent_router")
    assert fail_res is None
    assert len(events) == 2
    assert events[0]["ok"] is True
    assert events[0]["tag"] == "intent_router"
    assert events[0]["input_tokens"] == 42
    assert events[0]["output_tokens"] == 3
    assert events[0]["provider_cost_usd"] == 0.00005
    assert events[1]["ok"] is False
    assert events[1]["tag"] == "intent_router"

    # Reload via AgentLoop binds usage_sink -> telemetry.aux
    loop = AgentLoop(Config(model="main-model"))
    loop.reload_decision_client({
        "decision_model": {
            "enabled": True,
            "source": "custom",
            "base_url": "https://zenmux.ai/api/v1",
            "api_key": "zm-key",
            "model": "typesafe/jev-1.14",
            "protocol": "systemone",
        }
    })
    assert loop.decision_client is not None
    loop.decision_client._http = _mock_http(handler)
    loop.decision_client.choose("fix bug", "Classify", {"edit": "edit", "question": "q"}, tag="intent_router")
    loop.decision_client.choose("FAIL", "Classify", {"edit": "edit", "question": "q"}, tag="dynamic_effort")
    kinds = [row.kind for row in loop.telemetry.aux]
    assert kinds == ["decision:intent_router", "decision_error:dynamic_effort"]
    assert loop.telemetry.aux[0].model == "typesafe/jev-1.14"


def test_router_decision_classify_combines_edit_command_and_llm_max_tokens():
    from codelet.plugins.builtin.router import decision_classify, llm_classify

    class _SplitExecDecision:
        confidence_threshold = 0.80

        def choose(self, state: str, instructions: str, criteria: dict[str, str], **kw: Any) -> DecisionResult:
            return DecisionResult(
                value="edit",
                confidence=0.53,
                probs={"edit": 0.53, "command": 0.44, "question": 0.02, "plan": 0.01},
                protocol="systemone",
                latency_ms=120.0,
            )

    assert decision_classify(_SplitExecDecision(), "帮我把这个bug修掉并跑下测试") == "edit"

    class _UncertainQuestionDecision:
        confidence_threshold = 0.80

        def choose(self, state: str, instructions: str, criteria: dict[str, str], **kw: Any) -> DecisionResult:
            return DecisionResult(
                value="question",
                confidence=0.55,
                probs={"question": 0.55, "edit": 0.40, "command": 0.03, "plan": 0.02},
                protocol="systemone",
                latency_ms=120.0,
            )

    assert decision_classify(_UncertainQuestionDecision(), "帮我看下这个") is None

    seen_max_tokens: list[int] = []

    class _CapCheckClient:
        def chat(self, **kw: Any) -> LLMResponse:
            seen_max_tokens.append(int(kw.get("max_tokens") or 0))
            return LLMResponse(text_blocks=["question"], usage={"input_tokens": 50, "output_tokens": 10})

    assert llm_classify(_CapCheckClient(), "deepseek/deepseek-v4.1-flash", "帮我核查一下") == "question"
    assert seen_max_tokens == [512]
