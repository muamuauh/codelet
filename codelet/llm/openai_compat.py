"""OpenAI-compatible LLM client (P5).

Works with any service that exposes the OpenAI Chat Completions API at a
configurable base_url. Verified shapes:
    - OpenAI official      (base_url=https://api.openai.com/v1)
    - DeepSeek             (base_url=https://api.deepseek.com/v1)
    - OpenRouter           (base_url=https://openrouter.ai/api/v1)
    - SiliconFlow / Moonshot / Zhipu (most claim "OpenAI-compatible")
    - Local Ollama         (base_url=http://localhost:11434/v1)
    - Generic LiteLLM / vLLM proxies

The agent loop only ever sees Anthropic-shaped internal messages; this client
translates in both directions:

    Internal (Anthropic-shape) -> OpenAI Chat Completions
        - assistant content is split into text + tool_calls
        - tool_use blocks become OpenAI `tool_calls` with stringified arguments
        - tool_result blocks become separate `role: "tool"` messages
        - top-level `system` becomes a leading `system` role message

    OpenAI response -> Internal LLMResponse
        - choices[0].message.content -> text block
        - choices[0].message.tool_calls -> tool_use blocks (arguments parsed)
        - usage.prompt_tokens / completion_tokens -> input_tokens / output_tokens

Provider quirks handled:
    - assistant.content may be `None` when only tool_calls are present (OpenAI
      requires `None`, not empty string, when tool_calls is the only payload)
    - tool_calls.function.arguments is a JSON string; we parse defensively
      since some providers occasionally emit malformed JSON for tiny tools
    - finish_reason "tool_calls" / "stop" / "length" mapped to a stable string
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from .cancellation import check_cancelled, stream_items
from .base import LLMClient, LLMResponse, ToolCall


def _field(obj: Any, name: str) -> Any:
    """Read a usage field from a dict or an SDK model (incl. pydantic extra fields)."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    val = getattr(obj, name, None)
    if val is None:
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            val = extra.get(name)
    return val


def _has_field(obj: Any, *names: str) -> bool:
    return any(_field(obj, n) is not None for n in names)


def _optional_count(obj: Any, *names: str) -> int | None:
    """A reported zero is evidence. An absent or malformed field is not."""
    result = None
    for name in names:
        raw = _field(obj, name)
        if raw is None:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if value > 0:
            return value
        if value == 0:
            result = 0
    return result


def _int_field(obj: Any, *names: str) -> int:
    return _optional_count(obj, *names) or 0


