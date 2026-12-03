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
