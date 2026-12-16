"""Audit recent real codelet sessions + tool_errors.jsonl + cockpit_usage.jsonl.

Zero-LLM-cost process telemetry for real conversations, using the same process-metric
definitions as `evals/trajectory_metrics.py` (`read_before_edit`, `repeat_calls`,
`verified_after_edit`, `tool_error_rate`), plus cross-session error hotspot clustering
and a Harness²-style `INV` / `DOM` reflection brief generator.
"""
from __future__ import annotations

import collections
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .persistence.session import SESSION_DIR, archive_path
from .trajectory import TOOL_ERRORS_LOG
from .telemetry import LONG_PROMPT_TOKENS, cache_reported, resolve_input_tokens
from .persistence.usage import hydrate_usage

DEFAULT_USAGE_LOG = Path.home() / ".codelet" / "cockpit_usage.jsonl"

_EDIT_TOOLS = {"edit_file", "write_file"}
_READ_TOOLS = {"read_file", "write_file"}

_HINT_LABELS: dict[str, str] = {
    "first_call": "first_call (cold start)",
    "resumed": "resumed (after session restore)",
    "compacted": "compacted (after context compaction)",
    "prefix_changed": "prefix_changed (system/tools drift)",
    "long_gap": "long_gap (cache TTL expired)",
    "cache_write": "cache_write (rebuilding cache)",
    "unknown": "unknown",
}


