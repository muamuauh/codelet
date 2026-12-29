"""Structured, evidence-backed experience library (inspired by Harness² Experience Library).

Each experience card is a plain Markdown file with YAML frontmatter enforcing four
core fields:
  - cue:        When this lesson applies (symptoms, step, file/tool pattern)
  - lesson:     Actionable, transferable guidance for future turns/tasks
  - evidence:   Concrete proof (session/run id, tool error, observed contrast)
  - confidence: high | medium | low

Two scopes separate general engineering habits from project-specific knowledge:
  - inv (invariant): stored in user-level `~/.codelet/experience/`
  - dom (domain):    stored in project-level `.codelet/experience/`

`INDEX.md` is regenerated from disk on every mutation so it never drifts, and is
bounded by a character budget to protect system-prompt cache stability.
"""
from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from . import workspace as _ws
from .harness_surface import assert_no_grader_leakage, contains_secret

DEFAULT_PROJECT_DIR = ".codelet/experience"
DEFAULT_USER_DIR = "~/.codelet/experience"

SCOPES = ("inv", "dom")
CONFIDENCES = ("high", "medium", "low")
_CONF_RANK = {"high": 3, "medium": 2, "low": 1}
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

MAX_CUE_CHARS = 200
MAX_LESSON_CHARS = 600
MAX_EVIDENCE_CHARS = 800
MIN_EVIDENCE_CHARS = 6
DEFAULT_INDEX_MAX_CHARS = 12_000


@dataclass
class ExperienceEntry:
    key: str
    scope: str           # "inv" (general) | "dom" (project/domain)
    category: str        # e.g. "general", "coding", "triage", "proposal"
    cue: str
    lesson: str
    evidence: str
    confidence: str = "medium"
    updated: str = ""
    notes: str = ""
    path: Path | None = None
    hits: int = 0
    last_used: str = ""

    def index_line(self) -> str:
        cat = f"/{self.category}" if self.category and self.category != "general" else ""
        when = f" ({self.updated})" if self.updated else ""
        hit_s = f" · {self.hits}×" if self.hits > 0 else ""
        return f"- [{self.scope}{cat} · {self.confidence}{hit_s}] `{self.key}` — {self.cue}{when}"


def normalize_key(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(raw or "").strip().lower()).strip("-_")
    return slug[:64]


def validate_entry(
    entry: ExperienceEntry,
    *,
    allow_grader_terms: bool = False,
) -> list[str]:
    """Validate an experience card before writing it to disk."""
    errs: list[str] = []
    if not entry.key or not _KEY_RE.match(entry.key):
        errs.append("key must be lowercase letters/digits/'-'/'_' (1-64 chars)")
    if entry.scope not in SCOPES:
        errs.append(f"scope must be one of {SCOPES} (inv=general, dom=project/domain)")
    if entry.confidence not in CONFIDENCES:
        errs.append(f"confidence must be one of {CONFIDENCES}")
    cue = (entry.cue or "").strip()
    lesson = (entry.lesson or "").strip()
    evidence = (entry.evidence or "").strip()
    if len(cue) < 6:
        errs.append("cue must describe when this applies (>= 6 chars)")
    elif len(cue) > MAX_CUE_CHARS:
        errs.append(f"cue too long ({len(cue)} > {MAX_CUE_CHARS} chars)")
    if len(lesson) < 8:
        errs.append("lesson must state the actionable guidance (>= 8 chars)")
    elif len(lesson) > MAX_LESSON_CHARS:
        errs.append(f"lesson too long ({len(lesson)} > {MAX_LESSON_CHARS} chars)")
    if len(evidence) < MIN_EVIDENCE_CHARS:
        errs.append(
            "evidence is required (>= 6 chars): cite the concrete session/run/error/contrast "
            "that proves this lesson"
        )
    elif len(evidence) > MAX_EVIDENCE_CHARS:
        errs.append(f"evidence too long ({len(evidence)} > {MAX_EVIDENCE_CHARS} chars)")

    combined = "\n".join([cue, lesson, evidence, entry.notes or ""])
    if contains_secret(combined):
        errs.append("refused: content appears to contain a secret or credential")
    if not allow_grader_terms:
        try:
            assert_no_grader_leakage(combined, where=f"experience '{entry.key}'")
        except ValueError as exc:
            errs.append(str(exc))
    return errs


