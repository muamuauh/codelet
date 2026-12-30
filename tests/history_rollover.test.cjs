// Run with: node --test tests/history_rollover.test.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const app = fs.readFileSync(path.join(__dirname, '../codelet/web/static/app.js'), 'utf8');

function harness() {
  const handlers = {};
  let clock = new Date(2026, 11, 2, 23, 59, 59);
  let timer;
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [clock.getTime()])); }
  }
  function node() {
    return {
      children: [], classList: { toggle() {} }, addEventListener() {}, remove() {},
      appendChild(child) { return this.insertBefore(child, null); },
      insertBefore(child, before) {
        this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, child);
        return child;
      },
      set innerHTML(_) { this.children = []; },
    };
  }
  const transcript = node();
  const ctx = vm.createContext({
    transcript, Date: Clock, document: { createElement: node, createComment: node,
      addEventListener: (key, fn) => { handlers[key] = fn; } },
    window: { addEventListener: (key, fn) => { handlers[key] = fn; } },
    el: node, currentLang: 'zh', activeSession: 'duty', busy: false,
    historyViewMode: 'day', historySessionMeta: { isManaged: true, totalMessages: 0 },
    historyDays: new Map(), historyDaySession: 'duty', historyOpenDay: null, historyDayTimer: null, historyTurnDay: null,
    setTimeout: (fn, delay) => { timer = { fn, delay }; return 1; },
    clearTimeout: () => { timer = null; }, renderHistoryModeBar() {},
  });
  vm.runInContext(app.slice(app.indexOf('function _parseIsoDate('), app.indexOf('function fmtFullDateTime(')), ctx);
  vm.runInContext(app.slice(app.indexOf('function formatBucketCounts('), app.indexOf('function renderHistoryModeBar(')), ctx);
  return { ctx, transcript, handlers, timer: () => timer,
    advance: () => { clock = new Date(2026, 11, 3, 0, 0, 1); } };
}

test('managed day view folds at midnight and creates today only when there is content', () => {
  const { ctx, transcript, timer, advance } = harness();
  ctx.appendLiveHistory('yesterday', null, 'msg_count');
  assert.equal(transcript.children[0].open, true);
  assert.ok(timer().delay < 2000);
  advance();
  timer().fn();
  assert.equal(transcript.children.length, 1);
  assert.equal(transcript.children[0].open, false);
  ctx.appendLiveHistory('today', null, 'note_count');
  assert.equal(transcript.children[1].open, true);
  assert.equal(ctx.historyDays.get('2026-12-03').body.children[0], 'today');
  const previous = ctx.historyDays.get('2026-12-02');
  previous.det.open = true;
  ctx.appendLiveHistory('late notice', new Date(2026, 11, 2, 23, 59, 58).toISOString(), 'note_count');
  assert.equal(previous.det.open, true); // Manually opened history remains open within the day.
  assert.equal(previous.body.children[1], 'late notice');
});

test('focus catches overnight sleep, but a live turn can finish before folding', () => {
  const { ctx, transcript, handlers, advance } = harness();
  ctx.appendLiveHistory('streaming');
  ctx.busy = true;
  advance();
  handlers.focus();
  assert.equal(transcript.children[0].open, true);
  ctx.busy = false;
  handlers.focus();
  assert.equal(transcript.children[0].open, false);
});

test('resuming a managed session keeps the latest day open and collapses earlier days', async () => {
  const { ctx, transcript, advance } = harness();
  advance();
  const requests = [];
  ctx.document.createDocumentFragment = () => ({ children: [] });
  Object.assign(ctx, {
    historyBucketsGen: 0,
    historyBucketCache: new Map(),
    setBucketCache() {},
    appendHistoryItem() {},
    scroller: { scrollHeight: 0, scrollTop: 0 },
    safe: async (url) => {
      requests.push(url);
      if (url.includes('/buckets')) {
        return {
          is_managed: true,
          total_messages: 2,
          buckets: [
            { key: '2026-12-01', count: 1, msg_count: 1, note_count: 0, start_idx: 0, end_idx: 1 },
            { key: '2026-12-02', count: 1, msg_count: 1, note_count: 0, start_idx: 1, end_idx: 2 },
          ],
        };
      }
      return { messages: [{ role: 'user', text: 'latest' }] };
    },
    current: null, historyLoadedStart: 0, historyHasOlder: false, historyLoadingOlder: false,
    activeMode: 'auto', toggleEmpty() {}, scroll() {},
  });
  vm.runInContext(app.slice(app.indexOf('async function loadBucketedHistory('), app.indexOf('function renderLoadOlderBar(')), ctx);
  await ctx.loadBucketedHistory('duty', 'day');
  assert.equal(transcript.children.length, 2);
  assert.equal(transcript.children[0].open, false); // earlier day collapsed
  assert.equal(transcript.children[1].open, true);  // latest day expanded by default
  assert.equal(requests.length, 2); // buckets + latest day body only (earlier day stays lazy)
});

