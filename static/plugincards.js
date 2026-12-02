// Plugin cards (plugins/README.md): cards made at run time from /api/plugin-cards.
// The server owns what a card holds (values, level, live chart window); this file
// only draws it. Loaded after charts.js and before cards.js; nothing here runs at
// load. Calls into later files (app.js's registerCard, poll.js's guard, ...)
// happen once polling starts.

// A full card id is "<entry>.<card>"; a placeholder (no good run yet) is "<entry>".
const PLUGIN_CARD_ID_RE = /^[a-z0-9][a-z0-9_-]{0,31}(\.[a-z0-9][a-z0-9_-]{0,31})?$/;
const PLUGIN_CARD_DOT = { ok: 'svc-up', warning: 'svc-warn', critical: 'svc-down' };
const PLUGIN_CARD_TEXT = { ok: 'text-success', warning: 'text-warning', critical: 'text-error' };
const PLUGIN_CARD_BAR = { ok: '--color-success', warning: '--color-warning', critical: '--color-error' };
// Traces stay apart without colour (the print theme draws most of them black).
const PLUGIN_CARD_DASHES = [[], [6, 3], [2, 2], [8, 3, 2, 3], [12, 4], [4, 4], [1, 3], [10, 2, 2, 2]];
// Full card id -> { el, shape, parts, entry }.
const pluginCardViews = new Map();
// The server's clock at the last response, to age the cards' "ago".
let pluginCardsClock = null;

function pluginCardDomId(fullId) { return 'plugin-' + fullId; }
function pluginCardLookup(table, key) {
  return typeof key === 'string' && Object.hasOwn(table, key) ? table[key] : null;
}

// One number format for every widget: up to 2 decimals; the unit after a space
// unless it starts with % or °. Unknown is "--", never 0.
function pluginCardNumber(value, unit) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '--';
  const text = value.toLocaleString(undefined, { maximumFractionDigits: 2 });
  if (!unit) return text;
  return /^[%°]/.test(unit) ? text + unit : text + ' ' + unit;
}

function pluginCardAgeText(ts) {
  if (!Number.isFinite(ts) || !pluginCardsClock) return '';
  const now = pluginCardsClock.now + (Date.now() - pluginCardsClock.at) / 1000;
  return formatAgeSeconds(now - ts);
}

// /api/plugin-cards on the fast loop (fetchDataOnce).
function applyPluginCards(result) {
  if (result.ok && Array.isArray(result.data?.cards)) {
    if (!result.cached) updateCache('pluginCards', result.data);
    pluginCardsClock = { now: Number(result.data.now) || Date.now() / 1000, at: Date.now() };
    const cards = result.data.cards.filter(card => typeof card?.id === 'string' && PLUGIN_CARD_ID_RE.test(card.id));
    reconcilePluginCards(cards);
    for (const card of cards) guard(pluginCardDomId(card.id), () => renderPluginCard(card));
  } else if (result.errorType !== 'unavailable') {
    for (const id of pluginCardViews.keys()) {
      updateCardCritical(pluginCardDomId(id), false);
      updateCardNoData(pluginCardDomId(id), false);
    }
  }
}

// Where a new card goes, as the card to insert it before (null: at the end).
// Its place in the saved order when it has one; else after its entry's other
// cards; else after the built-in cards and before any history cards.
function pluginCardPlacement(grid, domId, entry, savedOrder) {
  const present = new Map(Array.from(grid.querySelectorAll('.card[data-card-id]')).map(card => [card.dataset.cardId, card]));
  const at = Array.isArray(savedOrder) ? savedOrder.indexOf(domId) : -1;
  if (at >= 0) {
    // Open history cards count too: the saved order may put one right after this card.
    const placed = new Map(Array.from(grid.querySelectorAll('.card')).map(card => [cardKey(card), card]));
    for (const id of savedOrder.slice(at + 1)) if (placed.has(id)) return placed.get(id);
    return null;
  }
  const siblings = Array.from(present.values()).filter(card => card.dataset.pluginEntry === entry);
  if (siblings.length) return siblings[siblings.length - 1].nextElementSibling;
  return Array.from(grid.querySelectorAll('.card')).find(card => card.dataset.historyMetric) || null;
}

function pluginCardSavedOrder() {
  try {
    const order = JSON.parse(lsGet('cardOrder'));
    return Array.isArray(order) ? order : [];
  } catch (e) {
    return [];
  }
}

