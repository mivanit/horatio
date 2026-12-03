// Page wiring, loaded last: startup, the toolbar selectors, card drag and
// visibility, manual refresh, and the version footer. The files before it
// only define things; startup runs here, once all of them have loaded.

// Startup may finish after Pause or Reconnect. Keep one timer per polling loop.
function startPolling() {
  if (!dashboardReady || !isConnected) return;
  // A hidden tab does not poll (see the visibilitychange handler).
  if (typeof document !== 'undefined' && document.hidden) return;
  if (pollingInterval === null) pollingInterval = setInterval(fetchData, pollInterval);
  if (slowPollingInterval === null) slowPollingInterval = setInterval(fetchSlowData, SLOW_POLL_INTERVAL);
}

// Toggle connection (pause/resume polling)
function toggleConnection() {
  const btn = document.getElementById('toggle-btn');
  const statusEl = document.getElementById('status');
  const statusText = statusEl.querySelector('.status-text');
  const spinner = statusEl.querySelector('.spinner');

  if (isConnected) {
    // Disconnect - stop polling
    clearInterval(pollingInterval);
    clearInterval(slowPollingInterval);
    pollingInterval = null;
    slowPollingInterval = null;
    disconnectTime = Date.now();
    isConnected = false;
    btn.textContent = 'Reconnect';
    btn.classList.add('disconnected');
    statusText.textContent = 'Paused';
    statusText.style.color = COLORS.errorLight;
    spinner.style.animationPlayState = 'paused';
  } else {
    // Reconnect - fill gaps with nulls for x-axis accuracy
    const missedIntervals = Math.floor((Date.now() - disconnectTime) / pollInterval);
    const fillCount = Math.min(missedIntervals, historyLength);
    fillHistoryGaps(fillCount);

    // Clear time-based caches to force fresh data on reconnect
    dataCache.drives.data = null;
    dataCache.drives.lastUpdate = null;
    dataCache.processes.data = null;
    dataCache.processes.lastUpdate = null;
    dataCache.networkProcesses.data = null;
    dataCache.networkProcesses.lastUpdate = null;
    dataCache.diskProcesses.data = null;
    dataCache.diskProcesses.lastUpdate = null;
    // Reconnect also refreshes metadata, while retaining the last readings
    // until their replacements arrive.
    for (const key of ['cpuInfo', 'systemInfo', 'gpuInfo']) dataCache[key].lastUpdate = null;

    // Update all charts to show the gaps
    charts.cpu.update();
    charts.cpuCoresSpread.update();
    charts.mem.update();
    charts.swap.update();
    charts.net.update();
    charts.disk.update();
    charts.gpu.update();
    charts.gpuMem.update();
    charts.ping.update();
    charts.diskDrives.update();
    charts.netInterfaces.update();

    // Resume polling
    isConnected = true;
    disconnectTime = null;
    if (dashboardReady) {
      fetchSlowData();
      fetchData();
    }
    startPolling();
    btn.textContent = 'Disconnect';
    btn.classList.remove('disconnected');
    statusText.textContent = 'Connected';
    statusText.style.color = COLORS.success;
    spinner.style.animationPlayState = 'running';
  }
}