test('switching sessions or views stops managed day grouping', () => {
  const { ctx, transcript, timer } = harness();
  ctx.appendLiveHistory('duty');
  ctx.resetHistoryDays();
  assert.equal(timer(), null);
  ctx.activeSession = 'ordinary';
  ctx.appendLiveHistory('ordinary');
  assert.equal(transcript.children[1], 'ordinary');
  ctx.activeSession = 'duty';
  ctx.historyViewMode = 'week';
  ctx.resetHistoryDays('duty');
  ctx.appendLiveHistory('week');
  assert.equal(transcript.children[2], 'week');
});

test('cross-midnight assistant reply stays in the prompting user turn day bucket', () => {
  const { ctx, transcript, advance } = harness();
  ctx.busy = true;
  ctx.appendLiveHistory('user_prompt', new Date(2026, 11, 2, 23, 59, 55).toISOString(), 'msg_count', 'user');
  advance(); // 2026-12-03 00:00:01
  ctx.appendLiveHistory('assistant_reply', new Date(2026, 11, 3, 0, 0, 1).toISOString(), 'msg_count', 'assistant');
  // Both prompt and reply belong to 2026-12-02, no orphan reply bucket created for 2026-12-03.
  assert.equal(transcript.children.length, 1);
  assert.deepEqual(ctx.historyDays.get('2026-12-02').body.children, ['user_prompt', 'assistant_reply']);
  // After the turn finishes, yesterday's completed turn folds cleanly and a new day message opens today.
  ctx.busy = false;
  ctx.historyTurnDay = null;
  ctx.syncHistoryDay();
  assert.equal(ctx.historyDays.get('2026-12-02').det.open, false);
  ctx.appendLiveHistory('new_day_msg', new Date(2026, 11, 3, 0, 5, 0).toISOString(), 'msg_count', 'user');
  assert.equal(transcript.children.length, 2);
  assert.equal(ctx.historyDays.get('2026-12-03').det.open, true);
});

test('past-day ordinary session expands the latest day and collapses earlier days', async () => {
  const { ctx, transcript, advance } = harness();
  advance(); // 2026-12-03
  ctx.historySessionMeta = { isManaged: false, multiDay: true, hasPastDay: true, totalMessages: 3 };
  ctx.activeSession = 'past-multi-day';
  ctx.historyViewMode = 'day';
  ctx.document.createDocumentFragment = () => ({ children: [] });
  Object.assign(ctx, {
    historyBucketsGen: 0,
    historyBucketCache: new Map(),
    setBucketCache() {},
    appendHistoryItem() {},
    scroller: { scrollHeight: 0, scrollTop: 0 },
    safe: async (url) => {
      if (url.includes('/buckets')) {
        return {
          is_managed: false,
          total_messages: 3,
          buckets: [
            { key: '2026-11-28', count: 1, msg_count: 1, note_count: 0, start_idx: 0, end_idx: 1 },
            { key: '2026-11-29', count: 2, msg_count: 2, note_count: 0, start_idx: 1, end_idx: 3 },
          ],
        };
      }
      return { messages: [{ role: 'user', text: 'hi' }] };
    },
    current: null, historyLoadedStart: 0, historyHasOlder: false, historyLoadingOlder: false,
    activeMode: 'ask', toggleEmpty() {}, scroll() {},
  });
  vm.runInContext(app.slice(app.indexOf('async function loadBucketedHistory('), app.indexOf('function renderLoadOlderBar(')), ctx);
  await ctx.loadBucketedHistory('past-multi-day', 'day');
  assert.equal(transcript.children.length, 2);
  assert.equal(transcript.children[0].open, false);
  assert.equal(transcript.children[1].open, true);
});

