"""Interactive clarifying questions tool (`ask_user_question`).

Inspired by Claude Code's Plan-mode `AskUserQuestion`: lets the model pause
before writing a final plan (or making an ambiguous architectural choice) to
present 1-4 concise multiple-choice questions with trade-off descriptions,
wait for the user's selections, and continue in the same turn with concrete
requirements.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import Tool, ToolResult

if TYPE_CHECKING:
    from ..agent_loop import AgentLoop


def normalize_questions(raw: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Validate and normalize raw `questions` input into a clean list of dicts."""
    if not isinstance(raw, list) or not raw:
        return [], "Error: 'questions' must be a non-empty list of 1 to 4 questions."
    if len(raw) > 4:
        raw = raw[:4]

    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return [], f"Error: question #{idx + 1} must be an object."
        q_text = str(entry.get("question") or "").strip()
        if not q_text:
            return [], f"Error: question #{idx + 1} needs a non-empty 'question'."
        header = str(entry.get("header") or "").strip() or f"Q{idx + 1}"
        if len(header) > 28:
            header = header[:27] + "…"
        multi = bool(entry.get("multiSelect") or entry.get("multi_select") or False)
        raw_opts = entry.get("options")
        if not isinstance(raw_opts, list) or len(raw_opts) < 2:
            return [], f"Error: question #{idx + 1} must provide at least 2 options."

        opts: list[dict[str, Any]] = []
        for o in raw_opts[:5]:
            if isinstance(o, str):
                lbl = o.strip()
                desc = ""
                rec = False
            elif isinstance(o, dict):
                lbl = str(o.get("label") or o.get("title") or "").strip()
                desc = str(o.get("description") or "").strip()
                rec = bool(o.get("recommended", False))
            else:
                continue
            if not lbl:
                continue
            if not rec and ("(recommended)" in lbl.lower() or "（推荐）" in lbl or "(推荐)" in lbl):
                rec = True
            opts.append({"label": lbl, "description": desc, "recommended": rec})

        if len(opts) < 2:
            return [], f"Error: question #{idx + 1} must have at least 2 valid options."
        out.append({
            "id": f"q{idx}",
            "header": header,
            "question": q_text,
            "multiSelect": multi,
            "options": opts,
        })
    return out, None


def format_question_answers(questions: list[dict[str, Any]], response: dict[str, Any] | None) -> str:
    """Format user selections into a crisp tool_result string for the LLM."""
    if not isinstance(response, dict) or response.get("skipped"):
        return (
            "User skipped the clarifying questions and asked you to proceed using "
            "your recommended defaults. Produce the final concrete plan now."
        )
    answers = response.get("answers")
    if not isinstance(answers, dict) or not answers:
        return (
            "No explicit selections were returned. Proceed with your recommended "
            "defaults and produce the final concrete plan."
        )

    lines = ["User answered your clarifying questions:"]
    for idx, q in enumerate(questions, 1):
        qid = q["id"]
        ans = answers.get(qid)
        selected: list[str] = []
        custom = ""
        if isinstance(ans, dict):
            raw_sel = ans.get("selected")
            if isinstance(raw_sel, list):
                selected = [str(s).strip() for s in raw_sel if str(s).strip()]
            elif isinstance(raw_sel, str) and raw_sel.strip():
                selected = [raw_sel.strip()]
            custom = str(ans.get("custom") or "").strip()
        elif isinstance(ans, list):
            selected = [str(s).strip() for s in ans if str(s).strip()]
        elif isinstance(ans, str) and ans.strip():
            selected = [ans.strip()]

        parts = list(selected)
        if custom:
            parts.append(f"Other/Note: {custom}")
        choice_str = "; ".join(parts) if parts else "(no selection — use recommended default)"
        lines.append(f"{idx}. [{q['header']}] {q['question']}\n   -> {choice_str}")

    lines.append("")
    lines.append("Use these confirmed decisions to produce the final concrete plan.")
    return "\n".join(lines)


class AskUserQuestionTool(Tool):
    read_only = True  # Pure user clarification; always allowed in PLAN mode and read-only turns.

    def __init__(self, parent: "AgentLoop") -> None:
        self._parent = parent

    @property
    def name(self) -> str:
        return "ask_user_question"

    @property
    def description(self) -> str:
        return (
            "Ask the user 1 to 4 concise multiple-choice clarifying questions with "
            "interactive option cards before finalizing a plan or making ambiguous "
            "design decisions. Put the recommended option first (`recommended: true`) "
            "and explain trade-offs briefly in each option's `description`. "
            "Wait for the user's selections in the tool result, then generate the "
            "final plan incorporating their choices."
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "1 to 4 concise clarifying questions for the user.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "header": {
                                "type": "string",
                                "description": "Short 1-3 word topic tag (e.g. 'Storage', 'Scope', 'UI').",
                            },
                            "question": {
                                "type": "string",
                                "description": "Clear, specific decision question.",
                            },
                            "multiSelect": {
                                "type": "boolean",
                                "description": "Allow selecting multiple options (default false).",
                            },
                            "options": {
                                "type": "array",
                                "minItems": 2,
                                "maxItems": 5,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "label": {
                                            "type": "string",
                                            "description": "Short option label.",
                                        },
                                        "description": {
                                            "type": "string",
                                            "description": "Brief trade-off or implication of this choice.",
                                        },
                                        "recommended": {
                                            "type": "boolean",
                                            "description": "Set true on the recommended default option.",
                                        },
                                    },
                                    "required": ["label"],
                                },
                            },
                        },
                        "required": ["question", "options"],
                    },
                },
            },
            "required": ["questions"],
        }

    def execute(self, params: dict[str, Any]) -> ToolResult:
        questions, err = normalize_questions(params.get("questions"))
        if err:
            return ToolResult(output=err, is_error=True)
        return ToolResult(output=format_question_answers(questions, {"skipped": True, "answers": {}}))

    async def aexecute(self, params: dict[str, Any]) -> ToolResult:
        questions, err = normalize_questions(params.get("questions"))
        if err:
            return ToolResult(output=err, is_error=True)
        response = await self._parent.ask_user_questions(questions)
        return ToolResult(output=format_question_answers(questions, response))
