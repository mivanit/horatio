// Plugin cards in the page (static/plugincards.js), against a small DOM stub.
// Run with: node tests/frontend/plugincards.js (no dependencies).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '..', '..', 'static', name), 'utf8');
// app.js and the files split from it, joined in the page's load order.
const app = ['cards.js', 'processes.js', 'alarms.js', 'poll.js', 'history.js', 'app.js'].map(read).join('\n'), config = read('config.js'), plugin = read('plugincards.js');
function between(source, start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert(a >= 0 && b > a, `source markers: ${start} -> ${end}`);
  return source.slice(a, b);
}

// Elements keep their innerHTML as a string; querySelector answers with one
// stub element per selector, and only when that selector appears in the HTML.
class El {
  constructor(tag = 'div') {
    this.tag = tag; this.dataset = {}; this.style = {}; this.children = []; this.parent = null;
    this.html = ''; this.text = ''; this.className = ''; this.title = ''; this.sub = new Map(); this.classes = new Set();
    this.attributes = {};
    const classes = this.classes;
    this.classList = {
      add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
      toggle: (c, on) => (on ?? !classes.has(c)) ? classes.add(c) : classes.delete(c),
    };
  }
  set innerHTML(value) { this.html = String(value); this.children = []; this.sub = new Map(); }
  get innerHTML() { return this.html + this.children.map(c => c.innerHTML).join(''); }
  set textContent(value) { this.text = String(value); }
  get textContent() { return this.text; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  querySelector(sel) {
    const child = this.children.find(c => sel.startsWith('.') ? c.className.split(' ').includes(sel.slice(1)) : c.tag === sel);
    if (child) return child;
    const found = sel.startsWith('.') ? new RegExp(`class="[^"]*\\b${sel.slice(1)}\\b`).test(this.html)
      : new RegExp(`<${sel}\\b`).test(this.html);
    if (!found) return null;
    if (!this.sub.has(sel)) this.sub.set(sel, new El(sel));
    return this.sub.get(sel);
  }
  querySelectorAll(selector) { return this.children.filter(c => c.dataset.cardId || (selector === '.card' && c.dataset.historyMetric)); }
  appendChild(child) { child.remove(); child.parent = this; this.children.push(child); return child; }
  prepend(child) { child.remove(); child.parent = this; this.children.unshift(child); }
  insertBefore(child, ref) {
    child.parent = this;
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(child); else this.children.splice(at, 0, child);
    return child;
  }
  remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; }
  get nextElementSibling() { const s = this.parent.children; return s[s.indexOf(this) + 1] || null; }
}

function makeContext({ savedOrder = null, configuredOrder = [] } = {}) {
  const grid = new El();
  const savedStorage = savedOrder ? {cardOrder: JSON.stringify(savedOrder)} : {};
  for (const id of ['cpu', 'processes']) { const card = new El(); card.dataset.cardId = id; grid.appendChild(card); }
  const calls = { noData: {}, critical: {}, warning: {}, registered: [], titles: [], unregistered: [], removedHistory: [], charts: 0, destroyed: 0, visibility: 0 };
  class Chart {
    constructor(canvas, cfg) { calls.charts++; this.data = cfg.data; this.options = cfg.options; this.updates = 0; }
    update() { this.updates++; }
    destroy() { calls.destroyed++; }
  }
  const context = vm.createContext({
    console, JSON, Math, Number, String, Object, Array, Set, Map, Date, RegExp,
    calls, grid, Chart, htmlTooltip: config => config, savedStorage, dashboardConfig: {card_order: configuredOrder}, savedHistoryCards: () => ({}),
    document: { querySelector: sel => (sel === '.grid' ? grid : null), createElement: tag => new El(tag),
      querySelectorAll: sel => grid.querySelectorAll(sel.includes('[data-card-id]') ? '.card[data-card-id]' : '.card') },
    lsGet: key => savedStorage[key] ?? null, lsSet: (key, value) => { savedStorage[key] = value; },
    lsRemove: key => { delete savedStorage[key]; },
    updateCache() {}, cardStatus: {}, HISTORY_METRICS: {}, GPU_COLORS: ['#111111', '#222222', '#333333'],
    getCssColor: name => name, withAlpha: (c, a) => c + a, userHiddenCards: new Set(),
    CHART_TOOLTIP: {}, CHART_GRID: {}, CHART_TICK: {}, axisNumber: v => String(v), historyTicks: () => [],
    updateCardNoData: (id, ok) => { calls.noData[id] = ok; },
    updateCardCritical: (id, on) => { calls.critical[id] = !!on; },
    updateCardWarning: (id, value) => { calls.warning[id] = value > 0; },
    applyCardWidth() {}, setPanelOpen() {},
    applyCardVisibility: () => { calls.visibility++; },
    registerCard: el => {
      calls.registered.push(el.dataset.cardId); calls.titles.push(el.querySelector('h2')?.textContent);
      const panel = new El(); panel.className = 'card-info-panel'; panel.hidden = true;
      if (el.dataset.help) { const explanation = new El('p'); explanation.textContent = el.dataset.help; panel.appendChild(explanation); }
      const button = new El('button'); button.className = 'card-info-btn'; button.hidden = !panel.children.length;
      button.setAttribute('aria-expanded', 'false');
      el.appendChild(panel); el.appendChild(button);
    },
    unregisterCard: id => calls.unregistered.push(id),
    historyCards: new Map(),
    removeHistoryCard: id => { calls.removedHistory.push(id); context.historyCards.delete(id); },
  });
  vm.runInContext(between(config, 'function cardKey', '// Panels this browser'), context);
  vm.runInContext(between(app, '  // Capture immutable built-in defaults', '  // Reset card order to default'), context);
  vm.runInContext(between(config, 'function escapeHtml', '// Connection state'), context);
  vm.runInContext(between(app, 'function guard', '// Labels are presentation'), context);
  vm.runInContext(between(config, 'function formatDuration', '// The one badge style') + between(config, 'function formatTimeAgo', 'function updateCacheDisplay'), context);
  vm.runInContext(plugin, context);
  return context;
}