test('appendMsgCostBadge inserts before .msg-acts without NotFoundError when .msg-copy is nested', () => {
  const kids = [];
  const head = {
    children: kids,
    querySelector(sel) {
      if (sel === '.msg-cost') return kids.find((k) => k.cls === 'msg-cost') || null;
      if (sel === ':scope > .msg-acts') return kids.find((k) => k.cls === 'msg-acts') || null;
      if (sel === ':scope > .msg-copy') return kids.find((k) => k.cls === 'msg-copy') || null;
      if (sel === '.msg-copy') return { cls: 'msg-copy', parentNode: acts }; // nested child!
      return null;
    },
    insertBefore(node, ref) {
      const idx = kids.indexOf(ref);
      if (idx === -1) throw new Error('NotFoundError: ref is not a direct child of head');
      node.parentNode = head;
      kids.splice(idx, 0, node);
      return node;
    },
    appendChild(node) {
      node.parentNode = head;
      kids.push(node);
      return node;
    },
  };
  const acts = { cls: 'msg-acts', parentNode: head };
  kids.push({ cls: 'who', parentNode: head }, acts);

  const ctx = vm.createContext({
    currentLang: 'zh',
    el: (tag, cls, text) => ({ tag, cls, text: text || '', title: '' }),
  });
  vm.runInContext(app.slice(app.indexOf('function _insertBeforeMsgActs('), app.indexOf('function finalizeAssistantTurn(')), ctx);
  ctx.appendMsgCostBadge({ head }, 0.025);
  assert.deepEqual(kids.map((k) => k.cls), ['who', 'msg-cost', 'msg-acts']);
});

test('appendTransientNote does not create a fake today bucket on past-day sessions', () => {
  const { ctx, transcript, advance } = harness();
  ctx.appendLiveHistory('yesterday_msg', null, 'msg_count');
  advance(); // 2026-12-03
  ctx.syncHistoryDay();
  assert.equal(transcript.children.length, 1);
  assert.equal(ctx.historyDays.has('2026-12-03'), false);

  // Transient notice (e.g. compacting / compact-done) appends directly to transcript, no fake 2026-12-03 bucket.
  ctx.appendTransientNote('compacting_banner');
  assert.equal(ctx.historyDays.has('2026-12-03'), false);
  assert.equal(transcript.children.length, 2);
  assert.equal(transcript.children[1], 'compacting_banner');

  // Once today has a real message bucket, transient notes go inside today without inflating count.
  ctx.appendLiveHistory('today_real_msg', null, 'msg_count');
  assert.equal(ctx.historyDays.get('2026-12-03').totals.count, 1);
  ctx.appendTransientNote('today_compact_done');
  assert.equal(ctx.historyDays.get('2026-12-03').body.children.at(-1), 'today_compact_done');
  assert.equal(ctx.historyDays.get('2026-12-03').totals.count, 1);
});

test('shortModelName strips vendor prefixes, org paths and noisy suffixes', () => {
  const ctx = vm.createContext({});
  vm.runInContext(app.slice(app.indexOf('function shortModelName('), app.indexOf('function updateModelChip(')), ctx);
  assert.equal(ctx.shortModelName('DeepSeek: DeepSeek V4.1', 'deepseek/deepseek-v4.1'), 'DeepSeek V4.1');
  assert.equal(ctx.shortModelName('Anthropic: Claude Sonnet 4.6', 'anthropic/claude-sonnet-4-6'), 'Claude Sonnet 4.6');
  assert.equal(ctx.shortModelName('', 'moonshotai/kimi-k3'), 'kimi-k3');
  assert.equal(ctx.shortModelName('', 'claude-sonnet-4-5-20250929'), 'claude-sonnet-4-5');
  assert.equal(ctx.shortModelName('OpenAI: GPT-5 (free)', 'openai/gpt-5:free'), 'GPT-5');
});

