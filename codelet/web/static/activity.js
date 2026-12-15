"use strict";

const Activity = (() => {
  const tr = (zh, en) => currentLang === "en" ? en : zh;
  function statusName(status) {
    const labels = {done:"完成",ok:"成功",running:"运行中",idle:"空闲",failed:"失败",error:"出错",
      cancelled:"已取消",waiting:"待处理",queued:"排队中",unread:"未读",alert:"告警",off:"已关闭",
      manual_mode:"手动模式",needs_input:"等待输入",verify_failed:"验证失败",cost_limit:"费用上限",
      max_turns:"轮数上限",read_only:"只读",auto_continue_limit:"续跑上限",stalled:"已暂停",
      goal:"目标",schedule:"定时任务",watcher:"观察器",auto_continue_off:"自动续跑已关闭"};
    return status ? tr(labels[status] || status,status) : "—";
  }
  const modal = document.getElementById("activity");
  const body = document.getElementById("activity-body");
  let generation = 0;
  const tabs = {
    history: ["回合时间线","Timeline"], cache:["缓存","Cache"], compare:["模型对比","Models"],
    budget:["预算","Budgets"], tasks:["后台任务","Jobs"], branches:["会话分支","Branches"]
  };
  const formatTime = ts => ts ? new Date(ts * 1000).toLocaleString() : "—";
  const pct = ratio => ratio == null ? "—" : Math.round(ratio * 100) + "%";
  const ms = value => {
    if (typeof fmtMs === "function") return fmtMs(value);
    if (value == null) return "—";
    const v = Math.max(0, Number(value));
    if (!Number.isFinite(v)) return "—";
    if (Math.round(v) < 1000) return Math.round(v) + "ms";
    const s = v / 1000;
    if (s < 59.95) return s.toFixed(1) + "s";
    const ts = Math.round(s);
    if (ts < 3600) return `${Math.floor(ts / 60)}m ${String(ts % 60).padStart(2, "0")}s`;
    const tm = Math.round(ts / 60);
    if (tm < 1440) return `${Math.floor(tm / 60)}h ${String(tm % 60).padStart(2, "0")}m`;
    const th = Math.round(tm / 60);
    return `${Math.floor(th / 24)}d ${String(th % 24).padStart(2, "0")}h`;
  };
  const money = (cost, source) => cost == null || source === "none" ? tr("未知","Unknown") :
    fmtCostWithBasis(cost, source) + " " + costBasisLabel(source || "estimate");
  const note = text => el("p", "ac-note", text);
  const empty = () => note(tr("暂无记录","No records yet"));
  function button(text, fn) {
    const b = el("button", "btn ghost sm", text);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function select(label, choices, selected, change) {
    const s = el("select");
    s.setAttribute("aria-label", label);
    for (const [id, title] of choices) s.add(new Option(title, id));
    s.value = selected;
    s.onchange = change;
    return s;
  }
  function table(headers, rows) {
    if (!rows.length) return empty();
    const wrap = el("div", "ac-table");
    wrap.tabIndex = 0;
    const grid = el("table");
    const head = grid.createTHead().insertRow();
    for (const text of headers) head.append(el("th", "", text));
    const list = grid.createTBody();
    for (const row of rows) {
      const line = list.insertRow();
      for (const text of row) line.insertCell().append(text ?? "—");
    }
    wrap.append(grid);
    return wrap;
  }
  async function fetchData(path) {
    const r = await workspaceFetch("/api/activity" + path);
    if (!r.ok) {
      if (r.status === 409) throw new Error(tr("会话已变化，请重新打开","Session changed. Reopen this view."));
      if (r.status === 403) throw new Error(tr("认证已失效，请刷新页面","Authentication expired. Reload the page."));
      throw new Error(tr(`加载失败 (HTTP ${r.status})`, `Failed to load (HTTP ${r.status})`));
    }
    return r.json();
  }
  async function open(tab="history", selected="") {
    const currentGeneration = ++generation, sid = activeSession;
    $("activity-title").textContent = tr("工作台记录","Activity");
    $("activity-close").textContent = tr("关闭","Close");
    $("activity-refresh").textContent = tr("刷新","Refresh");
    $("activity-refresh").onclick = () => open(tab, selected);
    const nav = $("activity-tabs");
    nav.replaceChildren();
    for (const [id, names] of Object.entries(tabs)) {
      const b = button(tr(...names), () => open(id));
      b.setAttribute("aria-pressed", String(tab === id));
      nav.append(b);
    }
    if (!modal.open) modal.showModal();
    nav.querySelector('[aria-pressed="true"]').focus();
    body.replaceChildren(note(tr("读取中…","Loading…")));
    try {
      const data = await fetchData(tab === "tasks" || tab === "branches" ? "/" + tab : "");
      if (!modal.open || currentGeneration !== generation) return;
      if (sid !== activeSession || (sid && data.id && data.id !== sid)) { modal.close(); return; }
      body.replaceChildren();
      body.scrollTop = 0;
      if (tab === "tasks") tasks(data);
      else if (tab === "branches") branches(data);
      else if (tab === "budget") budgets(data);
      else if (tab === "history") timeline(data, selected);
      else metrics(data, tab);
    } catch (e) {
      if (generation === currentGeneration) body.replaceChildren(note(e.message));
    }
  }

  function metrics(data, mode) {
    const all = tr("全部","All");
    const model = select(tr("模型","Model"), [["", all+" · "+tr("模型","Models")],
      ...[...new Set(data.calls.map(r => r.model).filter(Boolean))].map(m => [m,m])], "", draw);
    const session = select(tr("会话","Session"), [["", all+" · "+tr("会话","Sessions")],
      [data.id, tr("当前会话","Current session")], ...[...new Set(data.calls.map(r => r.session_id))]
        .filter(s => s && s !== data.id).map(s => [s,s])], "", draw);
    const results = el("div");
    const filters = el("div","ac-controls");
    filters.append(model,session);
    body.append(filters,note(tr("最近 500 次主对话调用。跨会话数据来自 Cockpit，未上报的指标显示为 —。",
      "Last 500 main calls. Cross-session data comes from Cockpit. Missing metrics show as —.")), results);
    function draw() {
      const rows = data.calls.filter(r => (!model.value || model.value === r.model) && (!session.value || session.value === r.session_id));
      results.replaceChildren();
      if (mode === "compare") {
        results.append(note(tr("每档不足 5 次时仅列样本数。失败请求按估算输入分档，费用为已计价调用均值。",
          "Metrics require 5 samples per group. Failed inputs are estimated. Cost averages priced calls.")));
        results.append(table([tr("模型","Model"),tr("输入","Input"),"N",tr("成功","Success"),"TTFT P50","P95",tr("命中","Hit"),tr("均费","Cost")],
          ActivityMetrics.compare(rows).map(g=>[g.model,g.band,g.n,...(g.n < 5 ?
            [tr("样本不足","Too few"),"—","—","—","—"] :
            [pct(g.ok/g.n),ms(g.first),ms(g.p95),pct(g.cache),money(g.cost,g.basis)])])));
        return;
      }
      const rate = r => r.cache_reported && r.input_tokens ? (r.cache_read_tokens || 0)/r.input_tokens : null;
      if (rows.length) {
        const bars = el("div","ac-trend");
        bars.setAttribute("role","img");
        bars.setAttribute("aria-label",tr("最近 40 次的缓存命中率，从左到右按时间排列","Last 40 cache hit rates, oldest first"));
        for (const r of rows.slice(0,40).reverse()) {
          const bar = el("i");
          bar.title = formatTime(r.ts) + " · " + pct(rate(r));
          bar.style.height = Math.max(4, Math.min(100, 100*rate(r)))+"%";
          if (rate(r) == null) bar.className = "unknown";
          bars.append(bar);
        }
        results.append(note(tr("命中率趋势 · 最近 40 次，右侧最新","Cache hit trend · latest on right")),bars);
      }
      const labels = {history:"历史压缩",results:"工具结果清理",tools:"工具变化",system:"系统提示变化",stable:"静态前缀相同",baseline:"基线",
        first_call:"首次调用",model_changed:"更换模型",long_gap:"间隔过长",compacted:"压缩",resumed:"恢复",cache_write:"缓存写入",unknown:"未知",prefix_changed:"前缀变化"};
      const explain = v => v ? v.split(",").map(k=>tr(labels[k]||k,k)).join(" · ") : "—";
      results.append(table([tr("时间","When"),tr("模型","Model"),tr("输入","In"),tr("读取","Read"),tr("写入","Write"),tr("命中","Hit"),tr("前缀 / 线索","Prefix / hint")],
        rows.map(r=>[formatTime(r.ts),r.model,r.input_tokens,r.cache_reported?r.cache_read_tokens:"—",r.cache_write_tokens,pct(rate(r)),
          r.category || explain([r.prefix_change,r.cache_hint].filter(Boolean).join(","))])));
    }
    draw();
  }

  const prefKey = "codelet_budget_v1";
  function prefs() {
    try { return JSON.parse(localStorage.getItem(prefKey)) || {}; } catch (_) { return {}; }
  }
  const names = () => ({sessionTokens:tr("会话 Tokens","Session tokens"), sessionCost:tr("会话费用 USD","Session USD"),
    todayTokens:tr("今日 Tokens","Daily tokens"), todayCost:tr("今日费用 USD","Daily USD")});
  function budgets(data) {
    const settings = prefs();
    if (!data.today) body.append(note(tr("启用 Cockpit 插件后可跟踪每日用量。停用期间不补记。","Enable Cockpit for daily totals. Disabled periods are not backfilled.")));
    const form = el("form","ac-budget");
    for (const [key,title] of Object.entries(names())) {
      const row = el("label","ac-stat",title);
      const input = el("input");
      input.name = key;
      input.type = "number"; input.min = "0"; input.step = key.endsWith("Tokens") ? "1" : "0.0001";
      input.value = settings[key] || "";
      if (!data.today && key.startsWith("today") && !settings[key]) input.disabled = true;
      input.placeholder = tr("不提醒","Off");
      const usage = key.startsWith("today") ? data.today : data.session;
      const current = !usage ? tr("Cockpit 未开启","Cockpit disabled") : key.endsWith("Tokens") ?
        (usage.input_tokens + usage.output_tokens).toLocaleString() : money(usage.cost_usd, usage.cost_basis);
      row.append(el("strong","",current),input);
      form.append(row);
    }
    const save = el("button","btn primary",tr("保存提醒","Save limits"));
    save.type = "submit";
    const feedback = el("span");
    feedback.role = "status";
    form.onsubmit = e => {
      e.preventDefault();
      try {
        localStorage.setItem(prefKey, JSON.stringify({...settings,...Object.fromEntries(new FormData(form))}));
        feedback.textContent = tr("已保存","Saved");
      } catch (_) { feedback.textContent = tr("无法保存","Save failed"); }
    };
    form.append(save,feedback);
    body.append(note(tr("本机偏好。回合结束后检查阈值，达到任一上限即暂停本页普通排队消息。清空或填 0 可关闭提醒。单轮费用限制仍由设置控制。",
      "Local preferences. At turn end, reaching any limit pauses normal sends in this tab. Clear or enter 0 to disable. Per-turn caps remain in Settings.")),form);
  }

  async function afterTurn(advance) {
    const limits = prefs();
    const sid = activeSession;
    if (!advance || !Object.values(limits).some(n=>Number(n)>0)) return handleTurnFinishedQueue(advance);
    let hits;
    try {
      const data = await fetchData("?totals_only=true");
      if (sid !== activeSession || data.id !== sid || busy) return;
      hits = ActivityMetrics.limits(data, limits);
      if (!data.today && (limits.todayCost > 0 || limits.todayTokens > 0)) hits.push("dailyUnavailable");
    } catch (_) { hits = ["offline"]; }
    if (sid !== activeSession || busy) return;
    if (!hits.length) return handleTurnFinishedQueue(true);
    const warning = el("div","ac-summary ac-warn",tr("队列已暂停 · ","Queue paused · ") +
      hits.map(k => k === "dailyUnavailable" ? tr("每日预算需要 Cockpit","Daily limits need Cockpit") : names()[k] || tr("用量暂不可用","Usage unavailable")).join(" / "));
    warning.role = "status";
    warning.append(button(tr("调整预算","Budgets"),()=>open("budget")));
    if (getActiveQueue().length) warning.append(button(tr("继续一条","Continue once"),()=>{
      if (activeSession === sid && !busy && !resumingId) { warning.remove(); handleTurnFinishedQueue(true); }
    }));
    appendTransientNote(warning);
    if (atBottom()) scroll();
  }

  function go(sid) {
    if (!sid || resumingId) return;
    modal.close();
    if (sid !== activeSession) send({type:"resume", id:sid});
    else if (_minimizedApprovals.size) $("inbox-btn").click();
  }
  function tasks(rows) {
    const all = tr("所有项目","All projects");
    const project = select(all,[["",all],...[...new Set(rows.map(r=>r.workspace).filter(Boolean))].map(w=>[w,w])],"",draw);
    const state = select(tr("状态","Status"),[["",tr("全部状态","All states")],["attention",tr("待处理","Needs attention")],
      ...[...new Set(rows.map(r=>r.status).filter(Boolean))].map(s=>[s,statusName(s)])],"",draw);
    const list = el("div"), filters = el("div","ac-controls");
    filters.append(project,state);
    body.append(filters,list);
    function draw() {
      list.replaceChildren();
      for (const r of rows) {
        if (project.value && r.workspace !== project.value) continue;
        if (state.value === "attention" ? !["waiting","unread","alert","error","failed"].includes(r.status) :
            state.value && state.value !== r.status) continue;
        const row = el("article","ac-row");
        row.append(el("small","",statusName(r.kind)+" · "+statusName(r.status)),el("strong","",r.title||r.kind), note(r.workspace||""));
        if (r.detail) row.append(note(r.detail));
        if (r.session_id) row.append(button(tr("打开会话","Open session"),()=>go(r.session_id)));
        if (r.status === "waiting") row.append(button(tr("查看审批","Review"),()=>{
          modal.close();
          const pending = [..._minimizedApprovals.values()].find(a=>a.session_id===r.session_id);
          if (pending) showDiff(pending); else go(r.session_id);
        }));
        list.append(row);
      }
      if (!list.childElementCount) list.append(empty());
    }
    draw();
  }
  function branches(rows) {
    const ids = new Map(rows.map(r=>[r.id,r]));
    const groups = new Map();
    for (const r of rows) {
      const parent = r.branch?.parent;
      if (!parent) continue;
      if (!groups.has(parent)) groups.set(parent,[]);
      groups.get(parent).push(r);
    }
    const title = r => (r.id === activeSession ? "● " : "") + (r.summary || r.id);
    const fork = button(tr("从当前会话分叉","Fork current session"),()=>{ modal.close(); forkActiveSession(); });
    fork.disabled = busy || !ids.has(activeSession);
    body.append(fork);
    if (!groups.size) body.append(note(tr("分叉后会在此显示父子关系。","Fork a session to see its branches.")));
    for (const [parent, children] of groups) {
      const row = el("article","ac-row");
      row.append(ids.has(parent) ? button(title(ids.get(parent)),()=>go(parent)) :
        note(tr("父会话已删除","Parent unavailable")+" · "+parent));
      for (const child of children) {
        const jump = button("↳ #"+child.branch.at+"  "+title(child),()=>go(child.id));
        jump.classList.add("ac-branch");
        row.append(jump);
      }
      body.append(row);
    }
  }
  function summary(r) {
    const checks = r.checks, files = Object.entries(r.files);
    let status = "";
    if (checks.length) {
      status = checks.at(-1).before_edit ? tr("未验证","Unverified") :
        checks.at(-1).ok ? tr("最近检查通过","Last check passed") : tr("最近检查失败","Last check failed");
    } else if (files.length) {
      status = tr("未验证","Unverified");
    }
    const stats = [];
    if (files.length) {
      stats.push(files.length+tr(" 个文件"," files"));
      if (files.every(([,counts])=>counts)) {
        const sum = index => files.reduce((n,[,counts])=>n+counts[index],0);
        stats.push("+"+sum(0)+" −"+sum(1));
      }
    }
    return [...stats,status,ms(r.duration),money(r.cost_usd,r.cost_basis)].filter(Boolean).join(" · ");
  }
  function showSummary(r) {
    if (!r || !(r.checks.length || Object.keys(r.files).length || r.checkpoint)) return;
    const box = el("div","ac-summary",summary(r));
    box.append(button(tr("查看详情","Details"),()=>open("history",r.id)));
    appendTransientNote(box);
  }
  function jumpTool(id) {
    const selector = '[data-tool-use-id="' + CSS.escape(id) + '"]';
    const trace = [...transcript.querySelectorAll(".turn-trace")].find(node =>
      node.toolIds?.has(id) || node.querySelector(selector));
    modal.close();
    if (!trace) {
      showToast(tr("请先加载对应的历史消息","Load the relevant history page first"),{level:"info"});
      return;
    }
    _pauseAutoFollow();
    const focus = () => {
      const head = trace.querySelector(selector+" .head");
      head?.focus({preventScroll:true});
      head?.scrollIntoView({block:"center"});
    };
    if (!trace.open) {
      trace.addEventListener("toggle", focus, {once:true});
      trace.open = true;
    } else focus();
  }
  function timeline(data, selected) {
    if (!data.reports.length) return body.append(empty());
    body.append(note(tr("最近 24 个回合。行数按写入累计，时间相对回合开始。","Last 24 turns. Line counts accumulate across writes. Times are relative to turn start.")));
    const kinds = {model:"等待模型",response:"模型返回",tool_start:"工具开始",tool_result:"工具结束",
      approval:"请求审批",decision:"审批完成",verify:"验证",model_error:"模型错误"};
    for (const r of data.reports) {
      const section = el("details","ac-row");
      section.open = r.id === (selected || data.reports[0].id);
      section.append(el("summary","",formatTime(r.ts)+" · "+statusName(r.status)+" · "+summary(r)),note(r.model+" · "+r.session_id+" / "+r.id.slice(0,8)));
      for (const [path, counts] of Object.entries(r.files)) {
        section.append(el("div","mono",path+"   "+(counts ? "+"+counts[0]+"  −"+counts[1] : "—")));
      }
      if (Object.keys(r.files).length) section.append(button(tr("查看改动","Changes"),()=>{modal.close();openInspector("changes");}));
      if (r.checkpoint) section.append(button(tr("检查点","Checkpoint")+" "+r.checkpoint,async()=>{
        modal.close(); await openSettingsModal("autonomy");
        $("st-auto-cp-list").closest("details").open = true;
        $("st-auto-cp-list").scrollIntoView();
      }));
      for (const c of r.checks) {
        const check = el("details");
        check.append(el("summary","",tr("验证日志","Check log")+" · "+c.name+(c.ok?" ✓":" ×")),
          el("pre","",c.log || tr("无输出","No output")));
        section.append(check);
      }
      const events = r.events.map(e=>[ms(e.ms),e.tool_use_id ?
        button(tr(kinds[e.kind]||e.kind,e.kind)+" ↗",()=>jumpTool(e.tool_use_id)) : tr(kinds[e.kind]||e.kind,e.kind),
        [e.name, e.tool_use_id, e.category, e.failed ? "×" : "", e.approved===false || e.ok===false ? "×" :
          e.approved || e.ok ? "✓" : "", e.ttft_ms!=null ? "TTFT "+ms(e.ttft_ms) : ""].filter(Boolean).join(" · ")]);
      section.append(table([tr("时间","Time"),tr("步骤","Step"),"ID / "+tr("结果","Result")],events));
      if (r.omitted) section.append(note("… +"+r.omitted));
      body.append(section);
      if (selected === r.id) section.scrollIntoView({block:"start"});
    }
  }
  function failure(ev) {
    const labels = {network:["网络中断","Network interruption"], rate_limit:["请求受限","Rate limited"],
      model:["模型不可用","Model unavailable"],auth:["认证失败","Authentication failed"],
      parameters:["参数错误","Invalid parameters"],provider:["服务异常","Provider error"]};
    const label = labels[ev.category];
    const box = el("div","note error",(label ? tr(...label)+" · " : "")+ev.message);
    if (ev.partial) {
      const sid = activeSession;
      const resume = button(tr("仅续写文字","Continue text only"),()=>{
        if (activeSession !== sid || busy || resumingId || ws?.readyState !== 1) return;
        const item = newMessage(tr("请接着上次中断处继续回答，不调用工具。","Continue the interrupted answer without tools."),[]);
        item.textOnly = true;
        resume.disabled = true;
        dispatchPayloadNow(item);
      });
      box.append(resume);
    }
    appendTransientNote(box);
  }
  function init() {
    $("activity-open").onclick = ()=>open();
    $("activity-close").onclick = ()=>modal.close();
    modal.addEventListener("keydown", e=>e.stopPropagation());
  }
  return {init, open, failure, showSummary, afterTurn};
})();