// The one way cards come to exist and go: on every response, add the new ones,
// then remove the ones no longer listed.
function reconcilePluginCards(cards) {
  const grid = document.querySelector('.grid');
  if (!grid) return;
  const wanted = new Set(cards.map(card => card.id));
  let changed = false;
  for (const card of cards) {
    if (pluginCardViews.has(card.id)) continue;
    const el = pluginCardShell(card);
    grid.insertBefore(el, pluginCardPlacement(grid, el.dataset.cardId, String(card.entry), pluginCardSavedOrder()));
    pluginCardViews.set(card.id, { el, shape: null, parts: [], entry: String(card.entry) });
    cardStatus[el.dataset.cardId] = { ok: true, lastSuccess: Date.now() };
    if (card.history === true && card.id.includes('.')) {
      HISTORY_METRICS[el.dataset.cardId] = { name: String(card.title || card.id), color: GPU_COLORS[0], unit: '',
        perDevice: true, seriesDict: true, sideField: 'plugin_cards' };
    }
    if (typeof registerCard === 'function') registerCard(el);
    changed = true;
  }
  for (const id of Array.from(pluginCardViews.keys())) {
    if (!wanted.has(id)) { removePluginCard(id); changed = true; }
  }
  if (changed) applyCardVisibility();
  // A history card saved open for a card that has just arrived reopens now.
  if (changed && typeof restoreHistoryCards === 'function') restoreHistoryCards();
}

function removePluginCard(id) {
  const view = pluginCardViews.get(id);
  if (!view) return;
  const domId = pluginCardDomId(id);
  // All of its views go first: each reads HISTORY_METRICS on every refresh.
  if (typeof historyCards !== 'undefined') for (const [viewId, entry] of historyCards) {
    if (entry.metric === domId) removeHistoryCard(viewId);
  }
  delete HISTORY_METRICS[domId];
  pluginCardDestroyCharts(view);
  view.el.remove();
  pluginCardViews.delete(id);
  delete cardStatus[domId];
  userHiddenCards.delete(domId);
  if (typeof unregisterCard === 'function') unregisterCard(domId);
}

// The card's frame, like the Services card's header. Nothing from the plugin is
// put in as HTML: the title is set as text on every update.
function pluginCardShell(card) {
  const domId = pluginCardDomId(card.id);
  const el = document.createElement('div');
  el.className = 'card plugin-card';
  el.dataset.cardId = domId;
  el.dataset.pluginEntry = String(card.entry);
  // The ⓘ panel (setupCardControls): which script makes the card and how often.
  const every = Number(card.interval) > 0 ? `every ${Number(card.interval)} s` : 'on a schedule';
  el.dataset.help = `A plugin card: the server runs plugins/${card.plugin} ${every} and draws what it prints. ` +
    (card.history === true ? 'Its values are kept in history (H). ' : '') +
    `If a run fails, the card shows why; /api/plugin-cards has the full report under entries.${card.entry}.failure.`;
  const history = card.history === true && card.id.includes('.')
    ? `<button class="history-btn" data-history-metric="${escapeHtml(domId)}" aria-label="History">H</button>` : '';
  el.innerHTML = '<div class="drag-handle"></div><div class="card-header"><h2></h2>' + history +
    '<span class="value plugin-card-value">--</span><span class="snapshot-time"></span><div class="cache-info"><span class="cache-time"></span></div></div>' +
    '<div class="info-content plugin-card-body"></div>';
  // The title is there before registerCard builds the toolbar, which names its
  // buttons after it ("Close NAS", not "Close Card").
  el.querySelector('h2').textContent = String(card.title || card.id);
  return el;
}

function pluginCardDestroyCharts(view) {
  for (const part of view.parts) part.chart?.destroy();
  view.parts = [];
}

// What decides the body's skeleton: a value change rewrites text, a shape
// change rebuilds (and the charts with it).
function pluginCardShape(card) {
  return JSON.stringify((card.widgets || []).map(w => [w?.type, w?.series, w?.title, w?.min, w?.max]));
}

