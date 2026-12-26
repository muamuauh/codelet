"""LLM client factory.

Picks a concrete `LLMClient` based on `Config.provider`. The (provider, model,
base_url, api_key) quartet is supplied via Config; profile resolution happens
upstream in `cli._build_config` / `settings.resolve_profile`.

By default `build_client()` returns a lightweight `LazyLLMClient` proxy so
creating an `AgentLoop` (e.g. on initial WebSocket connect) never blocks the
event loop for ~1.0-1.4s importing `openai` / `anthropic` SDKs. The web server
also pre-warms the configured provider SDK in a background thread after startup.
"""
from __future__ import annotations

import threading
from typing import Any, Callable

from ..config import Config, LLMProvider
from .base import LLMClient, LLMResponse

_SUPPORTED_PROVIDERS = (LLMProvider.ANTHROPIC, LLMProvider.OPENAI)


def _instantiate_concrete(provider: LLMProvider, api_key: str | None, base_url: str | None) -> LLMClient:
    if provider == LLMProvider.ANTHROPIC:
        from .anthropic_client import AnthropicClient
        return AnthropicClient(api_key=api_key, base_url=base_url)

    if provider == LLMProvider.OPENAI:
        from .openai_compat import OpenAICompatClient
        return OpenAICompatClient(api_key=api_key, base_url=base_url)

    raise ValueError(f"Unknown provider: {provider}")


def warm_provider_sdk(provider: LLMProvider | str | None) -> None:
    """Pre-import the heavy provider SDK module in a background thread."""
    p = provider.value if isinstance(provider, LLMProvider) else str(provider or "").strip().lower()
    if p == LLMProvider.ANTHROPIC.value:
        from . import anthropic_client  # noqa: F401
    elif p == LLMProvider.OPENAI.value:
        from . import openai_compat  # noqa: F401
        import openai  # noqa: F401


class LazyLLMClient(LLMClient):
    """Thread-safe lazy proxy that defers heavy SDK import until first call."""

    def __init__(self, provider: LLMProvider, api_key: str | None = None, base_url: str | None = None) -> None:
        if provider not in _SUPPORTED_PROVIDERS:
            raise ValueError(f"Unknown provider: {provider}")
        self._provider = provider
        self._api_key = api_key
        self._base_url = base_url
        self.provider_name = provider.value
        self._lock = threading.Lock()
        self._inner: LLMClient | None = None

    def _ensure(self) -> LLMClient:
        inner = self._inner
        if inner is not None:
            return inner
        with self._lock:
            if self._inner is None:
                self._inner = _instantiate_concrete(self._provider, self._api_key, self._base_url)
            return self._inner

    def warm(self) -> LLMClient:
        """Eagerly construct the underlying SDK client (safe from any thread)."""
        return self._ensure()

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        model: str,
        max_tokens: int = 8192,
        on_text: "Callable[[str], None] | None" = None,
        **kwargs: Any,
    ) -> LLMResponse:
        return self._ensure().chat(
            messages=messages,
            system=system,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            on_text=on_text,
            **kwargs,
        )

    def count_tokens(self, text: str) -> int:
        if self._inner is not None:
            return self._inner.count_tokens(text)
        return super().count_tokens(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure(), name)


def build_client(config: Config, *, lazy: bool = True) -> LLMClient:
    if config.provider not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"Unknown provider: {config.provider}")
    if lazy:
        return LazyLLMClient(config.provider, api_key=config.api_key, base_url=config.base_url)
    return _instantiate_concrete(config.provider, config.api_key, config.base_url)
