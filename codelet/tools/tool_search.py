"""On-demand discovery & activation tool for deferred tools (Claude Code style).

Low-frequency tools (meta-evolution, skill installation, scheduler, etc.) keep
their full JSON schemas out of the default API `tools` payload until needed,
saving ~3,000-4,500 tokens on every turn while preserving full capability.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .base import Tool, ToolResult


class ToolSearchTool(Tool):
    read_only = True
    deferred = False

    def __init__(self, loop: Any) -> None:
        self._loop = loop

    @property
    def name(self) -> str:
        return "tool_search"

    @property
    def description(self) -> str:
        return (
            "Search and load full parameter schemas for deferred tools listed in the system prompt. "
            "Pass exact `names` or a keyword `query`; matched tools become immediately callable on the next turn."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact deferred tool names to activate.",
                },
                "query": {
                    "type": "string",
                    "description": "Keyword query to search deferred tools by name or description.",
                },
            },
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        p = params or {}
        req_names = [str(n).strip() for n in (p.get("names") or []) if str(n).strip()]
        query = str(p.get("query") or "").strip().lower()
        disabled = getattr(self._loop, "_disabled_tools", set())

        deferred_tools = [
            t for t in sorted(self._loop.registry.all_tools(), key=lambda x: x.name)
            if getattr(t, "deferred", False) and t.name not in disabled
        ]
        if not deferred_tools:
            return ToolResult(output="No deferred tools are registered in this session.")

        matched: list[Tool] = []
        if req_names:
            want = {n.lower() for n in req_names}
            matched = [t for t in deferred_tools if t.name.lower() in want]
        elif query:
            tokens = [tok for tok in re.split(r"[\s,，/]+", query) if tok]
            scored: list[tuple[int, Tool]] = []
            for t in deferred_tools:
                hay = f"{t.name} {t.description}".lower()
                score = 0
                if query in t.name.lower():
                    score += 5
                if query in hay:
                    score += 3
                for tok in tokens:
                    if tok in t.name.lower():
                        score += 2
                    elif tok in hay:
                        score += 1
                if score > 0:
                    scored.append((score, t))
            scored.sort(key=lambda pair: (-pair[0], pair[1].name))
            matched = [t for _, t in scored[:8]]
        else:
            lines = [f"- {t.name}: {' '.join((t.description or '').split())[:100]}" for t in deferred_tools]
            return ToolResult(
                output=f"Available deferred tools ({len(deferred_tools)}):\n"
                + "\n".join(lines)
                + "\n\nCall tool_search(names=[...]) to load full schemas."
            )

        if not matched:
            avail = ", ".join(t.name for t in deferred_tools)
            return ToolResult(output=f"No deferred tools matched. Available deferred tools: {avail}")

        activated = self._loop.activate_deferred_tools([t.name for t in matched])
        blocks: list[str] = []
        for t in matched:
            schema_json = json.dumps(t.input_schema, ensure_ascii=False)
            blocks.append(f"### {t.name}\n{t.description}\ninput_schema: {schema_json}")
        header = f"Activated {len(activated)} deferred tool(s): {', '.join(activated)}"
        return ToolResult(output=header + "\n\n" + "\n\n".join(blocks))
