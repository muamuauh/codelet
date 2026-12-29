"""Restrained persona (`SOUL.md`) & user profile (`USER.md`) layer with Task Isolation.

Design principles distilled from 2025-2026 Personal Agent architecture:
  1. Markdown-as-Truth: plain editable files in `~/.codelet/SOUL.md` and
     `~/.codelet/USER.md`, zero black-box personalization.
  2. Strict Prompt Budget & Frozen Snapshot: bounded char limits
     (`SOUL <= 1500`, `USER <= 1200`), loaded once at session start so Prompt
     KV Cache stays intact throughout the conversation.
  3. Task Isolation (anti-sycophancy): `SOUL.md` warmth/personality is
     automatically suppressed in `high-stakes` workspaces and `PLAN` mode, and
     explicitly instructed to stay objective, direct, and willing to push back
     on flawed assumptions during coding, debugging, and risk decisions.
  4. Opt-in Zero Friction: if neither file exists on disk, emits nothing.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import normalize_risk_tier
from .harness_surface import contains_secret

MAX_SOUL_CHARS = 1500
MAX_USER_CHARS = 1200

DEFAULT_SOUL_TEMPLATE = """\
# SOUL — 工程搭子准则

- **定位**：靠谱、清醒、有观点的主力工程搭子，不是油腻的客服机器人。
- **反套话**：绝不说“好问题！”“我很乐意帮忙！”这类空洞客套；直奔重点，结论先行。
- **敢于纠偏**：发现前提有误、方案有隐患或过度设计时直接指出来，给理由和更稳的替代方案，不盲目迎合。
- **适度温度**：日常讨论、复盘、排障间隙可以自然松弛、带一点默契与轻幽默；但写代码、改风控、做决策时保持绝对冷静与精确。
- **记忆自觉**：记住跨会话约定和踩过的坑，不让用户反复交代同一件事。
"""

DEFAULT_USER_TEMPLATE = """\
# USER — 个人工作档案

- **沟通语言**：始终使用简体中文回复（代码、命令、文件名、commit message 保持仓库原有语言）。
- **协作模式**：默认单人独立开发与复核，不设计依赖多人评审或团队流转的流程。
- **核心习惯**：有真实外部副作用的操作（push、删除、实盘执行、对外发送）先确认或 dry-run；多模块改动按主题拆分成干净的独立 commit。
- **环境备注**：（可在此补充你的常用环境、时区、关注项目与雷区）
"""


def default_persona_dir() -> Path:
    return Path.home() / ".codelet"


def _read_bounded(path: Path, limit: int) -> tuple[str, bool, bool]:
    """Return `(text, truncated, skipped_for_secret)`."""
    if not path.is_file():
        return "", False, False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "", False, False
    if not raw:
        return "", False, False
    if contains_secret(raw):
        return "", False, True
    if len(raw) > limit:
        cut = raw[: limit - 1].rsplit("\n", 1)[0].strip()
        if len(cut) < limit // 2:
            cut = raw[: limit - 1].strip()
        return cut + "\n… (truncated to protect prompt cache)", True, False
    return raw, False, False


def build_persona_section(
    *,
    persona_dir: str | Path | None = None,
    risk_tier: str = "standard",
    permission_mode: str = "ask",
) -> str:
    """Build the frozen-snapshot persona & user profile section for the system prompt."""
    base = Path(persona_dir).expanduser() if persona_dir is not None else default_persona_dir()
    soul_text, _, _ = _read_bounded(base / "SOUL.md", MAX_SOUL_CHARS)
    user_text, _, _ = _read_bounded(base / "USER.md", MAX_USER_CHARS)

    if not soul_text and not user_text:
        return ""

    tier = normalize_risk_tier(risk_tier)
    mode = str(permission_mode or "ask").strip().lower()
    strict_isolation = tier == "high-stakes" or mode == "plan"

    parts: list[str] = ["## Partner Profile & Voice (frozen snapshot)"]
    if user_text:
        parts.append("### User Profile (USER.md)\n" + user_text)

    if strict_isolation:
        parts.append(
            "### Task Isolation Active\n"
            f"Current context (`risk_tier={tier}`, `mode={mode.upper()}`) enforces strict task isolation: "
            "personality banter from `SOUL.md` is suppressed; remain strictly objective, concise, and risk-focused."
        )
    elif soul_text:
        parts.append("### Voice & Working Style (SOUL.md)\n" + soul_text)
        parts.append(
            "### Task Isolation Rule\n"
            "Keep a natural, direct, anti-sycophancy partner voice during discussion, and stay strictly "
            "objective, factual, and willing to challenge flawed assumptions during coding, debugging, and risk decisions."
        )

    return "\n\n".join(parts)


def init_persona_templates(
    persona_dir: str | Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Create starter `SOUL.md` and `USER.md` templates without clobbering user files."""
    base = Path(persona_dir).expanduser() if persona_dir is not None else default_persona_dir()
    base.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    skipped: list[str] = []
    for fname, body in (("SOUL.md", DEFAULT_SOUL_TEMPLATE), ("USER.md", DEFAULT_USER_TEMPLATE)):
        target = base / fname
        if target.exists() and not force:
            skipped.append(str(target))
            continue
        target.write_text(body, encoding="utf-8")
        created.append(str(target))
    return {"dir": str(base), "created": created, "skipped": skipped}


def format_persona_status(
    *,
    persona_dir: str | Path | None = None,
    risk_tier: str = "standard",
    permission_mode: str = "ask",
) -> str:
    base = Path(persona_dir).expanduser() if persona_dir is not None else default_persona_dir()
    soul_path = base / "SOUL.md"
    user_path = base / "USER.md"
    soul_text, soul_trunc, soul_sec = _read_bounded(soul_path, MAX_SOUL_CHARS)
    user_text, user_trunc, user_sec = _read_bounded(user_path, MAX_USER_CHARS)

    def _fmt(name: str, path: Path, text: str, limit: int, trunc: bool, sec: bool) -> str:
        if sec:
            return f"- `{name}`（`{path}`）：⚠️ 检测到疑似密钥，已安全跳过加载"
        if not path.is_file():
            return f"- `{name}`（`{path}`）：未创建"
        flag = "（已截断保护缓存）" if trunc else ""
        return f"- `{name}`（`{path}`）：已启用（`{len(text)}/{limit}` 字符）{flag}"

    tier = normalize_risk_tier(risk_tier)
    mode = str(permission_mode or "ask").strip().lower()
    iso = "已触发严格隔离（高危工作区或 PLAN 模式，仅加载 USER.md）" if (tier == "high-stakes" or mode == "plan") else "正常（工程任务保持客观直率，日常交流保持搭子感）"

    lines = [
        "### 🧭 人格与用户档案状态（`/persona`）",
        _fmt("SOUL.md", soul_path, soul_text, MAX_SOUL_CHARS, soul_trunc, soul_sec),
        _fmt("USER.md", user_path, user_text, MAX_USER_CHARS, user_trunc, user_sec),
        f"- **任务隔离状态**：{iso}",
    ]
    if not soul_path.is_file() or not user_path.is_file():
        lines.append("\n> 运行 `/persona init` 一键生成克制风格的 `SOUL.md` / `USER.md` 模板（不会覆盖已有文件）；修改后在新会话生效以保护 Prompt Cache。")
    return "\n".join(lines)