// Apply config to DOM (title, ping legend)
function applyConfigToDom() {
  const cfg = dashboardConfig;

  // Title: the placeholders in index.html say "Loading..."; a config without a
  // title must not leave that on screen.
  const h1 = document.getElementById('dashboard-title');
  if (h1) h1.textContent = cfg.title_emoji || cfg.title || 'Unknown Server, no config';
  pageTitle = cfg.title || cfg.title_emoji || 'Unknown Server, no config';
  updateDocumentTitle();

  // Ping targets — build header value and legend dynamically
  const targets = cfg.ping_targets || DEFAULT_PING_TARGETS;

  // Header value
  const pingValue = document.getElementById('ping-value');
  if (pingValue) {
    pingValue.innerHTML = targets.map((t, i) =>
      `<span class="color-ping-${i}">${escapeHtml(t.address)}</span> <span id="ping-value-${i}">--</span>`
    ).join(' ') + ' ms';
  }

  // Legend
  const pingLegend = document.getElementById('ping-legend');
  if (pingLegend) {
    pingLegend.innerHTML = targets.map((t, i) =>
      `<span class="legend-item"><span class="legend-dot bg-ping-${i}"></span>${escapeHtml(t.address)}</span>`
    ).join('');
  }

  // Initialize ping history arrays and chart datasets
  history.pings = targets.map(() => Array(historyLength).fill(null));
  const pingColors = targets.map((t, i) => getCssColor('--color-ping-' + i) || GPU_COLORS[i % GPU_COLORS.length]);
  charts.ping.data.datasets = targets.map((t, i) => ({
    label: t.address,
    data: history.pings[i],
    borderColor: pingColors[i],
    backgroundColor: withAlpha(pingColors[i], '20'),
    fill: true,
    tension: 0.4,
    pointRadius: 0,
    pointHoverRadius: 4,
    borderWidth: 2
  }));
  // Loss band (colored stripes) behind the lines, on a hidden 0..1 axis, plus the
  // shared latency+loss tooltip (latency-only rows; rolling %-up footer).
  charts.ping.data.datasets.unshift({
    label: 'loss', type: 'bar', yAxisID: 'yBand', order: 99,
    data: [], backgroundColor: [], borderWidth: 0, barPercentage: 1, categoryPercentage: 1
  });
  charts.ping.options.scales.yBand = { display: false, min: 0, max: 1 };
  charts.ping.options.plugins.tooltip = pingTooltipCfg(
    (i) => targets.map((t, k) => {
      const v = history.pings[k][i];
      return { name: t.address, color: pingColors[k], down: v == null && !history.pingGap[i], cur: v, min: null, max: null, pct: null };
    }),
    () => 'last ' + historyLength + ': ' + targets.map((t, k) => {
      const up = pingWinUp(history.pings[k], history.pingGap);
      return `${t.address} ${up == null ? '--' : up + '%'} up`;
    }).join('  ·  ')
  );
  charts.ping.update();
}

// The tab title: the dashboard's, led by the card's name in the single-card
// view (?card=, which setupCardControls records as soloName).
let pageTitle = 'Loading...';
function updateDocumentTitle() {
  const solo = document.documentElement?.dataset?.soloName;
  document.title = solo ? `${solo} — ${pageTitle}` : pageTitle;
}

// Load config, discover endpoints, then start fetching data
loadConfig().then(async () => {
  applyConfigToDom();
  globalThis.applyCardOrder?.();
  await fetchEndpointList();
  hideUnavailableCards();
  restoreHistoryCards();        // the history cards this browser had open
  initProcessTableListeners();  // Set up event delegation once
  dashboardReady = true;
  if (isConnected && !document.hidden) {
    fetchSlowData();
    fetchData();
  }
}).finally(startPolling);

// Set up toggle button
document.getElementById('toggle-btn').addEventListener('click', toggleConnection);

// A hidden tab (another tab in front, a minimised window) stops polling: nobody
// sees its charts, and every poll costs the server a dozen requests. Coming back
// shows the time away as a gap, like Reconnect, and polls at once.
let hiddenSince = null;
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (pollingInterval === null && slowPollingInterval === null) return;   // paused, or not started
    clearInterval(pollingInterval);
    clearInterval(slowPollingInterval);
    pollingInterval = null;
    slowPollingInterval = null;
    hiddenSince = Date.now();
  } else if (dashboardReady && isConnected) {
    if (hiddenSince !== null) {
      fillHistoryGaps(Math.min(Math.floor((Date.now() - hiddenSince) / pollInterval), historyLength));
      hiddenSince = null;
    }
    fetchSlowData();
    fetchData();
    startPolling();
  }
});