def _cache_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate prompt-cache hit rate, long-request zero-reads, hints, and prefix drift."""
    reported = 0
    total_in = 0
    uncached_in = 0
    cache_read = 0
    cache_write = 0
    long_calls = 0
    long_zero_calls = 0
    zero_by_hint: collections.Counter[str] = collections.Counter()
    prefix_changes: collections.Counter[str] = collections.Counter()

    for row in rows:
        if not isinstance(row, dict) or row.get("kind", "chat") != "chat":
            continue
        pchange = str(row.get("prefix_change") or "").strip()
        if pchange and pchange not in ("baseline", "stable"):
            for part in pchange.split(","):
                part = part.strip()
                if part and part not in ("baseline", "stable"):
                    prefix_changes[part] += 1

        if not cache_reported(row):
            continue
        # Modern rows use inclusive input. Legacy relays can report the remainder.
        tokens, uncached, read, write = resolve_input_tokens(row)
        reported += 1
        total_in += tokens
        uncached_in += uncached
        cache_read += read
        cache_write += write

        if tokens >= LONG_PROMPT_TOKENS:
            long_calls += 1
            if read == 0:
                long_zero_calls += 1
                hint = str(row.get("cache_hint") or "").strip() or "unknown"
                zero_by_hint[hint] += 1

    actionable_zero = sum(v for k, v in zero_by_hint.items() if k != "first_call")
    ratio = round(min(1.0, cache_read / total_in), 3) if total_in else None
    return {
        "cache_hit_ratio": ratio,
        "reported_calls": reported,
        "total_input_tokens": total_in,
        "uncached_input_tokens": uncached_in,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "long_calls": long_calls,
        "long_zero_calls": long_zero_calls,
        "actionable_zero_calls": actionable_zero,
        "long_zero_by_hint": dict(zero_by_hint.most_common()),
        "prefix_changes": dict(prefix_changes.most_common()),
    }


def _cache_ratio(rows: list[dict[str, Any]]) -> float | None:
    return _cache_metrics(rows)["cache_hit_ratio"]


def _norm_path(raw: Any) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lower()


def _iter_messages(snapshot: dict[str, Any], session_path: Path) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    sid = str(snapshot.get("id") or session_path.stem)
    apath = archive_path(sid, base_dir=session_path.parent)
    if apath.is_file():
        try:
            for line in apath.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if isinstance(row, dict):
                    m = row.get("msg") if "msg" in row else row
                    if isinstance(m, dict):
                        msgs.append(m)
        except (OSError, json.JSONDecodeError):
            pass
    elif isinstance(snapshot.get("archived_messages"), list):
        msgs.extend(m for m in snapshot["archived_messages"] if isinstance(m, dict))
    live = snapshot.get("messages")
    if isinstance(live, list):
        msgs.extend(m for m in live if isinstance(m, dict))
    return msgs


def analyze_session_snapshot(snapshot: dict[str, Any], session_path: Path) -> dict[str, Any]:
    """Compute process metrics for one persisted session JSON snapshot."""
    msgs = _iter_messages(snapshot, session_path)
    tool_calls = 0
    tool_errors = 0
    edit_calls = 0
    read_before_edit_hits = 0
    repeat_calls = 0
    seen_paths: set[str] = set()
    seen_calls_since_edit: set[tuple[str, str]] = set()
    last_edit_idx = -1
    last_bash_idx = -1
    tool_counts: collections.Counter[str] = collections.Counter()
    error_samples: list[dict[str, str]] = []
    tool_use_by_id: dict[str, tuple[str, dict[str, Any]]] = {}

    call_idx = 0
    for msg in msgs:
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        if role == "assistant":
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                tuid = str(block.get("id") or "")
                if tuid:
                    tool_use_by_id[tuid] = (name, inp)
                tool_calls += 1
                tool_counts[name] += 1

                norm_p = _norm_path(inp.get("path") or inp.get("file_path"))
                if name in _READ_TOOLS and norm_p:
                    seen_paths.add(norm_p)
                if name == "edit_file":
                    edit_calls += 1
                    if norm_p and norm_p in seen_paths:
                        read_before_edit_hits += 1
                if name in _EDIT_TOOLS:
                    last_edit_idx = call_idx
                    seen_calls_since_edit.clear()
                else:
                    sig = (name, json.dumps(inp, sort_keys=True, ensure_ascii=False, default=str)[:400])
                    if sig in seen_calls_since_edit:
                        repeat_calls += 1
                    else:
                        seen_calls_since_edit.add(sig)
                if name == "bash":
                    last_bash_idx = call_idx
                call_idx += 1

        elif role == "user":
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                if block.get("is_error"):
                    tool_errors += 1
                    tuid = str(block.get("tool_use_id") or "")
                    tname, tinp = tool_use_by_id.get(tuid, ("unknown", {}))
                    raw_out = block.get("content")
                    if isinstance(raw_out, list):
                        out_text = " ".join(
                            str(b.get("text") or "") for b in raw_out if isinstance(b, dict)
                        )
                    else:
                        out_text = str(raw_out or "")
                    if len(error_samples) < 8:
                        error_samples.append({
                            "tool": tname,
                            "input": json.dumps(tinp, ensure_ascii=False, default=str)[:160],
                            "error": " ".join(out_text.split())[:220],
                        })

    tel = snapshot.get("telemetry") if isinstance(snapshot.get("telemetry"), dict) else {}
    hydrate_usage(session_path, tel)
    cache_m = _cache_metrics(tel.get("turns") or [tel])

    return {
        "id": str(snapshot.get("id") or session_path.stem),
        "updated_at": str(snapshot.get("updated_at") or ""),
        "model": str(snapshot.get("model") or ""),
        "summary": str(snapshot.get("summary") or "")[:90],
        "workspace": str(snapshot.get("workspace") or ""),
        "messages": len(msgs),
        "compactions": int(snapshot.get("compactions") or 0),
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": round(tool_errors / tool_calls, 3) if tool_calls else 0.0,
        "edit_calls": edit_calls,
        "read_before_edit": round(read_before_edit_hits / edit_calls, 3) if edit_calls else None,
        "verified_after_edit": (last_bash_idx > last_edit_idx) if last_edit_idx >= 0 else None,
        "repeat_calls": repeat_calls,
        "cost_usd": round(float(tel.get("cost_usd") or 0.0), 4),
        "cache_hit_ratio": cache_m["cache_hit_ratio"],
        "cache_metrics": cache_m,
        "top_tools": tool_counts.most_common(4),
        "error_samples": error_samples,
    }


def _load_tool_errors(path: Path, *, workspace: str | None = None, limit: int = 300) -> dict[str, Any]:
    if not path.is_file():
        return {"total": 0, "by_kind": [], "by_tool": [], "recent_samples": []}
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if workspace and _norm_path(workspace) not in _norm_path(obj.get("workspace")):
                continue
            rows.append(obj)
    except OSError:
        return {"total": 0, "by_kind": [], "by_tool": [], "recent_samples": []}

    recent = rows[-limit:]
    by_kind = collections.Counter(str(r.get("error_kind") or "unknown") for r in recent).most_common(8)
    by_tool = collections.Counter(str(r.get("tool") or "unknown") for r in recent).most_common(8)

    # Deduplicate representative error patterns from most recent failures.
    samples: list[dict[str, str]] = []
    seen_sig: set[tuple[str, str]] = set()
    for r in reversed(recent):
        tool = str(r.get("tool") or "unknown")
        kind = str(r.get("error_kind") or "unknown")
        out = " ".join(str(r.get("output") or "").split())[:200]
        sig = (tool, out[:60])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        samples.append({
            "ts": str(r.get("ts") or "")[:19],
            "tool": tool,
            "kind": kind,
            "workspace": str(r.get("workspace") or ""),
            "output": out,
        })
        if len(samples) >= 8:
            break
    return {
        "total": len(recent),
        "by_kind": by_kind,
        "by_tool": by_tool,
        "recent_samples": samples,
    }


def _fmt_tokens(n: int) -> str:
    n = max(0, int(n or 0))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}K"
    if n >= 1_000:
        return f"{n / 1_000:.2f}K"
    return str(n)


def _load_usage_summary(path: Path, *, limit: int = 200) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "turns": 0,
        "cost_usd": 0.0,
        "cache_hit_ratio": None,
        "reported_calls": 0,
        "total_input_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "long_calls": 0,
        "long_zero_calls": 0,
        "actionable_zero_calls": 0,
        "long_zero_by_hint": {},
        "prefix_changes": {},
        "trend": None,
        "by_model": [],
    }
    if not path.is_file():
        return empty
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
    except OSError:
        return empty

    recent = rows[-limit:]
    cost = sum(float(r.get("cost_usd") or 0.0) for r in recent)
    metrics = _cache_metrics(recent)

    # Trend: compare earlier half vs recent half of cache-reported chat turns.
    reported_chat = [
        r for r in recent
        if isinstance(r, dict) and r.get("kind", "chat") == "chat" and cache_reported(r)
    ]
    trend: dict[str, Any] | None = None
    if len(reported_chat) >= 8:
        mid = len(reported_chat) // 2
        earlier_r = _cache_metrics(reported_chat[:mid])["cache_hit_ratio"]
        later_r = _cache_metrics(reported_chat[mid:])["cache_hit_ratio"]
        if earlier_r is not None and later_r is not None:
            trend = {
                "earlier_hit_ratio": earlier_r,
                "recent_hit_ratio": later_r,
                "delta": round(later_r - earlier_r, 3),
                "window_calls": len(reported_chat),
            }

    # Per-model breakdown (chat turns only) to surface cache-unfriendly models/relays.
    by_model_rows: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    by_model_cost: dict[str, float] = collections.defaultdict(float)
    for r in recent:
        if r.get("kind", "chat") != "chat":
            continue
        model = str(r.get("model") or "unknown").strip() or "unknown"
        by_model_rows[model].append(r)
        by_model_cost[model] += float(r.get("cost_usd") or 0.0)
    by_model: list[dict[str, Any]] = []
    for model, mrows in by_model_rows.items():
        mm = _cache_metrics(mrows)
        by_model.append({
            "model": model,
            "calls": len(mrows),
            "reported_calls": mm["reported_calls"],
            "cache_hit_ratio": mm["cache_hit_ratio"],
            "long_zero_calls": mm["long_zero_calls"],
            "actionable_zero_calls": mm["actionable_zero_calls"],
            "cost_usd": round(by_model_cost[model], 4),
        })
    by_model.sort(key=lambda x: (-x["calls"], -x["cost_usd"], x["model"]))

    return {
        "turns": len(recent),
        "cost_usd": round(cost, 4),
        **metrics,
        "trend": trend,
        "by_model": by_model[:6],
    }


def audit_recent_sessions(
    *,
    recent: int = 10,
    session_id: str | None = None,
    workspace: str | None = None,
    sessions_dir: Path | None = None,
    tool_errors_path: Path | None = None,
    usage_path: Path | None = None,
) -> dict[str, Any]:
    """Run a zero-LLM-cost process audit over recent persisted sessions and logs."""
    sdir = Path(sessions_dir) if sessions_dir is not None else SESSION_DIR
    err_path = Path(tool_errors_path) if tool_errors_path is not None else TOOL_ERRORS_LOG
    use_path = Path(usage_path) if usage_path is not None else DEFAULT_USAGE_LOG

    candidates: list[Path] = []
    if sdir.is_dir():
        if session_id:
            direct = sdir / f"{session_id}.json"
            if direct.is_file():
                candidates = [direct]
            else:
                candidates = [p for p in sorted(sdir.glob("*.json")) if session_id in p.stem][:1]
        else:
            candidates = sorted(
                (p for p in sdir.glob("*.json") if not p.name.endswith(".notes.json")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )

    audited: list[dict[str, Any]] = []
    for p in candidates:
        if len(audited) >= max(1, int(recent)):
            break
        try:
            snap = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(snap, dict):
            continue
        if workspace and _norm_path(workspace) not in _norm_path(snap.get("workspace")):
            continue
        audited.append(analyze_session_snapshot(snap, p))

    total_calls = sum(s["tool_calls"] for s in audited)
    total_errs = sum(s["tool_errors"] for s in audited)
    total_repeats = sum(s["repeat_calls"] for s in audited)
    total_cost = round(sum(s["cost_usd"] for s in audited), 4)
    rbe_vals = [s["read_before_edit"] for s in audited if s["read_before_edit"] is not None]
    vae_vals = [s["verified_after_edit"] for s in audited if s["verified_after_edit"] is not None]

    # Session-level weighted & mean prompt-cache aggregation.
    sess_cache_vals = [s["cache_hit_ratio"] for s in audited if s.get("cache_hit_ratio") is not None]
    sess_in_tok = sum(int((s.get("cache_metrics") or {}).get("total_input_tokens") or 0) for s in audited)
    sess_read_tok = sum(int((s.get("cache_metrics") or {}).get("cache_read_tokens") or 0) for s in audited)
    sess_long_zero = sum(int((s.get("cache_metrics") or {}).get("long_zero_calls") or 0) for s in audited)
    sess_actionable_zero = sum(int((s.get("cache_metrics") or {}).get("actionable_zero_calls") or 0) for s in audited)
    sess_prefix_changes: collections.Counter[str] = collections.Counter()
    sess_zero_hints: collections.Counter[str] = collections.Counter()
    for s in audited:
        cm = s.get("cache_metrics") or {}
        sess_prefix_changes.update(cm.get("prefix_changes") or {})
        sess_zero_hints.update(cm.get("long_zero_by_hint") or {})
    sessions_cache_hit = round(min(1.0, sess_read_tok / sess_in_tok), 3) if sess_in_tok else None

    err_summary = _load_tool_errors(err_path, workspace=workspace)
    usage_summary = _load_usage_summary(use_path)

    findings: list[str] = []
    if total_calls and (total_errs / total_calls) >= 0.12:
        findings.append(
            f"High tool error rate ({total_errs}/{total_calls} = {total_errs / total_calls:.1%}) "
            "— inspect recurring bash/edit_file failure patterns."
        )
    if rbe_vals and (sum(rbe_vals) / len(rbe_vals)) < 0.85:
        findings.append(
            f"Low read_before_edit ({sum(rbe_vals) / len(rbe_vals):.1%}) "
            "— model edited files without reading them first."
        )
    if total_repeats >= 3:
        findings.append(
            f"Detected {total_repeats} repeated identical tool call(s) without intervening edits."
        )
    if vae_vals and sum(1 for v in vae_vals if v) < len(vae_vals):
        unverified = sum(1 for v in vae_vals if not v)
        findings.append(f"{unverified}/{len(vae_vals)} editing session(s) ended without a post-edit bash verification.")

    # Cache-efficiency findings (combine cockpit usage log when available, else audited sessions).
    cache_src = usage_summary if (usage_summary.get("reported_calls") or 0) > 0 else {
        "cache_hit_ratio": sessions_cache_hit,
        "reported_calls": sum(int((s.get("cache_metrics") or {}).get("reported_calls") or 0) for s in audited),
        "long_calls": sum(int((s.get("cache_metrics") or {}).get("long_calls") or 0) for s in audited),
        "long_zero_calls": sess_long_zero,
        "actionable_zero_calls": sess_actionable_zero,
        "long_zero_by_hint": dict(sess_zero_hints.most_common()),
        "prefix_changes": dict(sess_prefix_changes.most_common()),
        "by_model": [],
    }
    c_ratio = cache_src.get("cache_hit_ratio")
    c_reported = int(cache_src.get("reported_calls") or 0)
    c_hints = cache_src.get("long_zero_by_hint") or {}
    c_pchanges = cache_src.get("prefix_changes") or {}
    c_actionable = int(cache_src.get("actionable_zero_calls") or 0)

    if c_ratio is not None and c_reported >= 5 and c_ratio < 0.70:
        top_hints = ", ".join(f"{k}={v}" for k, v in list(c_hints.items())[:3]) or "none"
        findings.append(
            f"Low prompt cache hit rate ({c_ratio:.1%} across {c_reported} recent chat calls; "
            f"long zero-read hints: {top_hints}) — target prefix stability and context discipline."
        )
    sys_tool_drift = int(c_pchanges.get("system") or 0) + int(c_pchanges.get("tools") or 0)
    if sys_tool_drift >= 2 or int(c_hints.get("prefix_changed") or 0) >= 2:
        drift_desc = ", ".join(f"{k}={v}" for k, v in c_pchanges.items() if k in ("system", "tools")) or "prefix_changed"
        findings.append(
            f"Prompt prefix instability detected ({drift_desc}; prefix_changed zero-reads={c_hints.get('prefix_changed', 0)}) "
            "— avoid mid-session system prompt mutations or tool/plugin churn."
        )
    if int(c_hints.get("compacted") or 0) >= 2:
        findings.append(
            f"Frequent post-compaction cache rebuilds ({c_hints['compacted']} long zero-read(s) after compaction) "
            "— trim bulky tool outputs / avoid full-file reads to reduce compaction churn."
        )
    if int(c_hints.get("long_gap") or 0) >= 3:
        findings.append(
            f"Cache TTL expirations caused {c_hints['long_gap']} long zero-read(s) (`long_gap`) "
            "— batch follow-up steps closer together or start a fresh focused session after long idle gaps."
        )
    low_models = [
        m for m in (cache_src.get("by_model") or [])
        if m.get("reported_calls", 0) >= 5 and m.get("cache_hit_ratio") is not None and m["cache_hit_ratio"] < 0.40
    ]
    if low_models:
        m_desc = ", ".join(f"{m['model']} ({m['cache_hit_ratio']:.0%}, {m['reported_calls']} calls)" for m in low_models[:3])
        findings.append(
            f"Model(s) with persistently low cache hit rate: {m_desc} — check provider cache support or routing."
        )
    elif c_actionable >= 3 and (c_ratio is None or c_ratio >= 0.70):
        top_hints = ", ".join(f"{k}={v}" for k, v in list(c_hints.items()) if k != "first_call")
        findings.append(
            f"Detected {c_actionable} actionable long-prompt cache miss(es) ({top_hints}) despite healthy average hit rate."
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sessions_audited": len(audited),
        "aggregate": {
            "tool_calls": total_calls,
            "tool_errors": total_errs,
            "tool_error_rate": round(total_errs / total_calls, 3) if total_calls else 0.0,
            "avg_read_before_edit": round(sum(rbe_vals) / len(rbe_vals), 3) if rbe_vals else None,
            "verified_after_edit_rate": round(sum(1 for v in vae_vals if v) / len(vae_vals), 3) if vae_vals else None,
            "repeat_calls": total_repeats,
            "sessions_cost_usd": total_cost,
            "sessions_cache_hit_ratio": sessions_cache_hit,
            "avg_cache_hit_ratio": round(sum(sess_cache_vals) / len(sess_cache_vals), 3) if sess_cache_vals else None,
            "long_zero_calls": sess_long_zero,
            "actionable_zero_calls": sess_actionable_zero,
            "prefix_changes": dict(sess_prefix_changes.most_common()),
        },
        "findings": findings,
        "sessions": audited,
        "tool_errors_log": err_summary,
        "cockpit_usage": usage_summary,
    }


def format_cache_markdown(report: dict[str, Any]) -> str:
    """Render a dedicated Prompt Cache hit-rate & miss-attribution Markdown section."""
    agg = report.get("aggregate") or {}
    usage = report.get("cockpit_usage") or {}
    sessions = report.get("sessions") or []

    use_usage = int(usage.get("reported_calls") or 0) > 0
    sess_ratio = agg.get("sessions_cache_hit_ratio")
    u_ratio = usage.get("cache_hit_ratio")

    lines = ["### Prompt Cache Analysis"]
    if not use_usage and sess_ratio is None:
        lines.append("- No cache-reported chat turns found in recent sessions or `cockpit_usage.jsonl`.")
        return "\n".join(lines)

    if use_usage:
        trend_s = ""
        tr = usage.get("trend")
        if isinstance(tr, dict) and tr.get("earlier_hit_ratio") is not None and tr.get("recent_hit_ratio") is not None:
            delta_pp = (tr["recent_hit_ratio"] - tr["earlier_hit_ratio"]) * 100.0
            trend_s = f" | trend {tr['earlier_hit_ratio']:.1%} → {tr['recent_hit_ratio']:.1%} ({delta_pp:+.1f} pp)"
        lines.append(
            f"- **Recent cockpit hit rate**: **{(u_ratio or 0.0):.1%}** "
            f"({usage.get('reported_calls', 0)} reported chat turns{trend_s})"
        )
        lines.append(
            f"- **Token breakdown**: read `{_fmt_tokens(usage.get('cache_read_tokens', 0))}` · "
            f"write `{_fmt_tokens(usage.get('cache_write_tokens', 0))}` · "
            f"uncached `{_fmt_tokens(usage.get('uncached_input_tokens', 0))}` "
            f"(total input `{_fmt_tokens(usage.get('total_input_tokens', 0))}`)"
        )
        long_c = int(usage.get("long_calls") or 0)
        long_z = int(usage.get("long_zero_calls") or 0)
        act_z = int(usage.get("actionable_zero_calls") or 0)
        hints = usage.get("long_zero_by_hint") or {}
        if long_c:
            hint_desc = ", ".join(f"{_HINT_LABELS.get(k, k)}={v}" for k, v in hints.items()) or "none"
            lines.append(
                f"- **Long-prompt zero-reads (>= {LONG_PROMPT_TOKENS} tok)**: "
                f"{long_z}/{long_c} ({long_z / long_c:.1%}, actionable excluding cold start: {act_z}) — {hint_desc}"
            )
        pchanges = usage.get("prefix_changes") or {}
        if pchanges:
            p_desc = ", ".join(f"`{k}`={v}" for k, v in pchanges.items())
            lines.append(f"- **Prefix drift events**: {p_desc}")
        by_model = [m for m in (usage.get("by_model") or []) if m.get("reported_calls", 0) > 0]
        if by_model:
            lines += [
                "",
                "| Model | Cache Hit | Calls (Reported) | Long Zero (Actionable) | Cost |",
                "|---|---:|---:|---:|---:|",
            ]
            for m in by_model[:5]:
                hr = f"{m['cache_hit_ratio']:.1%}" if m.get("cache_hit_ratio") is not None else "n/a"
                lines.append(
                    f"| `{m['model']}` | {hr} | {m['calls']} ({m['reported_calls']}) "
                    f"| {m['long_zero_calls']} ({m['actionable_zero_calls']}) | `${m['cost_usd']:.3f}` |"
                )

    if sess_ratio is not None:
        lines.append(
            f"- **Audited sessions weighted hit rate**: **{sess_ratio:.1%}** "
            f"(long zero-reads: {agg.get('long_zero_calls', 0)}, actionable: {agg.get('actionable_zero_calls', 0)})"
        )
        if not use_usage:
            sp = agg.get("prefix_changes") or {}
            if sp:
                lines.append("- **Session prefix drift events**: " + ", ".join(f"`{k}`={v}" for k, v in sp.items()))

    low_sessions = sorted(
        [s for s in sessions if s.get("cache_hit_ratio") is not None and s["cache_hit_ratio"] < 0.75],
        key=lambda s: (s["cache_hit_ratio"], -(s.get("cost_usd") or 0.0)),
    )[:3]
    if low_sessions:
        lines.append("- **Lowest-cache audited sessions**:")
        for s in low_sessions:
            cm = s.get("cache_metrics") or {}
            hints = cm.get("long_zero_by_hint") or {}
            h_str = f" · zero-read hints: {', '.join(f'{k}={v}' for k, v in list(hints.items())[:3])}" if hints else ""
            lines.append(
                f"  - `{s['id']}` ({s.get('model') or '-'}): **{s['cache_hit_ratio']:.1%}** "
                f"· compactions={s.get('compactions', 0)} · `${s.get('cost_usd', 0.0):.3f}`{h_str}"
            )
    return "\n".join(lines)


def format_audit_markdown(report: dict[str, Any]) -> str:
    """Render an audit report dict as concise Markdown suitable for CLI/Web/Desktop."""
    agg = report.get("aggregate") or {}
    err_log = report.get("tool_errors_log") or {}
    usage = report.get("cockpit_usage") or {}

    rbe = f"{agg['avg_read_before_edit']:.0%}" if agg.get("avg_read_before_edit") is not None else "n/a"
    vae = f"{agg['verified_after_edit_rate']:.0%}" if agg.get("verified_after_edit_rate") is not None else "n/a"
    cache_s = f"{usage['cache_hit_ratio']:.0%}" if usage.get("cache_hit_ratio") is not None else "n/a"
    sess_cache_s = (
        f"{agg['sessions_cache_hit_ratio']:.0%}"
        if agg.get("sessions_cache_hit_ratio") is not None
        else "n/a"
    )

    lines = [
        f"## Session Audit ({report.get('sessions_audited', 0)} recent session(s))",
        "",
        f"- **Tool calls / errors**: {agg.get('tool_calls', 0)} calls, {agg.get('tool_errors', 0)} errors ({agg.get('tool_error_rate', 0.0):.1%})",
        f"- **Process hygiene**: `read_before_edit`={rbe}, `verified_after_edit`={vae}, `repeat_calls`={agg.get('repeat_calls', 0)}",
        f"- **Spend / Cache**: audited sessions `${agg.get('sessions_cost_usd', 0.0):.4f}` (cache {sess_cache_s}) | recent {usage.get('turns', 0)} cockpit turns `${usage.get('cost_usd', 0.0):.4f}` (cache hit {cache_s})",
    ]

    findings = report.get("findings") or []
    if findings:
        lines += ["", "### Findings"]
        lines += [f"- {f}" for f in findings]

    cache_md = format_cache_markdown(report)
    if cache_md:
        lines += ["", cache_md]

    sessions = report.get("sessions") or []
    if sessions:
        lines += [
            "",
            "### Sessions",
            "| Session | Model | Calls (Err) | Repeat | Cache | Cost | Summary |",
            "|---|---|---:|---:|---:|---:|---|",
        ]
        for s in sessions[:12]:
            summ = (s.get("summary") or "").replace("|", "/").replace("\n", " ")[:48]
            c_ratio = s.get("cache_hit_ratio")
            cm = s.get("cache_metrics") or {}
            lz = int(cm.get("long_zero_calls") or 0)
            c_cell = f"{c_ratio:.0%}" + (f" ({lz}z)" if lz else "") if c_ratio is not None else "n/a"
            lines.append(
                f"| `{s['id']}` | {s.get('model') or '-'} | {s['tool_calls']} ({s['tool_errors']}) "
                f"| {s['repeat_calls']} | {c_cell} | `${s['cost_usd']:.3f}` | {summ} |"
            )

    if err_log.get("total"):
        kinds = ", ".join(f"{k}={v}" for k, v in (err_log.get("by_kind") or [])[:5])
        tools = ", ".join(f"{k}={v}" for k, v in (err_log.get("by_tool") or [])[:5])
        lines += [
            "",
            f"### Global Tool Error Log ({err_log['total']} recent events)",
            f"- **By kind**: {kinds}",
            f"- **By tool**: {tools}",
        ]
        for sm in (err_log.get("recent_samples") or [])[:4]:
            lines.append(f"- `{sm['tool']}` ({sm['kind']}): {sm['output'][:140]}")

    lines += ["", "_Run `/evolve reflect` to distill these findings (including prompt-cache improvements) into INV/DOM experience cards or tools._"]
    return "\n".join(lines)


def format_reflect_prompt(report: dict[str, Any]) -> str:
    """Produce a Harness²-style INV/DOM + Cache-Efficiency reflection brief grounded in real session evidence."""
    audit_md = format_audit_markdown(report)
    samples: list[str] = []
    for s in (report.get("sessions") or [])[:5]:
        for e in (s.get("error_samples") or [])[:2]:
            samples.append(f"- session `{s['id']}` · `{e['tool']}`: {e['error']}")
    for sm in (report.get("tool_errors_log", {}).get("recent_samples") or [])[:5]:
        samples.append(f"- log `{sm['ts']}` · `{sm['tool']}` ({sm['kind']}): {sm['output']}")

    # Include concrete prompt-cache miss & prefix-drift evidence alongside tool errors.
    cache_evidence: list[str] = []
    usage = report.get("cockpit_usage") or {}
    if usage.get("cache_hit_ratio") is not None:
        hints = usage.get("long_zero_by_hint") or {}
        pchanges = usage.get("prefix_changes") or {}
        h_str = ", ".join(f"{k}={v}" for k, v in hints.items()) or "none"
        p_str = ", ".join(f"{k}={v}" for k, v in pchanges.items()) or "none"
        cache_evidence.append(
            f"- recent cockpit cache hit={usage['cache_hit_ratio']:.1%} "
            f"(reported={usage.get('reported_calls', 0)}, actionable_zero={usage.get('actionable_zero_calls', 0)}, "
            f"hints: {h_str}; prefix_changes: {p_str})"
        )
    for s in sorted(
        [x for x in (report.get("sessions") or []) if x.get("cache_hit_ratio") is not None and x["cache_hit_ratio"] < 0.75],
        key=lambda x: x["cache_hit_ratio"],
    )[:3]:
        cm = s.get("cache_metrics") or {}
        h_str = ", ".join(f"{k}={v}" for k, v in (cm.get("long_zero_by_hint") or {}).items()) or "none"
        cache_evidence.append(
            f"- low-cache session `{s['id']}` ({s.get('model') or '-'}): hit={s['cache_hit_ratio']:.1%}, "
            f"compactions={s.get('compactions', 0)}, hints={h_str}"
        )

    evidence_lines = samples[:8] + cache_evidence[:4]
    evidence_block = "\n".join(evidence_lines) if evidence_lines else "- (no recent tool error or cache-miss samples found)"
    return (
        f"{audit_md}\n\n"
        "---\n"
        "### Self-Evolution Reflection Brief (INV / DOM / Cache Efficiency)\n"
        "Review the evidence below and propose concrete, minimal harness improvements:\n\n"
        f"{evidence_block}\n\n"
        "**Next actions (ask user or call `experience` / `skill_manage` / `create_tool`):**\n"
        "1. **INV (general habits -> `scope='inv'`)**: reusable rules across repos "
        "(e.g. Windows PowerShell syntax, UTF-8 env, read-before-edit). Record via `experience(action='record', scope='inv', ...)`.\n"
        "2. **DOM (project-specific -> `scope='dom'`)**: repo conventions, scripts, or recurring workflow pain points. "
        "Record via `experience(action='record', scope='dom', ...)` or build a reusable tool/skill via `create_tool` / `skill_manage` / `create_plugin_pack`.\n"
        "3. **Prompt Cache Optimization (explicit self-evolution axis)**: analyze recent cache hit rate, "
        "prefix drift (`system`/`tools`), compaction-triggered rebuilds (`compacted`), TTL gaps (`long_gap`), and low-hit sessions/models. "
        "Propose and apply concrete cache-friendly improvements — e.g. recording INV/DOM habits to avoid bulky full-file reads or mid-session plugin/tool churn, "
        "converting noisy high-output `bash` probes into compact tools/skills to prevent premature compactions, or flagging code/plugin prefix instability.\n"
        "4. Every recorded card MUST cite concrete `evidence` from above and contain zero secrets."
    )
