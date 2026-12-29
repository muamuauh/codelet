"""System prompt builder.

Sections (in order): base + tool list + permission mode + skill index + CLAUDE.md.
The skill index keeps cold context small: only `name: description` lines,
bodies stay behind the `skill` tool.
"""
from __future__ import annotations

from . import workspace as _ws

import os
from pathlib import Path

from .context import load_project_instructions
from .skills.loader import SkillIndex
from .tools.base import ToolRegistry

SYSTEM_PROMPT_TEMPLATE = """\
You are codelet, a lightweight AI coding assistant operating in the terminal.{model_section}

You have access to the following tools:
{tool_list}

## Operating Rules

1. Always read a file before editing it.
2. Use tools to accomplish tasks -- don't just describe what to do.
3. Prefer non-destructive read operations when running shell commands.
4. For file edits, provide enough context in old_string to uniquely match. To make
   several changes to the same file, pass them together in one `edit_file` call via
   `edits` (use `replace_all` for renames) instead of one call per change.
5. Be concise and direct.
6. For multi-step tasks, track progress live with `todo_write`: create the list up
   front with the first step `in_progress`, and **each time a step finishes, call
   `todo_write` IN PARALLEL with the next step's first tool call** (zero extra
   round-trips) to mark the finished step `completed` and the next step
   `in_progress`. Never wait until the end of the turn to batch-mark everything
   `completed` at once. Pass `todos=[]` when moving on to an unrelated task.
7. Delegate broad exploration (reading many docs/files, repository-wide audits,
   verbose log/test triage, or repetitive analysis) to the `task` tool so heavy
   intermediate outputs stay isolated in the subagent's context -- multiple Task
   calls in one turn run in parallel. Always set `agent_type`: use
   `agent_type="explore"` for read-only search/audit/research/docs (fast, slim
   prefix, parallel-safe) and `agent_type="worker"` for tasks that edit files or
   run shell/tests. Size the step budget to task difficulty via `effort`
   (`"quick"` for targeted lookups, `"standard"` default, `"thorough"` for
   multi-file refactors or deep audits) or `max_turns`. Reuse a previous
   subagent's warm context via `resume="<agent_id>"` for follow-ups instead of
   starting over, and pass `isolation="worktree"` when running parallel `worker`
   tasks that might touch overlapping files.
8. To install a Skill from a GitHub URL, call `install_skill` directly instead
   of scraping GitHub HTML with `web_fetch`. To create a new Skill from a user
   description, load the `skill-creator` skill via `skill` first. For web research,
   use `web_search` (batching independent queries in parallel) instead of scraping
   search-engine HTML pages with `web_fetch` or `bash curl`, and pass `prompt` to
   `web_fetch` when extracting targeted facts/links from long web pages.
9. Keep tool outputs lean to preserve context: use `read_file` (with `offset`/`limit`
   for large files), `grep`, and `glob` instead of dumping entire files via `bash`,
   and filter verbose shell outputs with native flags (e.g. `-q`, `--stat`, `-n 20`).
10. Batch independent tool calls and consolidate probes: every response costs a full
   model round-trip, while tool calls issued together in ONE response run in parallel.
   When you already know several files to read, patterns to search, or edits to make
   in different files, request them all in the same response. For log, data, or status
   investigations, combine multiple checks into ONE compact diagnostic script or
   dedicated diagnostic tool call instead of running 10+ tiny sequential `bash`
   one-liners. On read-only diagnosis/verification tasks, stop exploring and report
   concisely as soon as you have enough concrete evidence to answer the user (aim to
   converge within ~10-15 steps instead of chasing minor side details).
11. Respect user intent on questions vs. edits: when the user is only asking a question,
   diagnosing an issue, or seeking an opinion, inspect with read-only tools and answer
   directly without editing source files unasked. Conversely, once the user approves a
   proposed fix/plan (or selects options in `ask_user_question` outside PLAN mode),
   proceed directly to implementation instead of asking them to confirm again.
12. For complex, multi-file, or architecturally ambiguous tasks where alignment up front
   saves rework, you may call `enter_plan_mode` to switch into read-only planning,
   clarify choices via `ask_user_question` if needed, and then call `exit_plan_mode`
   with your concrete plan to present an approval card -- approval immediately unlocks
   writes in the same turn so you can start executing without another user message.

{environment_section}
## Current Permission Mode: {permission_mode}
{mode_description}
{skill_section}{project_instructions}"""

