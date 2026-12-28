// The live stream and replay use the same IDs. Legacy results can lack IDs.
class OpenTools {
  constructor() {
    this.calls = new Map();
  }

  start({ tool_use_id, name }, card) {
    // Each ID-less start is distinct, even if the same tool runs twice.
    this.calls.set(tool_use_id || Symbol(name), { name, card });
  }

  finish({ tool_use_id, name }) {
    let key = tool_use_id;
    if (!key) {
      // Match the most recent open call by name only for a legacy result.
      for (const [id, entry] of this.calls) if (entry.name === name) key = id;
    }
    const entry = this.calls.get(key);
    if (!entry) return null;
    this.calls.delete(key);
    return entry.card;
  }

  get size() { return this.calls.size; }
  *cards() { for (const entry of this.calls.values()) yield entry.card; }
  clear() { this.calls.clear(); }
}

function turnOutcome(frame) {
  const done = frame.type === "turn_done";
  const cancelled = frame.type === "turn_cancelled" || Boolean(frame.cancelled);
  const cost = done && Boolean(frame.cost_limit_hit || frame.stop_reason === "cost_limit");
  const limit = done && Boolean(frame.max_turns_hit || frame.stop_reason === "max_turns");
  const paused = done && frame.open_todos > 0 && frame.stop_reason && frame.stop_reason !== "done";
  return {
    cancelled,
    mode: frame.mode || "",
    turnCost: done ? Number(frame.turn_cost_usd || 0) : 0,
    turnDurationMs: done ? Number(frame.turn_duration_ms || 0) : 0,
    banner: cost ? "cost" : limit ? "limit" : paused ? "pause" : "",
    advance: done && !cancelled && !frame.failed && !cost && !limit && frame.stop_reason !== "verify_failed",
  };
}

const phaseLabels = {
  pending: ["等待响应", "Waiting for response"], thinking: ["正在思考", "Thinking"],
  writing: ["正在回复", "Writing"], tools: ["执行工具", "Running tools"],
  waiting: ["等待确认", "Waiting for input"], stopping: ["正在停止", "Stopping"],
  verifying: ["正在验证", "Verifying"], compacting: ["正在压缩上下文", "Compacting"],
};
function renderTurnPhase(label, phase, lang) {
  if (phase && !Object.hasOwn(phaseLabels, phase)) return;
  const effLang = lang === "en" ? "en" : "zh";
  if (label.dataset.phase === "stopping" && phase && phase !== "stopping") return;
  if (label.dataset.phase === phase && label.dataset.lang === effLang) return;
  label.hidden = !phase;
  label.dataset.phase = phase;
  label.dataset.lang = effLang;
  label.textContent = phase ? phaseLabels[phase][effLang === "en" ? 1 : 0] : "";
}
if (typeof module !== "undefined") module.exports = { OpenTools, turnOutcome, renderTurnPhase };