const response = (cards, now = 1000) => ({ ok: true, data: { schema: 1, now, entries: {}, cards } });
const okCard = (changes = {}) => ({
  id: 'nas.q', entry: 'nas', title: 'NAS', plugin: 'nas.sh', interval: 30, history: true, wide: false,
  status: 'ok', detail: null, ts: 990, level: 'ok', level_since: 900, summary: '12 jobs',
  series: { depth: { value: 12, label: 'Queue', unit: 'jobs' }, zero: { value: 0, label: 'Zero', unit: '' },
            gone: { value: null, label: 'Gone', unit: '%' } },
  widgets: [{ type: 'stat', series: 'depth' }, { type: 'stat', series: 'zero' }, { type: 'stat', series: 'gone' }],
  points: { t: [] },
  ...changes,
});
const cardIds = context => context.grid.children.map(c => c.dataset.cardId);
// Top-level consts are not properties of the context: read them as code.
const view = (context, id) => vm.runInContext('pluginCardViews', context).get(id);
const body = (context, id) => view(context, id).el.querySelector('.plugin-card-body').innerHTML;

function testNumbers() {
  const c = makeContext();
  assert.equal(c.pluginCardNumber(0, ''), '0', 'zero is a value');
  assert.equal(c.pluginCardNumber(null, 'jobs'), '--', 'unknown is never 0');
  assert.equal(c.pluginCardNumber(12, 'jobs'), '12 jobs');
  assert.equal(c.pluginCardNumber(71.256, '%'), '71.26%');
  assert.equal(c.pluginCardNumber(20.5, '°C'), '20.5°C');
  assert.equal(c.pluginCardNumber('12', ''), '--', 'a string is not a number');
}

