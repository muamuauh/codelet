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
import re
from typing import Any

from .plugins.builtin.memory import DEFAULT_DIR as DEFAULT_MEM_DIR
from .plugins.builtin.memory import DEFAULT_USER_DIR as DEFAULT_MEM_USER_DIR
from .plugins.builtin.memory import MemoryStore

DEFAULT_EXP_DIR = ".codelet/experience"
DEFAULT_EXP_USER_DIR = "~/.codelet/experience"
DEFAULT_COMBINED_BUDGET_CHARS = 2500

_ASCII_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+")


def tokenize_mixed(text: str) -> list[str]:
    """Mixed English/identifier + CJK bigram/unigram tokenizer (zero deps)."""
    raw = str(text or "")
    tokens = [t.lower() for t in _ASCII_WORD_RE.findall(raw)]
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens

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
    scope: str         # "project" | "user" | "inv" | "dom"
    key: str
    summary: str
    body: str
    updated: str
    path: Path
    hits: int = 0
    last_used: str = ""

    def index_line(self) -> str:
        tag = f"{self.source_store[:3]}/{self.kind}"
        hit_s = f" · {self.hits}×" if self.hits > 0 else ""
        return f"- [{tag}] {self.key}: {self.summary}{hit_s}"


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
                    hits=int(getattr(card, "hits", 0) or 0),
                    last_used=str(getattr(card, "last_used", "") or ""),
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
                    hits=int(getattr(mem, "hits", 0) or 0),
                    last_used=str(getattr(mem, "last_used", "") or ""),
                )
            )
        for exp in self._load_experience_entries():
            ident = ("experience", exp.key)
            if ident in seen_keys:
                continue
            seen_keys.add(ident)
            entries.append(exp)
        entries.sort(key=lambda e: (e.hits > 0, e.updated or "", e.hits, e.key), reverse=True)
        return entries

    def search(self, query: str, *, limit: int = 20) -> list[KnowledgeEntry]:
        q_raw = str(query or "").strip().lower()
        tokens = list(dict.fromkeys(tokenize_mixed(q_raw) + [t for t in q_raw.split() if t]))
        all_entries = self.list_all()
        if not tokens:
            return all_entries[: max(1, int(limit))]
        scored: list[tuple[int, KnowledgeEntry]] = []
        for entry in all_entries:
            hay = f"{entry.key} {entry.kind} {entry.summary} {entry.body}".lower()
            hay_tokens = set(tokenize_mixed(hay))
            hits = sum(1 for tok in tokens if (tok in hay_tokens or tok in hay))
            if hits > 0:
                key_bonus = 2 if any(tok in entry.key.lower() for tok in tokens) else 0
                util_bonus = 1 if entry.hits >= 2 else 0
                scored.append((hits + key_bonus + util_bonus, entry))
        scored.sort(key=lambda pair: (-pair[0], -(pair[1].hits), pair[1].updated or ""), reverse=False)
        return [e for _, e in scored[: max(1, int(limit))]]

    def budget_stats(self, *, max_chars: int = DEFAULT_COMBINED_BUDGET_CHARS) -> dict[str, Any]:
        all_entries = self.list_all()
        mem_entries = [e for e in all_entries if e.source_store == "memory"]
        exp_entries = [e for e in all_entries if e.source_store == "experience"]
        mem_chars = sum(len(e.index_line()) + 1 for e in mem_entries)
        exp_chars = sum(len(e.index_line()) + 1 for e in exp_entries)
        total_chars = mem_chars + exp_chars
        budget = max(200, int(max_chars))
        return {
            "total_entries": len(all_entries),
            "memory_entries": len(mem_entries),
            "experience_entries": len(exp_entries),
            "memory_index_chars": mem_chars,
            "experience_index_chars": exp_chars,
            "total_index_chars": total_chars,
            "budget_chars": budget,
            "budget_pct": round(total_chars / budget * 100.0, 1),
        }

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

    def render_frozen_snapshot(self, *, max_chars: int = DEFAULT_COMBINED_BUDGET_CHARS) -> str:
        """Render a single cache-stable system prompt snapshot across memory + experience."""
        body = self.render_index(max_chars=max_chars)
        if not body:
            return ""
        return (
            "## Long-Term Knowledge Snapshot (frozen for prompt cache)\n\n"
            "Unified curated index across `memory` and `experience` (edits persist to disk immediately "
            "and refresh on the next session to protect KV cache). Use `memory(action='search', query=...)` "
            "for cross-store search, `memory(action='view', key=...)` or `experience(action='view', key=...)` "
            "for full details, and `/dream` to consolidate stale/duplicate entries.\n\n"
            f"{body}"
        )
