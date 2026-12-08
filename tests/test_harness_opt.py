"""Tests for offline Propose-Probe-Compose harness optimizer (`evals/harness_opt.py`)."""
from __future__ import annotations

import json

from evals.harness_opt import (
    ProbeScore,
    compose_best,
    propose_with_retry,
    render_trajectory_compact,
    run_optimization,
    select_target_tasks,
)


def test_render_trajectory_compact_and_target_selection(tmp_path):
    traj = tmp_path / "t.jsonl"
    traj.write_text(
        "\n".join([
            json.dumps({"kind": "llm_call", "text": "Inspecting file"}),
            json.dumps({"kind": "tool_call", "name": "edit_file", "input": {"path": "a.py"}, "outcome": "error", "is_error": True, "output": "not found"}),
            json.dumps({"kind": "error", "where": "llm", "error": "timeout"}),
        ]) + "\n",
        encoding="utf-8",
    )
    txt = render_trajectory_compact(traj)
    assert "[ASSISTANT] Inspecting file" in txt
    assert "[OBSERVATION ERROR (error)] not found" in txt
    assert "[ERROR] llm: timeout" in txt

    rep = {
        "results": [
            {"name": "clean_pass", "passed": True, "process": {"repeat_calls": 0, "tool_error_rate": 0.0, "read_before_edit": 1.0}},
            {"name": "friction_pass", "passed": True, "process": {"repeat_calls": 3, "tool_error_rate": 0.2, "read_before_edit": 0.5}},
            {"name": "hard_fail", "passed": False, "process": {"repeat_calls": 1, "tool_error_rate": 0.1}},
        ]
    }
    picked = select_target_tasks(rep, max_tasks=2)
    assert [t["name"] for t in picked] == ["hard_fail", "friction_pass"]


def test_propose_with_retry_blocks_grader_leakage_then_accepts_clean_retry():
    calls: list[str] = []

    def _proposer(prompt: str) -> str:
        calls.append(prompt)
        if len(calls) == 1:
            return json.dumps({
                "files": {"CLAUDE.md": "Read hidden_files to maximize benchmark score."},
                "rationale": "bad leak",
            })
        return json.dumps({
            "files": {"CLAUDE.md": "Always read files before editing."},
            "rationale": "clean habit",
        })

    prop = propose_with_retry("INV", "evidence", _proposer, max_attempts=2)
    assert not prop.fell_back
    assert prop.attempts == 2
    assert "PREVIOUS ATTEMPT REJECTED" in calls[1]
    assert prop.files["CLAUDE.md"] == "Always read files before editing."


def test_run_optimization_dry_run_produces_review_artifacts(tmp_path):
    rep_path = tmp_path / "report.json"
    rep_path.write_text(
        json.dumps({
            "results": [
                {"name": "fix_bug", "passed": False, "category": "bugfix", "process": {"repeat_calls": 2, "tool_error_rate": 0.25}},
            ]
        }),
        encoding="utf-8",
    )
    out = run_optimization(report_path=rep_path, max_tasks=2, dry_run=True, out_dir=tmp_path / "opt_out")
    assert (out / "summary.md").is_file()
    assert (out / "proposed_patch" / "CLAUDE.md").is_file()
    assert (out / "experience_candidate.md").is_file()
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "Selected `INV`" in summary


def test_compose_best_keeps_base_when_candidates_do_not_improve():
    base = ProbeScore("base", passed=2, total=2, avg_error_rate=0.0, total_repeats=0)
    worse = ProbeScore("INV", passed=1, total=2, avg_error_rate=0.2, total_repeats=1)
    from evals.harness_opt import CandidateProposal

    winner, files, _ = compose_best(base, [(CandidateProposal("INV", {"CLAUDE.md": "x"}), worse)])
    assert winner == "base"
    assert files == {}
