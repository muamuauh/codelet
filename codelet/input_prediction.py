"""Three-tier Input Prediction engine (L1 Post-turn + L2 Mid-typing Inline AI).

L0 (instant client-side reply cue & workspace history prefix match) lives in the
web frontend for 0ms responsiveness. This module implements the server-side AI
layers:

  - L1 (`predict_next_input`): Runs fire-and-forget right after a turn finishes,
    proposing a single concise follow-up prompt in the user's own voice (or ""
    when no obvious next step exists). Supports two modes:
      * "aux" (default): compact context sent to `aux_model` (cheap & fast across
        all providers, no risk of expensive long-context cache reads).
      * "cache_fork" (Codex / Claude Code style): reuses the exact main-turn
        `system` + `tools` + `messages` prefix so KV prompt caching hits ~99%,
        appending a tiny prediction prompt without executing any tool calls.
        Automatically falls back to "aux" if the context exceeds the safety cap
        or if the fork call fails.

  - L2 (`predict_inline_completion`): Triggered after a brief typing pause when
    local history has no prefix match, returning ONLY the suffix to append right
    after the user's cursor.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
from typing import Any

from .config import Config

INPUT_PREDICTION_MODES: tuple[str, ...] = ("aux", "cache_fork")
DEFAULT_CACHE_FORK_MAX_TOKENS = 80_000
MAX_PREDICTION_CHARS = 80
MAX_INLINE_SUFFIX_CHARS = 64

_NONE_TOKENS = frozenset({
    "none", "null", "n/a", "na", "empty", "无", "无建议", "不需要", "无需预测", "暂无",
})

# Assistant-voiced openers that mean the model answered as the assistant instead of predicting the user.
_ASSISTANT_VOICE_RE = re.compile(
    r"^(?:好的[，,。!！\s]*我(?:来|先|将|会)|我(?:来|先|将|会|可以)(?:帮你|为你)?|接下来我将|"
    r"sure[,!\s]+i(?:'ll| will)|i(?:'ll| will| can) (?:help|now|start))",
    re.I,
)
# Valid single-character replies (e.g. numbered option "1"-"9", letter choice "A"-"F"/"y"/"n", or single CJK reply like "好").
_VALID_SINGLE_CHAR_RE = re.compile(r"^(?:[1-9A-Fa-fYyNn]|[\u4e00-\u9fff])$")

_L1_AUX_SYSTEM = """\
You predict the user's SINGLE most likely next message in an AI coding assistant chat.
Write strictly from the USER's perspective, matching the language and concise phrasing style
of the user's recent messages (e.g., Simplified Chinese if the user writes in Chinese).

Rules:
1. Output ONLY one short, natural prompt the user would actually type next (4-26 Chinese chars or 2-10 English words).
2. Base it concretely on what just happened (e.g., running tests after edits, committing/pushing, fixing a failure, continuing to the next phase, or answering a direct question the assistant just asked).
3. When the assistant offered numbered options (1/2/3), prefer a brief self-explanatory reply combining the choice and intent (e.g., "2，排查重复调用" or "1，先记下这几条") rather than a bare digit alone.
4. If the assistant finished a standalone factual Q&A with no obvious follow-up action, output exactly: NONE
5. Never speak as the assistant. Never add quotes, bullets, labels, or explanations."""

_L1_FORK_USER_PROMPT = (
    "[SYSTEM INSTRUCTION - INPUT PREDICTION ONLY, DO NOT CALL TOOLS OR ANSWER AS ASSISTANT]\n"
    "Based on this conversation so far, predict the SINGLE short follow-up prompt the user "
    "is most likely to type next, matching the user's language and concise tone (<= 26 Chinese "
    "chars or <= 10 English words). If the assistant offered numbered options, combine the likely "
    "option with a brief intent (e.g., '2，排查重复调用') rather than a bare digit alone. "
    "Output ONLY the predicted user prompt with no quotes or explanation. "
    "If no clear follow-up exists, output exactly: NONE"
)

_L2_INLINE_SYSTEM = """\
You are an inline autocomplete engine for a developer typing a message to an AI coding assistant.
Given the user's partial input `PREFIX` and brief conversation context, predict ONLY the natural
continuation suffix immediately following `PREFIX`.

