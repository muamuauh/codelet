// A queued message belongs to one session until the backend acknowledges it.
// Keep queues in memory. Only unsent text drafts persist across page reloads.
class SessionDelivery {
  constructor() {
    this.queues = new Map();
    this.pending = new Map();
    this.interrupts = new Map();
  }

  queue(sid) {
    if (!this.queues.has(sid)) this.queues.set(sid, []);
    return this.queues.get(sid);
  }

  transmit(item, sid, workspace, sendFrame) {
    if (!sid || item.sessionId !== sid || item.workspace !== workspace || item.sending) return false;
    const slash = item.text.startsWith("/") && !item.attachments.length;
    const frame = slash ? { type: "slash", line: item.text } : {
      type: "prompt", text: item.text,
      attachments: item.attachments.map(({name, path, is_image}) => ({name, path, is_image})),
    };
    if (!sendFrame({ ...frame, session_id: sid, workspace, client_message_id: item.id })) return false;
    item.sending = true;
    this.pending.set(item.id, item);
    return true;
  }

  settle(frame) {
    const item = this.pending.get(frame.id);
    if (!item || frame.session_id !== item.sessionId) return null;
    this.pending.delete(item.id);
    item.sending = false;
    const queue = this.queue(item.sessionId);
    const index = queue.indexOf(item);
    if (frame.type === "message_ack") {
      if (index !== -1) queue.splice(index, 1);
      if (!queue.length) this.queues.delete(item.sessionId);
    } else if (index === -1) queue.unshift(item);
    return item;
  }
}
if (typeof module !== "undefined") module.exports = { SessionDelivery };
