#!/usr/bin/env python3
"""Bump or verify codelet's version in every file that embeds it.

    python scripts/bump-version.py 0.2.0           # rewrite the version everywhere
    python scripts/bump-version.py --check         # do all files agree?
    python scripts/bump-version.py --check v0.2.0  # ...and match this release tag?

Edits are targeted regex substitutions, so file formatting is preserved byte for
byte apart from the version string itself. CI runs `--check` on every push and the
release workflow runs `--check <tag>` before building, so a tag can never ship
binaries named after a different version.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class Site:
    path: str          # repo-relative
    pattern: str       # regex; group 1 = text before the version, group 2 = the version
    label: str


SITES: tuple[Site, ...] = (
    Site("pyproject.toml", r'(?m)^(version\s*=\s*")([^"]+)"', "pyproject [project].version"),
    Site("codelet/__init__.py", r'(?m)^(__version__\s*=\s*")([^"]+)"', "codelet.__version__"),
    # top-level keys are the only ones indented by exactly two spaces in npm-formatted JSON
    Site("desktop/package.json", r'(?m)^(  "version":\s*")([^"]+)"', "package.json version"),
    Site("desktop/package-lock.json", r'(?m)^(  "version":\s*")([^"]+)"', "package-lock root version"),
    Site("desktop/package-lock.json", r'("":\s*\{\s*"name":\s*"[^"]*",\s*"version":\s*")([^"]+)"', 'package-lock packages[""] version'),
    Site("README.md", r"(label=Version&message=v)([^&\"]+)", "README.md badge"),
    Site("README_EN.md", r"(label=Version&message=v)([^&\"]+)", "README_EN.md badge"),
)


def read_versions(root: Path = REPO_ROOT) -> list[tuple[Site, str | None]]:
    out: list[tuple[Site, str | None]] = []
    for site in SITES:
        p = root / site.path
        if not p.is_file():
            out.append((site, None))
            continue
        m = re.search(site.pattern, p.read_text(encoding="utf-8"))
        out.append((site, m.group(2) if m else None))
    return out


def check(root: Path = REPO_ROOT, tag: str | None = None) -> list[str]:
    """Return a list of problems (empty == consistent)."""
    problems: list[str] = []
    found = read_versions(root)
    for site, ver in found:
        if ver is None:
            problems.append(f"{site.path}: could not find {site.label}")
    versions = {ver for _, ver in found if ver is not None}
    if len(versions) > 1:
        detail = ", ".join(f"{s.label}={v}" for s, v in found if v is not None)
        problems.append(f"versions disagree: {detail}")
    if tag is not None:
        want = tag[1:] if tag.startswith("v") else tag
        if versions and versions != {want}:
            problems.append(f"tag {tag} does not match file version(s) {', '.join(sorted(versions))}")
    return problems


def bump(new_version: str, root: Path = REPO_ROOT) -> list[str]:
    """Rewrite every site to `new_version`; returns the touched paths."""
    new_version = new_version[1:] if new_version.startswith("v") else new_version
    if not SEMVER_RE.match(new_version):
        raise ValueError(f"not a semantic version: {new_version!r}")
    texts: dict[str, str] = {}
    for site in SITES:
        text = texts.get(site.path)
        if text is None:
            text = (root / site.path).read_text(encoding="utf-8")
        def _swap(m: re.Match[str]) -> str:
            # keep everything in the match except the version span (group 2)
            whole, start = m.group(0), m.start(0)
            return whole[: m.start(2) - start] + new_version + whole[m.end(2) - start:]

        text, n = re.subn(site.pattern, _swap, text, count=1)
        if n != 1:
            raise RuntimeError(f"{site.path}: could not find {site.label}")
        texts[site.path] = text
    for rel, text in texts.items():
        (root / rel).write_bytes(text.encode("utf-8"))
    return list(texts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", nargs="?", help="new version, e.g. 0.2.0 (a leading 'v' is accepted)")
    ap.add_argument("--check", nargs="?", const="", metavar="TAG",
                    help="verify all files agree (and match TAG if given) instead of bumping")
    args = ap.parse_args(argv)

    if args.check is not None:
        problems = check(tag=args.check or None)
        if problems:
            for p in problems:
                print(f"::error::{p}" if "GITHUB_ACTIONS" in os.environ else f"error: {p}",
                      file=sys.stderr)
            return 1
        ver = read_versions()[0][1]
        print(f"version {ver} is consistent across {len({s.path for s in SITES})} files"
              + (f" and matches tag {args.check}" if args.check else ""))
        return 0

    if not args.version:
        ap.error("give a new version, or use --check")
    current = read_versions()[0][1]
    try:
        touched = bump(args.version)
    except (ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    new = args.version.lstrip("v")
    print(f"bumped {current} -> {new} in: {', '.join(touched)}")
    print("next:")
    print(f'  git commit -am "chore(release): bump version to v{new}"')
    print(f"  git tag v{new} && git push origin main v{new}   # pushing the tag triggers the release build")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