function testPlaceholderThenCardsThenRemoval() {
  const c = makeContext();
  c.applyPluginCards(response([{ id: 'nas', entry: 'nas', title: 'NAS', status: 'pending', history: false, series: {}, widgets: [] }]));
  assert.deepEqual(cardIds(c), ['cpu', 'processes', 'plugin-nas'], 'a new custom card goes after Processes');
  assert(body(c, 'nas').includes('Waiting for first run'));
  assert.equal(c.calls.noData['plugin-nas'], true, 'pending is not a failure');
  assert.deepEqual(c.calls.registered, ['plugin-nas']);
  assert(!c.HISTORY_METRICS['plugin-nas'], 'a placeholder has no history');
  assert.equal(view(c, 'nas').el.querySelector('.history-btn'), null);

  c.applyPluginCards(response([okCard(), okCard({ id: 'nas.r', title: 'Other' })]));
  assert.deepEqual(cardIds(c), ['cpu', 'processes', 'plugin-nas.q', 'plugin-nas.r'], 'the placeholder is replaced; siblings stay together');
  assert.deepEqual(c.calls.unregistered, ['plugin-nas']);
  assert(!('plugin-nas' in c.cardStatus) && 'plugin-nas.q' in c.cardStatus);
  assert.equal(c.HISTORY_METRICS['plugin-nas.q'].sideField, 'plugin_cards');
  assert.deepEqual([...c.calls.titles], ['NAS', 'NAS', 'Other'], 'the toolbar is built after the title is set');
  assert(!view(c, 'nas.q').el.dataset.help, 'plugin cards have no generic explanation');
  assert(view(c, 'nas.q').el.querySelector('.card-info-btn').hidden, 'no Info button without text');
  assert(view(c, 'nas.q').el.querySelector('.history-btn'));

  c.historyCards.set('plugin-nas.r', {metric: 'plugin-nas.r'});
  c.historyCards.set('plugin-nas.r~extra', {metric: 'plugin-nas.r'});
  c.applyPluginCards(response([okCard()]));
  assert.deepEqual(cardIds(c), ['cpu', 'processes', 'plugin-nas.q']);
  assert.deepEqual(c.calls.removedHistory, ['plugin-nas.r', 'plugin-nas.r~extra'], 'all its open history views close first');
  assert(!c.HISTORY_METRICS['plugin-nas.r']);
}

function testPlacementFollowsTheSavedOrder() {
  const c = makeContext({ savedOrder: ['processes', 'plugin-nas.q', 'cpu'] });
  c.applyPluginCards(response([okCard()]));
  assert.deepEqual(cardIds(c), ['processes', 'plugin-nas.q', 'cpu'], 'all cards share the saved order');
  const end = makeContext({ savedOrder: ['cpu', 'processes', 'plugin-nas.q'] });
  end.applyPluginCards(response([okCard()]));
  assert.deepEqual(cardIds(end), ['cpu', 'processes', 'plugin-nas.q'], 'a saved final position stays last');
}

function testResetUsesTheInitialPluginPosition() {
  const c = makeContext({ savedOrder: ['cpu', 'processes', 'plugin-nas.q'], configuredOrder: ['plugin-nas.r', 'processes'] });
  c.addHideButton = () => {};
  c.bindDragHandle = () => {};
  vm.runInContext(between(app, '  globalThis.registerCard =', '  applyCardOrder();\n  applyCardVisibility();'), c);
  c.applyPluginCards(response([okCard(), okCard({ id: 'nas.r' })]));
  assert.deepEqual(Array.from(vm.runInContext('defaultCardOrder', c)), ['cpu', 'processes'], 'built-in defaults never absorb plugin arrival order');
  c.document.getElementById = () => ({});
  c.document.querySelectorAll = () => c.grid.children;
  c.DEFAULT_HISTORY_LENGTH = 60;
  c.resizeHistory = () => {};
  c.resetCardVisibility = () => {};
  c.resetSavedViews = () => {};
  c.charts = new Proxy({}, { get: () => ({ update() {} }) });
  vm.runInContext(between(app, '  function resetCardOrder()', '  // Reset layout button handler'), c);
  c.resetCardOrder();
  assert.deepEqual(cardIds(c), ['plugin-nas.r', 'processes', 'cpu', 'plugin-nas.q'], 'Reset restores the configured default');
  c.applyPluginCards(response([okCard(), okCard({id: 'other.q', entry: 'other'}), okCard({id: 'nas.r'})]));
  assert.deepEqual(cardIds(c), ['plugin-nas.r', 'processes', 'cpu', 'plugin-nas.q', 'plugin-other.q'], 'late plugins obey config after Reset');
}

function testCustomCardsArrivingAfterHistoryStayBeforeIt() {
  const c = makeContext();
  const history = new El();
  history.dataset.historyMetric = 'cpu';
  c.grid.appendChild(history);
  c.applyPluginCards(response([okCard(), okCard({id: 'other.q', entry: 'other'})]));
  assert.deepEqual(c.grid.children.map(c.cardKey), ['cpu', 'processes', 'plugin-nas.q', 'plugin-other.q', 'history:cpu']);
  c.applyPluginCards(response([okCard(), okCard({id: 'nas.r'}), okCard({id: 'other.q', entry: 'other'})]));
  assert.deepEqual(c.grid.children.map(c.cardKey), ['cpu', 'processes', 'plugin-nas.q', 'plugin-nas.r', 'plugin-other.q', 'history:cpu']);
}

