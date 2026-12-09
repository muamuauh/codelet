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

SANDBOX_MODES = ("workspace-write", "read-only", "off")
SANDBOX_BACKENDS = ("auto", "native", "wsl_bwrap", "docker", "off")
SANDBOX_NETWORK_MODES = ("allowlist", "off", "allow")

DEFAULT_SANDBOX_ALLOWED_DOMAINS: tuple[str, ...] = (
    # Core Python / Node / Git registries
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "codeload.github.com",
    # Conda / ML / Package ecosystems
    "repo.anaconda.com",
    "conda.anaconda.org",
    "huggingface.co",
    "cdn-lfs.huggingface.co",
    "cdn-lfs-us-1.huggingface.co",
    # Common CN mirrors
    "pypi.tuna.tsinghua.edu.cn",
    "mirrors.tuna.tsinghua.edu.cn",
    "mirrors.aliyun.com",
    "registry.npmmirror.com",
    "hf-mirror.com",
)


@dataclass
class SandboxConfig:
    """Unified sandbox configuration across file tools, web_fetch, and bash.

    Defaults to `workspace-write` + `auto` backend (native Windows/Linux/macOS
    isolation without requiring Docker Desktop) + `allowlist` outbound network.
    """
    mode: str = "workspace-write"         # workspace-write | read-only | off
    backend: str = "auto"                 # auto | native | wsl_bwrap | docker | off
    network: str = "allowlist"            # allowlist | off | allow
    allowed_domains: list[str] = field(default_factory=lambda: list(DEFAULT_SANDBOX_ALLOWED_DOMAINS))
    extra_writable_dirs: list[str] = field(default_factory=list)
    extra_readable_dirs: list[str] = field(default_factory=list)
    allow_sensitive_paths: list[str] = field(default_factory=list)
    env_passthrough: list[str] = field(default_factory=list)
    memory_limit_mb: int = 4096
    max_processes: int = 64
    docker_image: str = "python:3.12-slim"
    wsl_distro: str = "Ubuntu-24.04"

    def normalized(self) -> "SandboxConfig":
        mode = self.mode if self.mode in SANDBOX_MODES else "workspace-write"
        backend = self.backend if self.backend in SANDBOX_BACKENDS else "auto"
        network = self.network if self.network in SANDBOX_NETWORK_MODES else "allowlist"
        return SandboxConfig(
            mode=mode,
            backend=backend,
            network=network,
            allowed_domains=[str(d).strip().lower() for d in (self.allowed_domains or []) if str(d).strip()],
            extra_writable_dirs=[str(p).strip() for p in (self.extra_writable_dirs or []) if str(p).strip()],
            extra_readable_dirs=[str(p).strip() for p in (self.extra_readable_dirs or []) if str(p).strip()],
            allow_sensitive_paths=[str(p).strip() for p in (self.allow_sensitive_paths or []) if str(p).strip()],
            env_passthrough=[str(k).strip() for k in (self.env_passthrough or []) if str(k).strip()],
            memory_limit_mb=max(256, min(65536, int(self.memory_limit_mb or 4096))),
            max_processes=max(8, min(1024, int(self.max_processes or 64))),
            docker_image=str(self.docker_image or "python:3.12-slim").strip() or "python:3.12-slim",
            wsl_distro=str(self.wsl_distro or "Ubuntu-24.04").strip() or "Ubuntu-24.04",
        )

    def to_dict(self) -> dict[str, Any]:
        c = self.normalized()
        return {
            "mode": c.mode,
            "backend": c.backend,
            "network": c.network,
            "allowed_domains": list(c.allowed_domains),
            "extra_writable_dirs": list(c.extra_writable_dirs),
            "extra_readable_dirs": list(c.extra_readable_dirs),
            "allow_sensitive_paths": list(c.allow_sensitive_paths),
            "env_passthrough": list(c.env_passthrough),
            "memory_limit_mb": c.memory_limit_mb,
            "max_processes": c.max_processes,
            "docker_image": c.docker_image,
            "wsl_distro": c.wsl_distro,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "SandboxConfig":
        if not isinstance(raw, dict):
            return cls()
        d = cls()
        if "mode" in raw and raw["mode"] is not None:
            d.mode = str(raw["mode"]).strip().lower()
        if "backend" in raw and raw["backend"] is not None:
            d.backend = str(raw["backend"]).strip().lower()
        if "network" in raw and raw["network"] is not None:
            d.network = str(raw["network"]).strip().lower()
        if isinstance(raw.get("allowed_domains"), list):
            d.allowed_domains = [str(x) for x in raw["allowed_domains"] if str(x).strip()]
        if isinstance(raw.get("extra_writable_dirs"), list):
            d.extra_writable_dirs = [str(x) for x in raw["extra_writable_dirs"] if str(x).strip()]
        if isinstance(raw.get("extra_readable_dirs"), list):
            d.extra_readable_dirs = [str(x) for x in raw["extra_readable_dirs"] if str(x).strip()]
        if isinstance(raw.get("allow_sensitive_paths"), list):
            d.allow_sensitive_paths = [str(x) for x in raw["allow_sensitive_paths"] if str(x).strip()]
        if isinstance(raw.get("env_passthrough"), list):
            d.env_passthrough = [str(x) for x in raw["env_passthrough"] if str(x).strip()]
        if raw.get("memory_limit_mb") is not None:
            try:
                d.memory_limit_mb = int(raw["memory_limit_mb"])
            except (TypeError, ValueError):
                pass
        if raw.get("max_processes") is not None:
            try:
                d.max_processes = int(raw["max_processes"])
            except (TypeError, ValueError):
                pass
        if raw.get("docker_image"):
            d.docker_image = str(raw["docker_image"]).strip()
        if raw.get("wsl_distro"):
            d.wsl_distro = str(raw["wsl_distro"]).strip()
        return d.normalized()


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

    # Sandbox (Docker-free native OS sandbox + proxy allowlist + path boundaries)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)

    # Permissions
    permission_mode: PermissionMode = PermissionMode.ASK
    allowed_commands: list[str] = field(default_factory=lambda: [
        "ls", "dir", "cat", "head", "tail", "wc", "find", "grep", "rg",
        "git status", "git diff", "git log", "git branch",
        "python -m pytest", "pytest", "node --test",
        "echo", "pwd", "which", "where", "date",
    ])
    denied_patterns: list[str] = field(default_factory=lambda: [
        "rm -rf /", "rm -rf ~", "sudo rm",
        "git push --force", "git reset --hard",
        "> /dev/sda", "mkfs", "dd if=",
        ":(){ :|:& };:",
    ])