// Set up theme selector. The theme loads in index.html's <head>, before these
// scripts read their colors from CSS, so choosing one reloads the page.
const THEME_KEY = 'horatioTheme';
// Built-in labels and representative colors; custom files still come from the server.
// Swatches are --bg-card, --text-primary, --color-download and --color-upload.
// The theme regression test keeps these tiny previews in sync with their CSS.
const THEME_CATALOG = {
  'default': { label: 'Default', group: 'Everyday', swatches: ['#101010', '#f0f0f0', '#06b6d4', '#f97316'] },
  'light': { label: 'Light', group: 'Everyday', swatches: ['#ffffff', '#111827', '#0891b2', '#ea580c'] },
  'parchment': { label: 'Parchment', group: 'Everyday', swatches: ['#fffcf5', '#28261f', '#176b82', '#a14423'] },
  'ripple': { label: 'Ripple', group: 'Everyday', swatches: ['#f8fbff', '#23364f', '#176b82', '#a14423'] },
  'slate': { label: 'Slate', group: 'Everyday', swatches: ['#192334', '#f1f5fb', '#67d9ed', '#ffb47b'] },
  'amber': { label: 'Amber', group: 'Retro', swatches: ['#1d160c', '#ffe6ad', '#81d8cf', '#f0b56f'] },
  'classic': { label: 'Classic', group: 'Retro', swatches: ['#c0c0c0', '#000000', '#000080', '#800000'] },
  'daybreak': { label: 'Daybreak', group: 'Retro', swatches: ['#f5fbff', '#173247', '#176b82', '#a14423'] },
  'phosphor': { label: 'Phosphor', group: 'Retro', swatches: ['#020a03', '#33ff66', '#00e5ff', '#ffb000'] },
  'pixel-desk': { label: 'Pixel Desk', group: 'Retro', swatches: ['#fffff9', '#181818', '#176b82', '#a14423'] },
  'tabtop': { label: 'Tabtop', group: 'Retro', swatches: ['#f5f4ef', '#272820', '#176b82', '#a14423'] },
  'afterglow': { label: 'Afterglow', group: 'Cinematic', swatches: ['#0b1218', '#e8f7fc', '#8ce4f5', '#b9afff'] },
  'vector': { label: 'Vector', group: 'Cinematic', swatches: ['#030a10', '#e0faff', '#80eaff', '#ffbd73'] },
  'wiretap': { label: 'Wiretap', group: 'Cinematic', swatches: ['#17101f', '#f3edf9', '#80e8f0', '#ffc26a'] },
  'high-contrast': { label: 'High Contrast', group: 'Accessibility', swatches: ['#000000', '#ffffff', '#00ffff', '#ff8000'] },
  'print': { label: 'Print', group: 'Accessibility', swatches: ['#ffffff', '#000000', '#000000', '#808080'] },
};
const THEME_GROUPS = ['Everyday', 'Retro', 'Cinematic', 'Accessibility', 'Custom'];
function themeOption(name) {
  const builtIn = Object.hasOwn(THEME_CATALOG, name) ? THEME_CATALOG[name] : null;
  return builtIn ? { value: name, ...builtIn } : {
    value: name,
    label: name.replace(/[-_]+/g, ' ').trim().replace(/\b[a-z]/g, c => c.toUpperCase()) || name,
    group: 'Custom',
  };
}
function themeOptions(names) {
  return [...new Set(['default', ...names])].map(themeOption).sort((a, b) =>
    THEME_GROUPS.indexOf(a.group) - THEME_GROUPS.indexOf(b.group)
      || (a.value === 'default' ? -1 : b.value === 'default' ? 1 : a.label.localeCompare(b.label)));
}
const themeSelectBtn = document.getElementById('theme-select');
// Names in themes/ (themes/index.json), or null when the list can't be read.
async function fetchThemeNames(signal) {
  if (signal?.aborted) return null;
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener('abort', abort, { once: true });
  // Keep the deadline through body consumption, not just response headers.
  const deadline = setTimeout(abort, 5000);
  try {
    const response = await fetch('themes/index.json', { cache: 'no-store', signal: controller.signal });
    const names = response.ok ? await response.json() : null;
    return Array.isArray(names)
      ? names.filter(n => typeof n === 'string' && /^[A-Za-z0-9_-]+$/.test(n) && n !== 'default')
      : null;
  } catch (e) {
    return null;
  } finally {
    clearTimeout(deadline);
    signal?.removeEventListener('abort', abort);
  }
}
function selectTheme(name) {
  if (name === (lsGet(THEME_KEY) || 'default')) return;
  if (name === 'default') lsRemove(THEME_KEY);
  else lsSet(THEME_KEY, name);
  location.reload();
}
const initialTheme = lsGet(THEME_KEY);
themeSelectBtn.textContent = themeOption(initialTheme || 'default').label;
// A stored theme that was deleted draws the default look; forget it and say so.
if (initialTheme) {
  fetchThemeNames().then(names => {
    // Validate only the startup choice. Another tab or a newer picker response
    // can have selected a newly added theme while this request was in flight.
    if (names && lsGet(THEME_KEY) === initialTheme && !names.includes(initialTheme)) {
      lsRemove(THEME_KEY);
      themeSelectBtn.textContent = themeOption('default').label;
    }
  });
}
let pendingThemePicker = null;
themeSelectBtn.addEventListener('click', async () => {
  pendingThemePicker?.abort();
  const request = new AbortController();
  pendingThemePicker = request;
  // A slow response must not open a popup after the user has moved elsewhere.
  const cancelOutside = event => { if (!themeSelectBtn.contains(event.target)) request.abort(); };
  const cancelKey = event => { if (event.key === 'Escape' || event.key === 'Tab') request.abort(); };
  document.addEventListener('pointerdown', cancelOutside, true);
  document.addEventListener('focusin', cancelOutside, true);
  document.addEventListener('keydown', cancelKey, true);
  let names;
  try {
    // Unreadable list: offer the bundled themes and the current one, not just Default.
    names = await fetchThemeNames(request.signal)
      || [...Object.keys(THEME_CATALOG), ...[lsGet(THEME_KEY)].filter(Boolean)];
  } finally {
    document.removeEventListener('pointerdown', cancelOutside, true);
    document.removeEventListener('focusin', cancelOutside, true);
    document.removeEventListener('keydown', cancelKey, true);
  }
  const current = pendingThemePicker === request;
  if (current) pendingThemePicker = null;
  if (request.signal.aborted || !current) return;
  createDropdownPicker(themeSelectBtn, {
    options: themeOptions(names),
    label: 'Choose theme',
    currentValue: lsGet(THEME_KEY) || 'default',
    onSelect: selectTheme,
  });
});