test('fmtMs formats durations across ms, s, m s, h m and d h without rollover glitches', () => {
  const ctx = vm.createContext({});
  vm.runInContext(app.slice(app.indexOf('function fmtMs('), app.indexOf('const fmtUsd =')), ctx);
  assert.equal(ctx.fmtMs(null), '—');
  assert.equal(ctx.fmtMs(0), '0ms');
  assert.equal(ctx.fmtMs(420), '420ms');
  assert.equal(ctx.fmtMs(999.6), '1.0s');
  assert.equal(ctx.fmtMs(5534), '5.5s');
  assert.equal(ctx.fmtMs(13563), '13.6s');
  assert.equal(ctx.fmtMs(59950), '1m 00s');
  assert.equal(ctx.fmtMs(80406), '1m 20s');
  assert.equal(ctx.fmtMs(241953), '4m 02s');
  assert.equal(ctx.fmtMs(3599500), '1h 00m');
  assert.equal(ctx.fmtMs(5400000), '1h 30m');
  assert.equal(ctx.fmtMs(86370000), '1d 00h');
  assert.equal(ctx.fmtMs(90000000), '1d 01h');
});

test('appendTraceThinking renders collapsed <details> by default and keeps trace open when user expands', () => {
  const mkEl = (tag, cls = '', text = '') => {
    const classes = new Set(cls ? cls.split(/\s+/).filter(Boolean) : []);
    const listeners = new Map();
    const node = {
      tagName: tag.toUpperCase(),
      open: false,
      innerHTML: '',
      textContent: text || '',
      scrollHeight: 100,
      scrollTop: 0,
      clientHeight: 100,
      children: [],
      classList: {
        add: (...xs) => xs.forEach((x) => classes.add(x)),
        remove: (...xs) => xs.forEach((x) => classes.delete(x)),
        contains: (x) => classes.has(x),
      },
      get className() { return [...classes].join(' '); },
      set className(v) {
        classes.clear();
        String(v || '').split(/\s+/).filter(Boolean).forEach((x) => classes.add(x));
      },
      appendChild(child) {
        this.children.push(child);
        if (child && child._isText) this.textContent += child.data;
        return child;
      },
      addEventListener(ev, fn) {
        listeners.set(ev, fn);
      },
      dispatch(ev) {
        const fn = listeners.get(ev);
        if (fn) fn();
      },
    };
    return node;
  };

  let traceUpdates = 0;
  const ctx = vm.createContext({
    currentLang: 'zh',
    SVG_BRAIN: '<svg class="ic"></svg>',
    document: {
      createElement: (tag) => mkEl(tag),
      createTextNode: (data) => ({ _isText: true, data: String(data) }),
    },
    el: (tag, cls, text) => mkEl(tag, cls, text),
    ensureTrace: () => {},
    updateTraceSummary: () => { traceUpdates += 1; },
    fmtDurationMs: (ms) => `${Math.round(ms)}ms`,
    atBottom: () => false,
    scroll: () => {},
    performance: { now: () => 1000 },
    requestAnimationFrame: (fn) => { fn(); return 0; },
    cancelAnimationFrame: () => {},
    setTimeout,
    clearTimeout,
    Date,
  });

  vm.runInContext(
    app.slice(app.indexOf('function formatThinkingPreview('), app.indexOf('function appendToolCard(')),
    ctx,
  );

  const a = {
    finalized: false,
    traceSteps: mkEl('div', 'trace-steps'),
    thinkCount: 0,
    keepTrace: false,
    activeThinkBox: null,
    activeThinkBody: null,
    activeThinkText: '',
    activeThinkStartedAt: 0,
  };

  ctx.appendTraceThinking(a, '第一步检查配置\n', { streaming: true });
  assert.equal(a.traceSteps.children.length, 1);
  const box = a.traceSteps.children[0];
  assert.equal(box.tagName, 'DETAILS');
  assert.equal(box.open, false);
  assert.equal(box.classList.contains('trace-think'), true);
  assert.equal(box.classList.contains('is-streaming'), true);
  assert.equal(box._titleEl.textContent, '正在思考…');

  ctx.appendTraceThinking(a, '第二步定位根因', { streaming: true });
  ctx.finishActiveThinking(a);
  assert.equal(box.open, false);
  assert.equal(box.classList.contains('is-streaming'), false);
  assert.equal(box._titleEl.textContent, '思考过程');
  assert.equal(box.children[1].textContent, '第一步检查配置\n第二步定位根因');
  assert.match(box._previewEl.textContent, /第一步检查配置 第二步定位根因/);
  assert.match(box._metaEl.textContent, /15 字/);
  assert.ok(traceUpdates >= 1);

  // User clicks summary to expand -> keepTrace should become true
  box.open = true;
  box.dispatch('toggle');
  assert.equal(a.keepTrace, true);

  // Non-streaming historical thinking block is also collapsed by default
  ctx.appendTraceThinking(a, '历史思考记录', { streaming: false });
  const histBox = a.traceSteps.children[1];
  assert.equal(histBox.tagName, 'DETAILS');
  assert.equal(histBox.open, false);
  assert.equal(histBox.classList.contains('is-streaming'), false);
  assert.equal(histBox._titleEl.textContent, '思考过程');
});

