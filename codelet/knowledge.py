"""Unified long-term knowledge facade bridging `memory` and `experience` stores.

codelet persists cross-session knowledge in two file-backed Markdown stores:
  - `.codelet/memory/` + `~/.codelet/memory/` (facts, user preferences, references)
  - `.codelet/experience/` + `~/.codelet/experience/` (debugging lessons, invariants)

This module gives callers a single read/search/index view across both stores
with a strict prompt-character budget (default <= 2,500 chars) while preserving
100% backward compatibility with existing Markdown files on disk.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .plugins.builtin.memory import DEFAULT_DIR as DEFAULT_MEM_DIR
from .plugins.builtin.memory import DEFAULT_USER_DIR as DEFAULT_MEM_USER_DIR
from .plugins.builtin.memory import MemoryStore

DEFAULT_EXP_DIR = ".codelet/experience"
DEFAULT_EXP_USER_DIR = "~/.codelet/experience"
DEFAULT_COMBINED_BUDGET_CHARS = 2500

_MEMORY_KIND_MAP = {
    "user": "preference",
    "feedback": "lesson",
    "project": "fact",
    "reference": "reference",
}


@dataclass(frozen=True)
class KnowledgeEntry:
    """Normalized long-term knowledge record from either memory or experience."""

    source_store: str  # "memory" | "experience"
    kind: str          # "fact" | "lesson" | "preference" | "reference"
    scope: str         # "project" | "user" | "inv"
    key: str
    summary: str
    body: str
    updated: str
    path: Path

    def index_line(self) -> str:
        tag = f"{self.source_store[:3]}/{self.kind}"
        return f"- [{tag}] {self.key}: {self.summary}"


class UnifiedKnowledgeIndex:
    """Read-only unified index & keyword search across memory + experience."""

    def __init__(
        self,
        *,
        project_memory_dir: Path | None = None,
        user_memory_dir: Path | None = None,
        project_experience_dir: Path | None = None,
        user_experience_dir: Path | None = None,
    ) -> None:
        from . import workspace as _ws

        proj_mem = project_memory_dir or _ws.resolve(Path(DEFAULT_MEM_DIR))
        user_mem = user_memory_dir or Path(DEFAULT_MEM_USER_DIR).expanduser()
        self._mem_store = MemoryStore({"project": proj_mem, "user": user_mem})
        self._exp_proj = project_experience_dir or _ws.resolve(Path(DEFAULT_EXP_DIR))
        self._exp_user = user_experience_dir or Path(DEFAULT_EXP_USER_DIR).expanduser()

    def _load_experience_entries(self) -> list[KnowledgeEntry]:
        from .experience import ExperienceLibrary

        lib = ExperienceLibrary(
            project_dir=self._exp_proj,
            user_dir=self._exp_user,
        )
        out: list[KnowledgeEntry] = []
        for card in lib.list_entries():
            summary = " ".join(str(card.lesson or card.cue or "").split())
            if len(summary) > 150:
                summary = summary[:149].rstrip() + "…"
            body_parts = [p for p in (card.cue, card.lesson, card.evidence, card.notes) if p]
            out.append(
                KnowledgeEntry(
                    source_store="experience",
                    kind="lesson",
                    scope=str(card.scope or "dom"),
                    key=card.key,
                    summary=summary or card.key,
                    body="\n\n".join(body_parts),
                    updated=str(card.updated or ""),
                    path=card.path or (self._exp_proj / f"{card.key}.md"),
                )
            )
        return out

    def list_all(self) -> list[KnowledgeEntry]:
        entries: list[KnowledgeEntry] = []
        seen_keys: set[tuple[str, str]] = set()
        for mem in self._mem_store.all():
            ident = ("memory", mem.key)
            if ident in seen_keys:
                continue
            seen_keys.add(ident)
            entries.append(
                KnowledgeEntry(
                    source_store="memory",
                    kind=_MEMORY_KIND_MAP.get(mem.type, "fact"),
                    scope=mem.scope,
                    key=mem.key,
                    summary=mem.description,
                    body=mem.body,
                    updated=mem.updated,
                    path=mem.path,
                )
            )
        for exp in self._load_experience_entries():
            ident = ("experience", exp.key)
            if ident in seen_keys:
                continue
            seen_keys.add(ident)
            entries.append(exp)
        entries.sort(key=lambda e: (e.updated or "", e.key), reverse=True)
        return entries

    def search(self, query: str, *, limit: int = 20) -> list[KnowledgeEntry]:
        tokens = [t.lower() for t in str(query or "").split() if t.strip()]
        all_entries = self.list_all()
        if not tokens:
            return all_entries[: max(1, int(limit))]
        scored: list[tuple[int, KnowledgeEntry]] = []
        for entry in all_entries:
            hay = f"{entry.key} {entry.kind} {entry.summary} {entry.body}".lower()
            hits = sum(1 for tok in tokens if tok in hay)
            if hits > 0:
                key_bonus = 2 if any(tok in entry.key.lower() for tok in tokens) else 0
                scored.append((hits + key_bonus, entry))
        scored.sort(key=lambda pair: (-pair[0], pair[1].updated or ""), reverse=False)
        return [e for _, e in scored[: max(1, int(limit))]]

    def render_index(self, *, max_chars: int = DEFAULT_COMBINED_BUDGET_CHARS) -> str:
        budget = max(200, int(max_chars))
        lines: list[str] = []
        used = 0
        for entry in self.list_all():
            line = entry.index_line()
            add = len(line) + (1 if lines else 0)
            if used + add > budget:
                break
            lines.append(line)
            used += add
        return "\n".join(lines)