// Set up poll interval selector
const pollSelectBtn = document.getElementById('poll-select');
const pollOptions = [
  { value: 1, label: '1s' },
  { value: 2, label: '2s' },
  { value: 5, label: '5s' },
];
pollSelectBtn.textContent = (pollInterval / 1000) + 's';
pollSelectBtn.addEventListener('click', () => {
  createDropdownPicker(pollSelectBtn, {
    options: pollOptions,
    currentValue: pollInterval / 1000,
    onSelect: (val) => {
      pollInterval = Math.round(val * 1000);
      pollSelectBtn.textContent = val + 's';
      lsSet('pollInterval', pollInterval);

      const timeCharts = [charts.cpu, charts.cpuCoresSpread, charts.mem, charts.swap, charts.gpu, charts.gpuMem, charts.net, charts.netInterfaces, charts.disk, charts.diskDrives, charts.ping];
      timeCharts.forEach(chart => chart.update());

      if (isConnected && pollingInterval) {
        clearInterval(pollingInterval);
        pollingInterval = setInterval(fetchData, pollInterval);
      }
    },
    custom: { type: 'number', min: MIN_POLL_INTERVAL / 1000, max: 30, placeholder: 'secs' },
  });
});

// Set up process count selector
const processCountBtn = document.getElementById('process-count-select');
processCountBtn.textContent = topProcessesLimit;
updateProcessTableHeight();
processCountBtn.addEventListener('click', () => {
  createDropdownPicker(processCountBtn, {
    options: [5, 8, 10, 15, 20, 25].map(n => ({ value: n, label: String(n) })),
    currentValue: topProcessesLimit,
    onSelect: (val) => {
      topProcessesLimit = val;
      processCountBtn.textContent = val;
      lsSet('topProcessesLimit', topProcessesLimit);
      updateProcessTableHeight();
      const refreshBtn = document.querySelector('[data-refresh="processes"]');
      if (refreshBtn) refreshData('processes', refreshBtn);
    },
    custom: { type: 'int', min: 1, max: 50, placeholder: 'count' },
  });
});

// Set up history length selector
const historyLengthBtn = document.getElementById('history-length');
historyLengthBtn.textContent = historyLength;
historyLengthBtn.addEventListener('click', () => {
  createDropdownPicker(historyLengthBtn, {
    options: [30, 60, 120, 300].map(n => ({ value: n, label: String(n) })),
    currentValue: historyLength,
    onSelect: (val) => {
      historyLengthBtn.textContent = val;
      lsSet('historyLength', val);

      resizeHistory(val);

      const timeCharts = [charts.cpu, charts.cpuCoresSpread, charts.mem, charts.swap, charts.gpu, charts.gpuMem, charts.net, charts.netInterfaces, charts.disk, charts.diskDrives, charts.ping];
      timeCharts.forEach(chart => chart.update());
    },
    custom: { type: 'int', min: 10, max: 1000, placeholder: 'samples' },
  });
});

