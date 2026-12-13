"""Anthropic LLM client -- thin wrapper over anthropic.Anthropic.messages.create."""
from __future__ import annotations

import time
from typing import Any, Callable

import anthropic

from .cancellation import check_cancelled, stream_items
from .base import LLMClient, LLMResponse, ToolCall


class AnthropicClient(LLMClient):
    provider_name = "anthropic"

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        kwargs: dict[str, Any] = {"max_retries": 0}
        if api_key:
            kwargs["api_key"] = api_key
        if base_url:
            kwargs["base_url"] = base_url
        self._client = anthropic.Anthropic(**kwargs)
        self._thinking_unsupported: set[str] = set()
        self._cache_control_unsupported: bool = False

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
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": self._sanitize_messages(messages),
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools

        eff = (reasoning_effort or "").strip().lower()
        budget_map = {"low": 2048, "medium": 6144, "high": 12288, "xhigh": 24576}
        if eff in budget_map and model not in self._thinking_unsupported:
            budget = budget_map[eff]
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if kwargs["max_tokens"] <= budget:
                kwargs["max_tokens"] = budget + 2048

        cached_kwargs = kwargs if self._cache_control_unsupported else self._with_cache_control(kwargs)

        started = time.perf_counter()
        if on_text is None:
            response = self._create_with_fallback(cached_kwargs, kwargs, max_tokens=max_tokens)
            out = self._assemble(response)
            out.usage["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
            if on_reasoning is not None:
                for r in out.reasoning_blocks:
                    on_reasoning(r)
            return out

        # Streaming: forward text & thinking deltas as they arrive, then assemble
        # the same LLMResponse from the final message.
        emitted_any = False

        def _run_stream(req_kwargs: dict[str, Any]) -> LLMResponse:
            nonlocal emitted_any
            ttft_ms: float | None = None
            with self._client.messages.stream(**req_kwargs) as stream:
                for event in stream_items(stream):
                    if getattr(event, "type", "") == "content_block_delta":
                        dtype = getattr(event.delta, "type", "")
                        if dtype == "text_delta":
                            emitted_any = True
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                            on_text(event.delta.text)
                        elif dtype == "thinking_delta" and on_reasoning is not None:
                            emitted_any = True
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                            thinking = getattr(event.delta, "thinking", "")
                            if thinking:
                                on_reasoning(thinking)
                out_res = self._assemble(stream.get_final_message())
                out_res.usage["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
                if ttft_ms is not None:
                    out_res.usage["ttft_ms"] = ttft_ms
                return out_res

        return self._stream_with_fallback(
            _run_stream, cached_kwargs, kwargs, max_tokens=max_tokens,
            was_emitted=lambda: emitted_any,
        )

    @staticmethod
    def _sanitize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop OpenAI-compat-only `reasoning` blocks when switching to Anthropic."""
        out: list[dict[str, Any]] = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "reasoning" for b in content
            ):
                filtered = [b for b in content if not (isinstance(b, dict) and b.get("type") == "reasoning")]
                out.append({**m, "content": filtered})
            else:
                out.append(m)
        return out

    @staticmethod
    def _with_cache_control(kwargs: dict[str, Any]) -> dict[str, Any]:
        """Attach Anthropic prompt-caching breakpoints (`ephemeral`) to system,
        the last tool definition, and the last message without mutating inputs."""
        ephemeral = {"type": "ephemeral"}
        out = dict(kwargs)

        sys_val = out.get("system")
        if isinstance(sys_val, str) and len(sys_val) >= 1024:
            out["system"] = [{"type": "text", "text": sys_val, "cache_control": ephemeral}]

        tools = out.get("tools")
        if isinstance(tools, list) and tools and isinstance(tools[-1], dict):
            tools_copy = list(tools)
            tools_copy[-1] = {**tools_copy[-1], "cache_control": ephemeral}
            out["tools"] = tools_copy

        msgs = out.get("messages")
        if isinstance(msgs, list) and msgs:
            msgs_copy = list(msgs)

            def _mark_msg(idx: int) -> None:
                if not isinstance(msgs_copy[idx], dict):
                    return
                m = dict(msgs_copy[idx])
                content = m.get("content")
                if isinstance(content, str) and content:
                    m["content"] = [{"type": "text", "text": content, "cache_control": ephemeral}]
                    msgs_copy[idx] = m
                elif isinstance(content, list) and content:
                    blocks = list(content)
                    # Anthropic forbids cache_control on thinking/redacted_thinking blocks.
                    for bi in range(len(blocks) - 1, -1, -1):
                        blk = blocks[bi]
                        if isinstance(blk, dict) and blk.get("type") not in ("thinking", "redacted_thinking"):
                            blocks[bi] = {**blk, "cache_control": ephemeral}
                            m["content"] = blocks
                            msgs_copy[idx] = m
                            break

            # Use up to 4 Anthropic breakpoints: system + tools[-1] + stable history boundary + tail.
            if len(msgs_copy) >= 2:
                _mark_msg(-2)
            _mark_msg(-1)
            out["messages"] = msgs_copy

        return out

    @staticmethod
    def _is_bad_request(exc: Exception) -> bool:
        if isinstance(exc, getattr(anthropic, "BadRequestError", ())):
            return True
        status = getattr(exc, "status_code", None)
        if status in (400, 422):
            return True
        msg = str(exc).lower()
        return any(tok in msg for tok in ("400", "invalid_request", "cache_control", "thinking"))

    def _create_with_fallback(
        self,
        cached_kwargs: dict[str, Any],
        plain_kwargs: dict[str, Any],
        *,
        max_tokens: int,
    ) -> Any:
        try:
            return self._client.messages.create(**cached_kwargs)
        except Exception as exc:
            if not self._is_bad_request(exc):
                raise
            # 1) If thinking failed, drop thinking first while KEEPING cache_control intact.
            if "thinking" in cached_kwargs:
                fb_cached = {k: v for k, v in cached_kwargs.items() if k != "thinking"}
                fb_cached["max_tokens"] = max_tokens
                try:
                    res = self._client.messages.create(**fb_cached)
                    self._thinking_unsupported.add(str(cached_kwargs.get("model") or ""))
                    return res
                except Exception as exc_t:
                    if not self._is_bad_request(exc_t):
                        raise
            # 2) Drop cache_control (keep thinking if present).
            if cached_kwargs is not plain_kwargs:
                try:
                    res = self._client.messages.create(**plain_kwargs)
                    self._cache_control_unsupported = True
                    return res
                except Exception as exc2:
                    if not self._is_bad_request(exc2) or "thinking" not in plain_kwargs:
                        raise
            elif "thinking" not in plain_kwargs:
                raise
            # 3) Drop both thinking and cache_control.
            fb = {k: v for k, v in plain_kwargs.items() if k != "thinking"}
            fb["max_tokens"] = max_tokens
            res = self._client.messages.create(**fb)
            self._thinking_unsupported.add(str(plain_kwargs.get("model") or ""))
            return res

    def _stream_with_fallback(
        self,
        run_stream: "Callable[[dict[str, Any]], LLMResponse]",
        cached_kwargs: dict[str, Any],
        plain_kwargs: dict[str, Any],
        *,
        max_tokens: int,
        was_emitted: "Callable[[], bool] | None" = None,
    ) -> LLMResponse:
        try:
            check_cancelled()
            return run_stream(cached_kwargs)
        except Exception as exc:
            check_cancelled()
            if (was_emitted and was_emitted()) or not self._is_bad_request(exc):
                raise
            if "thinking" in cached_kwargs:
                check_cancelled()
                fb_cached = {k: v for k, v in cached_kwargs.items() if k != "thinking"}
                fb_cached["max_tokens"] = max_tokens
                try:
                    res = run_stream(fb_cached)
                    self._thinking_unsupported.add(str(cached_kwargs.get("model") or ""))
                    return res
                except Exception as exc_t:
                    check_cancelled()
                    if (was_emitted and was_emitted()) or not self._is_bad_request(exc_t):
                        raise
            if cached_kwargs is not plain_kwargs:
                check_cancelled()
                try:
                    res = run_stream(plain_kwargs)
                    self._cache_control_unsupported = True
                    return res
                except Exception as exc2:
                    check_cancelled()
                    if (was_emitted and was_emitted()) or not self._is_bad_request(exc2) or "thinking" not in plain_kwargs:
                        raise
            elif "thinking" not in plain_kwargs:
                raise
            check_cancelled()
            fb = {k: v for k, v in plain_kwargs.items() if k != "thinking"}
            fb["max_tokens"] = max_tokens
            res = run_stream(fb)
            self._thinking_unsupported.add(str(plain_kwargs.get("model") or ""))
            return res

    @staticmethod
    def _assemble(response: Any) -> LLMResponse:
        text_blocks: list[str] = []
        reasoning_blocks: list[str] = []
        tool_calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []

        for block in response.content:
            if block.type == "text":
                text_blocks.append(block.text)
                raw.append({"type": "text", "text": block.text})
            elif block.type == "thinking":
                t = getattr(block, "thinking", "")
                sig = getattr(block, "signature", None)
                if t:
                    reasoning_blocks.append(t)
                blk: dict[str, Any] = {"type": "thinking", "thinking": t}
                if sig is not None:
                    blk["signature"] = sig
                raw.append(blk)
            elif block.type == "redacted_thinking":
                data = getattr(block, "data", "")
                raw.append({"type": "redacted_thinking", "data": data})
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name, input=dict(block.input)))
                raw.append({
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": dict(block.input),
                })

        usage: dict[str, Any] = {}
        if getattr(response, "usage", None):
            u = response.usage
            ipt = int(getattr(u, "input_tokens", 0) or 0)
            out_tok = int(getattr(u, "output_tokens", 0) or 0)
            cache_read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
            cache_write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
            usage = {
                "input_tokens": ipt,
                "output_tokens": out_tok,
                # Anthropic's `input_tokens` excludes cache read/creation tokens.
                "cache_exclusive": True,
                "total_input_tokens": ipt + cache_read + cache_write,
            }
            if getattr(u, "cache_read_input_tokens", None) is not None:
                usage["cache_read_tokens"] = cache_read
            if cache_write:
                usage["cache_write_tokens"] = cache_write

        return LLMResponse(
            text_blocks=text_blocks,
            tool_calls=tool_calls,
            raw_content=raw,
            stop_reason=getattr(response, "stop_reason", "") or "",
            usage=usage,
            reasoning_blocks=reasoning_blocks,
        )

    def count_tokens(self, text: str) -> int:
        # Anthropic SDK provides a token counter; fall back to heuristic if absent.
        try:
            result = self._client.messages.count_tokens(
                model="claude-sonnet-4-5",
                messages=[{"role": "user", "content": text}],
            )
            return int(getattr(result, "input_tokens", 0) or 0) or super().count_tokens(text)
        except Exception:
            return super().count_tokens(text)
