"""SubAgent runner.

A subagent is a fresh AgentLoop with:
  - a separate ConversationContext (parent's history does NOT leak in)
  - a stripped system prompt (subagent guidance + skill index, no parent CLAUDE.md)
  - shared tools / LLM client / skill index from the parent
  - depth = parent.depth + 1, hard-capped at MAX_SUBAGENT_DEPTH

Result protocol:
  The final assistant text is returned as a single summary string, truncated
  to MAX_SUMMARY_CHARS. Per-subagent turn cap is half the parent's max_turns
  (or PER_SUBAGENT_TURN_CAP, whichever is smaller) -- the spawning side can
  override.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from rich.console import Console

from ..config import Config
from ..context import ConversationContext
from ..hooks.runner import HookRunner
from ..llm.base import LLMClient
from ..skills.loader import SkillIndex
from ..telemetry import Telemetry
from ..tools.base import ToolRegistry

if TYPE_CHECKING:  # avoid circular at runtime
    from ..agent_loop import AgentLoop


MAX_SUBAGENT_DEPTH = 2          # default cap: parent (0) -> subagent (1) -> sub-subagent (2).
PER_SUBAGENT_TURN_CAP = 20      # default max turns per subagent (configurable via Config.subagent_max_turns)
MAX_SUMMARY_CHARS = 8_000       # default summary char cap back to parent (configurable via Config.subagent_max_summary_chars)
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 180.0  # wall-clock soft cap per subagent (0 = unlimited)


@dataclass(frozen=True)
class SubAgentSpec:
    """Inputs the parent gives the runner to spawn a child."""

    description: str
    prompt: str
    agent_type: str = "general"
    allowed_tools: tuple[str, ...] | None = None  # None = inherit parent registry
    max_turns: int | None = None
    timeout_seconds: float | None = None


@dataclass
class SubAgentResult:
    summary: str
    turns: int
    tools_used: list[str] = field(default_factory=list)
    truncated: bool = False
    depth_capped: bool = False
    timed_out: bool = False
    error: str | None = None


SUBAGENT_PROMPT_TEMPLATE = """\
You are a SubAgent ({agent_type}) inside codelet.

You were spawned for a focused task and operate in an isolated context: you
cannot see the parent's conversation history or other subagents' work. Your
job is to complete the task and return a concise summary as your FINAL text
response (no tool_use). Be brief but complete.

You have access to the following tools:
{tool_list}

## Operating Rules

1. Stay focused on the task you were given; do not range beyond it.
2. Do not call the Task tool to spawn further subagents unless absolutely
   necessary -- the depth limit is {max_depth} and exceeding it is wasteful.
3. For web research, use `web_search` instead of scraping search engines with `web_fetch` or `bash`.
4. Batch independent tool calls in parallel and end with a plain text summary (no final tool_use).

