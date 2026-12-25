"""Intent router: lightweight guard for explicit read-only / planning turns.

Enable in settings.json:
    {"plugins": {"enabled": ["router"], "config": {"router": {"strict_question": false, "llm": false}}}}

Design philosophy (Model-First, aligned with Claude Code):
  - Never hard-lock turns as "unclear" based on short-text regex heuristics.
    The main model already has full conversation history and dedicated tools
    (`ask_user_question`, `enter_plan_mode`, `exit_plan_mode`) to handle
    ambiguity without trapping confirmations in read-only deadlocks.
  - Only *explicit* no-edit / planning requests ("先别改", "给个方案",
    "design an approach") hard-lock the turn read-only (`label="plan"`).
  - Pure questions default to a non-blocking *soft hint* (`read_only=False`)
    reminding the model not to edit source files unasked, without blocking
    diagnostic tools (e.g. read-only analysis scripts) or misclassifying
    multi-intent prompts. Users who want the legacy hard lock on questions
    can opt in via `config.router.strict_question = true`.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any

from ...plugins.base import PluginContext, TurnPolicy

LABELS = ("question", "plan", "edit", "command")
RESTRICTED = frozenset({"plan"})
STRICT_RESTRICTED = frozenset({"question", "plan"})

_I = re.IGNORECASE
# Order of the checks is the policy; see classify().
_AFFIRM = re.compile(
    r"^\s*(?:好|好的|可以|行|行吧|嗯|同意|批准|改吧|改吧改吧|就这么改|就这样(?:吧)?|按这个(?:改|做|来)|"
    r"就按(?:这个|你说的|上面|方案)(?:改|做|来|办|执行)?|按你说的(?:来|改|做|办|执行)?|照(?:这个|你说的|上面)(?:改|做|来|办)?|"
    r"确认(?:了|过|无误)?|是的|对|没问题|没意见|全做|都做|都改|直接(?:改|做|来|执行|开始)(?:吧)?|"
    r"继续(?:执行|做|吧)?|开始(?:执行|做|吧)?|动手(?:吧)?|执行(?:吧)?|做吧|开干|照做|按上面(?:做|来|改)|"
    r"(?:yes|yep|yeah|ok|okay|sure|confirm(?:ed)?|agreed?|go ahead|do it|please do|proceed|continue|resume|start|sounds good|lgtm)\b)"
    r"[\s。.!！,，:：;；]*",
    _I)
# Explicit short continuation/start commands in an ongoing conversation should
# never fall through to an LLM classifier and get misrouted as "unclear (read-only)".
_CONTINUE_ONLY = re.compile(
    r"^\s*(?:请)?(?:继续(?:执行|做|处理|推进|吧)?|开始(?:执行|做|干|吧)?|动手(?:吧)?|执行(?:吧)?|开干(?:吧)?|"
    r"照做(?:吧)?|按(?:上面|刚才|这个|计划|方案)(?:继续|开始|做|来|改|执行)(?:吧)?|"
    r"(?:continue|resume|proceed|go ahead|start|do it)(?:\s+(?:please|now))?)"
    r"[\s。.!！,，]*$",
    _I)
_VAGUE = re.compile(
    r"优化|完善|整理|弄|搞|处理|修|改|调|看看|看一下|看着办|有点问题|有问题|不对|不行|老样子|那个|"
    r"\b(improve|optimi[sz]e|fix|update|refactor|clean|tidy|polish|sort|make|handle|help|look|"
    r"doesn'?t work|broken|something'?s off|the thing)\b", _I)
# A named target makes a short request concrete: a file, an identifier, code.
# Case-sensitive on purpose: with IGNORECASE the CamelCase branch matched any
# word of three letters or more, so "help" and "fix it" counted as named targets.
_TARGET = re.compile(r"\w+\.[a-zA-Z]{1,4}\b|`|\w+_\w+|\w+\(\)|\b[A-Z][a-z]+[A-Z]\w*|(?i:\breadme\b)")
_EDIT_SHAPE = re.compile(r"把|改成|改为|换成|删掉|删除|加上|添加")


def _vague(t: str) -> bool:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
    words = len(re.findall(r"[A-Za-z']+", t))
    short = cjk <= 8 and words <= 4
    return (short and bool(_VAGUE.search(t)) and not _TARGET.search(t)
            and not _EDIT_SHAPE.search(t))
_NO_EDIT = re.compile(
    r"先别改|先不要改|暂不修改|不要改代码|别改代码|别动代码|先别动|先不要动|先不要实现|先别实现|"
    r"不用改|不需要改|不写代码|先不写|保持在\s*plan\s*模式|"
    r"stay in plan mode|do not edit|don'?t (?:change|implement|edit|touch|write)|"
    r"before (?:changing|implementing|you change)|no code (?:yet|changes)",
    _I)
# Explicit plan approval ("方案已批准...", "Plan approved...", "按计划开始实施") must
# unlock edits instead of falling into _PLAN just because it mentions "方案/计划/plan".
_PLAN_APPROVE_LEAD = re.compile(
    r"^\s*(?:(?:方案|计划)已批准|批准(?:该|上述|这个)?(?:方案|计划)|plan\s+approved\b)",
    _I)
_PLAN_APPROVE_INLINE = re.compile(
    r"按(?:上述|这个|该|此)?(?:方案|计划|步骤).{0,8}(?:逐步|开始)?(?:实施|执行|落地|实现|修改|改动|改)|"
    r"(?:开始|逐步)(?:实施|执行|落地)(?:上述|这个|该|此)?(?:方案|计划)|"
    r"\b(?:proceed with|begin|start)\s+implementing\s+(?:the\s+)?plan\b",
    _I)
_PLAN = re.compile(
    r"方案|计划|规划|先别改|先不要改|不要改代码|别改代码|别动代码|先别动|先不要动|先不要实现|先别实现|设计一下|设计下|怎么设计|"
    r"不用改|不需要改|不写代码|先不写|利弊|优缺点|权衡|评估一下|想想怎么|想一想怎么|"
    r"\btradeoffs?\b|pros and cons|options for|\boutline\b|\bsketch\b|"
    r"\bplan\b|\bdesign\b|\bapproach\b|\bproposal\b|\bstrategy\b|how should (we|i)\b|"
    r"don'?t (change|implement|edit|touch|write)|before (changing|implementing|you change)|no code (yet|changes)",
    _I)
_RUN = re.compile(
    r"跑一下|跑下|跑跑|跑一遍|运行|执行|安装依赖|安装一下|装一下|启动|部署|编译|构建|打包|报错|挂了|失败|崩溃|崩了|"
    r"\bgit\s+[a-z]+|\bpytest\b|\bruff\b|\blint\b|^\s*trigger\b|\btests? (pass|passing)\b|"
    r"\brun\b|\bexecute\b|\binstall\b|\bstart\b|\blaunch\b|\bdeploy\b|\bbuild\b|\bcompile\b|\bdebug\b|"
    r"\bfail(s|ing|ed)?\b|\berrors?\b|\btraceback\b|\bcrash", _I)
_EDIT = re.compile(
    r"改成|改为|改一下|修改|修复|修一下|修掉|加上|加个|加一个|添加|增加|删除|删掉|去掉|移除|重命名|改名|实现|创建|新建|"
    r"写一个|写个|写一段|重构|替换|更新|升级|补上|补充|迁移|提交|格式化|"
    r"调大|调小|调成|改大|改小|设成|设为|设置成|改得|改掉|改进|拆一下|拆成|拆分|拆开|"
    r"自进化|进化工具|沉淀经验|记录经验|写入经验|入库经验|复盘并(?:自)?进化|复盘并沉淀|"
    r"把.{0,30}(改|换|删|加|拆|移|调)|让.{0,20}支持|"
    r"\badd\b|\bfix\b|\bchange\b|\bupdate\b|\brename\b|\bremove\b|\bdelete\b|\bimplement\b|\bcreate\b|"
    r"\bwrite\b|\brefactor\b|\breplace\b|\brewrite\b|\bmove\b|\bconvert\b|\bbump\b|\bupgrade\b|"
    r"\bformat\b|\bcommit\b|\bgenerate\b|\bself[- ]?evolve\b", _I)
_QUESTION = re.compile(
    r"[?？]\s*$|^\s*(为什么|为啥|怎么|如何|什么|哪|是否|有没有|是不是|解释|说明|介绍|讲讲|讲一下|说说)|"
    r"是做什么的|是干什么的|什么意思|什么作用|有什么区别|的区别|原理|是多少|指什么|说一下|理解一下|是什么|原因|"
    r"^\s*(what|why|how|where|when|which|who|is|are|does|explain|describe|tell me)\b", _I)
# A question that opens with a wh-word is a question even if it names an edit
# ("what files did we change"), unless it is a polite request ("could you ...").
_WH_LEAD = re.compile(r"^\s*(what|why|where|which|who|when)\b|^\s*(为什么|为啥|哪些|哪里|什么)", _I)
_POLITE = re.compile(r"\b(can|could|would) you\b|\bplease\b|能不能|能否|可不可以|麻烦", _I)


def _affirm_is_actionable(t: str) -> bool:
    """True when an affirmative message in an active conversation clearly approves acting,
    not a bare acknowledgement like '好的' or an opening before a question."""
    if _NO_EDIT.search(t) or _QUESTION.search(t):
        return False
    m = _AFFIRM.match(t)
    if not m:
        return False
    # Explicit action/approval confirmations always count in an active session,
    # even if the session was reloaded from disk and lost in-memory `after_restricted`.
    explicit_go = re.search(
        r"确认|同意|批准|改吧|做吧|动手|执行|开干|照做|全做|都做|都改|直接(?:改|做|来|执行|开始)|"
        r"按你说的|按这个|按上面|就这么改|就这样|就按|照(?:这个|你说的|上面)|"
        r"\b(?:confirm(?:ed)?|agreed?|go ahead|do it|please do|proceed|continue|resume|start|lgtm)\b",
        t, _I,
    )
    if explicit_go:
        return True
    # Otherwise require a follow-up verb/clause after the leading affirmative (e.g. "好的，开始改吧").
    rest = t[m.end():].strip()
    return bool(rest) and bool(_EDIT.search(rest) or _RUN.search(rest) or _VAGUE.search(rest))


def classify(text: str, after_restricted: bool = False, has_context: bool = False) -> tuple[str | None, str]:
    """(label, why). None = no confident call; the turn runs unrouted.

    Order matters:
      1. Explicit plan approvals & active-conversation confirmations unlock edits.
      2. Explicit no-edit / planning requests ("先别改，给个方案") beat edit verbs
         and hard-lock the turn read-only.
      3. Running / debugging commands, wh-questions, edit verbs, and general
         questions are tagged cleanly; short/ambiguous prompts intentionally
         fall through (`None`) so the main model decides with full context
         (calling `ask_user_question` or `enter_plan_mode` when genuinely needed).
    """
    t = text.strip()
    if _PLAN_APPROVE_LEAD.match(t) and not _NO_EDIT.search(t.splitlines()[0]):
        return "edit", "plan approved for implementation"
    if after_restricted and _AFFIRM.match(t) and len(t) <= 60 and not _NO_EDIT.search(t) and not _QUESTION.search(t):
        return "edit", "confirmation after a restricted turn"
    if has_context and len(t) <= 60 and _affirm_is_actionable(t):
        return "edit", "confirmation in active conversation"
    if (after_restricted or has_context) and _CONTINUE_ONLY.match(t) and len(t) <= 32:
        return "edit", "explicit continuation in active conversation"
    if _PLAN_APPROVE_INLINE.search(t) and not _NO_EDIT.search(t):
        return "edit", "plan approved for implementation"
    if _NO_EDIT.search(t):
        return "plan", "explicit no-edit directive"
    for label, rx in (("plan", _PLAN), ("command", _RUN)):
        m = rx.search(t)
        if m:
            return label, f"matched {m.group(0).strip()!r}"
    if _WH_LEAD.search(t) and not _POLITE.search(t):
        return "question", "opens with a wh-word"
    for label, rx in (("edit", _EDIT), ("question", _QUESTION)):
        m = rx.search(t)
        if m:
            return label, f"matched {m.group(0).strip()!r}"
    return None, "no signal"


NOTES = {
    "question_soft": (
        "Advisory: the user appears to be asking a question or seeking diagnosis. "
        "Inspect and answer directly without modifying source files unless the user "
        "explicitly asked for a fix or change."
    ),
    "question": "Routed as a question: answer it. Tools that change files are off for this "
                "turn; if a proper answer needs a change, describe it and ask the user to confirm.",
    "plan_soft": (
        "Advisory: the user appears to be asking for a design, plan, or options. "
        "Inspect with read-only tools and present the plan (or call `enter_plan_mode` / "
        "`exit_plan_mode`) without modifying source files unless the user explicitly asked for changes."
    ),
    "plan": "Routed as a planning request: inspect with read-only tools and present the plan "
            "(or call `exit_plan_mode` for interactive approval). Tools that change files are off "
            "for this turn.",
}

_LLM_PROMPT = (
    "Classify this request to a coding agent as exactly one word: question (wants "
    "information only), plan (wants a plan or design, no changes yet), edit (wants "
    "files created or changed, or confirms/continues pending work), command (wants "
    "something run).\n\n"
    "Request: {text}\n\nOne word:")


def llm_classify(client: Any, model: str, text: str, telemetry: Any = None) -> str | None:
    import inspect
    kwargs: dict[str, Any] = {
        "messages": [{"role": "user", "content": _LLM_PROMPT.format(text=(text or "")[:1500])}],
        "system": "",
        "tools": [],
        "model": model,
        "max_tokens": 512,
    }
    try:
        sig = inspect.signature(client.chat)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "reasoning_effort" in sig.parameters or has_varkw:
            kwargs["reasoning_effort"] = "off"
    except (TypeError, ValueError):
        pass
    response = client.chat(**kwargs)
    if telemetry is not None and getattr(response, "usage", None):
        telemetry.record_aux(model, response.usage, "router")
    words = re.findall(r"[a-z]+", " ".join(response.text_blocks).lower())
    return next((w for w in words if w in LABELS), None)


def policy_for(
    label: str | None,
    *,
    strict_question: bool = False,
    explicit_no_edit: bool = True,
) -> TurnPolicy | None:
    if label is None or label == "unclear":
        return None
    if label == "question" and not strict_question:
        return TurnPolicy(label="question", read_only=False, note=NOTES["question_soft"])
    if label == "plan" and not explicit_no_edit and not strict_question:
        return TurnPolicy(label="plan", read_only=False, note=NOTES["plan_soft"])
    restricted = STRICT_RESTRICTED if strict_question else RESTRICTED
    return TurnPolicy(label=label, read_only=label in restricted, note=NOTES.get(label, ""))


_DECISION_CRITERIA = {
    "question": "Wants explanation, diagnosis, or read-only inspection only (no file edits)",
    "plan": "Explicitly asks for a design, plan, or options without modifying files yet",
    "edit": "Asks to create, edit, refactor, fix, delete files, or confirms/continues pending work",
    "command": "Asks to run tests, build, git commands, or debug execution",
}


def _host_context_hint(host: Any, after_restricted: bool) -> tuple[bool, str]:
    """Summarize minimal session context so auxiliary classifiers understand short replies."""
    if host is None:
        return False, ""
    msgs = getattr(getattr(host, "context", None), "messages", None) or []
    todos = getattr(host, "todos", None) or []
    open_todos = sum(1 for td in todos if isinstance(td, dict) and td.get("status") != "completed")
    has_ctx = bool(msgs) or open_todos > 0
    if not has_ctx and not after_restricted:
        return False, ""
    parts: list[str] = []
    if after_restricted:
        parts.append("Previous turn was read-only (assistant could not edit files and may have asked user to confirm/continue).")
    if open_todos > 0:
        parts.append(f"There are {open_todos} unfinished todo item(s) in the active task list.")
    # Pull the tail of the latest assistant reply so replies like "好的/冲吧/按第一步来" make sense.
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        content = m.get("content")
        tail = ""
        if isinstance(content, str):
            tail = content.strip()
        elif isinstance(content, list):
            texts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            tail = "\n".join(t for t in texts if t.strip()).strip()
        if tail:
            parts.append("Last assistant message (tail):\n" + tail[-260:])
            break
    return has_ctx, "\n".join(parts)


def _dc_choose(dc: Any, state: str, instructions: str, criteria: dict[str, str], *, tag: str = "") -> Any:
    import inspect
    kw: dict[str, Any] = {"state": state, "instructions": instructions, "criteria": criteria}
    try:
        sig = inspect.signature(dc.choose)
        if "tag" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kw["tag"] = tag
    except (TypeError, ValueError):
        pass
    return dc.choose(**kw)


def decision_classify(dc: Any, text: str, context_hint: str = "") -> str | None:
    state = f"User message to coding assistant:\n{text[:1500]}"
    if context_hint:
        state = f"Conversation context:\n{context_hint}\n\n{state}"
    res = _dc_choose(
        dc,
        state=state,
        instructions=(
            "Classify the user's intent for this turn. If the user is confirming, approving, "
            "or telling the assistant to continue/start executing a pending plan or task list, "
            "classify as 'edit' (never 'unclear')."
        ),
        criteria=_DECISION_CRITERIA,
        tag="intent_router",
    )
    if res is None:
        return None
    threshold = float(getattr(dc, "confidence_threshold", 0.80))
    val = str(res.value or "").strip().lower()
    if val not in LABELS:
        return None
    if res.confidence >= threshold:
        return val
    # Execution actions (`edit` and `command`) share identical unlocked turn permissions;
    # avoid rejecting hybrid requests ("修掉 bug 并跑下测试") just because probability
    # split across `edit` and `command`.
    probs = getattr(res, "probs", None)
    if val in ("edit", "command") and isinstance(probs, dict):
        exec_prob = float(probs.get("edit", 0.0) or 0.0) + float(probs.get("command", 0.0) or 0.0)
        if exec_prob >= threshold:
            return val
    return None


def _history_indicates_prev_restricted(host: Any) -> bool:
    """Best-effort fallback after session reload/restart when in-memory
    `_prev_turn_read_only` was reset: inspect the previous turn's messages for
    a read-only block tool_result."""
    if host is None:
        return False
    msgs = getattr(getattr(host, "context", None), "messages", None) or []
    if not msgs:
        return False
    # Walk backward through the most recent turn (up to the previous plain user text).
    for m in reversed(msgs[-16:]):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role == "user":
            if isinstance(content, str):
                break  # reached the user prompt that started the previous turn
            if isinstance(content, list):
                has_tool_result = False
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        has_tool_result = True
                        txt = str(blk.get("content") or "")
                        if "Blocked: this turn was routed as" in txt:
                            return True
                if not has_tool_result:
                    break
    return False


class RouterPlugin:
    name = "router"

    def setup(self, ctx: PluginContext) -> None:
        use_llm = bool(ctx.config.get("llm", False))
        strict_question = bool(ctx.config.get("strict_question", False))
        restricted_labels = STRICT_RESTRICTED if strict_question else RESTRICTED
        host = ctx.host
        last: dict[str, str | None] = {"label": None}

        async def decide(text: str) -> TurnPolicy | None:
            after_restricted = (
                last["label"] in restricted_labels
                or bool(getattr(host, "_prev_turn_read_only", False))
                or _history_indicates_prev_restricted(host)
            )
            has_ctx, ctx_hint = _host_context_hint(host, after_restricted)
            label, _ = classify(text, after_restricted=after_restricted, has_context=has_ctx)
            if label is None and host is not None:
                dc = getattr(host, "decision_client", None)
                if dc is not None and dc.feature_enabled("intent_router"):
                    try:
                        label = await asyncio.to_thread(decision_classify, dc, text, ctx_hint)
                    except Exception:
                        label = None
            if label is None and use_llm and host is not None:
                try:
                    llm_input = f"{ctx_hint}\n\nUser: {text}" if ctx_hint else text
                    label = await asyncio.to_thread(
                        llm_classify, host.client, host.config.compact_model, llm_input,
                        getattr(host, "telemetry", None))
                except Exception:
                    label = None        # a failed classifier leaves the turn unrouted
            if label == "unclear":
                label = None
            explicit_no_edit = bool(_NO_EDIT.search(text))
            last["label"] = label if (label != "plan" or explicit_no_edit or strict_question) else None
            return policy_for(label, strict_question=strict_question, explicit_no_edit=explicit_no_edit)

        ctx.on_turn(decide)


PLUGIN = RouterPlugin()