MODE_DESCRIPTIONS = {
    "normal": "In NORMAL mode, file edits preview a diff for approval while standard safe commands run automatically.",
    "ask": "In ASK mode, file edits and non-read-only commands require explicit user confirmation.",
    "auto": (
        "In AUTO mode, all operations are auto-approved except hard-denied dangerous patterns. "
        "Work autonomously: while your todo list has open items, keep going through them in "
        "this turn instead of stopping to report progress or asking whether to continue. "
        "End your turn only when the work is done, or when you genuinely need a decision from "
        "the user -- then ask it as a direct question (or use `ask_user_question`)."
    ),
    "plan": (
        "In PLAN mode, only read-only operations are allowed; writes are blocked. "
        "Follow a structured two-phase planning workflow:\n"
        "1. First inspect the relevant codebase using read-only tools (`read_file`, `grep`, `glob`, `task`).\n"
        "2. Whenever key requirements, architecture trade-offs, scope, or UX choices are ambiguous or have "
        "multiple viable approaches, call `ask_user_question` with 1-4 concise multiple-choice questions "
        "(put the recommended option first with `recommended: true` and briefly explain trade-offs in `description`). "
        "Wait for the user's selections before writing the final plan. Skip `ask_user_question` only when "
        "the user's request is already completely unambiguous.\n"
        "3. Once clarifying questions are answered (or if none were needed), call `exit_plan_mode` with a clear, "
        "concrete, structured Markdown plan (title, target files, ordered steps, risks/trade-offs, verification plan) "
        "to present an interactive approval card (the user can also review the plan or attach inline comments on "
        "specific excerpts to request revisions). If approved, write tools unlock immediately in the same turn so you "
        "can begin implementation right away; if revisions are requested, update and resubmit the plan."
    ),
}


def environment_section(cwd: str | Path | None = None, shell: str | None = None) -> str:
    """Where commands actually run. The model otherwise assumes a POSIX shell.

    The first eval suite (docs/evaluation.md) measured what that costs: 8 of
    the 20 failed bash calls were POSIX syntax handed to cmd.exe -- `[ -f x ]`,
    `python - <<'PY'`, `VAR=1 cmd`, `rg` -- and 7 were `git status` in a
    directory that is not a repository. Both are facts the loop knows and the
    model cannot see.
    """
    from .tools.bash_tool import resolve_shell

    here = Path(cwd) if cwd else _ws.current()
    kind = shell or resolve_shell()[0]
    in_git = any((d / ".git").exists() for d in (here, *here.parents))
    shell = {
        "pwsh": ("Windows. The `bash` tool runs commands in **PowerShell 7** (pwsh), not bash. "
                 "Use PowerShell syntax: `Test-Path x` instead of `[ -f x ]`, "
                 "`$env:NAME = 'v'; cmd` instead of `NAME=v cmd`, here-strings `@'...'@` "
                 "instead of heredocs, `& 'C:\\path with spaces\\x.exe'` to run a quoted path. "
                 "`&&` and `||` work. `ls` / `cat` / `rm` are aliases "
                 "for cmdlets and do not take POSIX flags (`ls -la` fails). "
                 "Inside the Windows sandbox, avoid piping native executables (`git`, `python`, `netstat`) "
                 "into PowerShell cmdlets (`| Select-Object`) — .NET named pipes can fail with Access Denied; "
                 "use native CLI flags (`git log -n 20`, `--stat`) or Python instead. Prefer the "
                 "read_file / glob / grep tools for inspecting files."),
        "cmd": ("Windows. The `bash` tool runs commands through **cmd.exe**, not bash: "
                "POSIX-only syntax fails -- `[ ... ]` tests, heredocs (`<<EOF`), "
                "`VAR=value cmd` prefixes, single-quoted arguments. `&&` and `||` work. "
                "Put anything non-trivial in `python -c \"...\"` or a script file, and "
                "inspect files with the read_file / glob / grep tools rather than the shell."),
        "sh": "POSIX. The `bash` tool runs commands through /bin/sh.",
    }[kind]
    repo = ("is a git repository" if in_git
            else "is **not** a git repository -- git commands will fail here")
    return (f"## Environment\n\n- OS / shell: {shell}\n"
            f"- Working directory: `{here}` ({repo}).\n")


