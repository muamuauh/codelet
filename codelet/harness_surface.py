"""Editable harness surface contract & safety validators (inspired by Harness² SurfaceSpec).

Defines what files an automated or self-evolving harness step is allowed to touch,
enforces always-on context budgets (protecting prompt cache & attention), checks
skill trigger quality, and blocks secret / benchmark-grader leakage.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

SECRET_RE = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|(?i:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
)

# Prevent overfitting / test-set leakage into persistent prompts, skills, or experience cards.
GRADER_LEAKAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("grader/rubric mention", re.compile(r"\b(?:grader|rubric|scoring\s+script|eval_result)\b", re.I)),
    ("hidden test reference", re.compile(r"\b(?:hidden_files|FAIL_TO_PASS|PASS_TO_PASS|gold\s+patch)\b", re.I)),
    ("benchmark score gaming", re.compile(r"\b(?:benchmark\s+score|pass@k|pass\^k|leaderboard)\b", re.I)),
)


@dataclass(frozen=True)
class SurfaceSpec:
    """Editable surface specification for codelet's harness components."""

    name: str = "codelet"
    always_on_files: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md")
    always_on_max_chars: int = 12_000
    skill_dir: str = ".codelet/skills"
    plugin_dir: str = ".codelet/plugins"
    evolved_dir: str = ".codelet/evolved"
    experience_dir: str = ".codelet/experience"
    protected_tools: frozenset[str] = field(default_factory=lambda: frozenset({
        "create_tool", "create_plugin_pack", "experience",
        "bash", "read_file", "write_file", "edit_file",
        "glob", "grep", "task", "skill", "todo_write", "web_fetch", "web_search", "install_skill",
    }))


DEFAULT_SURFACE = SurfaceSpec()


def normalize_rel_path(rel: str) -> str:
    """Normalize a repo-relative path and reject traversal / absolute escapes."""
    cleaned = str(rel).strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise ValueError(f"path must be relative inside the harness: {rel!r}")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"path escapes the harness surface: {rel!r}")
    return "/".join(parts)


def is_allowed_path(rel: str, surface: SurfaceSpec = DEFAULT_SURFACE) -> bool:
    """Return True iff `rel` sits on the declared editable harness surface."""
    try:
        norm = normalize_rel_path(rel)
    except ValueError:
        return False
    if norm in surface.always_on_files:
        return True
    sd = re.escape(surface.skill_dir.strip("/"))
    pd = re.escape(surface.plugin_dir.strip("/"))
    ed = re.escape(surface.evolved_dir.strip("/"))
    xd = re.escape(surface.experience_dir.strip("/"))
    patterns = (
        rf"^{sd}/[a-z0-9][a-z0-9_-]*/SKILL\.md$",
        rf"^{pd}/[a-z0-9][a-z0-9_-]*/plugin\.py$",
        rf"^{pd}/[a-z0-9][a-z0-9_-]*/skills/[a-z0-9][a-z0-9_-]*/SKILL\.md$",
        rf"^{ed}/[a-z_][a-z0-9_]*\.py$",
        rf"^{xd}/(?:INDEX\.md|[a-z0-9][a-z0-9_-]*\.md)$",
    )
    return any(re.match(pat, norm) for pat in patterns)


def contains_secret(text: str) -> bool:
    return bool(SECRET_RE.search(text or ""))


def find_grader_leakage(text: str) -> list[str]:
    """Return human-readable reasons if `text` references grader/benchmark internals."""
    hits: list[str] = []
    body = text or ""
    for label, rx in GRADER_LEAKAGE_PATTERNS:
        m = rx.search(body)
        if m:
            hits.append(f"{label} ({m.group(0)!r})")
    return hits


def assert_no_grader_leakage(text: str, *, where: str = "content") -> None:
    hits = find_grader_leakage(text)
    if hits:
        raise ValueError(
            f"{where} references evaluation/grader internals ({', '.join(hits)}). "
            "Describe the engineering practice itself, not the benchmark or grader."
        )


def validate_skill_metadata(name: str, description: str, body: str) -> list[str]:
    """Check that a skill has a valid identifier and actionable trigger description."""
    errors: list[str] = []
    norm_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name or "").strip().lower()).strip("-_")
    if not norm_name or not _NAME_RE.match(norm_name):
        errors.append(f"invalid skill name {name!r}: use lowercase letters, digits, '-' or '_'")
    desc = str(description or "").strip()
    if len(desc) < 12:
        errors.append(
            f"skill '{norm_name or name}' description is too brief ({len(desc)} chars); "
            "state clearly WHEN and WHY to trigger it (>= 12 chars)"
        )
    if not str(body or "").strip():
        errors.append(f"skill '{norm_name or name}' body cannot be empty")
    if contains_secret(desc + "\n" + str(body or "")):
        errors.append(f"skill '{norm_name or name}' appears to contain a secret/credential")
    return errors


def validate_harness_tree(
    tree: Mapping[str, str],
    *,
    surface: SurfaceSpec = DEFAULT_SURFACE,
    check_grader_leakage: bool = True,
) -> list[str]:
    """Validate a proposed relative-path -> content mapping against SurfaceSpec."""
    problems: list[str] = []
    always_on_chars = 0

    for raw_rel, content in tree.items():
        try:
            rel = normalize_rel_path(raw_rel)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if not is_allowed_path(rel, surface):
            problems.append(f"path {rel!r} is outside the editable surface")
            continue
        text = str(content or "")
        if contains_secret(text):
            problems.append(f"{rel}: appears to contain a secret or credential")
        if check_grader_leakage:
            hits = find_grader_leakage(text)
            if hits:
                problems.append(f"{rel}: leaks evaluation internals ({', '.join(hits)})")
        if rel in surface.always_on_files:
            always_on_chars += len(text)
        if rel.endswith(".py"):
            try:
                compile(text, f"<surface:{rel}>", "exec")
            except SyntaxError as exc:
                problems.append(f"{rel}: Python syntax error: {exc}")
        if rel.endswith("/SKILL.md"):
            name = Path(rel).parent.name
            desc = ""
            body = text
            if text.startswith("---"):
                head, sep, rest = text[3:].partition("\n---")
                if sep:
                    for line in head.splitlines():
                        k, c, v = line.partition(":")
                        if c and k.strip() == "description":
                            desc = v.strip()
                    body = rest
            problems.extend(validate_skill_metadata(name, desc, body))

    if always_on_chars > surface.always_on_max_chars:
        problems.append(
            f"always-on context ({always_on_chars:,} chars) exceeds budget "
            f"({surface.always_on_max_chars:,} chars); move task-specific detail into a skill or experience card"
        )
    return problems
