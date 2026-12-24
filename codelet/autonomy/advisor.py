"""Phase 2: Proactive Advisor — Next-Step suggestions, Stuck Detector,
Inline Health Nudges, and Workspace Pulse card.

Every feature is gated by its own toggle in `Config.autonomy`.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from ..config import Config


_NEXT_STEPS_SYSTEM = """\
You are a concise, practical engineering co-pilot.
Given the user's last request, the assistant's reply summary, and files touched,
propose 2 to 3 concrete, high-value next actions the user can click to populate into the composer.
Rules:
1. Match the user's conversation language for both `label` and `prompt` (Simplified Chinese when the user speaks Chinese).
2. Keep each `label` ultra-short (<= 12 Chinese chars or <= 4 English words).
3. Make each `prompt` specific, self-contained, and directly actionable in this workspace.
4. Do NOT suggest actions already completed in this turn or actions blocked by permissions.
5. Reply with ONLY a JSON array, no markdown fences, no prose:
[{"label": "运行回归测试", "prompt": "运行相关 pytest 测试验证本次改动是否全部通过"}]
"""


def _parse_json_list(text: str) -> list[dict[str, str]]:
    raw = (text or "").strip()
    if not raw:
        return []
    candidates = [raw]
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    if m:
        candidates.insert(0, m.group(1).strip())
    i, j = raw.find("["), raw.rfind("]")
    if i != -1 and j > i:
        candidates.append(raw[i : j + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except Exception:
            continue
        if isinstance(data, list):
            out: list[dict[str, str]] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                lbl = str(item.get("label") or "").strip()[:36]
                prm = str(item.get("prompt") or "").strip()[:400]
                if lbl and prm:
                    out.append({"label": lbl, "prompt": prm})
                if len(out) >= 3:
                    break
            if out:
                return out
    return []


async def generate_next_steps(
    *,
    client: Any,
    config: Config,
    telemetry: Any,
    user_text: str,
    assistant_text: str,
    edited_files: list[str] | None = None,
    ran_tests: bool = False,
) -> list[dict[str, str]]:
    """Asynchronously generate 2-3 contextual next-step action chips using `aux_model`."""
    if client is None or not (user_text.strip() or assistant_text.strip()):
        return []
    if getattr(client, "provider_name", "abstract") == "abstract" and not getattr(client, "supports_suggestions", False):
        return []
    # Skip trivial 1-line acknowledgements when no files were changed and no tests ran.
    if not edited_files and not ran_tests and (len(user_text.strip()) + len(assistant_text.strip())) < 60:
        return []

    auto = config.autonomy.normalized()
    model = auto.proactive_suggestions_model or config.aux_model or config.model
    files_line = ", ".join((edited_files or [])[:8]) or "(none)"
    prompt = (
        f"User request: {user_text.strip()[:500]}\n"
        f"Assistant reply excerpt: {assistant_text.strip()[:900]}\n"
        f"Modified files this turn: {files_line}\n"
        f"Tests already run this turn: {ran_tests}\n"
    )
    kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "system": _NEXT_STEPS_SYSTEM,
        "tools": [],
        "model": model,
        "max_tokens": 1024,
    }
    try:
        sig = inspect.signature(client.chat)
        if "reasoning_effort" in sig.parameters:
            kwargs["reasoning_effort"] = "off"
    except (TypeError, ValueError):
        pass

    try:
        resp = await asyncio.wait_for(asyncio.to_thread(client.chat, **kwargs), timeout=15.0)
    except Exception:
        return []

    if telemetry is not None and getattr(resp, "usage", None):
        with contextlib.suppress(Exception):
            telemetry.record_aux(model, resp.usage, "suggestions")

    raw_text = " ".join(getattr(resp, "text_blocks", None) or []).strip()
    return _parse_json_list(raw_text)


_SEARCH_ENGINE_URL_RE = re.compile(
    r"https?://(?:www\.|cn\.|html\.|lite\.|search\.)?"
    r"(?:bing\.com/search|baidu\.com/s\b|duckduckgo\.com/(?:html|lite)|"
    r"yahoo\.com/search|yahoo\.co\.jp/search|brave\.com/search|"
    r"so\.com/s\b|sogou\.com/web|ecosia\.org/search|mojeek\.com/search)",
    re.I,
)
_ANTI_BOT_OUTPUT_RE = re.compile(
    r"安全验证码|人机验证|confirm you['’]?re not a robot|unusual traffic|"
    r"bots use duckduckgo too|select all squares containing|"
    r"appears to be sending automated queries|gated by .*?(?:captcha|anti-bot)|"
    r"blocked by .*?(?:captcha|anti-bot|waf)|rate limited \(http 429\)",
    re.I,
)


def _is_search_engine_scrape(tool_name: str, tool_input: dict[str, Any]) -> bool:
    if tool_name == "web_fetch":
        return bool(_SEARCH_ENGINE_URL_RE.search(str(tool_input.get("url") or "")))
    if tool_name == "bash":
        cmd = str(tool_input.get("command") or "")
        if re.search(r"\b(?:curl(?:\.exe)?|wget|invoke-webrequest|iwr)\b", cmd, re.I):
            return bool(_SEARCH_ENGINE_URL_RE.search(cmd))
    return False


_SERIAL_PROBE_TOOLS = frozenset({"bash", "grep", "glob", "read_file"})


class StuckDetector:
    """Detect repeated identical tool calls, consecutive tool failure loops,
    search-engine scraping / anti-bot loops, serial micro-probe loops, and
    periodic long-horizon drift within a turn (zero-cache-cost mid-turn nudges)."""

    def __init__(
        self,
        threshold: int = 3,
        nudge_interval: int = 12,
        serial_probe_threshold: int = 6,
    ) -> None:
        self.threshold = max(2, int(threshold or 3))
        self.nudge_interval = max(4, int(nudge_interval or 12))
        self.serial_probe_threshold = max(3, int(serial_probe_threshold or 6))
        self._last_sig: str = ""
        self._same_sig_streak: int = 0
        self._error_streak: int = 0
        self._scrape_streak: int = 0
        self._anti_bot_streak: int = 0
        self._serial_probe_streak: int = 0
        self._steps_since_progress: int = 0
        self._recent_errors: int = 0
        self._cooldown: int = 0
        self.interventions: int = 0
        self.mid_turn_nudges: int = 0

    def reset(self, threshold: int | None = None, nudge_interval: int | None = None) -> None:
        if threshold is not None:
            self.threshold = max(2, int(threshold or 3))
        if nudge_interval is not None:
            self.nudge_interval = max(4, int(nudge_interval or 12))
        self._last_sig = ""
        self._same_sig_streak = 0
        self._error_streak = 0
        self._scrape_streak = 0
        self._anti_bot_streak = 0
        self._serial_probe_streak = 0
        self._steps_since_progress = 0
        self._recent_errors = 0
        self._cooldown = 0
        self.interventions = 0
        self.mid_turn_nudges = 0

    def observe(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        is_error: bool,
        is_progress: bool = False,
        enable_stuck: bool = True,
        enable_periodic_nudge: bool = False,
        output_text: str = "",
        batch_size: int = 1,
    ) -> dict[str, str] | None:
        """Record one tool execution; return an intervention directive dict if stuck or drifting."""
        if self._cooldown > 0:
            self._cooldown -= 1

        try:
            raw = json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
        except Exception:
            raw = str(tool_input)
        sig = f"{tool_name}:{hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()[:12]}"

        if sig == self._last_sig:
            self._same_sig_streak += 1
        else:
            self._last_sig = sig
            self._same_sig_streak = 1

        if is_error:
            self._error_streak += 1
            self._recent_errors += 1
        else:
            self._error_streak = 0

        if _is_search_engine_scrape(tool_name, tool_input):
            self._scrape_streak += 1
        else:
            self._scrape_streak = 0

        if output_text and _ANTI_BOT_OUTPUT_RE.search(output_text[:4000]):
            self._anti_bot_streak += 1
        elif not is_error:
            self._anti_bot_streak = 0

        if is_progress and not is_error:
            self._steps_since_progress = 0
            self._recent_errors = 0
            self._serial_probe_streak = 0
        else:
            self._steps_since_progress += 1
            if batch_size == 1 and tool_name in _SERIAL_PROBE_TOOLS:
                self._serial_probe_streak += 1
            else:
                self._serial_probe_streak = 0

        if self._cooldown > 0:
            return None

        if enable_stuck and self._scrape_streak >= 2:
            self.interventions += 1
            self._scrape_streak = 0
            self._cooldown = 2
            return {
                "kind": "search_scrape_loop",
                "reason": f"检测到连续用 `{tool_name}` 抓取搜索引擎页面，已提示改用 `web_search`",
                "directive": (
                    f"<stuck_detector>STOP scraping search-engine HTML pages via `{tool_name}` — "
                    "search engines serve CAPTCHAs or junk pages to raw HTTP fetches. "
                    "Call the native `web_search` tool directly (and batch independent queries in parallel).</stuck_detector>"
                ),
            }

        if enable_stuck and self._anti_bot_streak >= self.threshold:
            self.interventions += 1
            self._anti_bot_streak = 0
            self._cooldown = 2
            return {
                "kind": "anti_bot_loop",
                "reason": f"连续 {self.threshold} 次网页抓取命中反爬/验证码拦截",
                "directive": (
                    f"<stuck_detector>Web fetches hit anti-bot/CAPTCHA blocks {self.threshold} times in a row. "
                    "STOP probing blocked search/web endpoints. Use `web_search` (or switch to another authoritative "
                    "source), or note the item as unverified if no accessible source is available.</stuck_detector>"
                ),
            }

        if enable_stuck and self._same_sig_streak >= self.threshold:
            self.interventions += 1
            self._same_sig_streak = 0
            self._cooldown = 2
            return {
                "kind": "repeat_call",
                "reason": f"工具 `{tool_name}` 已连续重复相同调用 {self.threshold} 次",
                "directive": (
                    f"<stuck_detector>You repeated the exact same `{tool_name}` call {self.threshold} times. "
                    "STOP repeating it. Step back, re-examine the root cause, try a materially different "
                    "approach, or concisely present 2 concrete options for the user to decide.</stuck_detector>"
                ),
            }

        if enable_stuck and self._error_streak >= self.threshold:
            self.interventions += 1
            self._error_streak = 0
            self._cooldown = 2
            return {
                "kind": "consecutive_errors",
                "reason": f"工具调用已连续失败 {self.threshold} 次（最近为 `{tool_name}`）",
                "directive": (
                    f"<stuck_detector>Tool calls failed {self.threshold} times in a row (latest: `{tool_name}`). "
                    "Pause and diagnose why the current strategy is failing before making another attempt. "
                    "Switch strategy or ask the user for clarification if blocked.</stuck_detector>"
                ),
            }

        if enable_periodic_nudge and self._steps_since_progress >= self.nudge_interval:
            steps = self._steps_since_progress
            errs = self._recent_errors
            self.mid_turn_nudges += 1
            self._steps_since_progress = 0
            self._recent_errors = 0
            self._serial_probe_streak = 0
            self._cooldown = 2
            err_note = f" (including {errs} error(s))" if errs else ""
            return {
                "kind": "periodic_reflection",
                "reason": f"连续执行 {steps} 步工具调用未收敛{err_note}",
                "directive": (
                    f"<mid_turn_reflection>Checkpoint after {steps} tool calls without a code/plan milestone{err_note}. "
                    "Briefly verify whether your current hypothesis is still on track: if you already have enough "
                    "evidence, act on the fix or report findings concisely; if you are spinning, change angle or ask the user.</mid_turn_reflection>"
                ),
            }

        if enable_periodic_nudge and self._serial_probe_streak >= self.serial_probe_threshold:
            streak = self._serial_probe_streak
            self.mid_turn_nudges += 1
            self._serial_probe_streak = 0
            self._cooldown = 3
            return {
                "kind": "serial_probe_loop",
                "reason": f"已连续 {streak} 步单工具串行探查（{tool_name}）",
                "directive": (
                    f"<efficiency_hint>You have run {streak} consecutive single-tool sequential probes without batching or converging. "
                    "STOP running tiny one-by-one shell/grep probes: either combine remaining checks into ONE consolidated diagnostic script "
                    "or parallel tool batch, or summarize your findings now if you already have enough evidence.</efficiency_hint>"
                ),
            }

        return None


def collect_inline_nudges(
    *,
    edited_files: list[str],
    ran_tests: bool,
    context_ratio: float,
    dirty_files_count: int = 0,
) -> list[dict[str, str]]:
    """Zero-LLM lightweight turn-end health nudges (actionable & dismissible)."""
    nudges: list[dict[str, str]] = []
    code_exts = (".py", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".css", ".html")
    code_edits = [f for f in edited_files if str(f).lower().endswith(code_exts)]
    if code_edits and not ran_tests:
        nudges.append({
            "id": "unverified_edits",
            "level": "info",
            "message": f"本轮修改了 {len(code_edits)} 个代码文件，尚未运行测试验证。",
            "action_label": "运行测试验证",
            "action_prompt": "请运行与本次改动相关的单元测试或检查命令，确认改动无误。",
        })
    if context_ratio >= 0.72:
        pct = int(round(context_ratio * 100))
        nudges.append({
            "id": "high_context",
            "level": "warn",
            "message": f"当前上下文窗口占用约 {pct}%，压缩后可显著提升响应速度并降低费用。",
            "action_label": "立即压缩 (/compact)",
            "action_slash": "/compact",
        })
    if dirty_files_count >= 12:
        nudges.append({
            "id": "many_dirty_files",
            "level": "info",
            "message": f"当前工作区已有 {dirty_files_count} 个未提交改动，建议检查并按主题拆分提交。",
            "action_label": "整理改动与提交建议",
            "action_prompt": "请帮我查看当前 git status 与 diff 概要，给出按模块拆分的提交建议（先不要提交）。",
        })
    return nudges


def _git_quick(ws: Path, args: list[str], timeout: float = 4.0) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def build_workspace_pulse(
    workspace: str | Path,
    *,
    managed_sessions: list[dict[str, Any]] | None = None,
    schedules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Zero-LLM snapshot of workspace health & suggested entry points for a fresh chat."""
    ws = Path(workspace).expanduser().resolve()
    branch = _git_quick(ws, ["rev-parse", "--abbrev-ref", "HEAD"])
    porcelain = _git_quick(ws, ["status", "--porcelain"]) if branch else ""
    dirty_lines = [ln for ln in porcelain.splitlines() if ln.strip()]
    dirty_count = len(dirty_lines)
    sample_files = [ln[3:].strip() for ln in dirty_lines[:5]]

    attention_sessions = [
        {"id": m.get("id"), "title": m.get("title") or m.get("owner"), "attention": bool(m.get("attention")), "unread": bool(m.get("unread"))}
        for m in (managed_sessions or [])
        if m.get("attention") or m.get("unread")
    ]
    failed_schedules = [
        {"id": s.get("id"), "name": s.get("name"), "last_error": str(s.get("last_error") or "")[:120]}
        for s in (schedules or [])
        if s.get("last_status") == "error" or s.get("last_error")
    ]

    actions: list[dict[str, str]] = []
    if dirty_count > 0:
        actions.append({
            "label": f"查看 {dirty_count} 处未提交改动",
            "prompt": "请先用 git status 和 git diff --stat 帮我梳理当前工作区的未提交改动，并建议下一步。",
        })
    if failed_schedules:
        actions.append({
            "label": f"排查失败定时任务 ({failed_schedules[0]['name']})",
            "prompt": f"定时任务「{failed_schedules[0]['name']}」最近一次运行失败，请帮我排查原因并给出修复方案。",
        })
    actions.append({
        "label": "快速体检项目测试",
        "prompt": "请帮我探测并运行本项目最核心的单元测试，汇报当前健康状态。",
    })
    if len(actions) < 3:
        actions.append({
            "label": "审计近期会话 (/evolve audit)",
            "slash": "/evolve audit",
        })

    return {
        "workspace": str(ws),
        "workspace_name": ws.name,
        "git_branch": branch,
        "dirty_count": dirty_count,
        "dirty_sample": sample_files,
        "attention_sessions": attention_sessions[:5],
        "failed_schedules": failed_schedules[:5],
        "actions": actions[:3],
    }
