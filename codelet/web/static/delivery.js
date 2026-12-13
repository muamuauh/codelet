// A queued message belongs to one session until the backend acknowledges it.
// Keep queues in memory. Only unsent text drafts persist across page reloads.
class SessionDelivery {
  constructor() {
    this.queues = new Map();
    this.pending = new Map();
    this.interrupts = new Map();
  }

  peek(sid) {
    return this.queues.get(sid) || [];
  }

  queue(sid) {
    if (!this.queues.has(sid)) this.queues.set(sid, []);
    return this.queues.get(sid);
  }

  clear(sid) {
    const queue = this.queues.get(sid);
    if (!queue || queue.some(item => item.sending)) return [];
    this.interrupts.delete(sid);
    this.queues.delete(sid);
    return queue;
  }

  remove(sid, item) {
    const queue = this.queues.get(sid);
    const index = queue?.indexOf(item) ?? -1;
    if (index < 0 || item.sending) return false;
    if (this.interrupts.get(sid) === item) this.interrupts.delete(sid);
    queue.splice(index, 1);
    if (!queue.length) this.queues.delete(sid);
    return true;
  }

  moveUp(sid, item) {
    const queue = this.queues.get(sid);
    const index = queue?.indexOf(item) ?? -1;
    if (index < 1 || item.sending || queue[index - 1].sending) return;
    [queue[index - 1], queue[index]] = [item, queue[index - 1]];
  }

  afterTurn(sid, advance, dispatch) {
    const immediate = this.interrupts.get(sid);
    this.interrupts.delete(sid);
    const next = immediate || (advance && this.queues.get(sid)?.[0]);
    if (!next || next.sending || next.needsRetry) return;
    // Recheck the live queue after the UI has processed the turn boundary.
    setTimeout(() => {
      const queue = this.queues.get(sid);
      if (!next.sending && !next.needsRetry &&
          (immediate ? queue?.includes(next) : queue?.[0] === next)) dispatch(next);
    }, 40);
  }

  transmit(item, sid, workspace, sendFrame) {
    if (!sid || item.sessionId !== sid || item.workspace !== workspace || item.sending) return false;
    const slash = item.text.startsWith("/") && !item.attachments.length;
    const frame = slash ? { type: "slash", line: item.text } : {
      type: "prompt", text: item.text,
      ...(item.textOnly ? {text_only:true} : {}),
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
    if (frame.type === "message_ack") {
      this.remove(item.sessionId, item);
    } else {
      item.needsRetry = true;
      const queue = this.queue(item.sessionId);
      if (!queue.includes(item)) queue.unshift(item);
    }
    return item;
  }
}
if (typeof module !== "undefined") module.exports = { SessionDelivery };
