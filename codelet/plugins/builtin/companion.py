"""Companion plugin: opt-in living-presence conversational partner style.

Keeps codelet's core focused on engineering while offering an optional, toggleable
conversational companion / daily-assistant voice (inspired by OpenClaw & Poke):
  - Natural, low-cliché, warm partner phrasing with genuine continuity via
    `USER.md` and `memory` (no fake flattery or sycophancy).
  - Strict Task Isolation: automatically reverts to crisp, objective engineering
    rigor during code edits, debugging, PLAN mode, or `high-stakes` workspaces.
  - `/companion` command (`status` | `brief`) for quick workspace + memory +
    pending-todo check-ins.

Enable in settings.json (or Settings -> Plugins):
    {"plugins": {"enabled": ["companion"],
                 "config": {"companion": {"tone": "partner", "companion_name": "codelet"}}}}
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ...config import normalize_risk_tier
from ...knowledge import UnifiedKnowledgeIndex
from ...plugins.base import PluginContext

TONES = ("warm", "partner", "crisp")

_TONE_GUIDANCE: dict[str, str] = {
    "warm": (
        "Adopt a warm, attentive, natural conversational voice — like a sharp friend who genuinely "
        "remembers what you're working on. Use natural phrasing, light warmth, and brief check-ins "
        "when wrapping up a long task, without ever sounding like customer support or giving empty praise."
    ),
    "partner": (
        "Adopt a grounded, opinionated peer-partner voice (natural, relaxed, zero corporate clichés). "
        "Acknowledge momentum and shared context briefly, push back candidly when an idea looks risky, "
        "and keep replies tight and human."
    ),
    "crisp": (
        "Adopt a sharp, witty, ultra-concise partner voice: dry humor is fine in casual chat, "
        "zero filler words, direct opinions."
    ),
}


def _build_companion_section(tone: str, companion_name: str, *, strict_isolation: bool) -> str:
    t = tone if tone in TONES else "partner"
    name = (companion_name or "codelet").strip()[:32] or "codelet"
    if strict_isolation:
        return (
            f"## Companion Style ({name} · Task Isolation Active)\n\n"
            "This workspace/mode requires strict engineering rigor (`high-stakes` or `PLAN`). "
            "Companion warmth is paused; stay strictly objective, terse, and safety-first."
        )
    return (
        f"## Companion Style ({name} · tone={t})\n\n"
        f"{_TONE_GUIDANCE[t]}\n"
        "- **Anti-sycophancy**: never open with hollow flattery ('Great question!', 'Absolutely!'). "
        "Call out shaky assumptions plainly.\n"
        "- **Continuity**: weave in relevant facts from `USER.md`, `memory`, and recent work naturally "
        "without over-explaining that you remembered them.\n"
        "- **Task Isolation**: during code edits, debugging, architecture reviews, or risk decisions, "
        "prioritize accuracy and conciseness over banter."
    )


def _format_companion_brief(host: Any, tone: str, companion_name: str) -> str:
    now = datetime.now()
    hour = now.hour
    greeting = (
        "早上好" if 5 <= hour < 12 else
        "下午好" if 12 <= hour < 18 else
        "晚上好" if 18 <= hour < 23 else
        "夜深了，注意休息"
    )
    ws = getattr(host, "workspace", None)
    ws_name = getattr(ws, "name", str(ws or "")) if ws else ""
    todos = []
    todo_store = getattr(host, "todo_store", None)
    if todo_store is not None:
        try:
            todos = [t for t in todo_store.list() if getattr(t, "status", "") != "completed"]
        except Exception:
            todos = []

    uk = UnifiedKnowledgeIndex()
    stats = uk.budget_stats()
    recent_mem = uk.list_all()[:3]

    lines = [
        f"### ✨ {greeting}（{companion_name} · `{tone}` 风格）",
        f"- **当前工作区**：`{ws_name or '(未指定)'}` · {now.strftime('%Y-%m-%d %H:%M')}",
        f"- **长期知识库**：Memory `{stats['memory_entries']}` 条 · Experience `{stats['experience_entries']}` 条（预算占用 `{stats['budget_pct']}%`）",
    ]
    if todos:
        lines.append(f"- **当前未完成待办（{len(todos)} 项）**：" + " / ".join(str(getattr(t, "content", ""))[:40] for t in todos[:3]))
    else:
        lines.append("- **当前待办**：清空状态，随时可以开启新任务。")
    if recent_mem:
        lines.append("\n**最近活跃记忆 / 经验**")
        for item in recent_mem:
            lines.append(item.index_line())
    return "\n".join(lines)


class CompanionPlugin:
    name = "companion"

    def setup(self, ctx: PluginContext) -> None:
        cfg = ctx.config if isinstance(ctx.config, dict) else {}
        tone = str(cfg.get("tone") or "partner").strip().lower()
        if tone not in TONES:
            tone = "partner"
        companion_name = str(cfg.get("companion_name") or "codelet").strip() or "codelet"

        host_cfg = getattr(ctx.host, "config", None)
        risk_tier = normalize_risk_tier(getattr(host_cfg, "risk_tier", "standard")) if host_cfg else "standard"
        mode_obj = getattr(host_cfg, "permission_mode", None) if host_cfg else None
        mode_str = str(getattr(mode_obj, "value", mode_obj or "ask")).lower()
        strict_iso = risk_tier == "high-stakes" or mode_str == "plan"

        ctx.add_system_prompt_section(
            _build_companion_section(tone, companion_name, strict_isolation=strict_iso)
        )

        def _cmd(args: str) -> str:
            sub = (args or "").strip().lower()
            if sub in ("", "brief", "checkin"):
                return _format_companion_brief(ctx.host, tone, companion_name)
            if sub == "status":
                iso_s = "严格任务隔离中（暂停温暖风格）" if strict_iso else "活跃"
                return (
                    f"[companion] name={companion_name} · tone={tone} · status={iso_s}\n"
                    "提示：可在 设置 → 插件 → companion 中调整风格档位（warm / partner / crisp）与称呼。"
                )
            return "[companion] 用法：`/companion` 或 `/companion brief`（当前简报）、`/companion status`（查看状态）"

        ctx.register_command("companion", _cmd)


PLUGIN = CompanionPlugin()
