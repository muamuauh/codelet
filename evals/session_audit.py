"""CLI wrapper for real-session process auditing and reflection briefs.

Usage:
    python -m evals.session_audit --recent 10
    python -m evals.session_audit --session 20261201-135945-7b54 --reflect-brief
    python -m evals.session_audit --recent 20 --save
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from codelet.session_audit import (
    audit_recent_sessions,
    format_audit_markdown,
    format_reflect_prompt,
)

REPORTS_DIR = Path(__file__).parent / "reports"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Audit recent real codelet sessions (0 LLM cost).")
    ap.add_argument("--recent", type=int, default=10, help="Number of most recent sessions to audit.")
    ap.add_argument("--session", default=None, help="Audit a specific session ID (exact or substring).")
    ap.add_argument("--workspace", default=None, help="Filter sessions/errors by workspace substring.")
    ap.add_argument("--json", action="store_true", help="Print raw JSON report instead of Markdown.")
    ap.add_argument("--reflect-brief", action="store_true", help="Print INV/DOM reflection brief.")
    ap.add_argument("--save", action="store_true", help="Write JSON report to evals/reports/session-audit-*.json.")
    args = ap.parse_args(argv)

    report = audit_recent_sessions(
        recent=args.recent,
        session_id=args.session,
        workspace=args.workspace,
    )
    if args.save:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_path = REPORTS_DIR / f"session-audit-{stamp}.json"
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved report to {out_path}", file=sys.stderr)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.reflect_brief:
        print(format_reflect_prompt(report))
    else:
        print(format_audit_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
