"""scripts/bump-version.py: rewrites every version site, preserves formatting,
and `check` catches drift and tag mismatches."""
from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump-version.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod  # dataclasses look their module up in sys.modules
    spec.loader.exec_module(mod)
    return mod


bv = _load()


@pytest.fixture()
def repo_copy(tmp_path: Path) -> Path:
    for rel in {s.path for s in bv.SITES}:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
    return tmp_path


def test_real_repo_is_consistent():
    assert bv.check(ROOT) == []


def test_bump_rewrites_only_version_strings(repo_copy: Path):
    old = bv.read_versions(repo_copy)[0][1]
    before = {rel: (repo_copy / rel).read_text(encoding="utf-8") for rel in {s.path for s in bv.SITES}}
    touched = bv.bump("v9.8.7-rc.1", root=repo_copy)
    assert set(touched) == set(before)
    assert {v for _, v in bv.read_versions(repo_copy)} == {"9.8.7-rc.1"}
    assert bv.check(repo_copy, tag="v9.8.7-rc.1") == []
    for rel, text in before.items():
        after = (repo_copy / rel).read_text(encoding="utf-8")
        # undoing the substitution must give back the original byte-for-byte
        assert after.replace("9.8.7-rc.1", old) == text, rel
    # only the root package-lock entries change, not dependency versions
    lock = (repo_copy / "desktop/package-lock.json").read_text(encoding="utf-8")
    assert lock.count("9.8.7-rc.1") == 2


def test_check_reports_drift_and_tag_mismatch(repo_copy: Path):
    init = repo_copy / "codelet/__init__.py"
    init.write_text(init.read_text(encoding="utf-8").replace(
        bv.read_versions(repo_copy)[0][1], "0.0.1"), encoding="utf-8")
    problems = bv.check(repo_copy, tag="v123.0.0")
    assert any("disagree" in p for p in problems)
    assert any("does not match" in p for p in problems)


def test_bump_rejects_non_semver(repo_copy: Path):
    with pytest.raises(ValueError):
        bv.bump("1.2", root=repo_copy)
