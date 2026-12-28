const test = require("node:test");
const assert = require("node:assert/strict");
const frames = require("./turn-events.json");
const { OpenTools, turnOutcome, renderTurnPhase } = require("../codelet/web/static/turn-state.js");
const { SessionDelivery } = require("../codelet/web/static/delivery.js");
const { drawQueueTray } = require("../codelet/web/static/queue-tray.js");

test("parallel results and terminal cost use the Python sink contract", () => {
  const calls = new OpenTools();
  for (const frame of frames.slice(0, 2)) calls.start(frame, frame.input.path);
  assert.equal(calls.finish({ name: "read_file", tool_use_id: "unknown" }), null);
  assert.equal(calls.size, 2);
  assert.equal(calls.finish(frames[2]), "b");
  assert.equal(calls.finish(frames[2]), null);
  assert.equal(calls.finish(frames[3]), "a");
  assert.equal(calls.size, 0);
  const outcome = turnOutcome(frames.at(-1));
  assert.equal(outcome.turnCost, 0.12);
  assert.equal(outcome.banner, "cost");
  assert.equal(outcome.advance, false);
});

test("legacy results close an open card without leaving a running timer", () => {
  const calls = new OpenTools();
  calls.start({name: "read_file"}, "old");
  calls.start({name: "read_file", tool_use_id: "two"}, "new");
  assert.equal(calls.finish({name: "read_file"}), "new");
  assert.deepEqual([...calls.cards()], ["old"]);
  assert.equal(calls.finish({name: "read_file"}), "old");
  assert.equal(calls.size, 0);
});

test("legacy completions advance the queue, stopped and failed turns leave it intact", () => {
  const done = {type: "turn_done"};
  assert.equal(turnOutcome(done).advance, true);
  for (const extra of [
    {type:"turn_cancelled"}, {cancelled:true}, {failed:true}, {stop_reason:"verify_failed"},
    {max_turns_hit:true}, {stop_reason:"cost_limit"},
  ]) assert.equal(turnOutcome({...done, ...extra}).advance, false);
  assert.equal(turnOutcome({...done, cancelled:true}).cancelled, true);
});

test("stopping persists until idle, unknown phases leave the label alone", () => {
  const label = {dataset:{}};
  renderTurnPhase(label, "stopping", "zh");
  renderTurnPhase(label, "writing", "zh");
  assert.equal(label.textContent, "正在停止");
  renderTurnPhase(label, "", "zh");
  renderTurnPhase(label, "unknown", "zh");
  assert.equal(label.hidden, true);
  renderTurnPhase(label, "tools", "en");
  assert.equal(label.textContent, "Running tools");
});

test("queue actions protect in-flight messages and recheck delayed sends", async () => {
  const d = new SessionDelivery();
  const a = {id:"a", sending:true}, b = {id:"b"};
  d.queue("A").push(a, b);
  d.moveUp("A", b);
  assert.equal(d.remove("A", a), false);
  assert.deepEqual(d.clear("A"), []);
  assert.deepEqual(d.queue("A"), [a,b]);
  a.sending = false;
  const sent = [];
  d.afterTurn("A", true, item => sent.push(item));
  d.moveUp("A", b);
  assert.deepEqual(d.queue("A"), [b,a]);
  d.afterTurn("A", false, item => sent.push(item));
  d.interrupts.set("A", a);
  d.afterTurn("A", false, item => sent.push(item));
  await new Promise(resolve => setTimeout(resolve, 75));
  assert.deepEqual(sent, [a]);
  assert.deepEqual(d.clear("A"), [b,a]);
  assert.equal(d.queues.size, 0);
});

test("queue tray dispatches actions for the displayed item and labels controls", () => {
  function el(tag, cls, text) {
    return {tag, cls, text, children:[], classList:{remove(){}},
      appendChild(child) { this.children.push(child); },
      setAttribute(name, value) { this[name] = value; }};
  }
  const tray = el("div");
  const item = {text:"unsent", attachments:[]};
  let removed;
  drawQueueTray(tray, [item], "zh", el, {remove: value => { removed = value; }});
  const actions = tray.children[1].children[0].children.at(-1);
  const button = actions.children.at(-1);
  assert.equal(button["aria-label"], "移除");
  button.onclick();
  assert.equal(removed, item);
});

test("turnOutcome exposes turnDurationMs from turn_done frames", () => {
  const res = turnOutcome({
    type: "turn_done",
    cancelled: false,
    failed: false,
    mode: "normal",
    turn_cost_usd: 0.015,
    turn_duration_ms: 28400,
    stop_reason: "done",
  });
  assert.equal(res.turnCost, 0.015);
  assert.equal(res.turnDurationMs, 28400);
});