// Card drag-to-reorder functionality
(function() {
  const HOLD_DELAY = 200;
  let holdTimer = null;
  let dragSource = null;
  let dragHandle = null;
  let dragTarget = null;

  // Capture immutable built-in defaults before any browser/config reordering.
  const defaultCardOrder = Array.from(document.querySelectorAll('.grid .card[data-card-id]'))
    .map(c => c.dataset.cardId);
  let pluginDefaultOrder = [];
  const historyDefaultOrder = Object.keys(savedHistoryCards()).map(id => `history:${id}`);

  function savedCardOrder() {
    try {
      return normalizeCardOrder(JSON.parse(lsGet('cardOrder')));
    } catch (e) {
      return [];
    }
  }

  function applyCardOrder() {
    const grid = document.querySelector('.grid');
    if (!grid) return;
    const cards = new Map(Array.from(grid.querySelectorAll('.card')).map(card => [cardKey(card), card]));
    const after = new Map(Array.from(cards, ([key, card]) => [key, card.dataset.historyAfter]));
    const order = orderedCardKeys(savedCardOrder(), dashboardConfig.card_order,
      [...defaultCardOrder, ...pluginDefaultOrder, ...historyDefaultOrder], [...cards.keys()], after);
    order.forEach(key => grid.appendChild(cards.get(key)));
  }
  globalThis.applyCardOrder = applyCardOrder;
  globalThis.setPluginCardOrder = keys => {
    const order = normalizeCardOrder(keys);
    if (order.length === pluginDefaultOrder.length && order.every((key, i) => key === pluginDefaultOrder[i])) return;
    pluginDefaultOrder = order;
    applyCardOrder();
  };

  // Save the page's card order, history cards included. A saved card not on
  // the page (a plugin card still to arrive, a closed history card) keeps its
  // place after the card it followed.
  function saveCardOrder() {
    const order = normalizeCardOrder(Array.from(document.querySelectorAll('.grid .card')).map(cardKey));
    const onPage = new Set(order);
    let after = null;
    for (const key of savedCardOrder()) {
      if (!onPage.has(key) && !order.includes(key)) order.splice(after === null ? 0 : order.indexOf(after) + 1, 0, key);
      after = key;
    }
    lsSet('cardOrder', JSON.stringify(order));
  }
  globalThis.saveCardOrder = saveCardOrder;

  // A card's placement follows the same rules whether it opens now or at startup.
  globalThis.placeCardBySavedOrder = applyCardOrder;
  globalThis.forgetCardOrder = key => {
    if (lsGet('cardOrder') !== null) lsSet('cardOrder', JSON.stringify(savedCardOrder().filter(id => id !== key)));
    const at = historyDefaultOrder.indexOf(key);
    if (at >= 0) historyDefaultOrder.splice(at, 1);
  };

  // Reset card order to default and reset history length
  function resetCardOrder() {
    lsRemove('cardOrder');
    applyCardOrder();

    // Reset history length to default
    const historyLengthInput = document.getElementById('history-length');
    historyLengthInput.textContent = DEFAULT_HISTORY_LENGTH;
    lsRemove('historyLength');
    resizeHistory(DEFAULT_HISTORY_LENGTH);

    const timeCharts = [charts.cpu, charts.cpuCoresSpread, charts.mem, charts.swap, charts.gpu, charts.gpuMem, charts.net, charts.netInterfaces, charts.disk, charts.diskDrives, charts.ping];
    timeCharts.forEach(chart => chart.update());

    // Shown cards go back to config.json's hidden_cards as well.
    resetCardVisibility();
    cardWidthChoices = {};
    lsRemove('cardWidths');
    document.querySelectorAll('.grid .card').forEach(applyCardWidth);
    resetSavedViews();
    applyCardOrder();
  }

  // Reset layout button handler
  document.getElementById('reset-layout-btn').addEventListener('click', resetCardOrder);

  // Card visibility: an X on every card, beside its history button, and the top
  // bar's Cards checklist to bring cards back.
  function addHideButton(card) {
    setupCardControls(card, () => setCardShown(card.dataset.cardId, false));
  }
  document.querySelectorAll('.grid .card[data-card-id]').forEach(addHideButton);
  document.getElementById('cards-select').addEventListener('click', e => {
    createDropdownPicker(e.currentTarget, {
      // Not the cards this host cannot provide (hidden by style.display).
      options: Array.from(document.querySelectorAll('.grid .card[data-card-id]'))
        .filter(card => card.style.display !== 'none')
        .map(card => ({
          value: card.dataset.cardId,
          // The title's own text, without an info icon inside the heading.
          label: (card.querySelector('h2')?.firstChild?.textContent || '').trim() || card.dataset.cardId,
          checked: cardShown(card.dataset.cardId),
        })),
      onSelect: setCardShown,
    });
  });

  // Swap two cards in the DOM
  function swapCards(a, b) {
    if (a === b) return;
    const grid = a.parentNode;
    const aNext = a.nextSibling;
    const bNext = b.nextSibling;
    if (aNext === b) {
      grid.insertBefore(b, a);
    } else if (bNext === a) {
      grid.insertBefore(a, b);
    } else {
      grid.insertBefore(a, bNext);
      grid.insertBefore(b, aNext);
    }
    saveCardOrder();
  }

  // Find card under mouse position
  function getCardAtPoint(x, y) {
    const cards = document.querySelectorAll('.grid .card');
    for (const card of cards) {
      const rect = card.getBoundingClientRect();
      if (x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom) {
        return card;
      }
    }
    return null;
  }

  // Handle mouse move during drag
  function onMouseMove(e) {
    if (!dragSource) return;
    const card = getCardAtPoint(e.clientX, e.clientY);
    if (dragTarget && dragTarget !== card) {
      dragTarget.classList.remove('drag-over');
    }
    if (card && card !== dragSource) {
      card.classList.add('drag-over');
      dragTarget = card;
    } else {
      dragTarget = null;
    }
  }

  // Handle mouse up - end drag
  function onMouseUp() {
    clearTimeout(holdTimer);
    if (dragSource) {
      if (dragTarget) {
        dragTarget.classList.remove('drag-over');
        swapCards(dragSource, dragTarget);
      }
      dragSource.classList.remove('dragging');
      if (dragHandle) dragHandle.classList.remove('holding');
    }
    dragSource = null;
    dragHandle = null;
    dragTarget = null;
  }

  document.addEventListener('mousemove', onMouseMove);
  document.addEventListener('mouseup', onMouseUp);

  function bindDragHandle(handle) {
    const card = handle.closest('.card');

    handle.addEventListener('mousedown', e => {
      e.preventDefault();
      holdTimer = setTimeout(() => {
        handle.classList.add('holding');
        card.classList.add('dragging');
        dragSource = card;
        dragHandle = handle;
      }, HOLD_DELAY);
    });
  }
  document.querySelectorAll('.drag-handle').forEach(bindDragHandle);

  // Cards made after load (plugin cards, static/plugincards.js) get the same
  // drag handle and hide button, and a place in Reset Layout's order.
  globalThis.registerCard = (card, beforeId = null) => {
    if (!card.dataset.pluginEntry && !defaultCardOrder.includes(card.dataset.cardId)) {
      const at = defaultCardOrder.indexOf(beforeId);
      defaultCardOrder.splice(at < 0 ? defaultCardOrder.length : at, 0, card.dataset.cardId);
    }
    addHideButton(card);
    card.querySelectorAll('.drag-handle').forEach(bindDragHandle);
  };
  globalThis.registerHistoryCard = card => {
    const key = cardKey(card);
    if (!historyDefaultOrder.includes(key)) historyDefaultOrder.push(key);
    setupCardControls(card);
    card.querySelectorAll('.drag-handle').forEach(bindDragHandle);
  };
  globalThis.unregisterCard = cardId => {
    const at = defaultCardOrder.indexOf(cardId);
    if (at >= 0) defaultCardOrder.splice(at, 1);
  };

  applyCardOrder();
  applyCardVisibility();   // this browser's choices now; config.json's defaults once it loads
  initMaxColumns();

  // Set card-specific tooltips on history and refresh buttons
  document.querySelectorAll('.card').forEach(card => {
    const name = card.querySelector('h2')?.textContent?.trim();
    if (!name) return;
    card.querySelectorAll('.history-btn').forEach(btn => {
      // A button with its own title (ZFS snapshot history) keeps it.
      if (!btn.title) btn.title = `Show ${name} history`;
    });
    card.querySelectorAll('.refresh-btn').forEach(btn => {
      btn.title = `Refresh ${name}`;
    });
  });

  // One tooltip for the page: chart tooltips, segment bars, and every title= or
  // data-tip text show in the shared HTML tooltip (#ping-tooltip), at once and
  // styled by the theme, never the browser's slow native one. A title moves to
  // data-tip when first hovered, so a later el.title = ... still shows. A click
  // copies the text, except on controls, whose click does something else.
  const tip = _ensurePingTooltip();
  const hideTip = () => { if (tip.dataset.owner === 'chart') return; tip.style.opacity = 0; delete tip.dataset.owner; };
  const clearSegments = keep => document.querySelectorAll('.segment-chart.seg-hover').forEach(chart => {
    if (chart === keep) return;
    chart.classList.remove('seg-hover');
    chart.querySelectorAll('.seg-hot').forEach(el => el.classList.remove('seg-hot'));
  });
  // A title becomes data-tip. Screen readers keep it as the description (and as
  // the name of an icon-only control), since data-tip is not announced.
  const adoptTitle = el => {
    const text = el.getAttribute('title');
    el.removeAttribute('title');
    if (text && !el.hasAttribute('aria-label') && !el.textContent.trim()) el.setAttribute('aria-label', text);
    if (text) { el.dataset.tip = text; el.setAttribute('aria-description', text); }
    else { delete el.dataset.tip; el.removeAttribute('aria-description'); }
  };
  const tipTarget = target => {
    if (!(target instanceof Element)) return null;
    const part = target.closest('.segment-chart [data-seg]');
    if (part) return { el: part, lines: part.dataset.tipLines.split('\n'), heading: true };
    const el = target.closest('[title], [data-tip]');
    if (!el) return null;
    if (el.hasAttribute('title')) adoptTitle(el);
    return el.dataset.tip ? { el, lines: el.dataset.tip.split('\n'), heading: false } : null;
  };
  let tipFor = null;
  const show = (found, x, y) => {
    tipFor = found?.el || null;
    const part = found?.heading ? found.el : null;
    clearSegments(part?.closest('.segment-chart'));
    watchTitle.disconnect();
    if (!found) { hideTip(); return; }
    if (part) {
      const chart = part.closest('.segment-chart');
      chart.querySelectorAll('.seg-hot').forEach(el => el.classList.remove('seg-hot'));
      chart.classList.add('seg-hover');
      chart.querySelectorAll(`[data-seg="${part.dataset.seg}"]`).forEach(el => el.classList.add('seg-hot'));
    } else {
      watchTitle.observe(found.el, { attributes: true, attributeFilter: ['title'] });
    }
    showHtmlTip(found.lines, x, y, { heading: found.heading, owner: 'hover' });
  };
  let lastX = 0, lastY = 0;
  // Code that sets el.title while it is hovered (a ticking age): take the new
  // text at once, so neither the browser's tooltip nor the old text shows.
  const watchTitle = new MutationObserver(() => {
    if (tipFor?.hasAttribute('title')) show(tipTarget(tipFor), lastX, lastY);
  });
  document.addEventListener('mouseover', e => {
    lastX = e.clientX; lastY = e.clientY;
    const found = tipTarget(e.target);
    if (found?.el === tipFor && tipFor?.isConnected) return;  // still inside the same element
    show(found, e.clientX, e.clientY);
  });
  document.addEventListener('mousemove', e => {
    lastX = e.clientX; lastY = e.clientY;
    // The element under the pointer was redrawn (the power bar, every poll): find it again.
    if (tipFor && !tipFor.isConnected) { show(tipTarget(e.target), e.clientX, e.clientY); return; }
    if (tip.dataset.owner === 'hover' && tip.style.opacity === '1') placeHtmlTip(tip, e.clientX, e.clientY);
  });
  document.addEventListener('mouseout', e => { if (!e.relatedTarget) show(null); });
  // A mouse click copies; a tap on a touch screen only shows the tooltip.
  document.addEventListener('click', e => {
    if (['touch', 'pen'].includes(e.pointerType) || getSelection()?.toString()) return;
    if (e.target instanceof Element && e.target.closest('button, a, input, select, textarea, summary, label, [role="button"], [tabindex], th.sortable, .ip-copyable, .drag-handle, .col-resizer')) return;
    const found = tipTarget(e.target);  // what is under the pointer now, even if just redrawn
    if (found) copyTipText(found.lines.join('\n'));
  });
})();

