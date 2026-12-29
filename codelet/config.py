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
RISK_TIERS = ("standard", "elevated", "high-stakes")
PERMISSION_MODE_ORDER: dict[str, int] = {"plan": 0, "ask": 1, "normal": 2, "auto": 3}


def normalize_risk_tier(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    return val if val in RISK_TIERS else "standard"


def effective_permission_cap(risk_tier: str | None = "standard", explicit_cap: str | None = "") -> str:
    """Return the effective permission mode ceiling (`plan`/`ask`/`normal`/`auto` or `""`).

    - `standard`: no default cap (`""`, allows `auto`) unless `explicit_cap` tightens it.
    - `elevated`: allows Guarded `AUTO` by default (`""`), enforcing external side-effect
      confirmations (`git push`, `confirm_patterns`) unless `explicit_cap` tightens it.
    - `high-stakes`: defaults to `ask` to prevent accidental `AUTO` on live/production
      repos; if an explicit `explicit_cap` is configured by the user (e.g. `normal` or
      `auto`), honors it while Layer 1 redlines + forced confirmations stay mandatory.
    """
    tier = normalize_risk_tier(risk_tier)
    cap = str(explicit_cap or "").strip().lower()
    if cap not in PERMISSION_MODE_ORDER:
        cap = ""

    if cap:
        return "" if cap == "auto" else cap
    if tier == "high-stakes":
        return "ask"
    return ""


def clamp_permission_mode(
    mode: "PermissionMode | str",
    risk_tier: str | None = "standard",
    explicit_cap: str | None = "",
) -> tuple["PermissionMode", bool]:
    """Clamp `mode` to the effective ceiling for `(risk_tier, explicit_cap)`.

    Returns `(clamped_mode, was_clamped)`.
    """
    cur = mode if isinstance(mode, PermissionMode) else PermissionMode(str(mode).strip().lower())
    cap = effective_permission_cap(risk_tier, explicit_cap)
    if not cap:
        return cur, False
    if PERMISSION_MODE_ORDER[cur.value] > PERMISSION_MODE_ORDER[cap]:
        return PermissionMode(cap), True
    return cur, False
SUPERVISOR_LEVELS = ("conservative", "balanced", "autonomous")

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
    auto_allow_in_sandbox: bool = True    # standard workspaces: skip diff-confirm on bounded workspace edits in NORMAL mode
    allowed_domains: list[str] = field(default_factory=lambda: list(DEFAULT_SANDBOX_ALLOWED_DOMAINS))
    excluded_commands: list[str] = field(default_factory=list)  # safe command prefixes allowed to bypass sandbox in AUTO/standard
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
            auto_allow_in_sandbox=bool(self.auto_allow_in_sandbox),
            allowed_domains=[str(d).strip().lower() for d in (self.allowed_domains or []) if str(d).strip()],
            excluded_commands=[str(c).strip().lower() for c in (self.excluded_commands or []) if str(c).strip()],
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
            "auto_allow_in_sandbox": c.auto_allow_in_sandbox,
            "allowed_domains": list(c.allowed_domains),
            "excluded_commands": list(c.excluded_commands),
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
        if "auto_allow_in_sandbox" in raw and raw["auto_allow_in_sandbox"] is not None:
            d.auto_allow_in_sandbox = bool(raw["auto_allow_in_sandbox"])
        if isinstance(raw.get("allowed_domains"), list):
            d.allowed_domains = [str(x) for x in raw["allowed_domains"] if str(x).strip()]
        if isinstance(raw.get("excluded_commands"), list):
            d.excluded_commands = [str(x) for x in raw["excluded_commands"] if str(x).strip()]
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
class AutonomyConfig:
    """User-togglable autonomy & proactivity features across all 4 phases.

    Every active/proactive automation defaults to OFF so users opt in explicitly
    from Settings Center -> Autonomy, and can toggle any capability independently.
    """
    # Phase 1: AI Supervisor, Approval Memory, Auto-Checkpoint
    supervisor_enabled: bool = False
    supervisor_level: str = "balanced"            # conservative | balanced | autonomous
    supervisor_model: str = ""                    # empty -> aux_model -> active model
    supervisor_timeout_s: float = 12.0
    supervisor_min_confidence: float = 0.80
    supervisor_allow_sandbox_retry: bool = False
    supervisor_allow_plugin_confirm: bool = False
    approval_memory_enabled: bool = True
    auto_checkpoint_enabled: bool = False
    max_supervisor_denies_per_turn: int = 3

    # Phase 2: Proactive Suggestions, Workspace Pulse, Stuck Detector, Inline Nudges
    proactive_suggestions_enabled: bool = False
    proactive_suggestions_model: str = ""
    workspace_pulse_enabled: bool = False
    stuck_detector_enabled: bool = True
    stuck_repeat_threshold: int = 3
    mid_turn_nudge_enabled: bool = True
    mid_turn_nudge_interval: int = 12
    adaptive_step_effort_enabled: bool = True
    inline_nudges_enabled: bool = False

    # Phase 3: Verify-Before-Finish, Background Goal Runs, Autonomy Audit
    verify_before_finish_enabled: bool = False
    verify_command: str = ""
    verify_max_retries: int = 2
    goal_runs_enabled: bool = False
    goal_default_budget_usd: float = 2.0
    goal_default_max_turns: int = 40
    autonomy_audit_enabled: bool = True

    # Phase 4: Post-Session Auto-Reflect, Event-Driven Watchers
    auto_reflect_enabled: bool = False
    auto_reflect_min_tool_calls: int = 4
    watchers_enabled: bool = False
    watcher_poll_seconds: float = 15.0
    watchers: list[dict[str, Any]] = field(default_factory=list)

    def normalized(self) -> "AutonomyConfig":
        level = str(self.supervisor_level or "balanced").strip().lower()
        if level not in SUPERVISOR_LEVELS:
            level = "balanced"
        clean_watchers: list[dict[str, Any]] = []
        for item in (self.watchers or []):
            if isinstance(item, dict) and str(item.get("name") or item.get("id") or "").strip():
                clean_watchers.append(dict(item))
        return AutonomyConfig(
            supervisor_enabled=bool(self.supervisor_enabled),
            supervisor_level=level,
            supervisor_model=str(self.supervisor_model or "").strip(),
            supervisor_timeout_s=max(2.0, min(60.0, float(self.supervisor_timeout_s or 12.0))),
            supervisor_min_confidence=max(0.5, min(0.99, float(self.supervisor_min_confidence or 0.80))),
            supervisor_allow_sandbox_retry=bool(self.supervisor_allow_sandbox_retry),
            supervisor_allow_plugin_confirm=bool(self.supervisor_allow_plugin_confirm),
            approval_memory_enabled=bool(self.approval_memory_enabled),
            auto_checkpoint_enabled=bool(self.auto_checkpoint_enabled),
            max_supervisor_denies_per_turn=max(1, min(20, int(self.max_supervisor_denies_per_turn or 3))),
            proactive_suggestions_enabled=bool(self.proactive_suggestions_enabled),
            proactive_suggestions_model=str(self.proactive_suggestions_model or "").strip(),
            workspace_pulse_enabled=bool(self.workspace_pulse_enabled),
            stuck_detector_enabled=bool(self.stuck_detector_enabled),
            stuck_repeat_threshold=max(2, min(10, int(self.stuck_repeat_threshold or 3))),
            mid_turn_nudge_enabled=bool(self.mid_turn_nudge_enabled),
            mid_turn_nudge_interval=max(4, min(40, int(self.mid_turn_nudge_interval or 12))),
            adaptive_step_effort_enabled=bool(self.adaptive_step_effort_enabled),
            inline_nudges_enabled=bool(self.inline_nudges_enabled),
            verify_before_finish_enabled=bool(self.verify_before_finish_enabled),
            verify_command=str(self.verify_command or "").strip(),
            verify_max_retries=max(0, min(6, int(self.verify_max_retries if self.verify_max_retries is not None else 2))),
            goal_runs_enabled=bool(self.goal_runs_enabled),
            goal_default_budget_usd=max(0.0, min(500.0, float(self.goal_default_budget_usd if self.goal_default_budget_usd is not None else 2.0))),
            goal_default_max_turns=max(5, min(200, int(self.goal_default_max_turns or 40))),
            autonomy_audit_enabled=bool(self.autonomy_audit_enabled),
            auto_reflect_enabled=bool(self.auto_reflect_enabled),
            auto_reflect_min_tool_calls=max(1, min(50, int(self.auto_reflect_min_tool_calls or 4))),
            watchers_enabled=bool(self.watchers_enabled),
            watcher_poll_seconds=max(5.0, min(600.0, float(self.watcher_poll_seconds or 15.0))),
            watchers=clean_watchers,
        )

    def to_dict(self) -> dict[str, Any]:
        c = self.normalized()
        return {
            "supervisor_enabled": c.supervisor_enabled,
            "supervisor_level": c.supervisor_level,
            "supervisor_model": c.supervisor_model,
            "supervisor_timeout_s": c.supervisor_timeout_s,
            "supervisor_min_confidence": c.supervisor_min_confidence,
            "supervisor_allow_sandbox_retry": c.supervisor_allow_sandbox_retry,
            "supervisor_allow_plugin_confirm": c.supervisor_allow_plugin_confirm,
            "approval_memory_enabled": c.approval_memory_enabled,
            "auto_checkpoint_enabled": c.auto_checkpoint_enabled,
            "max_supervisor_denies_per_turn": c.max_supervisor_denies_per_turn,
            "proactive_suggestions_enabled": c.proactive_suggestions_enabled,
            "proactive_suggestions_model": c.proactive_suggestions_model,
            "workspace_pulse_enabled": c.workspace_pulse_enabled,
            "stuck_detector_enabled": c.stuck_detector_enabled,
            "stuck_repeat_threshold": c.stuck_repeat_threshold,
            "mid_turn_nudge_enabled": c.mid_turn_nudge_enabled,
            "mid_turn_nudge_interval": c.mid_turn_nudge_interval,
            "adaptive_step_effort_enabled": c.adaptive_step_effort_enabled,
            "inline_nudges_enabled": c.inline_nudges_enabled,
            "verify_before_finish_enabled": c.verify_before_finish_enabled,
            "verify_command": c.verify_command,
            "verify_max_retries": c.verify_max_retries,
            "goal_runs_enabled": c.goal_runs_enabled,
            "goal_default_budget_usd": c.goal_default_budget_usd,
            "goal_default_max_turns": c.goal_default_max_turns,
            "autonomy_audit_enabled": c.autonomy_audit_enabled,
            "auto_reflect_enabled": c.auto_reflect_enabled,
            "auto_reflect_min_tool_calls": c.auto_reflect_min_tool_calls,
            "watchers_enabled": c.watchers_enabled,
            "watcher_poll_seconds": c.watcher_poll_seconds,
            "watchers": [dict(w) for w in c.watchers],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "AutonomyConfig":
        if not isinstance(raw, dict):
            return cls().normalized()
        d = cls()
        bool_keys = (
            "supervisor_enabled", "supervisor_allow_sandbox_retry", "supervisor_allow_plugin_confirm",
            "approval_memory_enabled", "auto_checkpoint_enabled",
            "proactive_suggestions_enabled", "workspace_pulse_enabled", "stuck_detector_enabled",
            "mid_turn_nudge_enabled", "adaptive_step_effort_enabled", "inline_nudges_enabled",
            "verify_before_finish_enabled", "goal_runs_enabled",
            "autonomy_audit_enabled", "auto_reflect_enabled", "watchers_enabled",
        )
        for k in bool_keys:
            if k in raw and raw[k] is not None:
                setattr(d, k, bool(raw[k]))
        str_keys = ("supervisor_level", "supervisor_model", "proactive_suggestions_model", "verify_command")
        for k in str_keys:
            if k in raw and raw[k] is not None:
                setattr(d, k, str(raw[k]))
        float_keys = ("supervisor_timeout_s", "supervisor_min_confidence", "goal_default_budget_usd", "watcher_poll_seconds")
        for k in float_keys:
            if k in raw and raw[k] is not None:
                try:
                    setattr(d, k, float(raw[k]))
                except (TypeError, ValueError):
                    pass
        int_keys = (
            "max_supervisor_denies_per_turn", "stuck_repeat_threshold", "mid_turn_nudge_interval",
            "verify_max_retries", "goal_default_max_turns", "auto_reflect_min_tool_calls",
        )
        for k in int_keys:
            if k in raw and raw[k] is not None:
                try:
                    setattr(d, k, int(raw[k]))
                except (TypeError, ValueError):
                    pass
        if isinstance(raw.get("watchers"), list):
            d.watchers = [dict(w) for w in raw["watchers"] if isinstance(w, dict)]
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
    max_tokens: int = 16384
    reasoning_effort: str = "auto"   # auto | off | low | medium | high

    # Streaming: print assistant text token-by-token + show a spinner while
    # waiting for the first token. Auto-disabled for non-TTY output and for
    # subagents (their text isn't shown live). Toggle with --no-stream.
    stream: bool = True

    # Context
    max_context_messages: int = 800             # L3 hard ceiling (1 tool step = 2 msgs)
    max_output_chars: int = 16_000              # L0: longer tool outputs spill to a temp file

    # SubAgent (`task` tool)
    subagent_max_turns: int = 35                # default worker max tool-loop steps per subagent (explore caps at 20 unless overridden)
    subagent_max_depth: int = 2                 # max nested subagent recursion depth
    subagent_max_summary_chars: int = 8_000     # max characters returned by a subagent
    subagent_timeout_seconds: float = 180.0     # wall-clock soft timeout per subagent (0 = unlimited)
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
    compact_model: str = ""                     # empty -> follow main model (cfg.model)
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

    # Autonomy & Proactivity (all independently togglable in Settings -> Autonomy)
    autonomy: AutonomyConfig = field(default_factory=AutonomyConfig)

    # Permissions & Workspace Risk Policy
    permission_mode: PermissionMode = PermissionMode.ASK
    risk_tier: str = "standard"               # standard | elevated | high-stakes
    permission_mode_cap: str = ""             # "" | plan | ask | normal | auto
    protected_paths: list[str] = field(default_factory=list)
    confirm_patterns: list[str] = field(default_factory=list)
    allowed_commands: list[str] = field(default_factory=lambda: [
        "ls", "dir", "cat", "head", "tail", "wc", "find", "grep", "rg",
        "echo", "pwd", "which", "where", "date", "tree", "diff",
        "git status", "git diff", "git log", "git branch", "git show",
        "git blame", "git rev-parse", "git tag", "git remote -v",
        "git ls-files", "git describe", "git shortlog", "git check-ignore",
        "git stash list", "git config --get", "git config --list",
        "python -m pytest", "pytest", "python -m unittest", "python -m py_compile",
        "python --version", "python -V", "python -m pip list", "python -m pip show",
        "pip list", "pip show", "pip --version",
        "conda info", "conda env list", "conda list",
        "uv --version", "uv pip list",
        "node --test", "node --check", "node -v", "node --version",
        "npm test", "npm run test", "npm run lint", "npm run typecheck", "npm run check", "npm list",
        "pnpm test", "pnpm list",
        "ruff check", "mypy", "flake8", "cargo test", "cargo check", "go test", "go vet",
    ])
    denied_patterns: list[str] = field(default_factory=lambda: [
        "rm -rf /", "rm -rf ~", "sudo rm",
        "git push --force", "git reset --hard",
        "> /dev/sda", "mkfs", "dd if=",
        ":(){ :|:& };:",
    ])