function testRowsReadEveryResponse() {
  const c = makeContext();
  const card = rows => okCard({ widgets: [{ type: 'rows', title: 'Workers', rows }] });
  c.applyPluginCards(response([card([{ label: 'Worker', text: 'idle', level: 'ok' }])]));
  const part = view(c, 'nas.q').parts[0];
  assert(!body(c, 'nas.q').includes('text-success'), 'ok row text stays plain');
  c.applyPluginCards(response([card([{ label: 'New worker', text: 'busy', level: 'critical' }, { label: 'Queue', text: '12' }])]));
  assert.equal(view(c, 'nas.q').parts[0], part, 'content changes keep the same DOM part');
  assert(body(c, 'nas.q').includes('busy') && body(c, 'nas.q').includes('New worker'));
  assert(body(c, 'nas.q').includes('svc-down') && body(c, 'nas.q').includes('Queue'));
  assert(body(c, 'nas.q').includes('svc-name text-error') && body(c, 'nas.q').includes('svc-state text-error'));
  assert(!body(c, 'nas.q').includes('idle'));
  c.applyPluginCards(response([card([{ label: 'Worker', text: 'slow', level: 'warning' }])]));
  assert(body(c, 'nas.q').includes('svc-name text-warning') && body(c, 'nas.q').includes('svc-state text-warning'));
  c.applyPluginCards(response([card([])]));
  assert(!body(c, 'nas.q').includes('New worker'), 'removed rows disappear');
}

