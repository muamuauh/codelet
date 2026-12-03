"""Configuration -- single source of runtime settings.

P1 keeps this minimal (mirrors original). Later phases extend with settings.json
loader, hooks, and skill paths.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PermissionMode(Enum):
    NORMAL = "normal"
    ASK = "ask"
    AUTO = "auto"
    PLAN = "plan"


class LLMProvider(Enum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"  # OpenAI-compatible (DeepSeek/Ollama/SiliconFlow); P5


REASONING_EFFORTS = ("auto", "off", "low", "medium", "high")


@dataclass
class Config:
    # Model + provider (the (provider, model, base_url, api_key) quartet)
    provider: LLMProvider = LLMProvider.ANTHROPIC
    model: str = "claude-sonnet-4-5"
    base_url: str | None = None
    api_key: str | None = None
    profile_name: str | None = None  # diagnostic; what profile produced this config

    # Loop
    max_turns: int = 60
    # AUTO mode: when the model ends a turn while its todo list still has open
    # items, continue automatically (up to `auto_continue_max` times per user turn).
    auto_continue: bool = True
    auto_continue_max: int = 5
    max_tokens: int = 8192
    reasoning_effort: str = "auto"   # auto | off | low | medium | high

    # Streaming: print assistant text token-by-token + show a spinner while
    # waiting for the first token. Auto-disabled for non-TTY output and for
    # subagents (their text isn't shown live). Toggle with --no-stream.
    stream: bool = True

    # Context
    max_context_messages: int = 800             # L3 hard ceiling (1 tool step = 2 msgs)
    max_output_chars: int = 16_000              # L0: longer tool outputs spill to a temp file

    # SubAgent (`task` tool)
    subagent_max_turns: int = 20                # max tool-loop steps per subagent
    subagent_max_depth: int = 2                 # max nested subagent recursion depth
    subagent_max_summary_chars: int = 8_000     # max characters returned by a subagent
    subagent_model: str = ""                    # optional cheaper model override for subagents (empty = inherit)
    subagent_reasoning_effort: str = "low"      # auto | off | low | medium | high

    # Auxiliary cheap model (session titles, subagent synthesis, compaction fallback)
    aux_model: str = ""
    # Optional per-turn cost guard in USD (0 = unlimited; pauses autonomous loops when exceeded)
    turn_cost_limit_usd: float = 0.0

    # Compaction (P4; layers documented in context.py). Per profile, see
    # cli._build_config: `context_window` and `compact_model` follow the model.
    context_window: int = 200_000               # tokens; sonnet-4-5 default
    compact_clear_ratio: float = 0.5            # L1: clear old tool outputs past ratio * window
    compact_clear_max_tokens: int = 250_000     # L1: absolute ceiling so 1M-window models use ~25% before L1 clears
    compact_cache_ttl_seconds: int = 270        # L1: defer prefix-breaking clears while prompt cache is hot (<5m)
    compact_hot_clear_ratio: float = 0.60       # L1: hot-cache safety ceiling before forcing L1 clear
    compact_clear_min_chars: int = 1_500        # L1: only outputs longer than this are cleared
    # L1: also keep the newest tool outputs up to this many (heuristic) tokens beyond
    # the always-kept tail, so a batch clear doesn't wipe what the model is working
    # with. None = half of the L1 threshold; 0 = keep only the tail.
    compact_clear_keep_tokens: int | None = None
    compact_threshold_ratio: float = 0.75       # L2: summarize past ratio * window
    compact_keep_recent: int = 16               # last N messages always preserved verbatim
    # L2: gentle sliding tail token budget (for real >=32K windows) so L2 drops
    # context smoothly to ~15-25% instead of cliff-dropping to 1-2%. 0 = count-only.
    compact_keep_recent_tokens: int = 60_000
    compact_model: str = "claude-haiku-4-5"     # cheap summarizer
    compact_summary_target_tokens: int = 2_000  # seven structured sections

    # Hooks (P4): keyed by event name -> list of {"matcher": "...", "command": "..."}
    hooks: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    # Telemetry pricing overrides (USD per million tokens)
    pricing_overrides: dict[str, dict[str, float]] = field(default_factory=dict)
    # Spend source: "auto" (relay-reported cost, else estimate) | "estimate" | "provider".
    cost_source: str = "auto"

    # Plugins (P8): the `plugins` block from settings.json --
    # {"enabled": [...], "config": {name: {...}}}. Empty = no plugins.
    plugins: dict[str, Any] = field(default_factory=dict)

    # Permissions
    permission_mode: PermissionMode = PermissionMode.ASK
    allowed_commands: list[str] = field(default_factory=lambda: [
        "ls", "dir", "cat", "head", "tail", "wc", "find", "grep", "rg",
        "git status", "git diff", "git log", "git branch",
        "python", "python3", "pip", "npm", "node",
        "echo", "pwd", "which", "where", "env", "date",
    ])
    denied_patterns: list[str] = field(default_factory=lambda: [
        "rm -rf /", "rm -rf ~", "sudo rm",
        "git push --force", "git reset --hard",
        "> /dev/sda", "mkfs", "dd if=",
        ":(){ :|:& };:",
    ])
