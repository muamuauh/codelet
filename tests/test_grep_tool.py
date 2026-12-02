"""Tests for enhanced GrepTool options (ignore_case, fixed_strings, context_lines,
files_only, leading-dash patterns, and skipping .git/node_modules)."""
from __future__ import annotations

import shutil
from pathlib import Path

from codelet.tools.grep_tool import GrepTool


def _seed_tree(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text(
        "line1 = 'hello'\n"
        "FLAG = '--dry-run'\n"
        "def RunCheck(x):\n"
        "    return x + 1\n"
        "tail = 'done'\n",
        encoding="utf-8",
    )
    (root / "src" / "notes.md").write_text("runcheck in markdown\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("RunCheck should be skipped\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "pkg.js").write_text("RunCheck should be skipped\n", encoding="utf-8")


def test_grep_python_fallback_options(tmp_path: Path, monkeypatch) -> None:
    _seed_tree(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    tool = GrepTool()

    # Case-insensitive + skips .git and node_modules
    r_ic = tool.execute({"pattern": "runcheck", "path": str(tmp_path), "ignore_case": True})
    assert not r_ic.is_error
    assert "app.py:3:" in r_ic.output
    assert "notes.md:1:" in r_ic.output
    assert ".git" not in r_ic.output
    assert "node_modules" not in r_ic.output

    # Fixed strings with leading dashes and regex metachars
    r_fix = tool.execute({"pattern": "--dry-run", "path": str(tmp_path), "fixed_strings": True})
    assert not r_fix.is_error
    assert "app.py:2:" in r_fix.output

    # Context lines
    r_ctx = tool.execute({"pattern": "RunCheck", "path": str(tmp_path / "src" / "app.py"), "context_lines": 1})
    assert not r_ctx.is_error
    assert "2-FLAG" in r_ctx.output
    assert "3:def RunCheck" in r_ctx.output
    assert "4-    return x + 1" in r_ctx.output

    # Files only + include glob
    r_files = tool.execute({"pattern": "runcheck", "path": str(tmp_path), "ignore_case": True, "include": "*.py", "files_only": True})
    assert not r_files.is_error
    lines = [ln.strip() for ln in r_files.output.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].endswith("app.py")


def test_grep_rg_if_available(tmp_path: Path) -> None:
    if not shutil.which("rg"):
        return
    _seed_tree(tmp_path)
    tool = GrepTool()
    r = tool.execute({"pattern": "--dry-run", "path": str(tmp_path), "fixed_strings": True, "files_only": True})
    assert not r.is_error
    assert r.output.strip().endswith("app.py")