function testValuesAndEscaping() {
  const c = makeContext();
  const hostile = '<img src=x onerror=alert(1)>';
  c.applyPluginCards(response([okCard({
    title: hostile, summary: hostile,
    series: { depth: { value: 12, label: hostile, unit: 'jobs' }, zero: { value: 0, label: 'Zero', unit: '' }, gone: { value: null, label: 'Gone', unit: '%' } },
    widgets: [{ type: 'stat', series: 'depth' }, { type: 'stat', series: 'zero' }, { type: 'stat', series: 'gone' },
              { type: 'rows', title: hostile, rows: [{ label: hostile, text: hostile, level: 'warning' }, { label: 'x', text: 'y', level: 'bogus' }] },
              { type: 'meter', series: 'gone', max: 100 }, { type: '<script>', series: 'depth' }],
  })]));
  const v = view(c, 'nas.q');
  assert.equal(v.el.querySelector('h2').textContent, hostile, 'the title is text, not HTML');
  assert.equal(v.el.querySelector('.plugin-card-value').textContent, hostile);
  const html = body(c, 'nas.q');
  assert(!html.includes('<img'), html);
  assert(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
  assert(html.includes('>12 jobs<') && html.includes('>0<') && html.includes('>--<'), 'null is --, zero is 0');
  assert.equal(html.split('class="load-values plugin-stats"').length - 1, 1, 'consecutive stats share one row');
  assert(html.includes('svc-dot svc-warn') && !html.includes('bogus'), 'only known levels become classes');
  assert(!html.includes('drive-usage-bar"'), 'no bar for an unknown value');
  assert(!html.includes('script'), 'an unknown widget type is skipped');
}

function testInfoIsPlainTextAndUpdatesWithoutRebuildingThePanel() {
  const c = makeContext(), hostile = '<img src=x onerror=alert(1)> & **help**';
  c.applyPluginCards(response([okCard({ info: hostile })]));
  const panel = view(c, 'nas.q').el.querySelector('.card-info-panel');
  const info = panel.querySelector('.plugin-card-info'), button = view(c, 'nas.q').el.querySelector('.card-info-btn');
  assert.equal(panel.children.length, 1, 'only custom help is shown');
  assert.equal(button.hidden, false);
  assert.equal(info.textContent, hostile, 'plugin help is plain text');
  assert.equal(info.innerHTML, '', 'plugin help never becomes HTML');
  panel.hidden = false;
  c.applyPluginCards(response([okCard({ info: 'Updated explanation' })]));
  assert.equal(panel.querySelector('.plugin-card-info'), info);
  assert.equal(info.textContent, 'Updated explanation');
  assert.equal(panel.hidden, false, 'an open Info panel stays open during refresh');
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  for (const missing of [undefined, null, '']) {
    c.applyPluginCards(response([okCard({ info: 'Help again' })]));
    c.applyPluginCards(response([okCard({ info: missing })]));
    assert.equal(panel.querySelector('.plugin-card-info'), null);
    assert.deepEqual(panel.children, [], 'omitted or empty help removes the explanation');
    assert(button.hidden && panel.hidden, 'an empty panel and its button are hidden');
    assert.equal(button.getAttribute('aria-expanded'), 'false');
  }
  c.applyPluginCards(response([okCard({ info: 'Help returns' })]));
  assert(!button.hidden && panel.hidden, 'returning help is available without reopening the panel');
  assert.equal(c.calls.registered.length, 1, 'changing help does not recreate the card');
}

function testStatesAndLevels() {
  const c = makeContext();
  c.applyPluginCards(response([okCard({ level: 'warning' })]));
  assert.equal(c.calls.warning['plugin-nas.q'], true);
  assert.equal(c.calls.critical['plugin-nas.q'], false);
  c.applyPluginCards(response([okCard({ level: 'critical' })]));
  assert.equal(c.calls.critical['plugin-nas.q'], true);
  c.applyPluginCards(response([okCard({ status: 'error', detail: 'cards[0].level: <bad>', level: null, series: {}, widgets: [] })]));
  assert.equal(c.calls.noData['plugin-nas.q'], false, 'a failed run is no data, counted in Partial');
  assert.equal(c.calls.critical['plugin-nas.q'], false);
  assert(body(c, 'nas.q').includes('cards[0].level: &lt;bad&gt;'));
  c.applyPluginCards({ ok: false, errorType: 'network' });
  assert.equal(c.calls.noData['plugin-nas.q'], false);
  c.applyPluginCards(response([okCard()]));
  c.applyPluginCards({ ok: false, errorType: 'unavailable' });
  assert.equal(c.calls.noData['plugin-nas.q'], true, 'an endpoint this backend lacks is not a failure');
}

function testChartsSurviveValueChangesAndRebuildOnShape() {
  const c = makeContext();
  const chartCard = (points, changes = {}) => okCard({
    series: { rx: { value: 3, label: 'In', unit: 'MB/s' }, tx: { value: 1, label: 'Out', unit: 'MB/s' } },
    widgets: [{ type: 'chart', title: 'Net', series: ['rx', 'tx'], min: 0, max: null }], points, ...changes });
  c.applyPluginCards(response([chartCard({ t: [] })]));
  const part = view(c, 'nas.q').parts[0];
  assert.equal(c.calls.charts, 1);
  assert.equal(part.empty.style.display, '', 'no points yet: "collecting"');
  assert.equal(part.box.style.display, 'none');
  c.applyPluginCards(response([chartCard({ t: [900, 930, 960], series: { rx: [1, null, 3], tx: [0.5, 0.6, 0.7] } })], 1000));
  assert.equal(c.calls.charts, 1, 'a value change keeps the chart');
  assert.deepEqual(part.chart.data.labels, [900000, 930000, 960000]);
  assert.deepEqual(part.chart.data.datasets.map(d => d.data), [[1, null, 3], [0.5, 0.6, 0.7]]);
  assert.equal(part.chart.options.scales.x.max, 1000000);
  assert.equal(part.chart.options.scales.x.min, (1000 - 300) * 1000, 'at least ten intervals wide');
  assert.equal(part.chart.options.scales.y.min, 0);
  assert.equal(part.chart.options.scales.y.title.text, 'MB/s', 'a shared unit titles the axis');
  const radius = part.chart.data.datasets[0].pointRadius;
  assert.equal(radius({ dataset: { data: [null, 5, null] }, dataIndex: 1 }), 2, 'an isolated point is visible');
  assert.equal(radius({ dataset: { data: [4, 5, null] }, dataIndex: 1 }), 0);
  c.applyPluginCards(response([chartCard({ t: [900, 930, 960, 990], series: { rx: [null, null, null, 0.003], tx: [0.5, 0.6, 0.7, 1] } }, {
    series: { rx: { value: 0.003, label: 'Received', unit: 'GB/s' }, tx: { value: 1, label: 'Out', unit: 'MB/s' } },
  })]));
  assert.equal(c.calls.charts, 1, 'metadata refresh keeps the chart');
  assert.equal(part.chart.data.datasets[0].label, 'Received');
  assert.equal(part.chart.data.datasets[0].unit, 'GB/s');
  assert.equal(part.chart.options.scales.y.title.display, false, 'mixed units have no shared axis unit');
  c.applyPluginCards(response([chartCard({ t: [960], series: { rx: [3], tx: [1] } }, {
    widgets: [{ type: 'chart', title: 'Net', series: ['rx'], min: 0, max: null }] })]));
  assert.equal(c.calls.charts, 2, 'a shape change rebuilds');
  assert.equal(c.calls.destroyed, 1, 'and destroys the old chart');
}

function testSeriesNamedTDoesNotReplaceTime() {
  const c = makeContext();
  c.applyPluginCards(response([okCard({
    series: { t: { value: 42, unit: '°C' } },
    widgets: [{ type: 'chart', series: ['t'] }],
    points: { t: [900, 930], series: { t: [null, 42] } },
  })]));
  const chart = view(c, 'nas.q').parts[0].chart;
  assert.deepEqual(chart.data.labels, [900000, 930000]);
  assert.deepEqual(chart.data.datasets[0].data, [null, 42]);
}

function testHistoryDatasets() {
  const c = makeContext();
  const reading = (value, unit = 'jobs', label = 'Queue') => ({ title: 'NAS', observed_at: 1, level: 'ok', series: { depth: { value, label, unit } } });
  const times = [0, 600, 1200, 1800, 2400, 3000, 3600, 4200, 9000, 9600].map(s => s * 1000);
  const values = [
    reading(1), null, reading(2),                  // joined across "no new reading"
    { title: 'NAS', status: 'error', detail: 'timeout' }, reading(3), // broken at the failure
    reading(null), reading(4),                     // broken at an explicit null
    reading(5),                                    // joined
    reading(6),                                    // broken: 4800 s between records (gap 3600 s)
    reading(7, 'items', 'Queue now'),              // a new unit is a new line
  ];
  const before = JSON.stringify(values);
  const sets = c.pluginHistoryDatasets(values, times, 3600 * 1000, 'plugin-nas.q');
  assert.equal(JSON.stringify(values), before, 'records are not mutated');
  assert.equal(sets.length, 2);
  const [jobs, items] = sets;
  assert.deepEqual(jobs.data, [1, null, 2, null, 3, null, 4, 5, 6, null]);
  assert.equal(jobs.label, 'Queue');
  assert.equal(items.label, 'Queue now');
  assert.deepEqual(items.data, [null, null, null, null, null, null, null, null, null, 7]);
  assert.equal(jobs.unitSuffix, ' jobs');
  assert.equal(jobs.sensorKey, JSON.stringify(['plugin-nas.q', 'depth', 'jobs']), 'a hidden line stays hidden across a relabel');
  const style = index => jobs.segment.borderColor({ p1DataIndex: index });
  assert.equal(style(2), undefined, 'joined across an absent record');
  assert.equal(style(4), 'transparent', 'a failure breaks the line');
  assert.equal(style(6), 'transparent', 'an explicit null breaks the line');
  assert.equal(style(7), undefined);
  assert.equal(style(8), 'transparent', 'a recorder gap breaks the line');
  assert.equal(jobs.spanGaps, true);

  const relabel = c.pluginHistoryDatasets([reading(1, 'jobs', 'Old'), reading(2, 'jobs', 'New')], [0, 1], Infinity, 'k');
  assert.equal(relabel[0].label, 'New', 'the newest reading names the line');
  const same = c.pluginHistoryDatasets([{ series: { a: { value: 1, label: 'X', unit: 'MB' }, b: { value: 2, label: 'X', unit: 'GB' } } }], [0], Infinity, 'k');
  // Spread into this realm's array: deepEqual compares prototypes across vm contexts.
  assert.deepEqual([...same].map(d => d.label), ['X (MB)', 'X (GB)'], 'labels are unique on a chart');
  const sameUnit = c.pluginHistoryDatasets([{ series: { a: { value: 1, label: 'X', unit: 'MB' }, b: { value: 2, label: 'X', unit: 'MB' } } }], [0], Infinity, 'k');
  assert.deepEqual(Array.from(sameUnit, d => d.label), ['X (MB) [a]', 'X (MB) [b]'], 'keys distinguish identical labels and units');
}

for (const test of [testNumbers, testPlaceholderThenCardsThenRemoval, testPlacementFollowsTheSavedOrder,
  testResetUsesTheInitialPluginPosition, testCustomCardsArrivingAfterHistoryStayBeforeIt, testRowsReadEveryResponse, testSeriesNamedTDoesNotReplaceTime,
  testValuesAndEscaping, testStatesAndLevels, testInfoIsPlainTextAndUpdatesWithoutRebuildingThePanel,
  testChartsSurviveValueChangesAndRebuildOnShape, testHistoryDatasets]) {
  test();
}
console.log('plugin card tests passed');