// Manual refresh handlers
async function refreshData(cacheKey, btn) {
  if (manualRefreshPending.has(cacheKey)) return manualRefreshPending.get(cacheKey);
  // Paused: the live charts take no samples until Reconnect.
  if (cacheKey === 'live' && !isConnected) return;
  btn.classList.add('refreshing');
  // The live poll has its own loop; it need not wait behind slow refreshes.
  const pending = cacheKey === 'live' ? fetchData() : queueSlowRefresh(() => refreshDataOnce(cacheKey));
  manualRefreshPending.set(cacheKey, pending);
  try { await pending; } finally {
    manualRefreshPending.delete(cacheKey);
    btn.classList.remove('refreshing');
  }
}
async function refreshDataOnce(cacheKey) {
  // Keep prior data while fetching; fast sensor cards consume this cache.
  switch (cacheKey) {
    case 'live': await fetchData(); break;
    case 'gpuInfo': applyGpuInfo(await safeFetch('/api/gpu-info', [])); break;
    case 'cpuInfo': applyCpuInfo(await safeFetch('/api/cpu-info', {})); break;
    case 'systemInfo': {
      const [system, uptime] = await Promise.all([safeFetch(API_BASE + '/system', {}), safeFetch(API_BASE + '/uptime', '')]);
      applySystemInfo(system, uptime); break;
    }
    case 'drives': applyDrives(await safeFetch(API_BASE + '/fs', [])); break;
    case 'ipInfo': applyIpInfo(await safeFetch('/api/ip-info', {}, IP_INFO_TIMEOUT_MS)); break;
    case 'mail': applyMail(await safeFetch('/api/mail', {})); break;
    case 'storageHealth': await refreshAlarmSources(); break;
    case 'containers': await fetchContainers(true); break;
    case 'services': applyServices(await safeFetch('/api/services', {})); break;
    case 'sensors': {
      const sensors = await safeFetch('/api/sensors', {});
      if (sensors.ok) updateCache('sensors', sensors.data);
      break;
    }
      case 'processes':
        // Fetch all process data sources for unified table
        const [procs, gpuProcs] = await Promise.all([
          safeFetch('/api/processlist', []),
          safeFetch('/api/gpu-processes', [])
        ]);
        if (procs.ok && Array.isArray(procs.data)) {
          updateCache('processes', procs.data);
        }
        if (gpuProcs.ok && Array.isArray(gpuProcs.data)) {
          lastGpuProcesses = gpuProcs.data;
          lastGpuProcessesTime = Date.now();
        }
        renderUnifiedProcesses();
        break;
  }
}