class OpenAICompatClient(LLMClient):
    provider_name = "openai"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover -- handled in factory
            raise RuntimeError(
                "openai package not installed; run `pip install openai`"
            ) from exc

        kwargs: dict[str, Any] = {"max_retries": 0}
        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            kwargs["base_url"] = base_url
        self._client = OpenAI(**kwargs)
        # Remember per-model unsupported optional hints so a fallback on a cheap
        # aux/subagent model never poisons the main model's prompt caching.
        self._prompt_cache_key_unsupported_models: set[str] = set()
        self._cache_control_unsupported_models: set[str] = set()
        self._unsupported_efforts: set[tuple[str, str]] = set()
        self._stream_options_unsupported = False
        self._max_tokens_cap: dict[str, int] = {}

    @property
    def _prompt_cache_key_unsupported(self) -> bool:
        return bool(getattr(self, "_prompt_cache_key_unsupported_models", ()))

    @_prompt_cache_key_unsupported.setter
    def _prompt_cache_key_unsupported(self, value: bool) -> None:
        if not value:
            self._prompt_cache_key_unsupported_models = set()
        else:
            s = getattr(self, "_prompt_cache_key_unsupported_models", None)
            if s is None:
                self._prompt_cache_key_unsupported_models = {"*"}
            else:
                s.add("*")

    @property
    def _cache_control_unsupported(self) -> bool:
        return bool(getattr(self, "_cache_control_unsupported_models", ()))

    @_cache_control_unsupported.setter
    def _cache_control_unsupported(self, value: bool) -> None:
        if not value:
            self._cache_control_unsupported_models = set()
        else:
            s = getattr(self, "_cache_control_unsupported_models", None)
            if s is None:
                self._cache_control_unsupported_models = {"*"}
            else:
                s.add("*")

    def _is_prompt_cache_key_unsupported(self, ml: str) -> bool:
        s = getattr(self, "_prompt_cache_key_unsupported_models", None)
        return bool(s and (ml in s or "*" in s))

    def _is_cache_control_unsupported(self, ml: str) -> bool:
        s = getattr(self, "_cache_control_unsupported_models", None)
        return bool(s and (ml in s or "*" in s))

    def _mark_prompt_cache_key_unsupported(self, ml: str) -> None:
        s = getattr(self, "_prompt_cache_key_unsupported_models", None)
        if s is None:
            s = set()
            self._prompt_cache_key_unsupported_models = s
        s.add(ml)

    def _mark_cache_control_unsupported(self, ml: str) -> None:
        s = getattr(self, "_cache_control_unsupported_models", None)
        if s is None:
            s = set()
            self._cache_control_unsupported_models = s
        s.add(ml)

    @staticmethod
    def _is_reasoning_capable_model(model: str) -> bool:
        ml = (model or "").lower()
        return any(
            tok in ml
            for tok in (
                "gemini", "deepseek", "claude", "kimi", "qwen3", "qwq",
                "o1", "o3", "o4", "gpt-5", "gpt-6", "reason", "thinking", "r1",
            )
        )

    def _effective_max_tokens(self, model: str, requested: int, reasoning_effort: str | None) -> int:
        """Ensure reasoning/thinking models have enough total output headroom so
        internal thinking does not consume the entire `max_tokens` budget and
        truncate before emitting text or tool calls (matching AnthropicClient)."""
        base = max(1, int(requested or 16384))
        eff = (reasoning_effort or "").strip().lower()
        # Preserve small caller-specified caps (title/router/decision calls) and explicit off/none.
        if base < 1024 or eff in ("off", "none"):
            target = base
        else:
            floors = {
                "minimal": 16384,
                "low": 16384,
                "medium": 24576,
                "high": 32768,
                "xhigh": 49152,
            }
            if eff in floors:
                target = max(base, floors[eff])
            elif self._is_reasoning_capable_model(model):
                # "auto" or unset on a thinking-capable model: leave generous room for CoT + answer.
                target = max(base, 24576)
            else:
                target = base
        cap = self._max_tokens_cap.get(model)
        if cap is not None and target > cap:
            target = max(min(base, cap), min(cap, 8192))
        return target

    @staticmethod
    def _is_max_tokens_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(tok in msg for tok in ("max_tokens", "max_completion_tokens", "output_tokens")) and any(
            tok in msg for tok in ("exceed", "maximum", "limit", "too large", "invalid", "must be", "less than", "<=")
        )

    @staticmethod
    def _is_bad_request(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status in (400, 422):
            return True
        msg = str(exc).lower()
        return any(tok in msg for tok in ("400", "422", "unknown parameter", "invalid_request", "unsupported", "unrecognized"))

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        model: str,
        max_tokens: int = 8192,
        on_text: "Callable[[str], None] | None" = None,
        on_reasoning: "Callable[[str], None] | None" = None,
        reasoning_effort: str | None = None,
        prompt_cache_key: str | None = None,
    ) -> LLMResponse:
        oa_messages: list[dict[str, Any]] = []
        if system:
            oa_messages.append({"role": "system", "content": system})
        oa_messages.extend(self._to_openai_messages(messages))

        ml = (model or "").lower()
        use_cc = (
            not self._is_cache_control_unsupported(ml)
            and ("claude" in ml or "gemini" in ml)
            and bool(oa_messages)
        )
        raw_oa_messages = oa_messages
        if use_cc:
            oa_messages = self._with_cache_control(oa_messages)

        eff_max_tokens = self._effective_max_tokens(model, max_tokens, reasoning_effort)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": oa_messages,
            "max_tokens": eff_max_tokens,
        }
        raw_oa_tools: list[dict[str, Any]] | None = None
        if tools:
            raw_oa_tools = self._to_openai_tools(tools)
            if use_cc:
                cc_tools = [dict(t) for t in raw_oa_tools]
                cc_tools[-1] = {**cc_tools[-1], "cache_control": {"type": "ephemeral"}}
                kwargs["tools"] = cc_tools
            else:
                kwargs["tools"] = raw_oa_tools

        eff = (reasoning_effort or "").strip().lower()
        mapped_eff: str | None = None
        if eff == "off":
            mapped_eff = "none"
        elif eff in ("none", "minimal", "low", "medium", "high", "xhigh"):
            mapped_eff = eff
        if mapped_eff and (model, mapped_eff) in self._unsupported_efforts:
            if mapped_eff == "none" and (model, "low") not in self._unsupported_efforts:
                mapped_eff = "low"
            else:
                mapped_eff = None
        if mapped_eff:
            kwargs["reasoning_effort"] = mapped_eff

        if prompt_cache_key and not self._is_prompt_cache_key_unsupported(ml):
            kwargs["prompt_cache_key"] = prompt_cache_key

        def _strip_optional(
            kw: dict[str, Any],
            *,
            drop_cache_key: bool = True,
            drop_cache_control: bool = True,
            drop_effort: bool = False,
        ) -> dict[str, Any]:
            cleaned = dict(kw)
            if drop_cache_key:
                cleaned.pop("prompt_cache_key", None)
            if drop_cache_control and use_cc:
                cleaned["messages"] = raw_oa_messages
                if raw_oa_tools is not None:
                    cleaned["tools"] = raw_oa_tools
            if drop_effort:
                cleaned.pop("reasoning_effort", None)
            return cleaned

        if on_text is not None:
            emitted_any = False

            def _tracked_text(delta: str) -> None:
                nonlocal emitted_any
                emitted_any = True
                on_text(delta)

            def _tracked_reasoning(delta: str) -> None:
                nonlocal emitted_any
                emitted_any = True
                if on_reasoning is not None:
                    on_reasoning(delta)

            r_cb = _tracked_reasoning if on_reasoning is not None else None
            use_stream_opts = not self._stream_options_unsupported
            fallback_kw = kwargs
            try:
                check_cancelled()
                return self._chat_streaming(kwargs, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
            except Exception as first_exc:
                check_cancelled()
                # If partial text/reasoning already streamed to the UI, or this is
                # a transient network/5xx/429 error rather than a 400 param error,
                # do NOT silently strip cache hints or duplicate output.
                if emitted_any or not self._is_bad_request(first_exc):
                    raise
                cur_kw = dict(kwargs)
                # If only the usage extension is rejected, preserve the exact
                # cacheable request instead of spending retries stripping hints.
                if use_stream_opts and "stream_options" in str(first_exc).lower():
                    check_cancelled()
                    try:
                        res = self._chat_streaming(kwargs, _tracked_text, on_reasoning=r_cb, include_usage=False)
                    except Exception as retry_error:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(retry_error):
                            raise
                        use_stream_opts = False
                    else:
                        self._stream_options_unsupported = True
                        return res
                # 0) If an endpoint rejected our expanded max_tokens ceiling, clamp down and remember.
                if eff_max_tokens > max_tokens and self._is_max_tokens_error(first_exc):
                    check_cancelled()
                    clamped = min(max_tokens, 8192)
                    clamped_kw = {**cur_kw, "max_tokens": clamped}
                    try:
                        res = self._chat_streaming(clamped_kw, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
                        self._max_tokens_cap[model] = clamped
                        return res
                    except Exception as exc_mt:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc_mt):
                            raise
                        cur_kw = clamped_kw
                        eff_max_tokens = clamped
                # 1) Retry without `reasoning_effort` first while KEEPING cache hints intact.
                if "reasoning_effort" in cur_kw:
                    check_cancelled()
                    rejected_eff = str(cur_kw["reasoning_effort"])
                    no_eff_kw = _strip_optional(cur_kw, drop_cache_key=False, drop_cache_control=False, drop_effort=True)
                    try:
                        res = self._chat_streaming(no_eff_kw, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
                        self._unsupported_efforts.add((model, rejected_eff))
                        return res
                    except Exception as exc_eff:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc_eff):
                            raise
                # 2) Independently strip prompt_cache_key (never poison Claude/Gemini cache_control).
                if "prompt_cache_key" in cur_kw:
                    check_cancelled()
                    cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=False, drop_effort=False)
                    try:
                        res = self._chat_streaming(cur_kw, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
                        self._mark_prompt_cache_key_unsupported(ml)
                        return res
                    except Exception as exc2:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc2):
                            raise
                # 3) Independently strip cache_control if still rejected.
                if use_cc:
                    check_cancelled()
                    cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=True, drop_effort=False)
                    try:
                        res = self._chat_streaming(cur_kw, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
                        self._mark_cache_control_unsupported(ml)
                        return res
                    except Exception as exc3:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc3):
                            raise
                # 4) Strip both cache hints and reasoning_effort together.
                if "reasoning_effort" in cur_kw:
                    check_cancelled()
                    rejected_eff = str(cur_kw["reasoning_effort"])
                    cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=True, drop_effort=True)
                    try:
                        res = self._chat_streaming(cur_kw, _tracked_text, on_reasoning=r_cb, include_usage=use_stream_opts)
                        self._unsupported_efforts.add((model, rejected_eff))
                        return res
                    except Exception as exc4:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc4):
                            raise
                # 5) Retry streaming without `stream_options` before dropping to non-streaming.
                if use_stream_opts:
                    check_cancelled()
                    try:
                        res = self._chat_streaming(cur_kw, _tracked_text, on_reasoning=r_cb, include_usage=False)
                        self._stream_options_unsupported = True
                        return res
                    except Exception as exc5:
                        check_cancelled()
                        if emitted_any or not self._is_bad_request(exc5):
                            raise
                # Final fallback: non-streaming call using already-stripped kwargs.
                fallback_kw = cur_kw
        else:
            fallback_kw = kwargs

        check_cancelled()
        started = time.perf_counter()
        try:
            response = self._client.chat.completions.create(**fallback_kw)
        except Exception as first_exc:
            check_cancelled()
            if not self._is_bad_request(first_exc):
                raise
            cur_kw = dict(fallback_kw)
            response = None
            if eff_max_tokens > max_tokens and self._is_max_tokens_error(first_exc):
                clamped = min(max_tokens, 8192)
                clamped_kw = {**cur_kw, "max_tokens": clamped}
                try:
                    response = self._client.chat.completions.create(**clamped_kw)
                    self._max_tokens_cap[model] = clamped
                except Exception as exc_mt:
                    if not self._is_bad_request(exc_mt):
                        raise
                    cur_kw = clamped_kw
            if response is None and "reasoning_effort" in cur_kw:
                rejected_eff = str(cur_kw["reasoning_effort"])
                no_eff_kw = _strip_optional(cur_kw, drop_cache_key=False, drop_cache_control=False, drop_effort=True)
                try:
                    response = self._client.chat.completions.create(**no_eff_kw)
                    self._unsupported_efforts.add((model, rejected_eff))
                except Exception as exc_eff:
                    if not self._is_bad_request(exc_eff):
                        raise
            if response is None and "prompt_cache_key" in cur_kw:
                cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=False, drop_effort=False)
                try:
                    response = self._client.chat.completions.create(**cur_kw)
                    self._mark_prompt_cache_key_unsupported(ml)
                except Exception as exc2:
                    if not self._is_bad_request(exc2):
                        raise
            if response is None and use_cc:
                cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=True, drop_effort=False)
                try:
                    response = self._client.chat.completions.create(**cur_kw)
                    self._mark_cache_control_unsupported(ml)
                except Exception as exc3:
                    if not self._is_bad_request(exc3):
                        raise
            if response is None and "reasoning_effort" in cur_kw:
                rejected_eff = str(cur_kw["reasoning_effort"])
                cur_kw = _strip_optional(cur_kw, drop_cache_key=True, drop_cache_control=True, drop_effort=True)
                response = self._client.chat.completions.create(**cur_kw)
                self._unsupported_efforts.add((model, rejected_eff))
            if response is None:
                raise
        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        out = self._to_internal_response(response)
        out.usage["latency_ms"] = latency_ms
        if on_reasoning is not None:
            for r in out.reasoning_blocks:
                on_reasoning(r)
        return out

    def _chat_streaming(
        self,
        kwargs: dict[str, Any],
        on_text: "Callable[[str], None]",
        *,
        on_reasoning: "Callable[[str], None] | None" = None,
        include_usage: bool = True,
    ) -> LLMResponse:
        """Stream chunks, forward text deltas, and reassemble an LLMResponse.

        Tool-call arguments arrive fragmented across chunks (keyed by index), so
        we accumulate them and parse once at the end -- mirroring the non-stream
        path's defensive JSON handling.
        """
        stream_kwargs = dict(kwargs)
        stream_kwargs["stream"] = True
        # Ask for a trailing usage chunk; providers that support it give us
        # accurate telemetry, others simply omit it.
        if include_usage:
            stream_kwargs["stream_options"] = {"include_usage": True}

        started = time.perf_counter()
        ttft_ms: float | None = None
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        # index -> {"id", "name", "args_parts"}
        tool_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish = ""

        check_cancelled()
        stream = self._client.chat.completions.create(**stream_kwargs)
        for chunk in stream_items(stream):
            usage_obj = getattr(chunk, "usage", None)
            if usage_obj is not None:
                usage = self._extract_usage(usage_obj)
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)
            if delta is not None:
                reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if isinstance(reasoning, str) and reasoning:
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                    reasoning_parts.append(reasoning)
                    if on_reasoning is not None:
                        on_reasoning(reasoning)
                content = getattr(delta, "content", None)
                if content:
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                    text_parts.append(content)
                    on_text(content)
                for tc in (getattr(delta, "tool_calls", None) or []):
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                    idx = getattr(tc, "index", 0) or 0
                    slot = tool_acc.setdefault(idx, {"id": "", "name": "", "args_parts": []})
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] = fn.name
                        if getattr(fn, "arguments", None):
                            slot["args_parts"].append(fn.arguments)
            if getattr(choice, "finish_reason", None):
                finish = choice.finish_reason

        usage["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        if ttft_ms is not None:
            usage["ttft_ms"] = ttft_ms
        joined_tools = {
            idx: {"id": s["id"], "name": s["name"], "args": "".join(s["args_parts"])}
            for idx, s in tool_acc.items()
        }
        return self._assemble_streamed(
            "".join(text_parts),
            joined_tools,
            usage,
            finish,
            reasoning="".join(reasoning_parts),
        )

    @staticmethod
    def _extract_usage(usage_obj: Any) -> dict[str, Any]:
        ipt = _int_field(usage_obj, "prompt_tokens", "input_tokens")
        out_tok = _int_field(usage_obj, "completion_tokens", "output_tokens")
        usage: dict[str, Any] = {
            "input_tokens": ipt,
            "output_tokens": out_tok,
        }
        details = _field(usage_obj, "prompt_tokens_details") or _field(usage_obj, "input_tokens_details")
        details_cached = _optional_count(details, "cached_tokens", "cache_read_tokens", "cacheReadInputTokens")
        top_cached = _optional_count(usage_obj, "prompt_cache_hit_tokens", "cached_tokens")
        if not ipt and top_cached is not None and _has_field(usage_obj, "prompt_cache_miss_tokens"):
            ipt = top_cached + _int_field(usage_obj, "prompt_cache_miss_tokens")
            usage["input_tokens"] = ipt
        details_write = 0
        # Anthropic-style cache-write fields some relays (e.g. ZenMux) put inside
        # prompt_tokens_details. Their presence also means `prompt_tokens` is the
        # *uncached* remainder (Anthropic accounting), not an inclusive total.
        anthropic_details = False
        if details is not None:
            details_write = _int_field(
                details, "cache_creation_tokens", "cache_write_tokens",
                "cacheCreationInputTokens", "cache_creation_input_tokens",
            )
            ephemeral = (_int_field(details, "ephemeral_5m_input_tokens")
                         + _int_field(details, "ephemeral_1h_input_tokens"))
            details_write = details_write or ephemeral
            anthropic_details = _has_field(
                details, "cacheCreationInputTokens", "cache_creation_input_tokens", "cacheReadInputTokens",
                "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens",
            )
        # Relay-reported billed cost (ZenMux: usage.cost as a decimal string).
        provider_cost = _field(usage_obj, "cost")
        if provider_cost not in (None, ""):
            try:
                usage["provider_cost_usd"] = float(provider_cost)
            except (TypeError, ValueError):
                pass
        anthropic_cached = _optional_count(usage_obj, "cache_read_input_tokens", "cache_read_tokens")
        cached = details_cached or top_cached or anthropic_cached or 0
        if any(v is not None for v in (details_cached, top_cached, anthropic_cached)):
            usage["cache_read_tokens"] = cached
        cache_write = _int_field(usage_obj, "cache_creation_input_tokens", "cache_write_tokens") or details_write
        if cache_write:
            usage["cache_write_tokens"] = cache_write

        # Standard OpenAI `prompt_tokens` includes `cached_tokens`, whereas
        # Claude-passthrough relays often report uncached-only `prompt_tokens`
        # alongside Anthropic cache fields (or `prompt_tokens < cached + cache_write`).
        if (cached + cache_write) > 0:
            is_exclusive = anthropic_details or (ipt < cached + cache_write) or (
                not (details_cached or top_cached) and (anthropic_cached or cache_write)
            )
            if is_exclusive:
                usage["cache_exclusive"] = True
                usage["total_input_tokens"] = ipt + cached + cache_write
            else:
                usage["total_input_tokens"] = ipt
        return usage

    @staticmethod
    def _assemble_streamed(
        text: str,
        tool_acc: dict[int, dict[str, str]],
        usage: dict[str, Any],
        finish: str,
        *,
        reasoning: str = "",
    ) -> LLMResponse:
        text_blocks: list[str] = []
        tool_calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []

        if reasoning:
            raw.append({"type": "reasoning", "reasoning": reasoning})

        if text:
            text_blocks.append(text)
            raw.append({"type": "text", "text": text})

        for idx in sorted(tool_acc):
            slot = tool_acc[idx]
            args_raw = slot.get("args") or ""
            try:
                parsed = json.loads(args_raw) if args_raw else {}
            except json.JSONDecodeError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {"value": parsed}
            tool_calls.append(ToolCall(id=slot.get("id", ""), name=slot.get("name", ""), input=parsed))
            raw.append({
                "type": "tool_use",
                "id": slot.get("id", ""),
                "name": slot.get("name", ""),
                "input": parsed,
            })

        stop_reason = {
            "tool_calls": "tool_use",
            "stop": "end_turn",
            "length": "max_tokens",
        }.get(finish or "", finish or "")

        return LLMResponse(
            text_blocks=text_blocks,
            tool_calls=tool_calls,
            raw_content=raw,
            stop_reason=stop_reason,
            usage=usage,
            reasoning_blocks=[reasoning] if reasoning else [],
        )

    # ---------- inbound translation ----------

    @staticmethod
    def _to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]

    @staticmethod
    def _with_cache_control(oa_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach Anthropic-style `cache_control: {"type": "ephemeral"}` breakpoints
        for Claude models routed through OpenAI-compatible gateways (e.g. ZenMux /
        OpenRouter). Marks the system prompt and two recent messages so the
        prefix stays cached across turns without mutating the original list."""
        if not oa_messages:
            return oa_messages
        out = [dict(m) for m in oa_messages]
        cc = {"type": "ephemeral"}

        def _mark(idx: int) -> None:
            msg = out[idx]
            content = msg.get("content")
            if isinstance(content, str) and content:
                msg["content"] = [{"type": "text", "text": content, "cache_control": cc}]
            elif isinstance(content, list) and content:
                blocks = [dict(b) if isinstance(b, dict) else b for b in content]
                for i in range(len(blocks) - 1, -1, -1):
                    if isinstance(blocks[i], dict) and blocks[i].get("type") == "text":
                        blocks[i]["cache_control"] = cc
                        break
                msg["content"] = blocks

        if out[0].get("role") == "system":
            _mark(0)
        # Walk backwards to place up to 2 rolling breakpoints across user/assistant/tool
        # messages so multi-step tool loops cache accumulated tool outputs (falls back
        # cleanly via 400 handler if a relay rejects cache_control on tool messages).
        marked = 0
        for idx in range(len(out) - 1, -1, -1):
            role = out[idx].get("role")
            content = out[idx].get("content")
            if role in ("user", "assistant", "tool") and (
                (isinstance(content, str) and content)
                or (isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content))
            ):
                _mark(idx)
                marked += 1
                if marked >= 2:
                    break
        return out

    @classmethod
    def _to_openai_messages(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Only replay `reasoning_content` for assistant messages in the CURRENT
        # turn (after the latest real user prompt). Stripping historical turns'
        # reasoning_content follows DeepSeek/Kimi best practices and avoids
        # re-sending tens of thousands of stale thinking tokens on long chats.
        last_real_user_idx = -1
        for i, m in enumerate(messages):
            if m.get("role") != "user":
                continue
            c = m.get("content")
            if isinstance(c, str):
                last_real_user_idx = i
            elif isinstance(c, list):
                has_tool_result = any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in c
                )
                if not has_tool_result:
                    last_real_user_idx = i

        has_current_turn_reasoning = any(
            idx > last_real_user_idx
            and m.get("role") == "assistant"
            and isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") in ("reasoning", "thinking") for b in m["content"])
            for idx, m in enumerate(messages)
        )
        out: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            role = msg.get("role", "user")
            content = msg.get("content")
            if isinstance(content, str):
                out.append({"role": role, "content": content})
                continue
            if not isinstance(content, list):
                continue

            if role == "assistant":
                text_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                keep_reasoning = idx > last_real_user_idx
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        text_parts.append(block.get("text", ""))
                    elif btype in ("reasoning", "thinking"):
                        if keep_reasoning:
                            rtxt = block.get("reasoning") or block.get("thinking") or block.get("text") or ""
                            if isinstance(rtxt, str) and rtxt:
                                reasoning_parts.append(rtxt)
                    elif btype == "tool_use":
                        tool_calls.append({
                            "id": block.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": block.get("name", ""),
                                "arguments": json.dumps(block.get("input") or {}),
                            },
                        })
                merged_text = "\n".join(t for t in text_parts if t)
                merged_reasoning = "\n".join(reasoning_parts)
                # Skip truncated ghost assistant turns from prior history that have
                # neither text nor tool calls (e.g. a reasoning-only max_tokens cutoff)
                # so they do not confuse subsequent turns on upstream APIs.
                if not merged_text and not tool_calls and not keep_reasoning:
                    continue
                # OpenAI requires content=None (not "") when only tool_calls are present.
                msg_out: dict[str, Any] = {
                    "role": "assistant",
                    "content": merged_text or None,
                }
                if keep_reasoning:
                    if merged_reasoning:
                        msg_out["reasoning_content"] = merged_reasoning
                    elif tool_calls and has_current_turn_reasoning:
                        msg_out["reasoning_content"] = ""
                if tool_calls:
                    msg_out["tool_calls"] = tool_calls
                out.append(msg_out)
            else:
                # role == "user" with list content: either tool_results or text blocks.
                tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
                if tool_results:
                    # Each tool_result becomes its own `tool` role message in OpenAI.
                    for tr in tool_results:
                        body = tr.get("content")
                        if isinstance(body, list):
                            body = "".join(
                                b.get("text", "") for b in body
                                if isinstance(b, dict)
                            )
                        if tr.get("is_error"):
                            body = f"[ERROR] {body}"
                        out.append({
                            "role": "tool",
                            "tool_call_id": tr.get("tool_use_id", ""),
                            "content": str(body if body is not None else ""),
                        })
                    # Preserve trailing text blocks (e.g. `<mode_change>`, `<todo_reminder>`,
                    # `<turn_note>`) attached alongside tool_results.
                    trailing_text = "\n\n".join(
                        str(b.get("text", "")).strip()
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip()
                    )
                    if trailing_text:
                        out.append({"role": "user", "content": trailing_text})
                elif any(isinstance(b, dict) and b.get("type") == "image" for b in content):
                    # Multimodal user turn: text + image parts (OpenAI vision shape).
                    parts: list[dict[str, Any]] = []
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "text":
                            parts.append({"type": "text", "text": b.get("text", "")})
                        elif b.get("type") == "image":
                            url = cls._image_url(b.get("source") or {})
                            if url:
                                parts.append({"type": "image_url", "image_url": {"url": url}})
                    out.append({"role": "user", "content": parts})
                else:
                    text = "".join(
                        b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                    out.append({"role": "user", "content": text})
        return out

    @staticmethod
    def _image_url(source: dict[str, Any]) -> str:
        """Anthropic image `source` block -> OpenAI image_url string."""
        if source.get("type") == "base64":
            media = source.get("media_type", "image/png")
            return f"data:{media};base64,{source.get('data', '')}"
        if source.get("type") == "url":
            return str(source.get("url", ""))
        return ""

    # ---------- outbound translation ----------

    @classmethod
    def _to_internal_response(cls, response: Any) -> LLMResponse:
        text_blocks: list[str] = []
        reasoning_blocks: list[str] = []
        tool_calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []

        choice = response.choices[0] if getattr(response, "choices", None) else None
        message = getattr(choice, "message", None) if choice else None

        if message is not None:
            reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
            if isinstance(reasoning, str) and reasoning:
                reasoning_blocks.append(reasoning)
                raw.append({"type": "reasoning", "reasoning": reasoning})
            content = getattr(message, "content", None)
            if content:
                text_blocks.append(content)
                raw.append({"type": "text", "text": content})

            for tc in (getattr(message, "tool_calls", None) or []):
                fn = getattr(tc, "function", None)
                if fn is None:
                    continue
                args_raw = getattr(fn, "arguments", "") or ""
                try:
                    parsed = json.loads(args_raw) if args_raw else {}
                except json.JSONDecodeError:
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {"value": parsed}
                tc_id = getattr(tc, "id", "") or ""
                tc_name = getattr(fn, "name", "") or ""
                tool_calls.append(ToolCall(id=tc_id, name=tc_name, input=parsed))
                raw.append({
                    "type": "tool_use",
                    "id": tc_id,
                    "name": tc_name,
                    "input": parsed,
                })

        usage_obj = getattr(response, "usage", None)
        usage: dict[str, Any] = cls._extract_usage(usage_obj) if usage_obj is not None else {}

        finish = getattr(choice, "finish_reason", "") if choice else ""
        # Map OpenAI finish reasons onto Anthropic-shaped names so callers can
        # treat both providers uniformly.
        stop_reason = {
            "tool_calls": "tool_use",
            "stop": "end_turn",
            "length": "max_tokens",
        }.get(finish or "", finish or "")

        return LLMResponse(
            text_blocks=text_blocks,
            tool_calls=tool_calls,
            raw_content=raw,
            stop_reason=stop_reason,
            usage=usage,
            reasoning_blocks=reasoning_blocks,
        )