function renderPluginCard(card) {
  const view = pluginCardViews.get(card.id);
  if (!view) return;
  const domId = pluginCardDomId(card.id);
  const el = view.el;
  const panel = el.querySelector('.card-info-panel');
  if (panel) {
    let info = panel.querySelector('.plugin-card-info');
    if (card.info) {
      if (!info) {
        info = document.createElement('p');
        info.className = 'plugin-card-info';
        panel.prepend(info);
      }
      info.textContent = card.info;
    } else info?.remove();
  }
  const title = String(card.title || card.id);
  el.querySelector('h2').textContent = title;
  el.classList.toggle('card-full-width', card.wide === true);
  applyCardWidth(el);
  const historyBtn = el.querySelector('.history-btn');
  if (historyBtn) historyBtn.title = `Show ${title} history`;
  if (HISTORY_METRICS[domId]) HISTORY_METRICS[domId].name = title;
  el.querySelector('.snapshot-time').textContent = pluginCardAgeText(card.ts);
  const valueEl = el.querySelector('.plugin-card-value');
  const body = el.querySelector('.plugin-card-body');

  if (card.status === 'ok') {
    const level = pluginCardLookup(PLUGIN_CARD_TEXT, card.level) ? card.level : 'ok';
    valueEl.textContent = card.summary || level;
    valueEl.title = card.summary || '';
    valueEl.className = 'value plugin-card-value ' + PLUGIN_CARD_TEXT[level];
    updateCardNoData(domId, true);
    updateCardCritical(domId, level === 'critical');
    updateCardWarning(domId, level === 'warning' ? 1 : 0, 0);
    pluginCardBody(view, body, card);
    return;
  }
  pluginCardDestroyCharts(view);
  view.shape = null;
  updateCardCritical(domId, false);
  if (card.status === 'pending') {
    valueEl.textContent = '--';
    valueEl.className = 'value plugin-card-value';
    body.innerHTML = '<div class="info-item plugin-card-muted">Waiting for first run…</div>';
    updateCardNoData(domId, true);
    updateCardWarning(domId, 0, 0);
    return;
  }
  valueEl.textContent = 'error';
  valueEl.title = card.detail || '';
  valueEl.className = 'value plugin-card-value text-error';
  body.innerHTML = `<div class="info-item text-error plugin-card-error">${escapeHtml(card.detail || 'failed')}</div>`;
  updateCardNoData(domId, false);
}

// The body: one part per widget (consecutive stats share one), rebuilt only
// when the shape changes. Stats, meters and rows are rewritten on every
// update; a chart's canvas is made once and its data replaced.
function pluginCardBody(view, body, card) {
  const series = card.series && typeof card.series === 'object' ? card.series : {};
  const widgets = Array.isArray(card.widgets) ? card.widgets : [];
  const shape = pluginCardShape(card);
  if (view.shape !== shape) {
    pluginCardDestroyCharts(view);
    body.innerHTML = '';
    for (const [index, widget] of widgets.entries()) {
      const type = pluginCardLookup({ stat: 1, meter: 1, chart: 1, rows: 1 }, widget?.type) ? widget.type : null;
      if (!type) continue;
      const last = view.parts[view.parts.length - 1];
      if (type === 'stat' && last?.type === 'stat') { last.indexes.push(index); continue; }
      const el = document.createElement('div');
      el.className = 'plugin-widget plugin-widget-' + type;
      body.appendChild(el);
      const part = { type, el, indexes: [index], chart: null };
      if (type === 'chart') pluginCardChartPart(part, widget, card);
      view.parts.push(part);
    }
    if (!view.parts.length) body.innerHTML = `<div class="info-item plugin-card-muted">${card.summary ? '' : 'No values'}</div>`;
    view.shape = shape;
  }
  for (const part of view.parts) {
    if (part.type === 'stat') {
      part.el.innerHTML = '<div class="load-values plugin-stats">' + part.indexes.map(index => {
        const w = widgets[index];
        const s = pluginCardLookup(series, w.series) || {};
        return `<div class="load-item"><span class="load-label">${escapeHtml(s.label ?? w.series)}</span>` +
          `<span class="load-num">${escapeHtml(pluginCardNumber(s.value, s.unit))}</span></div>`;
      }).join('') + '</div>';
    } else if (part.type === 'meter') {
      const w = widgets[part.indexes[0]], s = pluginCardLookup(series, w.series) || {};
      const top = Number.isFinite(w.max) && w.max > 0 ? w.max : 100;
      const known = typeof s.value === 'number' && Number.isFinite(s.value);
      const percent = known ? Math.max(0, Math.min(100, s.value / top * 100)) : null;
      const color = getCssColor(PLUGIN_CARD_BAR[pluginCardLookup(PLUGIN_CARD_BAR, card.level) ? card.level : 'ok']);
      part.el.innerHTML = `<div class="drive-usage-item"><div class="drive-usage-header"><span>${escapeHtml(s.label ?? w.series)}</span>` +
        `<span>${escapeHtml(pluginCardNumber(s.value, s.unit))}</span></div>` +
        (percent == null ? '' : `<div class="drive-usage-bar-container"><div class="drive-usage-bar" style="width: ${percent.toFixed(1)}%; background: ${escapeHtml(color)};"></div></div>`) +
        '</div>';
    } else if (part.type === 'rows') {
      const w = widgets[part.indexes[0]];
      const rows = Array.isArray(w.rows) ? w.rows : [];
      part.el.innerHTML = (w.title ? `<div class="plugin-widget-title">${escapeHtml(w.title)}</div>` : '') +
        '<div class="svc-table svc-cols-2">' + rows.map(row => {
          const dot = pluginCardLookup(PLUGIN_CARD_DOT, row?.level);
          const color = row?.level === 'critical' ? 'text-error' : row?.level === 'warning' ? 'text-warning' : '';
          return `<span class="svc-name ${color}">${dot ? `<span class="svc-dot ${dot}"></span>` : ''}${escapeHtml(row?.label)}</span>` +
            `<span class="svc-state ${color}" title="${escapeHtml(row?.text)}">${escapeHtml(row?.text)}</span>`;
        }).join('') + '</div>';
    } else if (part.type === 'chart') {
      pluginCardChartUpdate(part, card);
    }
  }
}

