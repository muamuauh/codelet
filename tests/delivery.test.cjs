const test = require("node:test");
const assert = require("node:assert/strict");
const { SessionDelivery } = require("../codelet/web/static/delivery.js");

function sample() {
  const delivery = new SessionDelivery();
  const item = { id: "m1", sessionId: "A", workspace: "repo", text: "hello", attachments: [] };
  delivery.queue("A").push(item);
  return { delivery, item };
}

test("delayed send cannot move to a different session or workspace", () => {
  const { delivery, item } = sample();
  for (const [sid, ws] of [["B", "repo"], ["A", "other"]]) {
    assert.equal(delivery.transmit(item, sid, ws, () => assert.fail()), false);
  }
  assert.deepEqual(delivery.queue("A"), [item]);
});

test("only an acknowledgement for the original session dequeues the message", () => {
  const { delivery, item } = sample();
  const send = f => f.session_id === "A" && f.client_message_id === "m1";
  assert.equal(delivery.transmit(item, "A", "repo", send), true);
  assert.equal(delivery.transmit(item, "A", "repo", send), false);
  const ack = {type:"message_ack", session_id:"A", id:"m1"};
  assert.equal(delivery.settle({...ack, session_id:"B"}), null);
  assert.deepEqual(delivery.queue("A"), [item]);
  assert.equal(delivery.settle(ack), item);
  assert.equal(delivery.settle(ack), null);
  assert.equal(delivery.queue("A").length, 0);
});

test("disconnection and rejection both retain a retryable queue entry", () => {
  const { delivery, item } = sample();
  assert.equal(delivery.transmit(item, "A", "repo", () => false), false);
  assert.equal(delivery.transmit(item, "A", "repo", () => true), true);
  delivery.settle({type:"message_rejected", session_id:"A", id:"m1"});
  assert.deepEqual(delivery.queue("A"), [item]);
  assert.equal(item.sending, false);
});
