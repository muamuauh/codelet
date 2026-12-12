// Queue presentation only. The owner controls delivery, drafts and attachment lifetimes.
function drawQueueTray(tray, q, lang, el, actions) {
  if (!tray) return;
  if (!q.length) {
    tray.classList.add("hidden");
    tray.innerHTML = "";
    return;
  }
  tray.classList.remove("hidden");
  tray.innerHTML = "";

  const head = el("div", "queue-head");
  const headL = el("div", "queue-head-l");
  headL.appendChild(el("span", "", lang === "en" ? "Queued messages" : "待发送队列"));
  headL.appendChild(el("span", "queue-badge", String(q.length)));
  head.appendChild(headL);

  const clrBtn = el("button", "queue-act-btn danger", lang === "en" ? "Clear" : "清空");
  clrBtn.type = "button";
  clrBtn.disabled = q.some(m => m.sending);
  clrBtn.onclick = actions.clear;
  head.appendChild(clrBtn);
  tray.appendChild(head);

  const list = el("div", "queue-list");
  q.forEach((item, idx) => {
    const row = el("div", "queue-item");
    if (item.needsRetry) row.appendChild(el("span", "queue-att", lang === "en" ? "Retry" : "待重试"));
    row.appendChild(el("span", "queue-idx", `#${idx + 1}`));
    row.appendChild(el("span", "queue-text", item.text || (lang === "en" ? "(attachments)" : "(附件消息)")));
    if (item.attachments && item.attachments.length) {
      row.appendChild(el("span", "queue-att", `📎 ${item.attachments.length}`));
    }
    const acts = el("div", "queue-acts");

    const nowBtn = el("button", "queue-act-btn", lang === "en" ? "Send now" : "立即发送");
    nowBtn.type = "button";
    nowBtn.title = lang === "en" ? "Cancel current turn and send now" : "打断当前回复并立即发送";
    nowBtn.onclick = () => actions.send(item);

    const editBtn = el("button", "queue-act-btn", lang === "en" ? "Edit" : "编辑");
    editBtn.type = "button";
    editBtn.onclick = () => actions.edit(item);

    const delBtn = el("button", "queue-act-btn danger", "×");
    delBtn.type = "button";
    delBtn.title = lang === "en" ? "Remove" : "移除";
    delBtn.setAttribute("aria-label", delBtn.title);
    delBtn.onclick = () => actions.remove(item);

    if (idx > 0) {
      const up = el("button", "queue-act-btn", "↑");
      up.type = "button";
      up.title = lang === "en" ? "Move up" : "上移";
      up.setAttribute("aria-label", up.title);
      up.disabled = item.sending || q[idx - 1].sending;
      up.onclick = () => actions.moveUp(item);
      acts.appendChild(up);
    }
    nowBtn.disabled = editBtn.disabled = delBtn.disabled = Boolean(item.sending);
    acts.appendChild(nowBtn);
    acts.appendChild(editBtn);
    acts.appendChild(delBtn);
    row.appendChild(acts);
    list.appendChild(row);
  });
  tray.appendChild(list);
}

if (typeof module !== "undefined") module.exports = { drawQueueTray };
