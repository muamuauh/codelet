"""Tests for Phase 1 startup & performance optimizations (LazyLLMClient & warm_provider_sdk)."""
from __future__ import annotations

import inspect
from unittest.mock import MagicMock

import pytest

from codelet.config import Config, LLMProvider
from codelet.llm.base import LLMClient, LLMResponse
from codelet.llm.factory import LazyLLMClient, build_client


def test_build_client_returns_lazy_proxy_without_instantiating_sdk():
    cfg = Config(provider=LLMProvider.OPENAI, api_key="test-key", base_url="https://example.invalid/v1")
    client = build_client(cfg)
    assert isinstance(client, LazyLLMClient)
    assert isinstance(client, LLMClient)
    assert client.provider_name == "openai"
    assert client._inner is None
    # `inspect.signature(client.chat)` must expose VAR_KEYWORD so context.py passes reasoning_effort
    sig = inspect.signature(client.chat)
    assert any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def test_lazy_client_forwards_chat_and_kwargs_once(monkeypatch):
    fake_inner = MagicMock(spec=LLMClient)
    fake_inner.chat.return_value = LLMResponse(text_blocks=["ok"])
    created = []

    def fake_instantiate(provider, api_key, base_url):
        created.append((provider, api_key, base_url))
        return fake_inner

    monkeypatch.setattr("codelet.llm.factory._instantiate_concrete", fake_instantiate)

    cfg = Config(provider=LLMProvider.ANTHROPIC, api_key="k1", base_url="https://proxy.test")
    client = build_client(cfg)
    assert created == []

    resp = client.chat(
        messages=[{"role": "user", "content": "hi"}],
        system="sys",
        tools=[],
        model="claude-opus-4-6",
        reasoning_effort="off",
    )
    assert resp.text_blocks == ["ok"]
    assert len(created) == 1
    assert created[0] == (LLMProvider.ANTHROPIC, "k1", "https://proxy.test")
    fake_inner.chat.assert_called_once()
    assert fake_inner.chat.call_args.kwargs["reasoning_effort"] == "off"

    # Subsequent calls reuse the same concrete client
    client.warm()
    assert len(created) == 1


def test_build_client_rejects_unknown_provider_eagerly():
    cfg = Config()
    cfg.provider = "unknown-provider"  # type: ignore[assignment]
    with pytest.raises(ValueError, match="Unknown provider"):
        build_client(cfg)