Rules:
1. Output ONLY the text that comes AFTER `PREFIX` — do NOT repeat `PREFIX`.
2. Keep the suffix short and direct (typically 4-24 Chinese chars or 2-10 English words, single line).
3. Match the language and style of `PREFIX` (respect leading space if English needs one).
4. If the intent is too ambiguous or `PREFIX` already looks complete, output exactly: NONE
5. Never wrap in quotes, markdown, or explanations."""


def normalize_input_prediction_config(raw: Any) -> dict[str, Any]:
    """Return normalized `input_prediction` settings dict."""
    src = raw if isinstance(raw, dict) else {}
    enabled = True if src.get("enabled") is None else bool(src.get("enabled"))
    mode = str(src.get("mode") or "aux").strip().lower()
    if mode not in INPUT_PREDICTION_MODES:
        mode = "aux"
    inline_ai_enabled = False if src.get("inline_ai_enabled") is None else bool(src.get("inline_ai_enabled"))
    model = str(src.get("model") or "").strip()
    try:
        cap = int(src.get("cache_fork_max_tokens") or DEFAULT_CACHE_FORK_MAX_TOKENS)
    except (TypeError, ValueError):
        cap = DEFAULT_CACHE_FORK_MAX_TOKENS
    cap = max(8_000, min(500_000, cap))
    return {
        "enabled": enabled,
        "mode": mode,
        "inline_ai_enabled": inline_ai_enabled,
        "model": model,
        "cache_fork_max_tokens": cap,
    }


def _strip_wrappers(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    # Strip fenced code block if model accidentally emitted one
    m = re.match(r"^```[a-zA-Z0-9_-]*\s*([\s\S]*?)\s*```$", s)
    if m:
        s = m.group(1).strip()
    # Keep only the first non-empty line
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines:
        return ""
    s = lines[0]
    # Remove common list/label prefixes
    s = re.sub(r"^(?:[-*•]\s*|(?:预测|建议|Next|Suggestion|Prompt)\s*[:：]\s*)", "", s, flags=re.I).strip()
    # Strip matching outer quotes
    quote_pairs = [('"', '"'), ("'", "'"), ("`", "`"), ("「", "」"), ("『", "』"), ("“", "”")]
    for lo, hi in quote_pairs:
        if len(s) >= 2 and s.startswith(lo) and s.endswith(hi):
            s = s[len(lo) : -len(hi)].strip()
    return s


def clean_post_turn_prediction(raw: str) -> str:
    """Validate and clean an L1 post-turn prediction; returns '' if noisy or empty."""
    s = _strip_wrappers(raw)
    if not s:
        return ""
    if s.lower().rstrip(".。!！") in _NONE_TOKENS:
        return ""
    if len(s) > MAX_PREDICTION_CHARS:
        return ""
    if len(s) == 1 and not _VALID_SINGLE_CHAR_RE.match(s):
        return ""
    if _ASSISTANT_VOICE_RE.match(s):
        return ""
    return s


def clean_inline_suffix(prefix: str, raw: str) -> str:
    """Clean an L2 inline completion suffix, stripping accidental prefix echoes."""
    if not raw:
        return ""
    # Preserve a single leading space if needed for English word boundary, while stripping newlines.
    first_line = ""
    for ln in raw.splitlines():
        if ln.strip():
            first_line = ln.rstrip()
            break
    if not first_line:
        return ""

    # Strip outer quotes only if they wrap the whole string (keep leading space if unquoted)
    stripped = first_line.strip()
    if stripped.lower().rstrip(".。!！") in _NONE_TOKENS:
        return ""
    for lo, hi in [('"', '"'), ("'", "'"), ("`", "`")]:
        if len(stripped) >= 2 and stripped.startswith(lo) and stripped.endswith(hi):
            first_line = stripped[1:-1]
            break

    # If the model echoed the entire prefix, slice it off
    if first_line.startswith(prefix):
        first_line = first_line[len(prefix) :]
    elif prefix.strip() and first_line.lstrip().startswith(prefix.strip()):
        idx = first_line.find(prefix.strip())
        first_line = first_line[idx + len(prefix.strip()) :]
    else:
        # Remove small tail/head overlap (e.g. prefix ends with "提交并" and model starts with "提交并推送")
        max_ov = min(len(prefix), len(first_line), 24)
        for k in range(max_ov, 1, -1):
            if prefix[-k:] == first_line[:k]:
                first_line = first_line[k:]
                break

    if not first_line or not first_line.strip():
        return ""
    if first_line.strip().lower().rstrip(".。!！") in _NONE_TOKENS:
        return ""
    if len(first_line) > MAX_INLINE_SUFFIX_CHARS:
        first_line = first_line[:MAX_INLINE_SUFFIX_CHARS].rstrip()
    return first_line


def _extract_recent_user_texts(messages: list[dict[str, Any]] | None, limit: int = 3) -> list[str]:
    if not messages:
        return []
    found: list[str] = []
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        text = ""
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            parts = [
                str(b.get("text") or "").strip()
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            text = " ".join(p for p in parts if p).strip()
        if text:
            found.append(text[:160])
            if len(found) >= limit:
                break
    found.reverse()
    return found


def _call_kwargs_with_optional(client: Any, base_kwargs: dict[str, Any], *, no_tools: bool = False) -> dict[str, Any]:
    kwargs = dict(base_kwargs)
    try:
        sig = inspect.signature(client.chat)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "reasoning_effort" in sig.parameters or has_varkw:
            kwargs["reasoning_effort"] = "off"
        if no_tools and ("tool_choice" in sig.parameters or has_varkw):
            kwargs["tool_choice"] = "none"
    except (TypeError, ValueError):
        pass
    return kwargs


async def predict_next_input(
    *,
    client: Any,
    config: Config,
    telemetry: Any,
    assistant_text: str,
    user_text: str = "",
    messages: list[dict[str, Any]] | None = None,
    system_prompt: str = "",
    tools_schema: list[dict[str, Any]] | None = None,
    context_tokens: int = 0,
    edited_files: list[str] | None = None,
    ran_tests: bool = False,
    git_dirty_count: int = 0,
    pred_cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """L1 post-turn predictor. Returns `(predicted_prompt, used_mode)`."""
    cfg = normalize_input_prediction_config(pred_cfg)
    if not cfg["enabled"] or client is None:
        return "", ""
    if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_input_prediction", False):
        return "", ""

    asst = (assistant_text or "").strip()
    edited = list(edited_files or [])
    if not asst and not edited:
        return "", ""

    # Mode 1: Codex / Claude Code-style cache_fork (preserve exact prefix & tools list!)
    want_fork = (
        cfg["mode"] == "cache_fork"
        and bool(messages)
        and bool(system_prompt)
        and (context_tokens <= 0 or context_tokens <= cfg["cache_fork_max_tokens"])
        and isinstance(messages[-1], dict)
        and messages[-1].get("role") == "assistant"
    )
    if want_fork:
        fork_model = config.model
        fork_messages = list(messages or []) + [{"role": "user", "content": _L1_FORK_USER_PROMPT}]
        fork_kwargs = _call_kwargs_with_optional(
            client,
            {
                "messages": fork_messages,
                "system": system_prompt,
                "tools": list(tools_schema or []),
                "model": fork_model,
                "max_tokens": 1024,
            },
            no_tools=True,
        )
        try:
            resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **fork_kwargs), timeout=12.0)
            if telemetry is not None and getattr(resp, "usage", None):
                with contextlib.suppress(Exception):
                    telemetry.record_aux(fork_model, resp.usage, "input_prediction")
            raw = " ".join(getattr(resp, "text_blocks", None) or []).strip()
            cleaned = clean_post_turn_prediction(raw)
            if cleaned or raw:
                return cleaned, "cache_fork"
            # Empty text_blocks (e.g. reasoning consumed budget) -> fall back to aux
        except Exception:
            # Graceful fallback to lightweight aux mode
            pass

    # Mode 2: Lightweight aux model with compact structured context
    aux_model = cfg["model"] or config.aux_model or config.model
    recent_users = _extract_recent_user_texts(messages, limit=3)
    if user_text.strip() and (not recent_users or recent_users[-1] != user_text.strip()[:160]):
        recent_users.append(user_text.strip()[:160])
    recent_users = recent_users[-3:]

    user_hist_block = "\n".join(f"- {u}" for u in recent_users) or "- (none)"
    files_line = ", ".join(edited[:8]) or "(none)"
    prompt_body = (
        f"Recent user messages (match this language & style):\n{user_hist_block}\n\n"
        f"Assistant's last reply (tail):\n{asst[-1200:]}\n\n"
        f"Turn signals: modified_files={files_line}; tests_ran={ran_tests}; git_dirty_files={git_dirty_count}\n"
        "Predict the user's single most likely next message (or NONE):"
    )
    aux_kwargs = _call_kwargs_with_optional(
        client,
        {
            "messages": [{"role": "user", "content": prompt_body}],
            "system": _L1_AUX_SYSTEM,
            "tools": [],
            "model": aux_model,
            "max_tokens": 1024,
        },
    )
    try:
        resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **aux_kwargs), timeout=12.0)
    except Exception:
        return "", ""

    if telemetry is not None and getattr(resp, "usage", None):
        with contextlib.suppress(Exception):
            telemetry.record_aux(aux_model, resp.usage, "input_prediction")

    raw = " ".join(getattr(resp, "text_blocks", None) or []).strip()
    return clean_post_turn_prediction(raw), "aux"


async def predict_inline_completion(
    *,
    client: Any,
    config: Config,
    telemetry: Any,
    prefix: str,
    messages: list[dict[str, Any]] | None = None,
    last_assistant_text: str = "",
    pred_cfg: dict[str, Any] | None = None,
) -> str:
    """L2 mid-typing inline completion. Returns ONLY the suffix after `prefix`."""
    cfg = normalize_input_prediction_config(pred_cfg)
    if not cfg["enabled"] or not cfg["inline_ai_enabled"] or client is None:
        return ""
    if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_input_prediction", False):
        return ""

    raw_prefix = str(prefix or "")
    if len(raw_prefix.strip()) < 4 or len(raw_prefix) > 400:
        return ""
    if raw_prefix.lstrip().startswith("/"):
        return ""

    model = cfg["model"] or config.aux_model or config.model
    recent_users = _extract_recent_user_texts(messages, limit=2)
    hist_line = " | ".join(recent_users) if recent_users else "(none)"
    asst_tail = (last_assistant_text or "").strip()[-500:] or "(none)"

    user_msg = (
        f"Recent user style: {hist_line}\n"
        f"Last assistant reply tail: {asst_tail}\n"
        f"PREFIX: {raw_prefix}\n"
        "Output ONLY the continuation suffix after PREFIX (or NONE):"
    )
    kwargs = _call_kwargs_with_optional(
        client,
        {
            "messages": [{"role": "user", "content": user_msg}],
            "system": _L2_INLINE_SYSTEM,
            "tools": [],
            "model": model,
            "max_tokens": 512,
        },
    )
    try:
        resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=6.0)
    except Exception:
        return ""

    if telemetry is not None and getattr(resp, "usage", None):
        with contextlib.suppress(Exception):
            telemetry.record_aux(model, resp.usage, "input_inline_predict")

    raw = " ".join(getattr(resp, "text_blocks", None) or [])
    return clean_inline_suffix(raw_prefix, raw)