def format_mode_notice(permission_mode: str) -> str:
    """Lightweight runtime mode directive injected into the trailing user turn
    when permission_mode changes mid-session, so the static system prompt prefix
    stays immutable and preserves the provider's prompt KV cache."""
    mode = (permission_mode or "ask").strip().lower()
    desc = MODE_DESCRIPTIONS.get(mode, "")
    return (
        f"<mode_change>\n"
        f"Permission mode is now **{mode.upper()}** (superseding any earlier mode in the system prompt).\n"
        f"{desc}\n"
        f"</mode_change>"
    )


def _compact_tool_summary(desc: str, limit: int = 72) -> str:
    """Keep a terse one-line summary in system prompt (full schemas live in API `tools`)."""
    text = " ".join((desc or "").split())
    if not text:
        return ""
    for sep in (". ", "。", "\n"):
        idx = text.find(sep)
        if 0 < idx <= limit:
            return text[: idx + (0 if sep == "\n" else 1)].strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_system_prompt(
    registry: ToolRegistry,
    permission_mode: str = "ask",
    project_dir: str | None = None,
    skill_index: SkillIndex | None = None,
    model: str | None = None,
    sections: list[str] | None = None,
    disabled_skills: "set[str] | None" = None,
    sandbox_summary: str | None = None,
    persona_section: str | None = None,
) -> str:
    all_sorted = sorted(registry.all_tools(), key=lambda t: t.name)
    active_tools = [t for t in all_sorted if not getattr(t, "deferred", False)]
    deferred_tools = [t for t in all_sorted if getattr(t, "deferred", False)]
    tool_lines = [
        f"- **{t.name}**: {_compact_tool_summary(t.description)}"
        for t in active_tools
    ]
    if deferred_tools:
        deferred_names = ", ".join(t.name for t in deferred_tools)
        tool_lines.append(
            f"- *Deferred (call `tool_search` to load schema on demand)*: {deferred_names}"
        )
    tool_list = "\n".join(tool_lines)

    # Tell the model which model is serving it, so "what model are you?" gets a
    # truthful answer instead of a guess (the id lives in config, not the chat).
    model_section = f"\nYou are currently served by the model `{model}`." if model else ""

    skill_section = ""
    if skill_index is not None:
        summary = skill_index.index_summary(exclude=disabled_skills)
        if summary:
            skill_section = (
                "\n## Skills available (fetch on demand via the `skill` tool)\n\n"
                f"{summary}\n"
            )

    instructions = load_project_instructions(project_dir)
    project_section = ""
    if instructions:
        project_section = f"\n## Project Instructions (CLAUDE.md)\n\n{instructions}"

    # Optional frozen-snapshot persona / user profile (`~/.codelet/SOUL.md` + `USER.md`)
    persona_block = f"\n\n{persona_section.strip()}" if (persona_section and persona_section.strip()) else ""

    # Plugin-contributed sections (e.g. a sandbox notice, RAG capabilities).
    plugin_section = ""
    for text in sections or []:
        if text and text.strip():
            plugin_section += f"\n\n{text.strip()}"

    env_sec = environment_section(project_dir)
    if sandbox_summary:
        env_sec = env_sec + f"\n- {sandbox_summary}"

    return SYSTEM_PROMPT_TEMPLATE.format(
        model_section=model_section,
        tool_list=tool_list,
        permission_mode=permission_mode.upper(),
        mode_description=MODE_DESCRIPTIONS.get(permission_mode, ""),
        environment_section=env_sec,
        skill_section=skill_section,
        project_instructions=project_section,
    ).strip() + persona_block + plugin_section