function pluginCardChartPart(part, widget, card) {
  part.el.innerHTML = (widget.title ? `<div class="plugin-widget-title">${escapeHtml(widget.title)}</div>` : '') +
    '<div class="info-item plugin-card-muted plugin-chart-empty">collecting…</div><div class="chart-container plugin-chart"><canvas></canvas></div>';
  part.empty = part.el.querySelector('.plugin-chart-empty');
  part.box = part.el.querySelector('.plugin-chart');
  part.chart = new Chart(part.el.querySelector('canvas'), pluginCardChartConfig(widget, card));
}

// A live chart: a time x axis over the server's window, one trace per series.
function pluginCardChartConfig(widget, card) {
  const keys = Array.isArray(widget.series) ? widget.series : [];
  const series = card.series || {};
  const units = new Set(keys.map(k => pluginCardLookup(series, k)?.unit || ''));
  const unit = units.size === 1 ? [...units][0] : '';
  const datasets = keys.map((key, i) => {
    const color = GPU_COLORS[i % GPU_COLORS.length];
    const s = pluginCardLookup(series, key) || {};
    return {
      label: String(s.label ?? key), seriesKey: key, unit: s.unit || '', data: [],
      borderColor: color, backgroundColor: withAlpha(color, '20'), borderDash: PLUGIN_CARD_DASHES[i % PLUGIN_CARD_DASHES.length],
      fill: false, tension: 0, borderWidth: 2, spanGaps: false, pointHoverRadius: 4,
      // A point with no neighbour would draw nothing without a marker.
      pointRadius: ctx => {
        const d = ctx.dataset.data, i = ctx.dataIndex;
        return d[i] != null && d[i - 1] == null && d[i + 1] == null ? 2 : 0;
      },
    };
  });
  let xTicks = [];
  return {
    type: 'line',
    data: { labels: [], datasets },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: keys.length > 1, position: 'top', labels: { color: CHART_TICK.color, boxWidth: 12 } },
        tooltip: { ...CHART_TOOLTIP, filter: item => item.parsed.y != null, callbacks: {
          title: items => new Date(items[0].parsed.x).toLocaleString(),
          label: ctx => `${ctx.dataset.label}: ${pluginCardNumber(ctx.parsed.y, ctx.dataset.unit)}`,
        } },
      },
      scales: {
        x: {
          type: 'time', offset: false, time: { unit: 'hour' },
          ticks: { ...CHART_TICK, maxRotation: 0, autoSkip: false, callback: (value, i) => xTicks[i]?.label },
          afterBuildTicks: scale => {
            xTicks = historyTicks(scale.min, scale.max, scale.width);
            scale.ticks = xTicks.map(tick => ({ value: tick.value }));
          },
          grid: CHART_GRID,
        },
        // Not makeYAxis: that fixes min at 0, and a plugin's values may go below.
        y: {
          display: true,
          ...(Number.isFinite(widget.min) && { min: widget.min }),
          ...(Number.isFinite(widget.max) && { max: widget.max }),
          ticks: { ...CHART_TICK, callback: axisNumber },
          title: { display: !!unit, text: unit, color: CHART_TICK.color },
          grid: CHART_GRID, border: { display: false },
        },
      },
    },
  };
}

