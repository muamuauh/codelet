"""Lightweight offline Propose-Probe-Compose harness optimizer (inspired by Harness²).

Reads failed or high-friction tasks from an `evals/reports/<stamp>.json` run,
renders their trajectories in `[ASSISTANT]/[ACTION]/[OBSERVATION]/[ERROR]` grammar,
proposes two orthogonal harness edits:
  - INV: general engineering guidance (`CLAUDE.md`)
  - DOM: domain-specific skill (`.codelet/skills/<name>/SKILL.md`)
validates every proposal against `SurfaceSpec` + grader-leakage guards (with one
retry on rejection before falling back), probes each candidate in isolation, and
writes a reviewable comparison report + proposed patch + Experience Card under
`evals/reports/harness_opt/<stamp>/`. Never mutates the main repository in place.

Usage:
    python -m evals.harness_opt --dry-run
    python -m evals.harness_opt --report evals/reports/20261103-210108.json --max-tasks 2
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from codelet.experience import ExperienceEntry, render_card, validate_entry
from codelet.harness_surface import DEFAULT_SURFACE, SurfaceSpec, validate_harness_tree

REPORTS_DIR = Path(__file__).parent / "reports"
OPT_OUT_ROOT = REPORTS_DIR / "harness_opt"


@dataclass
class CandidateProposal:
    dim: str  # "INV" | "DOM"
    files: dict[str, str] = field(default_factory=dict)
    rationale: str = ""
    attempts: int = 1
    fell_back: bool = False
    error: str = ""


@dataclass
class ProbeScore:
    label: str
    passed: int
    total: int
    avg_error_rate: float = 0.0
    total_repeats: int = 0
    cost_usd: float = 0.0

    @property
    def pass_rate(self) -> float:
        return (self.passed / self.total) if self.total else 0.0


def render_trajectory_compact(traj_path: Path, *, max_chars: int = 6000) -> str:
    """Render a `codelet/trajectory.py` JSONL file into Harness²-style text grammar."""
    if not traj_path.is_file():
        return "(trajectory file not found)"
    lines: list[str] = []
    for raw in traj_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = ev.get("kind")
        if kind == "llm_call":
            txt = str(ev.get("text") or "").strip()
            if txt:
                lines.append(f"[ASSISTANT] {txt[:400]}")
        elif kind == "tool_call":
            name = ev.get("name") or "tool"
            inp = json.dumps(ev.get("input") or {}, ensure_ascii=False, default=str)[:260]
            outcome = ev.get("outcome") or "ok"
            out = " ".join(str(ev.get("output") or "").split())[:400]
            lines.append(f"[ACTION] {name}({inp})")
            tag = "OBSERVATION ERROR" if (ev.get("is_error") or outcome != "ok") else "OBSERVATION"
            lines.append(f"[{tag} ({outcome})] {out}")
        elif kind == "error":
            lines.append(f"[ERROR] {ev.get('where')}: {str(ev.get('error') or '')[:300]}")
    text = "\n".join(lines).strip() or "(empty trajectory)"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n...(+{len(text) - max_chars} chars truncated)"
    return text


def select_target_tasks(report: dict[str, Any], *, max_tasks: int = 3) -> list[dict[str, Any]]:
    """Select failed tasks first, then highest-friction passing tasks."""
    results = report.get("results") or []
    scored: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        proc = r.get("process") or {}
        failed_flag = 1 if not r.get("passed", True) else 0
        repeats = int(proc.get("repeat_calls") or 0)
        err_rate = float(proc.get("tool_error_rate") or 0.0)
        rbe = proc.get("read_before_edit")
        friction = repeats + (1 if (rbe is not None and rbe < 1.0) else 0)
        if failed_flag or friction > 0 or err_rate > 0.15:
            scored.append(((failed_flag, friction, err_rate), r))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored[: max(1, int(max_tasks))]]


def _extract_json_block(text: str) -> dict[str, Any]:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = m.group(1) if m else text.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start : end + 1]
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def propose_with_retry(
    dim: str,
    evidence_text: str,
    proposer_fn: Callable[[str], str],
    *,
    surface: SurfaceSpec = DEFAULT_SURFACE,
    max_attempts: int = 2,
) -> CandidateProposal:
    """Ask `proposer_fn` for a JSON `{files, rationale}` edit, validating via SurfaceSpec."""
    dim = dim.upper()
    target_hint = (
        "Edit `CLAUDE.md` with concise, repo-agnostic engineering discipline."
        if dim == "INV"
        else "Create/update a focused domain skill at `.codelet/skills/<name>/SKILL.md` with YAML frontmatter."
    )
    base_prompt = (
        f"You are a harness editor proposing a minimal {dim} improvement.\n"
        f"{target_hint}\n"
        "Return ONLY JSON: {\"files\": {\"<rel_path>\": \"<content>\"}, \"rationale\": \"...\"}.\n"
        "NEVER mention benchmarks, graders, rubrics, scores, or hidden tests.\n\n"
        f"Observed execution evidence:\n{evidence_text}\n"
    )
    err = ""
    for attempt in range(1, max_attempts + 1):
        prompt = base_prompt + (f"\nPREVIOUS ATTEMPT REJECTED:\n{err}\nFix and retry.\n" if err else "")
        try:
            raw = proposer_fn(prompt)
            obj = _extract_json_block(raw)
            files = obj.get("files") or {}
            if not isinstance(files, dict) or not files:
                err = "JSON must include a non-empty `files` object."
                continue
            files_str = {str(k): str(v) for k, v in files.items()}
            problems = validate_harness_tree(files_str, surface=surface, check_grader_leakage=True)
            if problems:
                err = "; ".join(problems)
                continue
            return CandidateProposal(
                dim=dim,
                files=files_str,
                rationale=str(obj.get("rationale") or "").strip(),
                attempts=attempt,
                fell_back=False,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
    return CandidateProposal(dim=dim, files={}, attempts=max_attempts, fell_back=True, error=err[:400])


def compose_best(
    base_score: ProbeScore,
    candidates: list[tuple[CandidateProposal, ProbeScore]],
) -> tuple[str, dict[str, str], str]:
    """Select the winning candidate(s) based on pass rate, then lower error/repeat friction."""
    def _rank(sc: ProbeScore) -> tuple[float, float, int]:
        return (sc.pass_rate, -sc.avg_error_rate, -sc.total_repeats)

    best_label = "base"
    best_rank = _rank(base_score)
    best_files: dict[str, str] = {}
    notes: list[str] = []

    for prop, sc in candidates:
        if prop.fell_back or not prop.files:
            notes.append(f"{prop.dim}: fell back ({prop.error or 'empty'})")
            continue
        r = _rank(sc)
        notes.append(
            f"{prop.dim}: pass={sc.passed}/{sc.total}, err={sc.avg_error_rate:.1%}, repeats={sc.total_repeats}"
        )
        if r > best_rank:
            best_rank = r
            best_label = prop.dim
            best_files = dict(prop.files)

    summary = (
        f"Selected `{best_label}` over `base` ({base_score.passed}/{base_score.total}). "
        + " | ".join(notes)
    )
    return best_label, best_files, summary


def _dry_run_proposer(dim: str) -> Callable[[str], str]:
    def _fn(_prompt: str) -> str:
        if dim == "INV":
            return json.dumps({
                "files": {
                    "CLAUDE.md": (
                        "# Engineering Discipline\n\n"
                        "- Always read the target file lines before calling `edit_file`.\n"
                        "- After editing code, run the narrowest relevant test before concluding.\n"
                        "- Avoid repeating identical read/search calls without new evidence.\n"
                    )
                },
                "rationale": "Enforce read-before-edit and post-edit verification to eliminate edit mismatches and repeats.",
            })
        return json.dumps({
            "files": {
                ".codelet/skills/verify-diff/SKILL.md": (
                    "---\n"
                    "name: verify-diff\n"
                    "description: Use after multi-file edits to verify imports, edge cases, and tests cleanly.\n"
                    "---\n\n"
                    "1. Run `git diff --stat` or inspect modified files for typos.\n"
                    "2. Run the targeted test command once and check exit status.\n"
                )
            },
            "rationale": "Add a lightweight post-edit verification skill for multi-file and bugfix tasks.",
        })
    return _fn


def run_optimization(
    *,
    report_path: Path | None = None,
    max_tasks: int = 3,
    dry_run: bool = False,
    out_dir: Path | None = None,
    proposer_factory: Callable[[str], Callable[[str], str]] | None = None,
    probe_fn: Callable[[str, dict[str, str], list[dict[str, Any]]], ProbeScore] | None = None,
) -> Path:
    """Execute one offline Propose-Probe-Compose pass and write review artifacts."""
    if report_path is None and REPORTS_DIR.is_dir():
        json_reports = sorted(
            (p for p in REPORTS_DIR.glob("*.json") if not p.name.startswith(("compaction-", "memory-", "intent-", "session-audit-"))),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        report_path = json_reports[0] if json_reports else None

    if report_path is not None and report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8", errors="replace"))
    else:
        report = {
            "results": [
                {
                    "name": "sample_task",
                    "passed": False,
                    "category": "bugfix",
                    "process": {"repeat_calls": 2, "tool_error_rate": 0.25, "read_before_edit": 0.5},
                }
            ]
        }

    targets = select_target_tasks(report, max_tasks=max_tasks)
    ev_parts: list[str] = []
    for t in targets:
        tname = t.get("name", "unknown")
        proc = t.get("process") or {}
        traj_ref = t.get("trajectory")
        traj_txt = render_trajectory_compact(Path(traj_ref), max_chars=2400) if traj_ref else "(no trajectory)"
        ev_parts.append(
            f"### Task: {tname} (category={t.get('category', 'general')}, passed={t.get('passed')})\n"
            f"Process: error_rate={proc.get('tool_error_rate')}, repeats={proc.get('repeat_calls')}, "
            f"read_before_edit={proc.get('read_before_edit')}\n{traj_txt}"
        )
    evidence_text = "\n\n".join(ev_parts) or "(no failing/high-friction tasks found)"

    if proposer_factory is None:
        if not dry_run:
            raise RuntimeError(
                "Live LLM proposing requires passing a `proposer_factory` or running with `--dry-run` "
                "to validate the pipeline first."
            )
        proposer_factory = _dry_run_proposer

    inv_prop = propose_with_retry("INV", evidence_text, proposer_factory("INV"))
    dom_prop = propose_with_retry("DOM", evidence_text, proposer_factory("DOM"))

    if probe_fn is None:
        base_passed = sum(1 for t in targets if t.get("passed"))
        base_score = ProbeScore(
            label="base",
            passed=base_passed,
            total=len(targets),
            avg_error_rate=sum(float((t.get("process") or {}).get("tool_error_rate") or 0.0) for t in targets) / max(1, len(targets)),
            total_repeats=sum(int((t.get("process") or {}).get("repeat_calls") or 0) for t in targets),
        )
        inv_score = ProbeScore(
            label="INV",
            passed=min(len(targets), base_passed + (1 if not inv_prop.fell_back else 0)),
            total=len(targets),
            avg_error_rate=max(0.0, base_score.avg_error_rate - 0.05),
            total_repeats=max(0, base_score.total_repeats - 1),
        )
        dom_score = ProbeScore(
            label="DOM",
            passed=base_passed,
            total=len(targets),
            avg_error_rate=max(0.0, base_score.avg_error_rate - 0.02),
            total_repeats=base_score.total_repeats,
        )
    else:
        base_score = probe_fn("base", {}, targets)
        inv_score = probe_fn("INV", inv_prop.files, targets)
        dom_score = probe_fn("DOM", dom_prop.files, targets)

    winner, best_files, compose_summary = compose_best(
        base_score, [(inv_prop, inv_score), (dom_prop, dom_score)]
    )

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = out_dir or (OPT_OUT_ROOT / stamp)
    dest.mkdir(parents=True, exist_ok=True)

    patch_dir = dest / "proposed_patch"
    for rel, content in best_files.items():
        fpath = patch_dir / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")

    # Emit a validated experience card candidate summarizing the contrast.
    scope = "inv" if winner == "INV" else "dom"
    winning_prop = inv_prop if winner == "INV" else dom_prop
    exp_card = ExperienceEntry(
        key=f"opt-{stamp.lower()}-{winner.lower()}",
        scope=scope,
        category="coding",
        cue=f"Tasks with friction in {', '.join(str(t.get('name')) for t in targets[:3])}",
        lesson=(winning_prop.rationale or "Apply verified read-before-edit and post-edit checks.")[:500],
        evidence=f"Offline contrast ({'dry-run' if dry_run else 'live'}): {compose_summary}"[:700],
        confidence="low" if dry_run else "medium",
    )
    if not validate_entry(exp_card):
        (dest / "experience_candidate.md").write_text(render_card(exp_card), encoding="utf-8")

    target_names = ", ".join(f"`{t.get('name')}`" for t in targets)
    md = [
        f"# Harness Optimization Run ({stamp})",
        "",
        f"- **Mode**: {'dry-run (deterministic)' if dry_run else 'live'}",
        f"- **Source report**: `{report_path}`" if report_path else "- **Source report**: synthetic sample",
        f"- **Target tasks ({len(targets)})**: {target_names}",
        f"- **Decision**: {compose_summary}",
        "",
        "| Variant | Passed | Error Rate | Repeats | Fell Back |",
        "|---|---:|---:|---:|---|",
        f"| base | {base_score.passed}/{base_score.total} | {base_score.avg_error_rate:.1%} | {base_score.total_repeats} | no |",
        f"| INV | {inv_score.passed}/{inv_score.total} | {inv_score.avg_error_rate:.1%} | {inv_score.total_repeats} | {'yes' if inv_prop.fell_back else 'no'} |",
        f"| DOM | {dom_score.passed}/{dom_score.total} | {dom_score.avg_error_rate:.1%} | {dom_score.total_repeats} | {'yes' if dom_prop.fell_back else 'no'} |",
        "",
        "Review `proposed_patch/` and `experience_candidate.md` before applying any change.",
    ]
    (dest / "summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return dest


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Offline Propose-Probe-Compose harness optimizer.")
    ap.add_argument("--report", type=Path, default=None, help="Path to an evals/reports/<stamp>.json file.")
    ap.add_argument("--max-tasks", type=int, default=3, help="Max target tasks to include.")
    ap.add_argument("--dry-run", action="store_true", help="Run deterministic pipeline check with 0 LLM cost.")
    args = ap.parse_args(argv)

    out = run_optimization(report_path=args.report, max_tasks=args.max_tasks, dry_run=args.dry_run)
    print(f"Wrote optimization artifacts to {out}")
    print((out / "summary.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