test('extractReplySuggestion extracts explicit reply cues and confirmation defaults cleanly', () => {
  const ctx = vm.createContext({});
  vm.runInContext(app.slice(app.indexOf('function extractReplySuggestion('), app.indexOf('function _renderGhostUI(')), ctx);

  // Explicit Chinese reply cues (exact phrasing from real sessions)
  assert.equal(
    ctx.extractReplySuggestion('如果你认可这 4 处调整，回复「继续修」我就直接改代码、跑测试并本地提交。'),
    '继续修'
  );
  assert.equal(ctx.extractReplySuggestion('回复『执行』我就开始跑 1→4。'), '执行');
  assert.equal(ctx.extractReplySuggestion('没问题的话回一句 "开干" 就开始。'), '开干');
  // Explicit English reply cues
  assert.equal(ctx.extractReplySuggestion('Reply "proceed" to apply these changes.'), 'proceed');
  // Confirmation questions without explicit cue
  assert.equal(ctx.extractReplySuggestion('要我推送到 `origin/feat/quant-ops-plugin` 吗？'), '推送吧');
  assert.equal(ctx.extractReplySuggestion('需要我现在提交并推送吗？'), '提交并推送吧');
  assert.equal(ctx.extractReplySuggestion('要我把 1+2 改掉并补一条单测吗？'), '确认，按你说的做吧');
  assert.equal(ctx.extractReplySuggestion('要不要我把 2.4.1.2 表格再压缩成一句注释？'), '确认，按你说的做吧');
  // Code blocks and plain statements must NOT trigger ghost suggestions
  assert.equal(ctx.extractReplySuggestion('```txt\n回复「不要提取代码里的词」\n```\n已完成所有修改。'), '');
  assert.equal(ctx.extractReplySuggestion('已推送到远端 origin/main，CI 全部通过。'), '');
});

test('L0/L2 inline prediction helpers match history, advance smoothly, and chunk by word', () => {
  const ctx = vm.createContext({});
  vm.runInContext(
    app.slice(app.indexOf('function matchInputHistoryPrefix('), app.indexOf('function _isCaretAtEnd(')),
    ctx
  );

  // History prefix matching (case-insensitive, skips slash commands and exact-length matches)
  const hist = ['提交并推送到远端吧', 'run pytest on web_search', '/compact'];
  assert.equal(ctx.matchInputHistoryPrefix('提交并', hist), '推送到远端吧');
  assert.equal(ctx.matchInputHistoryPrefix('RUN PY', hist), 'test on web_search');
  assert.equal(ctx.matchInputHistoryPrefix('/com', hist), '');
  assert.equal(ctx.matchInputHistoryPrefix('提', hist), '');

  // Smooth inline suffix advancement when user keeps typing matching chars
  assert.equal(ctx.advanceInlineSuffix('提交并', '推送到远端吧', '提交并推送'), '到远端吧');
  assert.equal(ctx.advanceInlineSuffix('提交并', '推送到远端吧', '提交并改代码'), '');
  assert.equal(ctx.advanceInlineSuffix('提交并', '推送', '提交并推送'), '');

  // Word / phrase chunking for Ctrl+Right partial acceptance
  assert.equal(ctx.takeNextPredictionChunk(' test_web_search.py now'), ' test_web_search.py ');
  assert.equal(ctx.takeNextPredictionChunk('推送到远端吧'), '推送到');
});