// The points come from the server as aligned columns; the page keeps none.
function pluginCardChartUpdate(part, card) {
  const points = card.points && typeof card.points === 'object' ? card.points : {};
  const times = Array.isArray(points.t) ? points.t.filter(Number.isFinite) : [];
  const has = times.length > 0;
  part.empty.style.display = has ? 'none' : '';
  part.box.style.display = has ? '' : 'none';
  if (!has) return;
  const chart = part.chart;
  chart.data.labels = times.map(t => t * 1000);
  for (const ds of chart.data.datasets) {
    const s = pluginCardLookup(card.series || {}, ds.seriesKey) || {};
    ds.label = String(s.label ?? ds.seriesKey);
    ds.unit = s.unit || '';
    const column = pluginCardLookup(points.series || {}, ds.seriesKey) || [];
    ds.data = times.map((_, i) => (typeof column[i] === 'number' && Number.isFinite(column[i]) ? column[i] : null));
  }
  const units = new Set(chart.data.datasets.map(ds => ds.unit));
  const unit = units.size === 1 ? [...units][0] : '';
  chart.options.scales.y.title.text = unit;
  chart.options.scales.y.title.display = !!unit;
  const now = (pluginCardsClock?.now ?? times[times.length - 1]);
  const interval = Number(card.interval) > 0 ? Number(card.interval) : 60;
  const max = Math.max(now, times[times.length - 1]);
  const min = Math.min(times[0], max - 10 * interval);
  chart.options.scales.x.min = min * 1000;
  chart.options.scales.x.max = max * 1000;
  chart.options.scales.x.time.unit = max - min > 48 * 3600 ? 'day' : 'hour';
  chart.update('none');
}

// History chart datasets for a plugin card (createHistoryChart's seriesDict
// branch). `values` holds each record's entry for this card: a reading
// ({series}), a failure ({status}) or null (no new reading). A line is one
// series in one unit, labelled from its newest reading. It joins across
// records with no new reading and breaks at a failure, at a reading that lacks
// it or holds null, and across a recorder gap (gapMs between two records).
function pluginHistoryDatasets(values, labels, gapMs, cardKey = '') {
  const lines = new Map();
  values.forEach(v => {
    if (!v || typeof v.series !== 'object' || v.series === null) return;
    for (const [key, s] of Object.entries(v.series)) {
      const unit = typeof s?.unit === 'string' ? s.unit : '';
      const id = JSON.stringify([key, unit]);
      const line = lines.get(id) || { key, unit, label: key };
      if (typeof s?.label === 'string' && s.label) line.label = s.label;
      lines.set(id, line);
    }
  });
  const reading = (v, key, unit) => {
    const s = v && typeof v.series === 'object' && v.series !== null && Object.hasOwn(v.series, key) ? v.series[key] : null;
    return s && (typeof s.unit === 'string' ? s.unit : '') === unit && typeof s.value === 'number' && Number.isFinite(s.value) ? s.value : null;
  };
  const counts = new Map();
  for (const line of lines.values()) counts.set(line.label, (counts.get(line.label) || 0) + 1);
  const labelsWithUnits = new Map();
  for (const line of lines.values()) {
    const label = counts.get(line.label) > 1 ? `${line.label} (${line.unit || line.key})` : line.label;
    line.displayLabel = label;
    labelsWithUnits.set(label, (labelsWithUnits.get(label) || 0) + 1);
  }
  const datasets = [];
  let i = 0;
  for (const line of lines.values()) {
    const data = values.map(v => reading(v, line.key, line.unit));
    if (!data.some(x => x != null)) continue;
    const joined = data.map(() => false);
    let last = -1;
    for (let b = 0; b < data.length; b++) {
      if (data[b] == null) continue;
      if (last >= 0) {
        let ok = true;
        for (let j = last + 1; j < b && ok; j++) {
          const v = values[j];
          if (v && (v.status != null || v.series != null)) ok = false;
        }
        for (let j = last; j < b && ok; j++) if (labels[j + 1] - labels[j] > gapMs) ok = false;
        joined[b] = ok;
      }
      last = b;
    }
    const color = GPU_COLORS[i % GPU_COLORS.length];
    const label = labelsWithUnits.get(line.displayLabel) > 1 ? `${line.displayLabel} [${line.key}]` : line.displayLabel;
    const gap = ctx => (joined[ctx.p1DataIndex] ? undefined : 'transparent');
    datasets.push({
      label, data, sensorKey: JSON.stringify([cardKey, line.key, line.unit]),
      borderColor: color, backgroundColor: 'transparent', spanGaps: true,
      segment: { borderColor: gap, backgroundColor: gap },
      unitSuffix: line.unit ? (/^[%°]/.test(line.unit) ? line.unit : ' ' + line.unit) : '', decimals: 2,
    });
    i++;
  }
  return datasets;
}
