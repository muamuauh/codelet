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
from .telemetry import cache_reported, resolve_input_tokens
from .persistence.usage import hydrate_usage

DEFAULT_USAGE_LOG = Path.home() / ".codelet" / "cockpit_usage.jsonl"

_EDIT_TOOLS = {"edit_file", "write_file"}
_READ_TOOLS = {"read_file", "write_file"}


def _cache_ratio(rows: list[dict[str, Any]]) -> float | None:
    total = hits = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("kind", "chat") != "chat" or not cache_reported(row):
            continue
        # Modern rows use inclusive input. Legacy relays can report the remainder.
        tokens, _, read, _ = resolve_input_tokens(row)
        total += tokens
        hits += read
    return round(hits / total, 3) if total else None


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
    cache_hit = _cache_ratio(tel.get("turns") or [tel])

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
        "cache_hit_ratio": cache_hit,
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


def _load_usage_summary(path: Path, *, limit: int = 200) -> dict[str, Any]:
    if not path.is_file():
        return {"turns": 0, "cost_usd": 0.0, "cache_hit_ratio": None}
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
        return {"turns": 0, "cost_usd": 0.0, "cache_hit_ratio": None}

    recent = rows[-limit:]
    cost = sum(float(r.get("cost_usd") or 0.0) for r in recent)
    return {
        "turns": len(recent),
        "cost_usd": round(cost, 4),
        "cache_hit_ratio": _cache_ratio(recent),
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

    err_summary = _load_tool_errors(err_path, workspace=workspace)
    usage_summary = _load_usage_summary(use_path)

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
        },
        "findings": findings,
        "sessions": audited,
        "tool_errors_log": err_summary,
        "cockpit_usage": usage_summary,
    }


def format_audit_markdown(report: dict[str, Any]) -> str:
    """Render an audit report dict as concise Markdown suitable for CLI/Web/Desktop."""
    agg = report.get("aggregate") or {}
    err_log = report.get("tool_errors_log") or {}
    usage = report.get("cockpit_usage") or {}

    rbe = f"{agg['avg_read_before_edit']:.0%}" if agg.get("avg_read_before_edit") is not None else "n/a"
    vae = f"{agg['verified_after_edit_rate']:.0%}" if agg.get("verified_after_edit_rate") is not None else "n/a"
    cache_s = f"{usage['cache_hit_ratio']:.0%}" if usage.get("cache_hit_ratio") is not None else "n/a"

    lines = [
        f"## Session Audit ({report.get('sessions_audited', 0)} recent session(s))",
        "",
        f"- **Tool calls / errors**: {agg.get('tool_calls', 0)} calls, {agg.get('tool_errors', 0)} errors ({agg.get('tool_error_rate', 0.0):.1%})",
        f"- **Process hygiene**: `read_before_edit`={rbe}, `verified_after_edit`={vae}, `repeat_calls`={agg.get('repeat_calls', 0)}",
        f"- **Spend / Cache**: audited sessions `${agg.get('sessions_cost_usd', 0.0):.4f}` | recent {usage.get('turns', 0)} cockpit turns `${usage.get('cost_usd', 0.0):.4f}` (cache hit {cache_s})",
    ]

    findings = report.get("findings") or []
    if findings:
        lines += ["", "### Findings"]
        lines += [f"- {f}" for f in findings]

    sessions = report.get("sessions") or []
    if sessions:
        lines += [
            "",
            "### Sessions",
            "| Session | Model | Calls (Err) | Repeat | Cost | Summary |",
            "|---|---|---:|---:|---:|---|",
        ]
        for s in sessions[:12]:
            summ = (s.get("summary") or "").replace("|", "/").replace("\n", " ")[:48]
            lines.append(
                f"| `{s['id']}` | {s.get('model') or '-'} | {s['tool_calls']} ({s['tool_errors']}) "
                f"| {s['repeat_calls']} | `${s['cost_usd']:.3f}` | {summ} |"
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

    lines += ["", "_Run `/evolve reflect` to distill these findings into INV/DOM experience cards or tools._"]
    return "\n".join(lines)


def format_reflect_prompt(report: dict[str, Any]) -> str:
    """Produce a Harness²-style INV/DOM reflection brief grounded in real session evidence."""
    audit_md = format_audit_markdown(report)
    samples: list[str] = []
    for s in (report.get("sessions") or [])[:5]:
        for e in (s.get("error_samples") or [])[:2]:
            samples.append(f"- session `{s['id']}` · `{e['tool']}`: {e['error']}")
    for sm in (report.get("tool_errors_log", {}).get("recent_samples") or [])[:5]:
        samples.append(f"- log `{sm['ts']}` · `{sm['tool']}` ({sm['kind']}): {sm['output']}")

    evidence_block = "\n".join(samples[:8]) if samples else "- (no recent tool error samples found)"
    return (
        f"{audit_md}\n\n"
        "---\n"
        "### Self-Evolution Reflection Brief (INV / DOM Split)\n"
        "Review the evidence below and propose concrete, minimal harness improvements:\n\n"
        f"{evidence_block}\n\n"
        "**Next actions (ask user or call `experience` / `create_tool`):**\n"
        "1. **INV (general habits -> `scope='inv'`)**: reusable rules across repos "
        "(e.g. Windows PowerShell syntax, UTF-8 env, read-before-edit). Record via `experience(action='record', scope='inv', ...)`.\n"
        "2. **DOM (project-specific -> `scope='dom'`)**: repo conventions, scripts, or recurring workflow pain points. "
        "Record via `experience(action='record', scope='dom', ...)` or build a reusable tool/skill via `create_tool` / `create_plugin_pack`.\n"
        "3. Every recorded card MUST cite concrete `evidence` from above and contain zero secrets."
    )