test('Plan A center-pane typography stack and live trace 260px auto-scroll contract', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'codelet', 'web', 'static', 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(__dirname, '..', 'codelet', 'web', 'static', 'style.css'), 'utf8');
  assert.match(css, /--sans:\s*"Segoe UI Variable Text",\s*"Segoe UI",\s*"PingFang SC",\s*"Noto Sans SC"/);
  assert.match(css, /--body-fs:\s*15px;/);
  assert.match(css, /--measure-w:\s*clamp\(780px,\s*88cqw,\s*1180px\);/);
  assert.match(css, /\.msg\.user \.body\s*\{\s*align-items:\s*flex-end;/);
  // Regression guard: interactive cards (.uq-card, .pa-card, .plan-review-box, .msg-cp-btn, .att) must never default to order:0 above .turn-trace
  assert.match(css, /\.msg \.body > \*\s*\{\s*order:\s*2;\s*\}/);
  assert.match(css, /\.msg \.turn-trace\s*\{\s*order:\s*1;\s*\}/);
  assert.match(css, /\.msg \.uq-card\s*\{\s*order:\s*2;\s*\}/);
  assert.match(css, /\.msg \.pa-card:not\(\.is-resolved\),\s*\.msg \.plan-review-box,\s*\.msg \.msg-cp-btn,\s*\.msg \.att\s*\{\s*order:\s*4;\s*\}/);
  assert.match(css, /\.msg \.pa-card\.is-resolved\s*\{\s*order:\s*2;\s*\}/);
  assert.match(css, /\.hist-bucket\s*\{\s*border:\s*0;/);
  assert.match(css, /\.turn-trace\.running \.trace-steps\s*\{[^}]*max-height:\s*260px;/);
  assert.match(css, /\.turn-trace \.trace-steps > \*\s*\{\s*flex-shrink:\s*0;/);
  // Regression guard: never nest content-visibility: auto on .tool rows or active/open trace messages
  assert.doesNotMatch(css, /^\.msg\s*\{\s*content-visibility:\s*auto/m);
  assert.doesNotMatch(css, /\.tool\s*\{[^}]*content-visibility:\s*auto/);
  assert.match(css, /\.turn-trace \.tool\s*\{\s*content-visibility:\s*visible;/);
  const actCss = fs.readFileSync(path.join(__dirname, '..', 'codelet', 'web', 'static', 'activity.css'), 'utf8');
  assert.match(actCss, /\.ac-summary\s*\{[^}]*max-width:\s*var\(--measure-w/);
  assert.doesNotMatch(app, /if\s*\(\s*a\.errCount\s*>\s*0\s*\|\|\s*cancelled\s*\)\s*a\.traceEl\.open\s*=\s*true/);
  assert.ok(html.includes('id="chat-search-btn"'));
  assert.ok(html.includes('id="inline-slash-pill"'));
  assert.match(html, /<textarea id="input" rows="1"/);

  // User bubble inline slash command & mention chip renderer
  const uCtx = vm.createContext({});
  vm.runInContext(
    app.slice(app.indexOf('function escHtml('), app.indexOf('function renderInline(')) +
    '\n' +
    app.slice(app.indexOf('function formatUserBubbleHtml('), app.indexOf('function renderUserBubbleText(')),
    uCtx
  );
  const cmdHtml = uCtx.formatUserBubbleHtml('/compact 保留 @server.py <script>alert(1)</script>');
  assert.match(cmdHtml, /<span class="u-cmd-chip mono"><span class="u-cmd-ic">⚡<\/span>\/compact<\/span>/);
  assert.match(cmdHtml, /<span class="u-mention-chip mono">@server\.py<\/span>/);
  assert.doesNotMatch(cmdHtml, /<script>/);
  assert.equal(uCtx.formatUserBubbleHtml('普通消息'), '普通消息');

  const ctx = vm.createContext({ requestAnimationFrame: (fn) => fn() });
  vm.runInContext(
    app.slice(app.indexOf('function _updateTraceScrollCue('), app.indexOf('function ensureTrace(')),
    ctx
  );
  const mkClassList = (init = []) => {
    const s = new Set(init);
    return {
      contains: (c) => s.has(c),
      toggle: (c, force) => { if (force) s.add(c); else s.delete(c); },
    };
  };
  const a = {
    traceEl: { open: true, classList: mkClassList(['turn-trace', 'running']) },
    traceWrap: { classList: mkClassList(['trace-steps-wrap']) },
    traceSteps: { scrollHeight: 520, clientHeight: 260, scrollTop: 0 },
    traceJumpBtn: { classList: mkClassList(['trace-jump-bottom', 'hidden']) },
    _traceUserScrolledUp: false,
  };
  ctx._syncTraceAutoScroll(a);
  assert.equal(a.traceSteps.scrollTop, 520);
  assert.equal(a.traceWrap.classList.contains('has-top-fade'), true);
  assert.equal(a.traceJumpBtn.classList.contains('hidden'), true);

  // Regression guard: a new step increasing scrollHeight before an async scroll event fires
  // must NOT falsely latch _traceUserScrolledUp = true when scrollTop never moved upward.
  a.traceSteps.scrollTop = 260; // clamped real max scrollTop (520 - 260)
  a._traceLastScrollTop = 260;
  a.traceSteps.scrollHeight = 580; // new step added (+60px) before async scroll fires
  a._traceProgScrollUntil = 0;
  ctx._handleTraceScroll(a);
  assert.equal(a._traceUserScrolledUp, false);
  ctx._syncTraceAutoScroll(a);
  assert.equal(a.traceSteps.scrollTop, 580);

  // Genuine upward scroll by user (scrollTop decreases outside programmatic window) pauses auto-follow
  a.traceSteps.scrollTop = 100;
  a._traceProgScrollUntil = 0;
  ctx._handleTraceScroll(a);
  assert.equal(a._traceUserScrolledUp, true);
  ctx._syncTraceAutoScroll(a);
  assert.equal(a.traceSteps.scrollTop, 100);
  assert.equal(a.traceJumpBtn.classList.contains('hidden'), false);
});

test('Plan 2A right-sidebar switcher and in-chat expandable Tasks contract', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'codelet', 'web', 'static', 'index.html'), 'utf8');
  const css = fs.readFileSync(path.join(__dirname, '..', 'codelet', 'web', 'static', 'style.css'), 'utf8');

  // Plan 2A switcher replaces cramped horizontal capsule tab bar
  assert.ok(html.includes('id="insp-switcher-btn"'));
  assert.ok(html.includes('id="insp-switcher-menu"'));
  assert.ok(!html.includes('class="insp-tabs"'));
  assert.ok(!html.includes('data-pane="tasks"'));

  // Tasks moved into main-chat dock above composer; Goals merged into Automation (schedules)
  assert.ok(html.includes('id="tb-head"') && html.includes('id="tb-sheet"') && html.includes('id="tasks-list"'));
  assert.ok(html.includes('id="auto-tab-sched"') && html.includes('id="tasks-tab-goals"') && html.includes('id="tasks-goals-view"'));

  // Plan overflow menu and collapsible git file list exist
  assert.ok(html.includes('id="plan-more-btn"') && html.includes('id="plan-more-menu"'));
  assert.ok(html.includes('id="git-files-toggle"'));

  // Inspector adopts calm unified surface and does not auto-wake removed tasks tab
  assert.match(css, /#inspector\s*\{\s*background:\s*var\(--bg\);/);
  assert.ok(!app.includes('autoWakeInspectorTab("tasks")'));

  // Bucketed history body keeps vertical gap between messages, and thinking preview strips raw markdown
  assert.match(css, /\.hist-bucket-body\s*\{[^}]*display:\s*flex;[^}]*gap:\s*22px;/);
  const ctx = vm.createContext({});
  vm.runInContext(
    app.slice(app.indexOf('function formatThinkingPreview('), app.indexOf('function formatThinkingMeta(')),
    ctx
  );
  assert.equal(
    ctx.formatThinkingPreview('**Identifying Tool Call** check `quant-ops` guard'),
    'Identifying Tool Call check quant-ops guard'
  );

  // Active todo summary prefers full content when activeForm is a terse stub (e.g. "Phase 4")
  const todoCtx = vm.createContext({});
  vm.runInContext(
    app.slice(app.indexOf('function formatActiveTodoSummary('), app.indexOf('function renderTodos(')),
    todoCtx
  );
  assert.equal(
    todoCtx.formatActiveTodoSummary({ content: 'Phase 4：脚本/邮件/调参层支持 live profile', activeForm: 'Phase 4' }),
    'Phase 4：脚本/邮件/调参层支持 live profile'
  );
  assert.equal(
    todoCtx.formatActiveTodoSummary({ content: 'Phase 4：脚本/邮件/调参层支持 live profile', activeForm: '实现 Phase 4' }),
    'Phase 4：脚本/邮件/调参层支持 live profile'
  );
  assert.equal(
    todoCtx.formatActiveTodoSummary({ content: 'Fix auth bug', activeForm: 'Fixing auth bug' }),
    'Fixing auth bug'
  );
});




