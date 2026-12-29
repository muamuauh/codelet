"""settings.json layered loader + .env loader + profile resolver (P5).

Discovery order for settings.json (project overrides user; both optional):
    1. ~/.codelet/settings.json
    2. ./.codelet/settings.json   (project)

Discovery order for .env files (project loaded first; shell env always wins):
    1. ./.env                            (project root)
    2. ~/.codelet/.env

Schema (all fields optional):
    {
      "profile": "anthropic",            // selects from `profiles` below
      "profiles": {
        "anthropic": {
          "provider": "anthropic",
          "model": "claude-sonnet-4-5",
          "api_key_env": "ANTHROPIC_API_KEY"
        },
        "deepseek": {
          "provider": "openai",
          "base_url": "https://api.deepseek.com/v1",
          "model": "deepseek-chat",
          "api_key_env": "DEEPSEEK_API_KEY",
          "context_window": 128000,        // optional; overrides the top-level value
          "compact_model": "deepseek-chat" // optional; empty = follow the active main model
        }
        // ...
      },
      "model": "claude-sonnet-4-5",      // fallback if no profile
      "permission_mode": "ask",
      "max_turns": 30,
      "max_tokens": 16384,
      "context_window": 200000,
      "compact_clear_ratio": 0.5,
      "compact_threshold_ratio": 0.75,
      "compact_keep_recent": 4,
      "compact_model": "",               // optional; empty = follow the active main model
      "max_skills_in_index": 30,
      "hooks": {
        "PreToolUse":       [{"matcher": "bash", "command": "..."}],
        "PostToolUse":      [{"matcher": "*",    "command": "..."}],
        "UserPromptSubmit": [{"matcher": "*",    "command": "..."}]
      },
      "pricing": {
        "claude-sonnet-4-5": {"input": 3.0, "output": 15.0}
      }
    }

Merge semantics:
    - top-level scalar keys: project value replaces user value
    - dict-typed keys (hooks, pricing, profiles): merged shallowly per inner key
    - list-typed keys inside hooks (PreToolUse, ...): project list APPENDS to
      user list (so hooks compose). To override, use only project file.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Built-in provider defaults: env var to read API key from when a profile
# doesn't specify `api_key_env`. Values are conventional names from each
# provider's docs.
DEFAULT_API_KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}

_PLACEHOLDER_KEY_TOKENS = (
    "paste-key-here",
    "your-api-key",
    "your_api_key",
    "replace-me",
    "replace_me",
    "changeme",
    "example-key",
)


def is_placeholder_secret(value: str | None) -> bool:
    """Return True if an API key string is clearly an unedited template placeholder."""
    if not value or not isinstance(value, str):
        return False
    s = value.strip().lower()
    if not s:
        return False
    if (s.startswith("<") and s.endswith(">")) or (s.startswith("${") and s.endswith("}")):
        return True
    if any(tok in s for tok in _PLACEHOLDER_KEY_TOKENS):
        return True
    if s in ("sk-...", "sk-xxx", "sk-xxxx", "xxx", "xxxx", "placeholder"):
        return True
    return False


def is_example_profile(name: str, entry: dict[str, Any] | None) -> bool:
    """Return True for sample/template profiles (e.g. `custom-inline-example`)
    that should not appear as real configured providers in the UI."""
    if not isinstance(entry, dict):
        return False
    lname = (name or "").strip().lower()
    base_url = str(entry.get("base_url") or "").strip().lower()
    model = str(entry.get("model") or "").strip().lower()
    raw_key = entry.get("api_key")
    has_placeholder_url = "example.com" in base_url or "your-proxy" in base_url
    has_placeholder_key = is_placeholder_secret(raw_key if isinstance(raw_key, str) else None)
    has_placeholder_model = model in ("your-model-name", "your-model", "<model>")
    if lname == "custom-inline-example":
        return True
    if (lname.endswith("-example") or lname.startswith("example-")) and (
        has_placeholder_url or has_placeholder_key or has_placeholder_model
    ):
        return True
    if has_placeholder_url and (has_placeholder_key or has_placeholder_model):
        return True
    return False


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def _merge_hooks(user_hooks: dict[str, Any], project_hooks: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    merged: dict[str, list[dict[str, Any]]] = {}
    for event in {"PreToolUse", "PostToolUse", "UserPromptSubmit"}:
        u = user_hooks.get(event) or []
        p = project_hooks.get(event) or []
        if u or p:
            merged[event] = list(u) + list(p)
    return merged


# ---------- .env loader ----------

def load_env_files(
    project_dir: str | Path | None = None,
    user_dir: str | Path | None = None,
) -> list[Path]:
    """Read KEY=VALUE pairs from .env files into os.environ.

    Honors three rules a Python dev expects from a .env loader:
      - shell env wins (`os.environ.setdefault`, never overwrites pre-set vars)
      - project `.env` is loaded BEFORE the user one, so the project's keys
        get first claim on each name (project tends to be more specific)
      - lines starting with `#`, blank lines, malformed lines are skipped
        without raising

    Quoting: surrounding "..." or '...' are stripped. No interpolation,
    multi-line values, or shell expansion -- this is intentionally tiny.

    Returns the list of files actually read (useful for tests / `/usage` panel).
    """
    if project_dir is None:
        project_dir = Path.cwd()
    else:
        project_dir = Path(project_dir)
    if user_dir is None:
        user_dir = Path.home() / ".codelet"
    else:
        user_dir = Path(user_dir)

    paths_in_order = [project_dir / ".env", user_dir / ".env"]
    loaded: list[Path] = []
    for path in paths_in_order:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if not key.isidentifier():  # skip junk like "1foo"
                continue
            value = value.strip()
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            os.environ.setdefault(key, value)
        loaded.append(path)
    return loaded


# ---------- settings.json ----------

def _default_user_settings_path() -> Path:
    return Path.home() / ".codelet" / "settings.json"


_RISK_TIER_STRICTER_ORDER: dict[str, int] = {"standard": 0, "elevated": 1, "high-stakes": 2}
_PERM_CAP_STRICTER_ORDER: dict[str, int] = {"auto": 0, "normal": 1, "ask": 2, "plan": 3}
_SANDBOX_MODE_STRICTER_ORDER: dict[str, int] = {"off": 0, "workspace-write": 1, "read-only": 2}
_SANDBOX_NET_STRICTER_ORDER: dict[str, int] = {"allow": 0, "allowlist": 1, "off": 2}


def _union_str_list(base: Any, extra: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for src in (base, extra):
        if not isinstance(src, (list, tuple)):
            continue
        for item in src:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def merge_project_settings(
    user_cfg: dict[str, Any],
    project_dir: str | Path | None = None,
    *,
    trust_project: bool = True,
) -> dict[str, Any]:
    """Merge `<project_dir>/.codelet/settings.json` onto `user_cfg`.

    When `trust_project=False` (untrusted repository), ONLY defensive/tightening
    settings are accepted from the project (`denied_patterns`, `protected_paths`,
    `confirm_patterns`, stricter `risk_tier`, stricter `permission_mode_cap`, and
    stricter `sandbox.mode`/`sandbox.network`). Permissive settings (`allowed_commands`,
    `hooks`, `plugins`, `sandbox.mode='off'`, `extra_writable_dirs`, etc.) are
    ignored to prevent untrusted repos from self-granting execution privileges.
    """
    base_cfg = dict(user_cfg) if isinstance(user_cfg, dict) else {}
    proj_dir = Path(project_dir) if project_dir is not None else Path.cwd()
    project_cfg = _read_json(proj_dir / ".codelet" / "settings.json")

    merged: dict[str, Any] = dict(base_cfg)
    if not project_cfg:
        merged.setdefault("hooks", _merge_hooks(base_cfg.get("hooks") or {}, {}))
        return merged

    if not trust_project:
        # Defensive tightening only: union hard redlines & take strictest risk/sandbox levels.
        for list_key in ("denied_patterns", "protected_paths", "confirm_patterns"):
            if isinstance(project_cfg.get(list_key), list):
                merged[list_key] = _union_str_list(base_cfg.get(list_key), project_cfg.get(list_key))
        p_tier = str(project_cfg.get("risk_tier") or "").strip().lower()
        u_tier = str(base_cfg.get("risk_tier") or "standard").strip().lower()
        if p_tier in _RISK_TIER_STRICTER_ORDER and _RISK_TIER_STRICTER_ORDER[p_tier] > _RISK_TIER_STRICTER_ORDER.get(u_tier, 0):
            merged["risk_tier"] = p_tier
        p_cap = str(project_cfg.get("permission_mode_cap") or "").strip().lower()
        u_cap = str(base_cfg.get("permission_mode_cap") or "").strip().lower()
        if p_cap in _PERM_CAP_STRICTER_ORDER and _PERM_CAP_STRICTER_ORDER[p_cap] > _PERM_CAP_STRICTER_ORDER.get(u_cap, -1):
            merged["permission_mode_cap"] = p_cap
        if isinstance(project_cfg.get("sandbox"), dict):
            u_sbx = dict(base_cfg.get("sandbox") or {}) if isinstance(base_cfg.get("sandbox"), dict) else {}
            p_sbx = project_cfg["sandbox"]
            pm = str(p_sbx.get("mode") or "").strip().lower()
            um = str(u_sbx.get("mode") or "workspace-write").strip().lower()
            if pm in _SANDBOX_MODE_STRICTER_ORDER and _SANDBOX_MODE_STRICTER_ORDER[pm] > _SANDBOX_MODE_STRICTER_ORDER.get(um, 1):
                u_sbx["mode"] = pm
            pn = str(p_sbx.get("network") or "").strip().lower()
            un = str(u_sbx.get("network") or "allowlist").strip().lower()
            if pn in _SANDBOX_NET_STRICTER_ORDER and _SANDBOX_NET_STRICTER_ORDER[pn] > _SANDBOX_NET_STRICTER_ORDER.get(un, 1):
                u_sbx["network"] = pn
            if p_sbx.get("auto_allow_in_sandbox") is False:
                u_sbx["auto_allow_in_sandbox"] = False
            if u_sbx:
                merged["sandbox"] = u_sbx
        merged.setdefault("hooks", _merge_hooks(base_cfg.get("hooks") or {}, {}))
        return merged

    for key, value in project_cfg.items():
        if key == "hooks":
            merged["hooks"] = _merge_hooks(base_cfg.get("hooks") or {}, value or {})
        elif key in ("denied_patterns", "protected_paths", "confirm_patterns") and isinstance(value, list):
            # Defensive lists are always unioned so a project cannot wipe user redlines.
            merged[key] = _union_str_list(base_cfg.get(key), value)
        elif key == "allowed_commands" and isinstance(value, list):
            merged[key] = _union_str_list(base_cfg.get(key), value)
        elif key == "risk_tier":
            p_tier = str(value or "").strip().lower()
            u_tier = str(base_cfg.get("risk_tier") or "standard").strip().lower()
            if p_tier in _RISK_TIER_STRICTER_ORDER:
                merged["risk_tier"] = (
                    p_tier if _RISK_TIER_STRICTER_ORDER[p_tier] >= _RISK_TIER_STRICTER_ORDER.get(u_tier, 0) else u_tier
                )
        elif key == "permission_mode_cap":
            p_cap = str(value or "").strip().lower()
            u_cap = str(base_cfg.get("permission_mode_cap") or "").strip().lower()
            if p_cap in _PERM_CAP_STRICTER_ORDER:
                merged["permission_mode_cap"] = (
                    p_cap if _PERM_CAP_STRICTER_ORDER[p_cap] >= _PERM_CAP_STRICTER_ORDER.get(u_cap, -1) else u_cap
                )
        elif key == "pricing" and isinstance(value, dict):
            base = dict(base_cfg.get("pricing") or {})
            base.update(value)
            merged["pricing"] = base
        elif key == "profiles" and isinstance(value, dict):
            base = dict(base_cfg.get("profiles") or {})
            base.update(value)  # project profile entries replace user ones with same name
            merged["profiles"] = base
        elif key == "plugins" and isinstance(value, dict):
            u_pl = base_cfg.get("plugins") if isinstance(base_cfg.get("plugins"), dict) else {}
            m_pl = dict(u_pl)
            m_pl.update(value)
            # Deep-merge per-plugin config maps so project overrides don't wipe user plugin settings.
            u_cfg_map = u_pl.get("config") if isinstance(u_pl.get("config"), dict) else {}
            p_cfg_map = value.get("config") if isinstance(value.get("config"), dict) else {}
            if u_cfg_map or p_cfg_map:
                merged_cfg_map: dict[str, Any] = {}
                for pname in set(u_cfg_map) | set(p_cfg_map):
                    uv = u_cfg_map.get(pname)
                    pv = p_cfg_map.get(pname)
                    if isinstance(uv, dict) and isinstance(pv, dict):
                        comb = dict(uv)
                        comb.update(pv)
                        merged_cfg_map[pname] = comb
                    elif pv is not None:
                        merged_cfg_map[pname] = pv
                    elif uv is not None:
                        merged_cfg_map[pname] = uv
                m_pl["config"] = merged_cfg_map
            merged["plugins"] = m_pl
        elif key in ("sandbox", "autonomy", "web_search", "decision_model", "input_prediction") and isinstance(value, dict):
            base = dict(base_cfg.get(key) or {}) if isinstance(base_cfg.get(key), dict) else {}
            for sk, sv in value.items():
                if isinstance(sv, dict) and isinstance(base.get(sk), dict):
                    sub = dict(base[sk])
                    sub.update(sv)
                    base[sk] = sub
                else:
                    base[sk] = sv
            merged[key] = base
        else:
            merged[key] = value

    # Ensure hooks is always a dict so callers can index without checks.
    merged.setdefault("hooks", _merge_hooks(base_cfg.get("hooks") or {}, project_cfg.get("hooks") or {}))
    return merged


def load_settings(
    project_dir: str | Path | None = None,
    user_path: str | Path | None = None,
    *,
    trust_project: bool = True,
) -> dict[str, Any]:
    """Load and merge user + project settings.json. Missing files are silently ignored."""
    if user_path is None:
        user_path = _default_user_settings_path()
    else:
        user_path = Path(user_path)

    user_cfg = _read_json(user_path)
    return merge_project_settings(user_cfg, project_dir=project_dir, trust_project=trust_project)


# ---------- profile resolution ----------

def resolve_profile(settings: dict[str, Any], profile_name: str | None = None) -> dict[str, Any]:
    """Pick the active profile and resolve its api_key from os.environ.

    Resolution order for the profile *name*:
        1. explicit `profile_name` argument (typically the CLI --profile flag)
        2. settings["profile"]
        3. the special name `"_env"` if `LLM_API_KEY` or `LLM_BASE_URL` is set
           in the environment -- lets users run any OpenAI-compatible endpoint
           by setting just the (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL) triple
           in `.env` without touching settings.json
        4. "anthropic"

    For api_key resolution within a profile (highest priority first):
        a. inline `api_key` field in the profile entry (self-contained config)
        b. env var named by `api_key_env`
        c. env var derived from provider name (DEFAULT_API_KEY_ENV)

    The returned dict has the shape:
        {
            "name": str,                 // resolved profile name
            "provider": "anthropic" | "openai",
            "model": str | None,
            "base_url": str | None,
            "api_key": str | None,       // None if missing -> CLI surfaces a friendly error
            "api_key_env": str | None,   // for diagnostics ("export X=...")
            "context_window": int | None,  // per-model window; overrides settings.json
            "compact_model": str | None,   // summarizer the profile's endpoint serves
        }

    Falls back gracefully when the named profile is missing from settings:
    treats the name itself as a provider (so `--profile anthropic` works
    even with an empty settings.json).
    """
    profiles = settings.get("profiles") or {}
    name = profile_name or settings.get("profile")

    # Implicit env-driven profile: when the user hasn't picked one and the
    # generic LLM_* triple is set, build a one-shot profile from those vars.
    if name is None:
        if os.environ.get("LLM_API_KEY") or os.environ.get("LLM_BASE_URL"):
            return {
                "name": "_env",
                "provider": os.environ.get("LLM_PROVIDER") or "openai",
                "model": os.environ.get("LLM_MODEL") or settings.get("model"),
                "base_url": os.environ.get("LLM_BASE_URL"),
                "api_key": os.environ.get("LLM_API_KEY"),
                "api_key_env": "LLM_API_KEY",
                "context_window": _int_or_none(os.environ.get("LLM_CONTEXT_WINDOW")),
                "compact_model": os.environ.get("LLM_COMPACT_MODEL") or None,
                "cost_source": normalize_cost_source(
                    os.environ.get("LLM_COST_SOURCE") or settings.get("cost_source")),
            }
        name = "anthropic"

    if name in profiles and isinstance(profiles[name], dict):
        prof = dict(profiles[name])
    else:
        # No profile entry; treat name as a bare provider.
        prof = {"provider": name}

    provider = prof.get("provider") or name

    # api_key resolution: inline > api_key_env > provider default
    # Ignore obvious template placeholder strings (e.g. "sk-paste-key-here-...").
    raw_inline = prof.get("api_key")
    api_key: str | None = (
        raw_inline if (isinstance(raw_inline, str) and raw_inline.strip() and not is_placeholder_secret(raw_inline)) else None
    )
    api_key_env = prof.get("api_key_env") or DEFAULT_API_KEY_ENV.get(provider, "")
    if api_key is None and api_key_env:
        env_val = os.environ.get(api_key_env)
        if env_val and not is_placeholder_secret(env_val):
            api_key = env_val

    # Top-level `model` (outside profiles) is a fallback for profiles that
    # don't specify their own.
    model = prof.get("model") or settings.get("model")

    return {
        "name": name,
        "provider": provider,
        "model": model,
        "base_url": prof.get("base_url"),
        "api_key": api_key,
        "api_key_env": api_key_env or None,
        "context_window": _int_or_none(prof.get("context_window")),
        "compact_model": prof.get("compact_model") or None,
        "cost_source": normalize_cost_source(prof.get("cost_source") or settings.get("cost_source")),
    }


COST_SOURCES = ("auto", "estimate", "provider")


def normalize_cost_source(value: Any) -> str:
    """How spend is computed for a profile:
    - "auto":     the relay's reported `cost` when present, else a price-table estimate
    - "estimate": always the price-table estimate (relays billing in CNY / credits)
    - "provider": only the relay's reported cost; calls without one stay unpriced
    """
    v = str(value or "").strip().lower()
    return v if v in COST_SOURCES else "auto"


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None