{environment_section}
{skill_section}"""


def _shallow_copy_registry(src: ToolRegistry) -> ToolRegistry:
    """Copy parent's tool dict into a fresh registry.

    The child loop will overwrite Task/TodoWrite bindings to reference itself,
    and may unregister entries outside `allowed_tools`. We don't want those
    mutations to leak back into the parent's registry, so we hand the child a
    fresh container that points at the same Tool instances for everything else.
    """
    sub = ToolRegistry()
    for tool in src.all_tools():
        sub.register(tool)
    return sub


def _build_subagent_prompt(
    *,
    agent_type: str,
    registry: ToolRegistry,
    skill_index: SkillIndex | None,
    max_depth: int = MAX_SUBAGENT_DEPTH,
    disabled_skills: "set[str] | None" = None,
) -> str:
    from ..system_prompt import _compact_tool_summary, environment_section
    tool_list = "\n".join(
        f"- **{t.name}**: {_compact_tool_summary(t.description)}"
        for t in sorted(registry.all_tools(), key=lambda t: t.name)
    ) or "(no tools)"

    skill_section = ""
    if skill_index is not None:
        summary = skill_index.index_summary(exclude=disabled_skills)
        if summary:
            skill_section = (
                "## Skills available (fetch on demand via the `skill` tool)\n\n"
                f"{summary}"
            )

    return SUBAGENT_PROMPT_TEMPLATE.format(
        agent_type=agent_type,
        tool_list=tool_list,
        max_depth=max_depth,
        environment_section=environment_section().strip(),
        skill_section=skill_section,
    ).strip()


def _extract_partial_findings(messages: list[dict], *, max_chars: int = 4500) -> str:
    """Deterministically recover useful notes and successful tool snippets from
    an interrupted/timed-out subagent without requiring another LLM round-trip."""
    notes: list[str] = []
    tool_snippets: list[str] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            if isinstance(content, str) and content.strip():
                notes.append(content.strip())
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text":
                        txt = str(b.get("text") or "").strip()
                        if txt:
                            notes.append(txt)
        elif role == "user" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result" or b.get("is_error"):
                    continue
                txt = str(b.get("content") or "").strip()
                if txt and len(txt) > 20:
                    tool_snippets.append(txt[:600])

    parts: list[str] = []
    if notes:
        parts.append("### SubAgent Notes Before Interruption\n" + "\n\n".join(notes[-4:]))
    if tool_snippets:
        parts.append("### Recovered Tool Findings (latest)\n" + "\n---\n".join(tool_snippets[-6:]))
    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        combined = combined[:max_chars] + "\n... (partial findings truncated)"
    return combined


class SubAgentSession:
    """Runs one isolated AgentLoop for a Task call.

    Construction stays cheap: shared registry/client/skills are passed by
    reference; only the Context and system prompt are fresh.
    """

    def __init__(
        self,
        *,
        parent_config: Config,
        parent_registry: ToolRegistry,
        client: LLMClient,
        parent_depth: int,
        skill_index: SkillIndex | None = None,
        console: Console | None = None,
        hook_runner: HookRunner | None = None,
        telemetry: Telemetry | None = None,
        parent_loop: "AgentLoop | None" = None,
    ) -> None:
        self._parent_config = parent_config
        self._parent_registry = parent_registry
        self._client = client
        self._parent_depth = parent_depth
        self._skill_index = skill_index
        self._console = console or Console()
        # Hooks are session-global; subagents inherit. Telemetry is shared so
        # subagent token spend rolls into the parent's panel.
        self._hook_runner = hook_runner
        self._telemetry = telemetry
        # Parent loop (if any) -- used to inherit plugin middleware/commands.
        self._parent_loop = parent_loop

    @property
    def parent_depth(self) -> int:
        return self._parent_depth

    @property
    def max_depth(self) -> int:
        raw = getattr(self._parent_config, "subagent_max_depth", MAX_SUBAGENT_DEPTH)
        return max(0, int(raw if raw is not None else MAX_SUBAGENT_DEPTH))

    @property
    def at_depth_cap(self) -> bool:
        return self._parent_depth + 1 > self.max_depth

    async def run(self, spec: SubAgentSpec) -> SubAgentResult:
        if self.at_depth_cap:
            return SubAgentResult(
                summary=(
                    f"SubAgent rejected: depth cap reached "
                    f"(parent depth={self._parent_depth}, max={self.max_depth})."
                ),
                turns=0,
                depth_capped=True,
            )

        # Imported here to avoid the agent_loop -> subagent -> agent_loop cycle.
        import asyncio
        from ..agent_loop import AgentLoop
        from ..events import NullSink

        # Hand the child a copy so unregister/replace inside the child can't
        # mutate the parent's registry.
        registry = _shallow_copy_registry(self._parent_registry)

        cfg_turns = getattr(self._parent_config, "subagent_max_turns", PER_SUBAGENT_TURN_CAP)
        default_turns = max(1, int(cfg_turns if cfg_turns is not None else PER_SUBAGENT_TURN_CAP))
        max_turns = max(1, int(spec.max_turns)) if spec.max_turns else default_turns
        sub_model = str(getattr(self._parent_config, "subagent_model", "") or "").strip() or self._parent_config.model
        sub_effort_raw = str(getattr(self._parent_config, "subagent_reasoning_effort", "") or "").strip().lower()
        sub_effort = (
            sub_effort_raw
            if sub_effort_raw in ("auto", "off", "low", "medium", "high")
            else self._parent_config.reasoning_effort
        )
        child_config = replace(
            self._parent_config,
            max_turns=max_turns,
            model=sub_model,
            reasoning_effort=sub_effort,
        )

        # AgentLoop applies `allowed_tools` itself (strip + rebind). We pass it
        # through so dynamic tools (Task/TodoWrite/Skill) bind to the child and
        # honor the spawn-time whitelist.
        child = AgentLoop(
            config=child_config,
            registry=registry,
            client=self._client,
            console=self._console,
            sink=NullSink(),
            skill_index=self._skill_index,
            allowed_tools=spec.allowed_tools,
            hook_runner=self._hook_runner,
            telemetry=self._telemetry,
            _is_subagent=True,
            _depth=self._parent_depth + 1,
        )
        # Inherit the parent's plugin middleware/commands and disabled tools/skills.
        disabled_skills: set[str] | None = None
        if self._parent_loop is not None:
            child.inherit_plugins_from(self._parent_loop)
            child._disabled_tools = set(getattr(self._parent_loop, "_disabled_tools", set()))
            child._disabled_skills = set(getattr(self._parent_loop, "_disabled_skills", set()))
            disabled_skills = child._disabled_skills
            parent_key = getattr(self._parent_loop, "_cache_key", None)
            if parent_key:
                child.set_cache_key(f"{parent_key}:sub:{spec.agent_type}")
            parent_trace = getattr(self._parent_loop, "trajectory", None)
            if parent_trace is not None:
                child.trajectory = parent_trace.child(
                    f"sub{self._parent_depth + 1}:{spec.agent_type}")

        child.context.depth = self._parent_depth + 1
        child.context.set_system_prompt(_build_subagent_prompt(
            agent_type=spec.agent_type,
            registry=child.registry,
            skill_index=self._skill_index,
            max_depth=self.max_depth,
            disabled_skills=disabled_skills,
        ))

        cfg_timeout = getattr(self._parent_config, "subagent_timeout_seconds", DEFAULT_SUBAGENT_TIMEOUT_SECONDS)
        if spec.timeout_seconds is not None:
            timeout_s = max(0.0, float(spec.timeout_seconds))
        else:
            timeout_s = max(0.0, float(DEFAULT_SUBAGENT_TIMEOUT_SECONDS if cfg_timeout is None else cfg_timeout))

        summary_text = ""
        timed_out = False
        run_error: str | None = None
        try:
            if timeout_s > 0:
                summary_text = await asyncio.wait_for(child.run_async(spec.prompt), timeout=timeout_s)
            else:
                summary_text = await child.run_async(spec.prompt)
        except asyncio.TimeoutError:
            timed_out = True
            child.context.sanitize_tool_pairs()
        except asyncio.CancelledError:
            child.context.sanitize_tool_pairs()
            raise
        except Exception as exc:
            run_error = f"{type(exc).__name__}: {exc}"
            child.context.sanitize_tool_pairs()

        # If the subagent exhausted its turn cap or hit the soft wall-clock timeout
        # without emitting a final answer, run one tool-less synthesis pass (bounded
        # to 25s) so the parent still receives findings instead of losing all work.
        needs_synthesis = (
            (timed_out or getattr(child, "last_max_turns_hit", False))
            and not run_error
            and (not summary_text.strip() or summary_text.strip() == "(max turns reached without a final response)")
        )
        if needs_synthesis:
            try:
                import inspect

                reason_line = (
                    f"You reached the wall-clock time limit ({timeout_s:g}s)."
                    if timed_out
                    else "You reached the step limit."
                )
                synth_msgs = list(child.context.get_api_messages()) + [{
                    "role": "user",
                    "content": (
                        f"{reason_line} Do NOT call any tools. "
                        "Provide a concise final summary of everything you found so far "
                        "and note anything still incomplete."
                    ),
                }]
                synth_model = str(getattr(self._parent_config, "aux_model", "") or "").strip() or child_config.model
                same_model = synth_model == child_config.model
                synth_tools = (
                    sorted(child.registry.api_schemas(), key=lambda s: str(s.get("name") or ""))
                    if same_model
                    else []
                )
                synth_kwargs: dict[str, Any] = {
                    "messages": synth_msgs,
                    "system": child.context.system_prompt,
                    "tools": synth_tools,
                    "model": synth_model,
                    "max_tokens": min(child_config.max_tokens, 2048),
                }
                try:
                    sig = inspect.signature(self._client.chat)
                    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                    if "reasoning_effort" in sig.parameters or has_varkw:
                        synth_kwargs["reasoning_effort"] = "off"
                    if same_model and ("prompt_cache_key" in sig.parameters or has_varkw):
                        ck = getattr(child, "_prompt_cache_key", None)
                        if ck:
                            synth_kwargs["prompt_cache_key"] = ck
                except (TypeError, ValueError):
                    pass
                resp = await asyncio.wait_for(asyncio.to_thread(self._client.chat, **synth_kwargs), timeout=25.0)
                if self._telemetry is not None and getattr(resp, "usage", None):
                    self._telemetry.record_aux(synth_model, resp.usage, "subagent_synthesis")
                synth_text = "\n".join(resp.text_blocks).strip()
                if synth_text:
                    tag = f"timeout={timeout_s:g}s" if timed_out else f"max_turns={max_turns}"
                    summary_text = synth_text + f"\n\n[note: reached subagent {tag}; synthesized from partial progress]"
            except Exception:
                pass

        # Deterministic fallback recovery: never drop completed research when a
        # subagent times out or hits a transient API/network error mid-run.
        if (timed_out or run_error) and not summary_text.strip():
            recovered = _extract_partial_findings(child.context.messages)
            reason = f"timeout after {timeout_s:g}s" if timed_out else run_error
            if recovered:
                summary_text = (
                    f"[SubAgent stopped early ({reason}); partial progress recovered below]\n\n"
                    f"{recovered}"
                )
            else:
                summary_text = f"SubAgent failed before producing findings ({reason})."

        cfg_summary_cap = getattr(self._parent_config, "subagent_max_summary_chars", MAX_SUMMARY_CHARS)
        summary_cap = max(500, int(cfg_summary_cap if cfg_summary_cap is not None else MAX_SUMMARY_CHARS))
        truncated = False
        if len(summary_text) > summary_cap:
            summary_text = summary_text[:summary_cap] + "\n... (summary truncated)"
            truncated = True

        # Approximate turns as count of assistant messages in child context.
        turns = sum(1 for m in child.context.messages if m["role"] == "assistant")
        tools_used = sorted({
            block["name"]
            for m in child.context.messages
            if m["role"] == "assistant" and isinstance(m["content"], list)
            for block in m["content"]
            if isinstance(block, dict) and block.get("type") == "tool_use"
        })

        return SubAgentResult(
            summary=summary_text,
            turns=turns,
            tools_used=tools_used,
            truncated=truncated,
            timed_out=timed_out,
            error=run_error,
        )