def _clean_meta_line(val: str) -> str:
    return " ".join(str(val or "").replace("\r", " ").replace("\n", " ").split())


def render_card(entry: ExperienceEntry) -> str:
    updated = entry.updated or date.today().isoformat()
    category = _clean_meta_line(entry.category or "general") or "general"
    lines = [
        "---",
        f"key: {entry.key}",
        f"scope: {entry.scope}",
        f"category: {category}",
        f"confidence: {entry.confidence}",
        f"cue: {_clean_meta_line(entry.cue)}",
        f"updated: {updated}",
    ]
    if entry.hits > 0:
        lines.append(f"hits: {entry.hits}")
    if entry.last_used:
        lines.append(f"last_used: {entry.last_used}")
    lines += [
        "---",
        "",
        "## Lesson",
        entry.lesson.strip(),
        "",
        "## Evidence",
        entry.evidence.strip(),
    ]
    if (entry.notes or "").strip():
        lines += ["", "## Notes", entry.notes.strip()]
    return "\n".join(lines) + "\n"


def parse_card(path: Path, default_scope: str = "dom") -> ExperienceEntry | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        head, sep, rest = text[3:].partition("\n---")
        if sep:
            for line in head.splitlines():
                k, colon, v = line.partition(":")
                if colon:
                    meta[k.strip().lower()] = v.strip()
            body = rest.lstrip("\n")

    sections: dict[str, list[str]] = {"": []}
    cur = ""
    for line in body.splitlines():
        if line.startswith("## "):
            cur = line[3:].strip().lower()
            sections.setdefault(cur, [])
        else:
            sections.setdefault(cur, []).append(line)

    lesson = "\n".join(sections.get("lesson", [])).strip()
    evidence = "\n".join(sections.get("evidence", [])).strip()
    notes = "\n".join(sections.get("notes", [])).strip()
    if not lesson:
        lesson = "\n".join(sections.get("", [])).strip()

    scope = meta.get("scope", default_scope)
    if scope not in SCOPES:
        scope = default_scope
    conf = meta.get("confidence", "medium")
    if conf not in CONFIDENCES:
        conf = "medium"
    try:
        hits = max(0, int(meta.get("hits") or 0))
    except ValueError:
        hits = 0
    return ExperienceEntry(
        key=meta.get("key") or path.stem,
        scope=scope,
        category=meta.get("category") or "general",
        cue=meta.get("cue") or (lesson.splitlines()[0][:MAX_CUE_CHARS] if lesson else path.stem),
        lesson=lesson,
        evidence=evidence,
        confidence=conf,
        updated=meta.get("updated", ""),
        notes=notes,
        path=path,
        hits=hits,
        last_used=meta.get("last_used", ""),
    )


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ExperienceLibrary:
    """Two-scope experience store (`inv` user-level, `dom` project-level) with auto INDEX.md."""

    def __init__(
        self,
        *,
        project_dir: Path | None = None,
        user_dir: Path | None = None,
        index_max_chars: int = DEFAULT_INDEX_MAX_CHARS,
    ) -> None:
        self.dirs: dict[str, Path] = {}
        if project_dir is not None:
            self.dirs["dom"] = Path(project_dir)
        if user_dir is not None:
            self.dirs["inv"] = Path(user_dir)
        self.index_max_chars = max(1000, int(index_max_chars))

    def dir_for(self, scope: str) -> Path:
        if scope in self.dirs:
            return self.dirs[scope]
        # Fallback if library was configured with a single directory
        if self.dirs:
            return next(iter(self.dirs.values()))
        raise ValueError("ExperienceLibrary has no configured directories")

    def list_entries(
        self,
        *,
        scope: str | None = None,
        category: str | None = None,
        query: str = "",
    ) -> list[ExperienceEntry]:
        found: list[ExperienceEntry] = []
        seen_paths: set[Path] = set()
        for sc, base in self.dirs.items():
            if scope and sc != scope:
                continue
            if not base.is_dir():
                continue
            for p in sorted(base.glob("*.md")):
                if p.name.upper() == "INDEX.MD" or p in seen_paths:
                    continue
                seen_paths.add(p)
                entry = parse_card(p, default_scope=sc)
                if entry is None:
                    continue
                if category and entry.category != category:
                    continue
                if query:
                    q = query.lower()
                    hay = f"{entry.key} {entry.category} {entry.cue} {entry.lesson}".lower()
                    if q not in hay:
                        continue
                found.append(entry)
        found.sort(
            key=lambda e: (_CONF_RANK.get(e.confidence, 0), e.hits > 0, e.updated, e.hits, e.key),
            reverse=True,
        )
        return found

    def view(self, key: str, scope: str | None = None, *, record_hit: bool = False) -> ExperienceEntry | None:
        norm = normalize_key(key)
        for entry in self.list_entries(scope=scope):
            if entry.key == norm or entry.key == key:
                if record_hit and entry.path is not None and entry.path.is_file():
                    entry.hits = int(entry.hits or 0) + 1
                    entry.last_used = date.today().isoformat()
                    try:
                        _write_atomic(entry.path, render_card(entry))
                    except OSError:
                        pass
                return entry
        return None

    def record(
        self,
        *,
        key: str,
        cue: str,
        lesson: str,
        evidence: str,
        scope: str = "dom",
        category: str = "general",
        confidence: str = "medium",
        notes: str = "",
        allow_grader_terms: bool = False,
    ) -> ExperienceEntry:
        norm_key = normalize_key(key)
        prev = self.view(norm_key, scope=scope)
        entry = ExperienceEntry(
            key=norm_key,
            scope=scope,
            category=_clean_meta_line(category or "general") or "general",
            cue=cue.strip(),
            lesson=lesson.strip(),
            evidence=evidence.strip(),
            confidence=confidence,
            updated=date.today().isoformat(),
            notes=notes.strip(),
            hits=prev.hits if prev else 0,
            last_used=prev.last_used if prev else "",
        )
        errs = validate_entry(entry, allow_grader_terms=allow_grader_terms)
        if errs:
            raise ValueError("; ".join(errs))

        base = self.dir_for(entry.scope)
        dest = base / f"{entry.key}.md"
        _write_atomic(dest, render_card(entry))
        entry.path = dest
        self.rebuild_index(entry.scope)
        return entry

    def delete(self, key: str, scope: str | None = None) -> bool:
        entry = self.view(key, scope=scope)
        if entry is None or entry.path is None or not entry.path.is_file():
            return False
        entry.path.unlink()
        self.rebuild_index(entry.scope)
        return True

    def archive(self, key: str, scope: str | None = None) -> Path | None:
        """Move an experience card into `<scope_dir>/_archive/` and rebuild INDEX.md."""
        entry = self.view(key, scope=scope)
        if entry is None or entry.path is None or not entry.path.is_file():
            return None
        arch_dir = entry.path.parent / "_archive"
        arch_dir.mkdir(parents=True, exist_ok=True)
        dest = arch_dir / entry.path.name
        if dest.exists():
            stamp = date.today().isoformat()
            dest = arch_dir / f"{entry.path.stem}-{stamp}{entry.path.suffix}"
        entry.path.replace(dest)
        self.rebuild_index(entry.scope)
        return dest

    def audit_hygiene(
        self,
        *,
        memory_dirs: Iterable[Path | str] | None = None,
        stale_days: int = 60,
    ) -> dict[str, Any]:
        """Inspect experience & memory stores for bloat, near-duplicates, and stale items."""
        entries = self.list_entries()
        by_scope = {
            "inv": [e for e in entries if e.scope == "inv"],
            "dom": [e for e in entries if e.scope == "dom"],
        }

        index_chars = sum(len(e.index_line()) + 1 for e in entries)
        prompt_budget = min(3200, max(400, self.index_max_chars // 3))
        budget_pct = round(index_chars / max(1, prompt_budget) * 100, 1)

        # Pairwise near-duplicate detection across experience cards (including cross-scope).
        tokens = [_hygiene_tokens(f"{e.key} {e.cue} {e.lesson}") for e in entries]
        duplicates: list[dict[str, Any]] = []
        for i in range(len(entries)):
            if not tokens[i]:
                continue
            for j in range(i + 1, len(entries)):
                if not tokens[j]:
                    continue
                same_key = entries[i].key == entries[j].key
                overlap = len(tokens[i] & tokens[j]) / max(1, min(len(tokens[i]), len(tokens[j])))
                if same_key or overlap >= 0.65:
                    duplicates.append({
                        "a": f"{entries[i].scope}/{entries[i].key}",
                        "b": f"{entries[j].scope}/{entries[j].key}",
                        "similarity": 1.0 if same_key else round(overlap, 2),
                        "reason": "duplicate_key_across_scopes" if same_key else "high_overlap",
                    })
                    if len(duplicates) >= 12:
                        break
            if len(duplicates) >= 12:
                break

        # Stale / low-confidence cards.
        today = date.today()
        stale: list[dict[str, Any]] = []
        for e in entries:
            age_days: int | None = None
            if e.updated:
                try:
                    age_days = (today - date.fromisoformat(e.updated[:10])).days
                except ValueError:
                    age_days = None
            if e.confidence == "low" or (age_days is not None and age_days >= stale_days and e.confidence != "high"):
                stale.append({
                    "key": e.key,
                    "scope": e.scope,
                    "confidence": e.confidence,
                    "updated": e.updated,
                    "age_days": age_days,
                })

        # Optional memory markdown hygiene scan.
        mem_total = 0
        mem_oversized: list[dict[str, Any]] = []
        mem_duplicates: list[dict[str, Any]] = []
        mem_records: list[tuple[str, set[str]]] = []
        scan_dirs: list[Path] = []
        if memory_dirs is not None:
            scan_dirs = [Path(p).expanduser() for p in memory_dirs]
        else:
            scan_dirs = [
                _ws.resolve(".codelet/memory"),
                Path.home() / ".codelet" / "memory",
            ]
        seen_mem_dirs: set[Path] = set()
        for mdir in scan_dirs:
            try:
                resolved = mdir.resolve()
            except OSError:
                continue
            if resolved in seen_mem_dirs or not resolved.is_dir():
                continue
            seen_mem_dirs.add(resolved)
            for mf in sorted(resolved.glob("*.md")):
                if mf.name.startswith(".") or mf.name.startswith("_"):
                    continue
                try:
                    raw = mf.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                mem_total += 1
                label = f"{resolved.parent.name}/{mf.stem}"
                if len(raw) > 2500:
                    mem_oversized.append({"name": label, "chars": len(raw), "path": str(mf)})
                mem_records.append((label, _hygiene_tokens(raw[:1200])))

        for i in range(len(mem_records)):
            if not mem_records[i][1]:
                continue
            for j in range(i + 1, len(mem_records)):
                if not mem_records[j][1]:
                    continue
                ov = len(mem_records[i][1] & mem_records[j][1]) / max(1, min(len(mem_records[i][1]), len(mem_records[j][1])))
                if ov >= 0.72:
                    mem_duplicates.append({
                        "a": mem_records[i][0],
                        "b": mem_records[j][0],
                        "similarity": round(ov, 2),
                    })
                    if len(mem_duplicates) >= 8:
                        break
            if len(mem_duplicates) >= 8:
                break

        return {
            "experience_total": len(entries),
            "inv_count": len(by_scope["inv"]),
            "dom_count": len(by_scope["dom"]),
            "index_chars": index_chars,
            "prompt_budget_chars": prompt_budget,
            "budget_pct": budget_pct,
            "budget_warning": budget_pct >= 75.0,
            "duplicate_cards": duplicates,
            "stale_cards": stale[:15],
            "memory_total": mem_total,
            "memory_oversized": mem_oversized[:8],
            "memory_duplicates": mem_duplicates,
        }

    def rebuild_index(self, scope: str | None = None) -> list[Path]:
        targets = [scope] if scope else list(self.dirs.keys())
        written: list[Path] = []
        seen_dirs: set[Path] = set()
        for sc in targets:
            if sc not in self.dirs:
                continue
            base = self.dirs[sc]
            if base in seen_dirs:
                continue
            seen_dirs.add(base)
            entries = self.list_entries(scope=sc)
            header = [
                f"# Experience Library ({'Invariant / General' if sc == 'inv' else 'Domain / Project'})",
                "",
                "Evidence-backed lessons from past sessions. Scan cues below and call `view` "
                "on relevant keys before repeating work or making changes.",
                "",
            ]
            body = _format_bounded_index(entries, self.index_max_chars - len("\n".join(header)) - 80)
            index_path = base / "INDEX.md"
            _write_atomic(index_path, "\n".join(header + body) + "\n")
            written.append(index_path)
        return written

    def render_prompt_section(self, *, max_chars: int = 3200) -> str:
        entries = self.list_entries()
        if not entries:
            return ""
        head = (
            "## Experience Library (evidence-backed)\n\n"
            "Proven lessons from earlier sessions (`inv`=general, `dom`=project). "
            "Only cues are listed; call `experience(action='view', key=...)` for full details "
            "and `experience(action='record', ...)` only when backed by concrete evidence.\n"
        )
        budget = max(400, max_chars - len(head) - 64)
        lines = _format_bounded_index(entries, budget)
        return head + "\n".join(lines)


def _format_bounded_index(entries: Iterable[ExperienceEntry], budget: int) -> list[str]:
    entries_list = list(entries)
    if not entries_list:
        return ["_(empty — no experience cards recorded yet)_"]
    lines: list[str] = []
    used = 0
    omitted = 0
    for idx, entry in enumerate(entries_list):
        line = entry.index_line()
        if used + len(line) + 1 > budget and lines:
            omitted = len(entries_list) - idx
            break
        lines.append(line)
        used += len(line) + 1
    if omitted:
        lines.append(f"- _(+{omitted} older/lower-confidence entries omitted to respect always-on budget)_")
    return lines


def _hygiene_tokens(text: str) -> set[str]:
    """Tokenize mixed English + Chinese text into normalized terms/bigrams for similarity."""
    lower = (text or "").lower()
    words = set(re.findall(r"[a-z0-9_]{2,}", lower))
    for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", lower):
        if len(run) == 1:
            words.add(run)
        else:
            for k in range(len(run) - 1):
                words.add(run[k : k + 2])
    return words


def format_hygiene_markdown(report: dict[str, Any]) -> str:
    """Render an experience & memory hygiene (GC) audit report as concise Markdown."""
    lines = [
        "### Memory & Experience Hygiene (GC)",
        (
            f"- **Experience cards**: {report['experience_total']} "
            f"(inv={report['inv_count']}, dom={report['dom_count']}) · "
            f"Prompt index: {report['index_chars']}/{report['prompt_budget_chars']} chars "
            f"({report['budget_pct']}%)"
            + (" **[budget warning]**" if report.get("budget_warning") else "")
        ),
        f"- **Memory files**: {report['memory_total']}",
    ]
    dups = report.get("duplicate_cards") or []
    stale = report.get("stale_cards") or []
    mem_big = report.get("memory_oversized") or []
    mem_dups = report.get("memory_duplicates") or []

    if dups:
        lines.append("\n**Potential duplicate experience cards (consider merging / archiving):**")
        for d in dups:
            lines.append(f"- `{d['a']}` <-> `{d['b']}` (similarity={d['similarity']}, {d['reason']})")
    if stale:
        lines.append("\n**Low-confidence or stale experience cards (consider `experience(action='archive', ...)`):**")
        for s in stale:
            age = f", {s['age_days']}d old" if s.get("age_days") is not None else ""
            lines.append(f"- `{s['scope']}/{s['key']}` (confidence={s['confidence']}{age})")
    if mem_big:
        lines.append("\n**Oversized memory files (>2,500 chars — keep concise):**")
        for m in mem_big:
            lines.append(f"- `{m['name']}` ({m['chars']} chars)")
    if mem_dups:
        lines.append("\n**Potential duplicate memory files:**")
        for d in mem_dups:
            lines.append(f"- `{d['a']}` <-> `{d['b']}` (similarity={d['similarity']})")
    if not (dups or stale or mem_big or mem_dups or report.get("budget_warning")):
        lines.append("- Status: **Clean** — no duplicates, bloat, or stale entries detected.")
    return "\n".join(lines)