// Set up refresh button handlers (delegated for dynamically added cards).
document.addEventListener('click', e => {
  const test = e.target.closest?.('.drive-test-toggle');
  if (test) {
    const panel = document.getElementById(test.getAttribute('aria-controls'));
    panel.hidden = !panel.hidden;
    test.setAttribute('aria-expanded', String(!panel.hidden));
    setPanelOpen(panel.id, !panel.hidden);
  }
  const btn = e.target.closest?.('.refresh-btn[data-refresh]');
  if (btn) { e.preventDefault(); refreshData(btn.dataset.refresh, btn); }
});

// Folded sections whose open state this browser keeps, by data attribute.
// toggle does not bubble, so listen while it is captured.
const SAVED_DETAILS = ['moreIssues', 'reviewed', 'hardwareDetails', 'alarmReviewed', 'alarmIdentity', 'alarmLegend'];
document.addEventListener('toggle', e => {
  const name = e.target instanceof HTMLDetailsElement ? SAVED_DETAILS.find(key => key in e.target.dataset) : null;
  if (name) setPanelOpen(`details:${name}`, e.target.open);
}, true);

// The rest of Reset Layout: what this browser left open or sorted goes back
// to the defaults, and the history cards close.
function resetSavedViews() {
  hideAllHistory();
  lsRemove('historyCards');
  openPanels.clear();
  lsRemove('openPanels');
  document.querySelectorAll('.card-info-panel, .drive-test-panel').forEach(panel => { panel.hidden = true; });
  document.querySelectorAll('.card-info-btn, .drive-test-toggle').forEach(btn => btn.setAttribute('aria-expanded', 'false'));
  document.querySelectorAll('details').forEach(details => {
    if (SAVED_DETAILS.some(key => key in details.dataset)) details.open = false;
  });
  lsRemove('cpuCoresSorted');
  cpuCoresSorted = true;
  renderCpuCores();
  lsRemove('processSort');
  processSort = { ...DEFAULT_PROCESS_SORT };
  refitProcessColumns();
  renderUnifiedProcesses();
  resetMaxColumns();
}

