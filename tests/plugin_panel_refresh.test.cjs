const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');
const assert = require('node:assert/strict');
const { test } = require('node:test');

const app = readFileSync(join(__dirname, '../codelet/web/static/app.js'), 'utf8');
const source = app.slice(app.indexOf('const pluginPanelParams'), app.indexOf('function syncPluginPanels'));

function setup() {
  const timers = new Map(), frames = [], prefs = new Map();
  let seq = 0;
  const ctx = {
    activeInspectorTab: 'plugin:ops', pluginPanelsMeta: [{ id: 'ops', auto_refresh_seconds: 60 }],
    ws: { readyState: 1 }, document: { hidden: false, addEventListener() {} }, window: { addEventListener() {} },
    localStorage: { getItem: (key) => prefs.get(key) ?? null },
    isInspectorTabVisible: (tab) => tab === ctx.activeInspectorTab,
    setTimeout: (fn, delay) => (timers.set(++seq, { fn, delay }), seq),
    clearTimeout: (id) => timers.delete(id),
    send: (frame) => (frames.push(JSON.parse(JSON.stringify(frame))), true),
  };
  const api = runInNewContext(`${source}\n({requestPluginPanel, schedulePluginPanelRefresh})`, ctx);
  return { api, ctx, frames, prefs, timers, tick() {
    const [id, timer] = timers.entries().next().value;
    timers.delete(id);
    timer.fn();
  } };
}

test('periodic and manual renders preserve selection, not action params', () => {
  const { api, frames, timers, tick } = setup();
  api.requestPluginPanel('ops', { selected: 'x' });
  api.requestPluginPanel('ops', { action: 'run' }, { ephemeral: true });
  assert.equal(timers.size, 1);
  assert.equal([...timers.values()][0].delay, 60000);
  tick();
  api.requestPluginPanel('ops');
  assert.deepEqual(frames.map((f) => f.params), [
    { selected: 'x' }, { selected: 'x', action: 'run' }, { selected: 'x' }, { selected: 'x' },
  ]);
});

test('off allows manual refresh; folded, hidden and disconnected panels do not poll', () => {
  const { api, ctx, frames, prefs, timers, tick } = setup();
  prefs.set('codelet_panel_refresh:ops', '0');
  api.requestPluginPanel('ops');
  assert.equal(frames.length, 1);
  assert.equal(timers.size, 0);
  prefs.set('codelet_panel_refresh:ops', '30');
  api.schedulePluginPanelRefresh();
  assert.equal([...timers.values()][0].delay, 30000);
  ctx.document.hidden = true;
  tick();
  assert.equal(frames.length, 1);
  ctx.document.hidden = false;
  ctx.activeInspectorTab = 'cockpit';
  api.schedulePluginPanelRefresh();
  assert.equal(timers.size, 0);
  ctx.activeInspectorTab = 'plugin:ops';
  ctx.ws.readyState = 0;
  api.schedulePluginPanelRefresh();
  assert.equal(timers.size, 0);
});

test('header title deduplicates plugin/title and refresh options use compact labels', () => {
  const helperSrc = app.slice(app.indexOf('function formatPluginPanelHeaderTitle'), app.indexOf('function syncPluginPanels'));
  const api = runInNewContext(`${helperSrc}\n({formatPluginPanelHeaderTitle, formatPluginRefreshOption})`, { currentLang: 'zh' });
  assert.equal(api.formatPluginPanelHeaderTitle({ plugin: 'quant-ops', title: 'Quant Ops', id: 'quant-ops' }), 'Quant Ops');
  assert.equal(api.formatPluginPanelHeaderTitle({ plugin: 'other', title: 'Monitor', id: 'mon' }), 'other · Monitor');
  assert.equal(api.formatPluginRefreshOption(0), '手动');
  assert.equal(api.formatPluginRefreshOption(30), '30s');
  assert.equal(api.formatPluginRefreshOption(60), '1m');
  assert.equal(api.formatPluginRefreshOption(300), '5m');
});

test('overview renders sections before collapsible index lists and keeps markdown detail order', () => {
  const fnIdx = app.indexOf('function renderPluginPanelData(ev)');
  const fnEnd = app.indexOf('$("toggle-inspector")', fnIdx);
  assert.ok(fnIdx > 0 && fnEnd > fnIdx);
  const body = app.slice(fnIdx, fnEnd);
  assert.ok(body.includes('const hasMarkdown = typeof ev.markdown === "string" && ev.markdown.length > 0;'));
  assert.match(body, /renderSections\(\);\s+renderItemSpecs\(\);/);
  assert.ok(body.includes('pl-row-sub') && body.includes('pl-row-acts'));
});

test('plugin panel supports secondary tabs, compact status bar, overflow menu, filter chips, scroll preservation and reader modal', () => {
  const fnIdx = app.indexOf('function renderPluginPanelData(ev)');
  const fnEnd = app.indexOf('$("toggle-inspector")', fnIdx);
  const body = app.slice(fnIdx, fnEnd);
  assert.ok(body.includes('pluginPanelLastHash.get(pid) === payloadHash'), 'skips rebuild on identical payload');
  assert.ok(body.includes('paneRoot.scrollTop = viewChanged ? 0 : prevScrollTop'), 'preserves scroll position across polling refreshes');
  assert.ok(body.includes('topBar.classList.add("has-tabs")'), 'mounts secondary tabs into top header bar');
  assert.ok(body.includes('pl-status-bar'), 'renders compact status_bar primitive');
  assert.ok(body.includes('pl-more-menu'), 'groups overflow actions into More menu');
  assert.ok(body.includes('pl-filter-bar') && body.includes('pl-chip'), 'supports client-side filter chips');
  assert.ok(body.includes('openMarkdownReader'), 'wires Expand button to full-width reader modal');
  assert.ok(app.includes('$("insp-expand-btn")') && app.includes('MAX_INSP_W = 920'), 'supports wide inspector toggle and wider resize cap');
});

test('plugin panel supports native charts, subtabs, clickable status bar, primary overflow and info badge', () => {
  const fnIdx = app.indexOf('function renderPluginPanelData(ev)');
  const fnEnd = app.indexOf('$("toggle-inspector")', fnIdx);
  const body = app.slice(fnIdx, fnEnd);
  assert.ok(body.includes('pl-subtabs') && body.includes('pl-subtab-btn'), 'supports segmented subtabs');
  assert.ok(body.includes('sbClickable') && body.includes('sb.params'), 'supports clickable status_bar');
  assert.ok(body.includes('pl-chart') && body.includes('pl-ch-plot') && body.includes('pl-ch-zero'), 'supports native bar & diverging charts');
  assert.ok(body.includes('act.style === "primary" ? " primary"'), 'supports primary overflow items');
  assert.ok(body.includes('it.badge === "running"'), 'supports running/info badge');
});