const coreSortButton = document.getElementById('cpu-cores-sort');
coreSortButton.addEventListener('click', () => {
  cpuCoresSorted = !cpuCoresSorted;
  lsSet('cpuCoresSorted', String(cpuCoresSorted));
  renderCpuCores();
});
renderCpuCores();

// Source snapshot ages stay visible in their cards; the toolbar reports fetch age.
const cacheDisplayInterval = setInterval(() => {
  document.querySelectorAll('.card-toolbar').forEach(toolbar => {
    const card = toolbar.parentElement;
    const key = toolbar.querySelector('.refresh-btn')?.dataset.refresh || toolbar.dataset.cacheKey;
    const at = card.dataset.refreshedAt || (key === 'live'
      ? (cardStatus[card.dataset.cardId]?.loaded ? cardStatus[card.dataset.cardId].lastSuccess : null)
      : dataCache[key]?.lastUpdate);
    const time = toolbar.querySelector('.cache-time');
    if (time) { time.textContent = formatTimeAgo(at ? Number(at) : null); time.title = 'Last successful refresh'; }
  });
}, 1000);

// Clean up intervals on page unload
window.addEventListener('beforeunload', () => {
  clearInterval(pollingInterval);
  clearInterval(slowPollingInterval);
  clearInterval(cacheDisplayInterval);
  networkCapture.stop();
  diskCapture.stop();
});

// The running version (/api/version) in the footer; the build is the installed commit.
safeFetch('/api/version', null).then(r => {
  if (!r.ok || typeof r.data?.version !== 'string') return;
  const label = document.getElementById('version-label');
  label.textContent = 'horatio ' + (/^\d/.test(r.data.version) ? 'v' : '') + r.data.version;  // 'demo' stays
  label.title = r.data.build ? 'build ' + r.data.build : '';
});
