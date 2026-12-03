const API_BASE = '/api/4';
// Browsers that block site data throw on any localStorage access; settings
// then just don't persist instead of the whole page failing to load.
function lsGet(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
// ?card=<key> shows that one card alone (ctrl-click its width button).
// Such a tab saves nothing, so the full dashboard's layout stays as it was.
// index.html's head sets the solo-view class, so the full grid never paints.
const SOLO_CARD = new URLSearchParams(String(location.search)).get('card');
function lsSet(key, value) { if (SOLO_CARD) return; try { localStorage.setItem(key, value); } catch (e) { /* not persisted */ } }
function lsRemove(key) { if (SOLO_CARD) return; try { localStorage.removeItem(key); } catch (e) { /* not persisted */ } }
// A card's name in the saved layout (order, widths): its card id, or
// history:<instance> for a history view. Legacy views keep their metric as ID.
function cardKey(card) { return card.dataset.cardId || `history:${card.dataset.historyInstance || card.dataset.historyMetric}`; }

// The same bounded, forgiving layout parser is used on Python and Lua hosts.
// Unknown keys remain valid: a plugin or history view may arrive later.
function normalizeCardOrder(value) {
  if (!Array.isArray(value)) return [];
  return [...new Set(value.filter(key => typeof key === 'string' && key.length <= 256
    && /^(?:history:)?[a-z0-9][a-z0-9_.-]*(?:~[a-z0-9-]+)?$/.test(key)))];
}

function orderedCardKeys(browser, configured, defaults, present, after = new Map()) {
  const explicit = normalizeCardOrder([...normalizeCardOrder(browser), ...normalizeCardOrder(configured)]);
  const available = new Set(present);
  const order = normalizeCardOrder([...explicit, ...defaults, ...present]).filter(key => available.has(key));
  const anchored = new Map();
  for (const [key, anchor] of after) {
    if (!explicit.includes(key) && key !== anchor && key.startsWith('history:')
        && anchor?.startsWith('history:') && available.has(key) && available.has(anchor)) anchored.set(key, anchor);
  }
  // Damaged saved anchors must not make cards disappear or depend on arrival order.
  for (const key of anchored.keys()) {
    const chain = [];
    let next = key;
    while (anchored.has(next)) {
      const cycle = chain.indexOf(next);
      if (cycle >= 0) { chain.slice(cycle).forEach(id => anchored.delete(id)); break; }
      chain.push(next);
      next = anchored.get(next);
    }
  }
  const result = [];
  const append = key => {
    result.push(key);
    for (const child of order) if (anchored.get(child) === key) append(child);
  };
  for (const key of order) if (!anchored.has(key)) append(key);
  return result;
}
// Panels this browser left open, by key: the ⓘ notes, drive test details and
// folded sections. Reset Layout closes them all (resetSavedViews).
let openPanels;
try { openPanels = new Set(JSON.parse(lsGet('openPanels'))); } catch (e) { openPanels = new Set(); }
function panelOpen(key) { return openPanels.has(key); }
function setPanelOpen(key, open) {
  if (open === openPanels.has(key)) return;
  if (open) openPanels.add(key); else openPanels.delete(key);
  lsSet('openPanels', JSON.stringify([...openPanels]));
}
const DEFAULT_HISTORY_LENGTH = 60;
const MIN_HISTORY_LENGTH = 10;
let historyLength = Math.max(
  parseInt(lsGet('historyLength')) || DEFAULT_HISTORY_LENGTH,
  MIN_HISTORY_LENGTH
);
const DEFAULT_POLL_INTERVAL = 2000;

// Dashboard config (loaded from config.json)
let dashboardConfig = {};

// Warning thresholds (loaded from config.json)
let thresholds = {
  cpu_percent: 50,
  memory_percent: 75,
  gpu_util_percent: 80,
  gpu_memory_percent: 80,
  temp_celsius: 60,
  network_mbps: 3,
  disk_percent: 80,
  disk_io_mbps: 50,
  swap_percent: 10,
  ping_ms: 100
};

// Ceilings (MB/s) for the network and disk I/O cards (config.json "limits").
// Glances' rates are counter deltas and now and then come out absurd. Each
// interface and each drive is capped on its own, totals are not; the server
// caps recorded samples the same way (_RateCaps).
let limits = {
  network_mbps: 1250,   // 10 Gbit/s
  disk_io_mbps: 15000   // a PCIe 5 NVMe
};
function clampRate(value, cap) { return Math.min(Math.max(value || 0, 0), cap); }

// Read a CSS custom property value. Kept once read: the charts ask for the same
// few colours on every poll, and each lookup makes the browser resolve the
// page's styles. A theme is applied by reloading the page, so none goes stale.
const cssValues = new Map();
function getCssColor(varName) {
  let value = cssValues.get(varName);
  if (value === undefined) {
    value = getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
    cssValues.set(varName, value);
  }
  return value;
}

// `color` at the opacity of two hex digits: withAlpha(c, '20') replaces appending '20'.
// A theme may write any CSS color (rgb(), a name, #abc), which appending digits
// breaks, so the canvas normalises it to #rrggbb or rgba() first.
function withAlpha(color, alphaHex) {
  const alpha = parseInt(alphaHex, 16) / 255;
  const rgba = cssRgb(color);
  if (!rgba) return color;  // a color the canvas keeps in another space (oklch...): drawn opaque
  return `rgba(${rgba[0]}, ${rgba[1]}, ${rgba[2]}, ${+(rgba[3] * alpha).toFixed(3)})`;
}

// [r, g, b, alpha] of any CSS color, or null for one the canvas can't express
// as #rrggbb / rgba() (or without a canvas, for anything but #rrggbb).
let _colorCtx;
function cssRgb(color) {
  if (_colorCtx === undefined) _colorCtx = document.createElement('canvas').getContext?.('2d') || null;
  if (!color) return null;
  let c = color;
  if (_colorCtx) {
    // The canvas ignores a color it can't parse, so try it over two different
    // starting values: an invalid one leaves them different.
    _colorCtx.fillStyle = '#000';
    _colorCtx.fillStyle = color;
    c = _colorCtx.fillStyle;
    _colorCtx.fillStyle = '#fff';
    _colorCtx.fillStyle = color;
    if (_colorCtx.fillStyle !== c) return null;
  }
  let m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(c);
  if (m) return [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16), 1];
  m = /^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)(?:[\s,/]+([\d.]+))?\s*\)$/.exec(c);
  if (m) return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  return null;
}

// A unitless number from a CSS variable (chart font size, radii), or `fallback`.
function getCssNumber(varName, fallback) {
  const n = parseFloat(getCssColor(varName));
  return Number.isFinite(n) ? n : fallback;
}

// Status colors (read from CSS variables)
const COLORS = {
  success: getCssColor('--color-success'),
  error: getCssColor('--color-error'),
  errorLight: getCssColor('--color-error-light'),
  warning: getCssColor('--color-warning'),
  partial: getCssColor('--color-partial'),
  muted: getCssColor('--text-muted'),
};

// IP info includes local addresses (5 s), two public lookups (3 s each), and
// Tailscale (5 s). Allow their fallback results to arrive when the WAN is down.
const IP_INFO_TIMEOUT_MS = 20000;
const SLOW_POLL_INTERVAL = 30000; // 30 seconds for static/slow-changing data
const DEFAULT_PROCESS_COUNT = 8;
let topProcessesLimit = parseInt(lsGet('topProcessesLimit')) || DEFAULT_PROCESS_COUNT;
const MIN_POLL_INTERVAL = 1000;
let pollInterval = Math.max(
  parseInt(lsGet('pollInterval')) || DEFAULT_POLL_INTERVAL,
  MIN_POLL_INTERVAL
);

const DEFAULT_NETHOGS_DURATION = 3;
let nethogsDuration = parseInt(lsGet('nethogsDuration')) || DEFAULT_NETHOGS_DURATION;

const DEFAULT_DISK_DURATION = 1;
let diskDuration = parseInt(lsGet('diskDuration')) || DEFAULT_DISK_DURATION;

// Calculate nethogs fetch timeout (matches server: 1.5x duration + 5s buffer)
function getNethogsTimeout() {
  return (nethogsDuration * 1.5 + 5) * 1000;
}

// Calculate disk processes fetch timeout (similar to nethogs)
function getDiskTimeout() {
  return (diskDuration * 1.5 + 5) * 1000;
}

// Escape HTML to prevent XSS
function escapeHtml(str) {
  if (str == null) return '';  // only null/undefined -> '' (so 0 / false still render)
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Connection state
let pollingInterval = null;
let slowPollingInterval = null;
let isConnected = true;
let dashboardReady = false;
let disconnectTime = null;

// Per-card connection tracking (keys match data-card-id attributes)
const cardStatus = {
  'cpu': { ok: true, lastSuccess: Date.now() },
  'cpu-cores': { ok: true, lastSuccess: Date.now() },
  'cpu-cores-spread': { ok: true, lastSuccess: Date.now() },
  'mem': { ok: true, lastSuccess: Date.now() },
  'swap': { ok: true, lastSuccess: Date.now() },
  'gpu': { ok: true, lastSuccess: Date.now() },
  'gpu-mem': { ok: true, lastSuccess: Date.now() },
  'network': { ok: true, lastSuccess: Date.now() },
  'network-interfaces': { ok: true, lastSuccess: Date.now() },
  'disk': { ok: true, lastSuccess: Date.now() },
  'temps': { ok: true, lastSuccess: Date.now() },
  'fans': { ok: true, lastSuccess: Date.now() },
  'voltage': { ok: true, lastSuccess: Date.now() },
  'power': { ok: true, lastSuccess: Date.now() },
  'load': { ok: true, lastSuccess: Date.now() },
  'processes': { ok: true, lastSuccess: Date.now() },
  'gpu-info': { ok: true, lastSuccess: Date.now() },
  'cpu-info': { ok: true, lastSuccess: Date.now() },
  'drive-usage': { ok: true, lastSuccess: Date.now() },
  'system-info': { ok: true, lastSuccess: Date.now() },
  'disk-drives': { ok: true, lastSuccess: Date.now() },
  'ping': { ok: true, lastSuccess: Date.now() },
  'ip-info': { ok: true, lastSuccess: Date.now() },
  'mail': { ok: true, lastSuccess: Date.now() },
  'hardware': { ok: true, lastSuccess: Date.now() },
  'drive-health': { ok: true, lastSuccess: Date.now() },
  'zfs': { ok: true, lastSuccess: Date.now() },
  'services': { ok: true, lastSuccess: Date.now() },
  'containers': { ok: true, lastSuccess: Date.now() },
};

// Set Chart.js defaults from the theme, so charts that set no style of their own
// (history charts, footers) still match it.
Chart.defaults.font.family = getCssColor('--font-family') || 'monospace';
Chart.defaults.font.size = getCssNumber('--chart-font-size', 16);
Chart.defaults.color = getCssColor('--text-muted');
Chart.defaults.borderColor = getCssColor('--border-color');
Object.assign(Chart.defaults.plugins.tooltip, {
  animation: { duration: motionEnabled() ? 100 : 0 },
  animations: {
    ...Chart.defaults.plugins.tooltip.animations,
    opacity: { ...Chart.defaults.plugins.tooltip.animations?.opacity, duration: motionEnabled() ? 100 : 0 },
  },
  backgroundColor: getCssColor('--bg-card'),
  borderColor: getCssColor('--border-color'),
  borderWidth: 1,
  titleColor: getCssColor('--text-secondary'),
  bodyColor: getCssColor('--text-primary'),
  footerColor: getCssColor('--text-muted'),
  cornerRadius: getCssNumber('--chart-radius', 2),
});
// A theme's web font may arrive after the first draw; redraw once it has.
document.fonts?.ready.then(() => {
  if (typeof charts === 'object') Object.values(charts).forEach(c => c?.update?.('none'));
});

// Error toast handling
let errorTimeout = null;

function showError(message) {
  const toast = document.getElementById('error-toast');
  const status = document.getElementById('status');
  const messageEl = document.getElementById('error-message');
  messageEl.textContent = message;
  toast.classList.add('visible');
  status.classList.add('hidden');

  if (errorTimeout) clearTimeout(errorTimeout);
  errorTimeout = setTimeout(hideError, 5000);
}

function hideError() {
  const toast = document.getElementById('error-toast');
  const status = document.getElementById('status');
  toast.classList.remove('visible');
  status.classList.remove('hidden');
  if (errorTimeout) {
    clearTimeout(errorTimeout);
    errorTimeout = null;
  }
}

// Update connection status based on card states
function updateConnectionStatus() {
  // A poll already in flight can finish after Disconnect stopped the timers.
  if (!isConnected) return;
  const statusEl = document.getElementById('status');
  const statusText = statusEl.querySelector('.status-text');
  const spinner = statusEl.querySelector('.spinner');
  const tooltip = document.getElementById('status-tooltip');

  const cards = Object.entries(cardStatus).filter(([cardId]) => !userHiddenCards.has(cardId));
  const working = cards.filter(([, s]) => s.ok).length;
  const total = cards.length;

  // Hidden cards cannot tell us whether the backend is reachable.
  if (total === 0) {
    statusText.textContent = 'No cards shown';
    statusText.style.color = COLORS.muted;
    spinner.style.borderTopColor = COLORS.muted;
  } else if (working === 0) {
    statusText.textContent = 'Disconnected';
    statusText.style.color = COLORS.errorLight;
    spinner.style.borderTopColor = COLORS.errorLight;
  } else if (working < total) {
    statusText.textContent = `Partial (${working}/${total})`;
    statusText.style.color = COLORS.partial;
    spinner.style.borderTopColor = COLORS.partial;
  } else {
    statusText.textContent = 'Connected';
    statusText.style.color = COLORS.success;
    spinner.style.borderTopColor = COLORS.success;
  }

  // Update tooltip content
  if (tooltip) {
    const failing = cards.filter(([, s]) => !s.ok).map(([name]) => name);
    if (failing.length > 0) {
      tooltip.textContent = 'Failing: ' + failing.join(', ');
    } else {
      tooltip.textContent = '';
    }
  }
}

// Cards the user has hidden (applyCardVisibility): off the page and out of the
// status above, though still polled and recorded.
const userHiddenCards = new Set();

// Something is actually bad (failed drive, degraded array, an alarm): red box.
// Independent of no-data (fetch failure) and warning (threshold); red wins on screen.
function updateCardCritical(cardId, bad) {
  const card = document.querySelector(`[data-card-id="${cardId}"]`);
  if (!card) return;
  card.classList.toggle('critical', !!bad);
}

// Update card no-data state
function updateCardNoData(cardId, ok) {
  const card = document.querySelector(`[data-card-id="${cardId}"]`);
  if (!card) return;

  const status = cardStatus[cardId];
  if (!status) return;

  if (ok) {
    status.ok = true;
    status.lastSuccess = Date.now();
    status.loaded = true;  // lastSuccess starts at page load; this says a fetch did
    card.classList.remove('no-data');
    const noDataEl = card.querySelector('.no-data-text');
    if (noDataEl) noDataEl.remove();
  } else {
    status.ok = false;
    card.classList.add('no-data');
    // .card.warning is declared after .card.no-data with equal specificity, so
    // a leftover warning would paint orange over red. Red wins.
    card.classList.remove('warning');

    // Update or create no-data text
    const secsSinceSuccess = Math.floor((Date.now() - status.lastSuccess) / 1000);
    let noDataEl = card.querySelector('.no-data-text');
    if (!noDataEl) {
      noDataEl = document.createElement('div');
      noDataEl.className = 'no-data-text';
      card.appendChild(noDataEl);
    }
    noDataEl.textContent = `No data for ${formatDuration(secsSinceSuccess)}`;
  }
}

// Load dashboard config from JSON file
async function loadConfig() {
  try {
    const response = await safeFetch('/config.json', {});
    if (response.ok) {
      const data = response.data;
      dashboardConfig = data;
      if (data.thresholds) {
        thresholds = { ...thresholds, ...data.thresholds };
      }
      // Validated like the server's _cfg_num, so a bad value never pins the
      // browser at 0/NaN while the server falls back to its default.
      if (data.limits && typeof data.limits === 'object') {
        for (const [k, v] of Object.entries(data.limits)) {
          if (k in limits && typeof v === 'number' && Number.isFinite(v) && v >= 1 && v <= 1e9) limits[k] = v;
        }
      }
    }
  } catch (e) {
    console.warn('Failed to load config.json, using defaults');
  }
}

// Update card warning state (orange border when value exceeds threshold)
function updateCardWarning(cardId, value, threshold) {
  const card = document.querySelector(`[data-card-id="${cardId}"]`);
  if (!card) return;

  // Red (no-data) takes precedence over orange (warning)
  if (card.classList.contains('no-data')) {
    card.classList.remove('warning');
    return;
  }

  if (value > threshold) {
    card.classList.add('warning');
  } else {
    card.classList.remove('warning');
  }
}

// Animate numeric values smoothly
function animateValue(element, newValue, suffix = '', decimals = 1) {
  // A new value replaces an animation still running, from where it had got to:
  // two at once would each write the element every frame.
  if (element.valueAnimation != null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(element.valueAnimation);
  }
  if (!motionEnabled()) {
    element.textContent = newValue.toFixed(decimals) + suffix;
    element.dataset.value = newValue;
    element.valueAnimation = null;
    return;
  }
  const current = parseFloat(element.dataset.value || 0);
  const duration = 400;
  const start = performance.now();

  function update(now) {
    const elapsed = now - start;
    // A frame's timestamp can predate `start`; a negative progress would overshoot backwards.
    const progress = Math.min(Math.max(elapsed / duration, 0), 1);
    const eased = 1 - Math.pow(1 - progress, 3); // easeOutCubic
    const value = current + (newValue - current) * eased;
    element.textContent = value.toFixed(decimals) + suffix;
    element.dataset.value = progress < 1 ? value : newValue;
    element.valueAnimation = progress < 1 ? requestAnimationFrame(update) : null;
  }
  element.valueAnimation = requestAnimationFrame(update);
}

// CSS themes can disable motion; check the system preference on each update so
// changing it also stops an in-flight value animation at the next reading.
function motionEnabled() {
  return getCssNumber('--motion-enabled', 1) !== 0
    && !globalThis.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
}

// Missing values, the same words everywhere:
//   --           a number or value that could not be read, or not yet (never 0)
//   pending      a check that has not reported yet
//   unavailable  a source or check that failed
//   unknown      a state that cannot be told from what was read
//   stale        an old observation, still shown
//   No …         nothing there to show ("No containers")
// In the process table, a cell that was not measured is blank, not "--".

// Every span of time on the page: "45s", "12m", "3h 5m", "2d 4h"; at most two
// units, the second left out when it is zero. Ages are this plus " ago".
function formatDuration(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const two = (a, unitA, b, unitB) => b ? `${a}${unitA} ${b}${unitB}` : `${a}${unitA}`;
  if (s >= 86400) return two(Math.floor(s / 86400), 'd', Math.floor(s % 86400 / 3600), 'h');
  if (s >= 3600) return two(Math.floor(s / 3600), 'h', Math.floor(s % 3600 / 60), 'm');
  if (s >= 60) return `${Math.floor(s / 60)}m`;
  return `${s}s`;
}

// The one badge style for a state: kind is ok (green), warn (amber), bad (red),
// info (blue) or muted (grey); tip, if any, shows on hover.
function badge(kind, text, tip = '') {
  return `<span class="hw-pill hw-pill-${kind}"${tip ? ` title="${escapeHtml(tip)}"` : ''}>${escapeHtml(text)}</span>`;
}

// GPU colors for multi-GPU support
const GPU_COLORS = [
  getCssColor('--color-gpu'), getCssColor('--color-gpu-mem'),
  getCssColor('--color-download'), getCssColor('--color-warning'),
  getCssColor('--color-success'), getCssColor('--color-error'),
  getCssColor('--color-accent'), getCssColor('--color-read'),
];

// ── Ping loss visualization (shared by the history and live ping charts) ────
// A target entry is {avg,min,max,loss} on success, {avg:null,...,loss:1.0} on a
// full outage, or absent (never measured). Drawn as a full-height band per slot:
// faint colored fill = partial loss, solid colored stripes = full outage, one
// colour per target (stripes phase-offset so overlapping outages interleave).
// Hover shows an aligned table via a custom HTML tooltip (Chart.js can't colour
// substrings of its built-in tooltip).
// Loss fraction (0..1) for a target entry, or null when the target is absent.
function pingLoss(entry) {
  if (entry === undefined) return null;                 // never measured -> no data
  if (entry === null || entry.avg == null) return 1;    // full outage (legacy bare null too)
  return entry.loss ?? 0;                               // partial / ok (legacy record: no loss = 0)
}

// % up among measured slots; null when the window contains only gaps.
function pingWinUp(arr, gaps) {
  const measured = arr.filter((_, i) => !gaps[i]);
  return measured.length ? Math.round(measured.filter(v => v != null).length / measured.length * 100) : null;
}

// Canvas hatch for one slot: faint fill (partial) + solid stripes (full outage),
// per-target colour; stripes phase-offset by target index so overlaps interleave.
// A pattern depends only on each target's colour and whether its loss is none,
// partial or total, so each distinct one is drawn once: an outage would
// otherwise make a canvas per lost slot on every poll.
const pingBandPatterns = new Map();
function pingBandPattern(entries) {   // entries: [{color, loss}]
  const key = entries.map(e => e.color + (e.loss >= 1 ? '!' : e.loss > 0 ? '~' : '-')).join('|');
  let pattern = pingBandPatterns.get(key);
  if (!pattern) {
    pattern = drawPingBandPattern(entries);
    pingBandPatterns.set(key, pattern);
  }
  return pattern;
}
function drawPingBandPattern(entries) {
  const s = 9, c = document.createElement('canvas'); c.width = c.height = s;
  const x = c.getContext('2d');
  entries.forEach(e => {
    if (e.loss > 0 && e.loss < 1) { x.globalAlpha = 0.16; x.fillStyle = e.color; x.fillRect(0, 0, s, s); }
  });
  x.globalAlpha = 0.9; x.lineWidth = 2;
  entries.forEach((e, i) => {
    if (e.loss >= 1) {
      x.strokeStyle = e.color;
      const ph = i * s / entries.length;
      x.beginPath();
      for (const o of [-2 * s, -s, 0, s]) { x.moveTo(o + ph, s); x.lineTo(o + ph + s, 0); }
      x.stroke();
    }
  });
  x.globalAlpha = 1;
  return x.createPattern(c, 'repeat');
}

// Rows for the shared tooltip. entry: {name,color,down,cur,min,max,pct}
function pingRowsHTML(entries) {
  return entries.map(e => {
    const cur = e.down ? 'down' : (e.cur == null ? '--' : `${e.cur}ms`);
    const rng = (e.down || e.min == null) ? '' : `[${e.min}ms, ${e.max}ms]`;
    const pct = e.pct == null ? '<span></span>'
      : `<span class="r ${e.pct >= 100 ? 'text-success' : e.pct <= 0 ? 'text-error' : 'text-warning'}">${e.pct}%</span>`;
    return `<span style="color:${e.color}">${escapeHtml(e.name)}</span>`
         + `<span class="cur${e.down ? ' down' : ''}">${cur}</span>`
         + `<span class="rng">${rng}</span>${pct}`;
  }).join('');
}

function _ensurePingTooltip() {
  let el = document.getElementById('ping-tooltip');
  if (el) return el;
  // Styled by #ping-tooltip in style.css, so themes reach it.
  el = document.createElement('div');
  el.id = 'ping-tooltip';
  document.body.appendChild(el);
  return el;
}

// The shared HTML tooltip beside a point on the page, flipped left near the
// window's right edge; lines[0] is its title. Charts and segment bars use it.
// heading: false for plain text, every line alike; owner: who may hide it.
function showHtmlTip(lines, clientX, clientY, { heading = true, owner = 'chart' } = {}) {
  const el = _ensurePingTooltip();
  el.dataset.owner = owner;
  el.innerHTML = (heading ? `<div class="ttl">${escapeHtml(lines[0] ?? '')}</div>` : '')
    + lines.slice(heading ? 1 : 0).map(line => `<div class="line">${escapeHtml(line)}</div>`).join('');
  placeHtmlTip(el, clientX, clientY);
  el.style.opacity = 1;
  return el;
}
// Viewport coordinates: the tooltip is position: fixed, so even hidden it never
// lengthens the page. Flipped left or up when it would leave the window.
function placeHtmlTip(el, clientX, clientY) {
  el.style.left = el.style.top = '0px';  // measure at full size, not squeezed against an edge
  const view = document.documentElement;
  let left = clientX + 14, top = clientY - 10;
  if (left + el.offsetWidth > view.clientWidth - 8) left = clientX - 14 - el.offsetWidth;
  if (top + el.offsetHeight > view.clientHeight - 8) top = clientY - 10 - el.offsetHeight;
  el.style.left = Math.max(8, left) + 'px';
  el.style.top = Math.max(8, top) + 'px';
}

// Copy a tooltip's text, saying so once at its foot (or that it failed).
function copyTipText(text) {
  const el = _ensurePingTooltip();
  const note = message => {
    el.querySelector('.foot.copied')?.remove();
    el.insertAdjacentHTML('beforeend', `<div class="foot copied">${message}</div>`);
  };
  copyToClipboard(text).then(() => note('Copied'), () => note('Copy failed'));
}

// Build a Chart.js tooltip config using the shared external HTML tooltip.
// entriesFor(i) -> [rows]; footerFor() -> string (optional); titleFor(i) -> string (optional).
function pingTooltipCfg(entriesFor, footerFor, titleFor) {
  const el = _ensurePingTooltip();
  return {
    enabled: false,
    external: (ctx) => {
      const { chart, tooltip } = ctx;
      // Only its own tooltip: one frame late, Chart.js would hide a hover tip.
      if (tooltip.opacity === 0) { if (el.dataset.owner === 'chart') el.style.opacity = 0; chart._tooltipText = ''; return; }
      el.dataset.owner = 'chart';
      const i = tooltip.dataPoints[0].dataIndex;
      const title = titleFor ? titleFor(i) : (chart.data.labels?.[i] ?? '');
      let html = `<div class="ttl">${escapeHtml(title)}</div><div class="grid">${pingRowsHTML(entriesFor(i))}</div>`;
      if (footerFor) html += `<div class="foot">${escapeHtml(footerFor())}</div>`;
      el.innerHTML = html;
      chart._tooltipText = el.innerText;  // a click copies it (htmlTooltip's onClick)
      const r = chart.canvas.getBoundingClientRect();
      placeHtmlTip(el, r.left + tooltip.caretX, r.top + tooltip.caretY);
      el.style.opacity = 1;
    }
  };
}

// History feature constants
const HISTORY_TIME_RANGES = [
  { value: 1, label: '1 hour' },
  { value: 6, label: '6 hours' },
  { value: 24, label: '24 hours' },
  { value: 168, label: '7 days' },
  { value: 720, label: '30 days' },
];
const _DEFAULT_HISTORY_HOURS = 24;
let defaultHistoryHours = parseFloat(lsGet('defaultHistoryHours')) || _DEFAULT_HISTORY_HOURS;

// History metric display names and colors
const HISTORY_METRICS = {
  containers: { name: 'Containers', help: 'Resource readings by full Docker ID. Recreated containers have separate traces; missing or stale observations leave gaps. CPU uses one core as 100%. RAM excludes reported inactive file cache. Collector samples preserve their read times; repeated samples are marked retained. In direct mode, Glances fetch time does not prove an upstream stats stream is advancing.', color: getCssColor('--color-accent'), unit: '%', perDevice: true, sideField: 'containers',
    fieldSelect: [
      { key: 'cpu_percent', label: 'CPU (%)', unit: '%' },
      { key: 'memory_gib', label: 'RAM (GiB)', unit: ' GiB' },
      { key: 'rx_mbps', label: 'Network receive (MB/s)', unit: ' MB/s' },
      { key: 'tx_mbps', label: 'Network send (MB/s)', unit: ' MB/s' },
      { key: 'read_mbps', label: 'Disk read (MB/s)', unit: ' MB/s' },
      { key: 'write_mbps', label: 'Disk write (MB/s)', unit: ' MB/s' },
    ] },
  cpu: { name: 'CPU', color: getCssColor('--color-accent'), unit: '%', hasMinMax: true },
  cpu_cores: { name: 'CPU Cores', color: getCssColor('--color-cpu-cores'), unit: '%', hasMinMax: true, centerLabel: 'Median', showMinMaxByDefault: true },
  cpu_freq: { name: 'CPU Clock', color: getCssColor('--color-cpu-freq'), unit: ' MHz', hasMinMax: true, centerLabel: 'Median', showMinMaxByDefault: true },
  memory: { name: 'Memory', color: getCssColor('--color-success'), unit: '%', hasUnitToggle: true, altUnit: ' GiB' },
  network: { name: 'Network', color: getCssColor('--color-download'), unit: 'MB/s', dual: true, colors: [getCssColor('--color-download'), getCssColor('--color-upload')], hasMinMax: true },
  disk: { name: 'Disk I/O', color: getCssColor('--color-read'), unit: 'MB/s', dual: true, colors: [getCssColor('--color-read'), getCssColor('--color-write')], hasMinMax: true },
  gpu: { name: 'GPU', color: getCssColor('--color-gpu'), unit: '%', perDevice: true },
  'gpu-mem': { name: 'GPU Memory', color: getCssColor('--color-gpu-mem'), unit: '%', hasUnitToggle: true, altUnit: ' GiB', perDevice: true },
  // sideField: /api/history leaves this record field out (it is heavy); the card fetches it alone.
  temps: { name: 'Temperatures', color: getCssColor('--color-warning'), unit: '°C', perDevice: true, sideField: 'temps' },
  // modeToggle: one button that switches the card into an alternative drawing (history.js createHistoryChart).
  fans: { name: 'Fan Speeds', color: getCssColor('--color-download'), unit: ' RPM', perDevice: true,
          modeToggle: { mode: 'range', title: 'One band: min / median / mean / max of all fans' } },
  power: { name: 'Power', color: getCssColor('--color-upload'), unit: ' W', perDevice: true },
  voltage: { name: 'Voltage', color: getCssColor('--color-download'), unit: ' V', perDevice: true, decimals: 3 },
  load: {
    name: 'System Load',
    color: getCssColor('--color-warning'),
    unit: '',
    triple: true,
    colors: [getCssColor('--color-warning'), getCssColor('--color-load-5m'), getCssColor('--color-load-15m')],
    labels: ['1m', '5m', '15m']
  },
  swap: { name: 'Swap', color: getCssColor('--color-swap'), unit: '%', hasUnitToggle: true, altUnit: ' GiB' },
  'network-interfaces': {
    name: 'Network Interfaces',
    color: getCssColor('--color-download'),
    unit: 'MB/s',
    perDevice: true
  },
  'disk-drives': {
    name: 'Physical Drive I/O',
    color: getCssColor('--color-read'),
    unit: 'MB/s',
    perDevice: true
  },
  'drive-usage': {
    name: 'Filesystems / Datasets',
    help: 'Used space includes children and snapshots for ZFS datasets when recorded; parent and child usage overlaps, so do not sum it. Older records may lack this measurement, leaving gaps even alongside newer points. Choose Reported used / referenced to see their original filesystem readings; inclusive totals cannot be reconstructed from them. Unmounted datasets are included. Available space may be shared; missing measurements remain gaps.',
    color: getCssColor('--color-download'),
    unit: ' GiB',
    perDevice: true,
    fieldSelect: [
      { key: 'used_gb', label: 'Used, including dataset children/snapshots (GiB)', unit: ' GiB' },
      { key: 'gb', label: 'Reported used / referenced (GiB)', unit: ' GiB' },
      { key: 'snapshots_gb', label: 'Dataset snapshots (GiB)', unit: ' GiB', requires: 'zfs' },
      { key: 'percent', label: 'Space %', unit: '%' },
      { key: 'free_gb', label: 'Available (GiB)', unit: ' GiB' },
      { key: 'total_gb', label: 'Size (GiB)', unit: ' GiB' },
      { key: 'read_mbps', label: 'Filesystem read (MB/s)', unit: ' MB/s' },
      { key: 'write_mbps', label: 'Filesystem write (MB/s)', unit: ' MB/s' },
      { key: 'inodes_percent', label: 'Inodes %', unit: '%' },
      { key: 'inodes_used', label: 'Inodes used', unit: '', decimals: 0 },
    ],
  },
  'physical-drives': {
    name: 'Physical Drives', color: getCssColor('--color-read'), unit: ' GiB', perDevice: true,
    help: 'Hardware fields belong to each physical device. Associated capacity fields describe each filesystem or pool it holds. Last known associations remain visible when unverified; dashed history segments mark uncertain readings, with details on hover. The same resource can appear under several mirror members: these are repeated measurements, not physical allocations to sum. Without any known association or capacity reading, no value is invented. Awake / asleep shows sampled collector observations, not exact transition times. Split cells contain multiple states; empty intervals and unverified readings are unknown. Hover over a cell for observation times.',
    fieldSelect: [
      { key: 'resource_used_gb', label: 'Associated filesystem / pool used (GiB)', unit: ' GiB' },
      { key: 'resource_size_gb', label: 'Associated filesystem / pool size (GiB)', unit: ' GiB' },
      { key: 'resource_percent', label: 'Associated filesystem / pool fill %', unit: '%' },
      { key: 'size_gb', label: 'Hardware size (GiB)', unit: ' GiB' },
      { key: 'power_state', label: 'Awake / asleep', unit: '' },
      { key: 'temperature_c', label: 'Temperature', unit: '°C' },
      { key: 'read_mbps', label: 'Read (MB/s)', unit: ' MB/s' },
      { key: 'write_mbps', label: 'Write (MB/s)', unit: ' MB/s' },
      { key: 'test_age_days', label: 'Successful long-test age (powered days)', unit: ' d' },
      { key: 'start_stop_count', label: 'Start/stop count', unit: '', decimals: 0 },
      { key: 'power_cycle_count', label: 'Power-cycle count', unit: '', decimals: 0 },
      { key: 'load_cycle_count', label: 'Head-load count', unit: '', decimals: 0 },
    ],
  },
  zfs: {
    name: 'ZFS Pools', color: getCssColor('--color-download'), unit: ' GiB', perDevice: true,
    help: 'Allocated, free and total space for each pool. Pool allocation is distinct from dataset usage and cannot be calculated by adding parent and child datasets.',
    fieldSelect: [
      { key: 'used_gb', label: 'Allocated (GiB)', unit: ' GiB' },
      { key: 'percent', label: 'Capacity %', unit: '%' },
      { key: 'free_gb', label: 'Free (GiB)', unit: ' GiB' },
      { key: 'size_gb', label: 'Pool size (GiB)', unit: ' GiB' },
    ],
  },
  'zfs-snapshots': {
    name: 'ZFS Snapshot Freshness', color: getCssColor('--color-warning'), unit: ' h', perDevice: true,
    fieldSelect: [{ key: 'age_hours', label: 'Newest qualifying snapshot age', unit: ' h' }],
  },
  ping: { name: 'Ping', color: getCssColor('--color-ping-0'), unit: ' ms', multiLine: true, hasMinMax: true },
  // grid: not a chart. The card draws passed / failed checks per time bucket from this
  // endpoint (alarms.js servicesGridHTML); the data is not in the history records.
  services: { name: 'Services', color: getCssColor('--color-success'), unit: '', grid: '/api/services/history',
    help: 'Each row shows recorded checks for one service. Green cells contain only passed checks; red cells include failures. Empty cells have no checks. Hover over a cell for its time range and results; the percentage counts recorded checks, not continuous uptime.' },
  alarms: { name: 'Alarm', color: getCssColor('--color-warning'), unit: '', grid: '/api/alarms/history',
    help: 'Recorded alarm events and current concerns as of the displayed snapshot time. Refresh to update. Select an alarm for its events, details and available actions. Missing observations do not imply that an alarm cleared.' },
  // Needs per-process logging on (History Settings); one line per process name.
  // fieldSelect: a dropdown picks which stat is drawn (the card's unitType holds its key);
  // an entry's optional decimals sets the tooltip precision (default 1).
  processes: {
    name: 'Top Processes', color: getCssColor('--color-accent'), unit: '%', perDevice: true, sideField: 'processes',
    fieldSelect: [
      { key: 'cpu_percent', label: 'CPU %', unit: '%' },
      { key: 'rss_mb', label: 'Memory (MiB)', unit: ' MiB' },
      { key: 'gpu_mem_mib', label: 'GPU memory (MiB)', unit: ' MiB' },
      { key: 'gpu_util_percent', label: 'GPU util %', unit: '%' },
      { key: 'disk_read_kbps', label: 'Disk read (KB/s)', unit: ' KB/s' },
      { key: 'disk_write_kbps', label: 'Disk write (KB/s)', unit: ' KB/s' },
      { key: 'threads', label: 'Threads', unit: '' },
    ],
  },
};

// Track active history cards
const historyCards = new Map(); // instance ID -> { id, metric, card, chart, ... }

// Endpoint discovery: which API endpoints does this backend support?
let availableEndpoints = null; // null = not yet loaded (assume all available), Set = loaded
let availableHistoryMetrics = null; // optional backend inventory; older servers use endpoint dependencies

// Map card IDs to the API endpoints they require (paths relative to /api)
const CARD_ENDPOINT_DEPS = {
  'gpu':          ['/4/gpu'],
  'gpu-mem':      ['/4/gpu'],
  'gpu-info':     ['/gpu-info'],
  'disk':         ['/disk-io'],
  'disk-drives':  ['/disk-io'],
  'network-interfaces': ['/network-io'],
  'zfs':          ['/storage-health'],
  'processes':    ['/processlist'],
  'mail':         ['/mail'],
  'hardware':     ['/storage-health'],
  'drive-health': ['/storage-health'],
  'power':        ['/sensors'],
  'voltage':      ['/4/sensors'],
  'services':     ['/services'],
  'containers':   ['/containers'],
};

async function fetchEndpointList() {
  try {
    const r = await safeFetch('/api/list-endpoints', {});
    if (r.ok) {
      const data = r.data;
      if (Array.isArray(data.endpoints)) {
        availableEndpoints = new Set(data.endpoints);
        availableHistoryMetrics = Array.isArray(data.history_metrics) ? new Set(data.history_metrics) : null;
      }
    }
  } catch (e) {
    // Backend doesn't support list-endpoints — assume all available
  }
}

function hideUnavailableCards() {
  applyCardVisibility();   // config.json is loaded by now: its hidden_cards apply
  // Starts hidden in index.html (no targets is the default), shown here.
  const services = document.querySelector('[data-card-id="services"]');
  if (services) services.style.display = servicesConfigured() ? '' : 'none';
  if (!servicesConfigured()) delete cardStatus.services;
  const containers = document.getElementById('containers-card');
  if (containers) containers.style.display = containersConfigured() ? '' : 'none';
  if (!containersConfigured()) delete cardStatus.containers;
  if (availableEndpoints === null) return;

  for (const [cardId, deps] of Object.entries(CARD_ENDPOINT_DEPS)) {
    const allAvailable = deps.every(ep => availableEndpoints.has(ep));
    if (!allAvailable) {
      const card = document.querySelector(`[data-card-id="${cardId}"]`);
      if (card) card.style.display = 'none';
      delete cardStatus[cardId];
    }
  }

  document.querySelectorAll('[data-history-metric]').forEach(button => {
    button.style.display = historyMetricAvailable(button.dataset.historyMetric) ? '' : 'none';
  });

  updateConnectionStatus();
}

// Which cards are shown. config.json hidden_cards is the host's default; this
// browser remembers only the cards changed here (localStorage cardVisibility,
// {id: shown}), so a card never touched keeps following the config. Hiding uses
// a class, never style.display, which belongs to the availability checks above.
let cardChoices = null;   // loaded on first use
function cardVisibilityChoices() {
  if (cardChoices === null) {
    try {
      const saved = JSON.parse(lsGet('cardVisibility'));
      cardChoices = saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
    } catch (e) {
      cardChoices = {};
    }
  }
  return cardChoices;
}
function cardShown(cardId) {
  // The single-card tab: the others are hidden, so the status line skips them.
  if (SOLO_CARD) return cardId === SOLO_CARD;
  const choice = cardVisibilityChoices()[cardId];
  if (typeof choice === 'boolean') return choice;
  return !(Array.isArray(dashboardConfig.hidden_cards) && dashboardConfig.hidden_cards.includes(cardId));
}
function applyCardVisibility() {
  userHiddenCards.clear();
  document.querySelectorAll('.grid .card[data-card-id]').forEach(card => {
    const shown = cardShown(card.dataset.cardId);
    card.classList.toggle('card-user-hidden', !shown);
    if (!shown) userHiddenCards.add(card.dataset.cardId);
  });
}
function setCardShown(cardId, shown) {
  cardVisibilityChoices()[cardId] = shown;
  lsSet('cardVisibility', JSON.stringify(cardChoices));
  applyCardVisibility();
  updateConnectionStatus();
}
// Back to the config's defaults (Reset Layout).
function resetCardVisibility() {
  cardChoices = {};
  lsRemove('cardVisibility');
  applyCardVisibility();
  updateConnectionStatus();
}

// The Services card and its history exist only with http_targets in config.json
// and a backend that checks them (the Lua one does not).
function containersConfigured() {
  return dashboardConfig.containers?.enabled === true &&
    (availableEndpoints === null || availableEndpoints.has('/containers'));
}
function servicesConfigured() {
  return Array.isArray(dashboardConfig.http_targets) && dashboardConfig.http_targets.length > 0 &&
    (availableEndpoints === null || availableEndpoints.has('/services'));
}

// Plugin cards (plugins/README.md) exist only with plugin_cards in config.json
// and a backend that runs them (the Lua one does not).
function pluginCardsConfigured() {
  return Array.isArray(dashboardConfig.plugin_cards) && dashboardConfig.plugin_cards.length > 0 &&
    (availableEndpoints === null || availableEndpoints.has('/plugin-cards'));
}

// History capability is independent of whether a particular device has data.
// Explicit inventories cover derived fields such as CPU clock; endpoint checks
// keep older servers compatible without coupling to a backend's name.
function historyMetricAvailable(metric) {
  const info = HISTORY_METRICS[metric];
  if (!info || (availableHistoryMetrics !== null && !availableHistoryMetrics.has(metric))) return false;
  if (metric === 'services' && !servicesConfigured()) return false;
  if (availableEndpoints === null) return true;
  const endpoint = info.grid ? info.grid.slice(4) : info.sideField ? '/history/field/' + info.sideField : '/history';
  if (!availableEndpoints.has(endpoint)) return false;
  return (CARD_ENDPOINT_DEPS[metric] || []).every(ep => availableEndpoints.has(ep));
}

// Helper to fetch with error tracking and timeout: returns {data, ok, errorType?, status?}
async function safeFetch(url, fallback, timeout = 5000) {
  // Skip fetch if endpoint is not available on this backend
  const match = url.match(/^\/api(\/[^?]*)/);
  if (match && availableEndpoints !== null && !availableEndpoints.has(match[1])) {
    return { data: fallback, ok: false, errorType: 'unavailable' };
  }

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), timeout);
  try {
    const r = await fetch(url, { signal: controller.signal });
    if (!r.ok) {
      return { data: fallback, ok: false, errorType: 'http', status: r.status };
    }
    const data = typeof fallback === 'string' ? await r.text() : await r.json();
    return { data, ok: true };
  } catch (err) {
    if (err.name === 'AbortError') {
      return { data: fallback, ok: false, errorType: 'timeout' };
    }
    return { data: fallback, ok: false, errorType: 'network', errorMessage: err.message };
  } finally {
    // Fetch resolves at the headers; keep the deadline through body consumption.
    clearTimeout(timeoutId);
  }
}

// Data cache for reducing API calls
const dataCache = {
  // Expire before the next 30 s poll: power_draw feeds the Power card.
  gpuInfo: { ttl: 10000, data: null, lastUpdate: null },
  cpuInfo: { ttl: Infinity, data: null, lastUpdate: null },
  systemInfo: { ttl: Infinity, data: null, lastUpdate: null },
  drives: { ttl: 60000, data: null, lastUpdate: null },
  processes: { ttl: 10000, data: null, lastUpdate: null },
  // Under the 30 s slow-poll interval: a ttl equal to it would still be "valid"
  // at the next tick and skip every other refresh. Capture results are stamped
  // with the capture's start (fetchSlowData), so the next tick finds them
  // expired however long the capture ran.
  networkProcesses: { ttl: 25000, data: null, lastUpdate: null },
  diskProcesses: { ttl: 25000, data: null, lastUpdate: null },
  ipInfo: { ttl: 60000, data: null, lastUpdate: null },
  mail: { ttl: 10000, data: null, lastUpdate: null },
  storageHealth: { ttl: 10000, data: null, lastUpdate: null },
  sensors: { ttl: 10000, data: null, lastUpdate: null },
  alarms: { ttl: 10000, data: null, lastUpdate: null },
  // Fast-poll snapshots: comfortably inside the minimum 30s observation lifetime.
  containers: { ttl: 10000, data: null, lastUpdate: null },
  services: { ttl: 10000, data: null, lastUpdate: null },
  // Below the fast poll: every poll asks, and the server answers from memory.
  pluginCards: { ttl: 1000, data: null, lastUpdate: null }
};

function isCacheValid(key) {
  const cache = dataCache[key];
  // A copy kept after a failed refresh is never served as a fresh answer.
  if (!cache || cache.data === null || cache.lastUpdate === null || cache.failed) return false;
  if (cache.ttl === Infinity) return true;
  return (Date.now() - cache.lastUpdate) < cache.ttl;
}

function updateCache(key, data, at = Date.now(), failed = false) {
  if (dataCache[key]) {
    dataCache[key].data = data;
    dataCache[key].lastUpdate = at;
    dataCache[key].failed = failed;
  }
}

function getCache(key) {
  return dataCache[key]?.data;
}
// Same, but null once the last SUCCESSFUL fetch is older than maxAgeMs: a
// snapshot whose refetches keep failing must not be drawn as live forever.
function getFreshCache(key, maxAgeMs) {
  const c = dataCache[key];
  return c?.lastUpdate && Date.now() - c.lastUpdate <= maxAgeMs ? c.data : null;
}

// Collector snapshots age before they reach the browser as well as afterward.
function getFreshSnapshot(key, maxAgeMs) {
  const snapshot = getFreshCache(key, maxAgeMs);
  if (snapshot?.status !== 'ok' || !Number.isFinite(snapshot.age_sec)) return null;
  const elapsedMs = Date.now() - dataCache[key].lastUpdate;
  return snapshot.age_sec * 1000 + elapsedMs <= maxAgeMs ? snapshot : null;
}

// The CPU core temperatures (e.g. 36 on a two-socket box: Glances labels socket 0's
// "Core N" and socket 1's "Core N <index>") collapse to one min / median / mean /
// max, for the live bars and the history band alike. `entries` are {label, value}
// objects; returns the aggregate (null when there are no cores) and the rest.
// Lua history appends the physical device/channel in brackets.
const CORE_TEMP_LABEL = /^Core \d+( \d+)?(?: \[[^\]]+\])?$/;
// min/max/mean/median of a list of numbers (the "band" shape used for the CPU
// cores and, in the fans history's range mode, for the fans); null when empty.
function rangeStats(nums) {
  const xs = nums.filter(v => v != null).sort((a, b) => a - b);
  if (xs.length === 0) return null;
  const mid = xs.length >> 1;
  return {
    min: xs[0],
    max: xs[xs.length - 1],
    mean: Math.round(xs.reduce((s, v) => s + v, 0) / xs.length * 10) / 10,
    median: xs.length % 2 ? xs[mid] : (xs[mid - 1] + xs[mid]) / 2,
    n: xs.length,
  };
}
function isCoreTemperature(row) {
  return row.kind === undefined ? CORE_TEMP_LABEL.test(row.label) : row.kind === 'cpu_core';
}
function aggregateCoreTemps(entries) {
  return {
    cores: rangeStats(entries.filter(e => isCoreTemperature(e)).map(e => e.value)),
    rest: entries.filter(e => !isCoreTemperature(e)),
  };
}

// A cooler core with a lower limit can be the one in danger. The band keeps
// its actual min/max geometry; its colour follows the most severe real reading.
function worstCoreTemperature(entries) {
  const severity = t => t.value >= t.critical ? 2 : t.value >= t.warning ? 1 : 0;
  return entries.filter(t => isCoreTemperature(t)).reduce((worst, t) =>
    !worst || severity(t) > severity(worst) ||
    (severity(t) === severity(worst) && t.value - t.warning > worst.value - worst.warning) ? t : worst, null);
}

function formatTimeAgo(timestamp) {
  return timestamp ? formatAgeSeconds((Date.now() - timestamp) / 1000) : '';
}

// Keep relative ages readable without changing the underlying timestamps.
function formatAgeSeconds(seconds) {
  if (!Number.isFinite(seconds)) return '';
  const secs = Math.max(0, Math.floor(seconds));
  if (secs < 10) return '<10s ago';
  if (secs < 60) return Math.floor(secs / 10) * 10 + 's ago';
  return formatDuration(secs) + ' ago';
}

function updateCacheDisplay(cardId, cacheKey) {
  const card = document.querySelector(`[data-card-id="${cardId}"]`);
  if (!card) return;
  const timeEl = card.querySelector('.cache-time');
  if (timeEl && dataCache[cacheKey]) {
    timeEl.textContent = formatTimeAgo(dataCache[cacheKey].lastUpdate);
  }
}

// Units on the page: sizes are binary (KiB, MiB, GiB, TiB, as the kernel and
// ZFS count them), rates are decimal (KB/s, MB/s, as disks and links are rated).
function formatBytes(bytes) {
  const kb = bytes / 1024;
  const mb = kb / 1024;
  const gb = mb / 1024;
  const tb = gb / 1024;
  if (mb < 1) return kb.toFixed(1) + ' KiB';
  if (gb < 1) return mb.toFixed(1) + ' MiB';
  if (tb < 1) return gb.toFixed(1) + ' GiB';
  return tb.toFixed(1) + ' TiB';
}

// A rate in decimal kilobytes per second: "0.52 KB/s", "12.0 KB/s", "3.4 MB/s".
function formatNetworkRate(kbps) {
  if (kbps < 1) return kbps.toFixed(2) + ' KB/s';
  if (kbps < 1000) return kbps.toFixed(1) + ' KB/s';
  return (kbps / 1000).toFixed(1) + ' MB/s';
}

// ============================================================================
// Reusable Dropdown Picker
// ============================================================================

let _activeDropdown = null;

/**
 * Create a dropdown picker popup positioned below a trigger element.
 * Only one picker can be open at a time (singleton).
 *
 * @param {Element} triggerEl - Element to position the picker below
 * @param {Object} opts
 * @param {Array<{value:*, label:string, group?:string, swatches?:string[]}>} opts.options - Preset options
 * @param {string} [opts.label] - Accessible title for a grouped picker
 * @param {*} opts.currentValue - Currently active value (highlighted)
 * @param {function(*):void} opts.onSelect - Called when a value is chosen
 * @param {Object|null} [opts.custom] - Custom input config, or null to omit
 * @param {string} [opts.custom.type] - 'number' or 'int'
 * @param {number} [opts.custom.min]
 * @param {number} [opts.custom.max]
 * @param {string} [opts.custom.step]
 * @param {string} [opts.custom.placeholder]
 * @returns {{close: function():void}}
 */
function createDropdownPicker(triggerEl, { options, currentValue, onSelect, custom, label: pickerLabel }) {
  if (_activeDropdown) _activeDropdown.close();

  const picker = document.createElement('div');
  picker.className = 'dropdown-picker';
  const grouped = options.some(option => option.group);
  if (grouped) {
    picker.classList.add('dropdown-picker-themed');
    picker.setAttribute('role', 'dialog');
    picker.setAttribute('aria-label', pickerLabel || 'Choose option');
    triggerEl.setAttribute('aria-haspopup', 'dialog');
    triggerEl.setAttribute('aria-expanded', 'true');
  }

  const isPreset = options.some(o => o.value === currentValue);
  let groupName, container = picker;

  options.forEach(({ value, label, checked, group, swatches }) => {
    if (!group) {
      groupName = undefined;
      container = picker;
    } else if (group !== groupName) {
      groupName = group;
      container = document.createElement('div');
      container.className = 'dropdown-picker-group';
      container.setAttribute('role', 'group');
      container.setAttribute('aria-label', group);
      const heading = document.createElement('div');
      heading.className = 'dropdown-picker-heading';
      heading.textContent = group;
      heading.setAttribute('aria-hidden', 'true');
      container.appendChild(heading);
      picker.appendChild(container);
    }
    if (typeof checked === 'boolean') {
      // A checklist entry toggles in place; the picker stays open for the next.
      const item = document.createElement('label');
      item.className = 'dropdown-picker-item dropdown-picker-check';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.checked = checked;
      box.addEventListener('change', () => onSelect(value, box.checked));
      item.append(box, label);
      picker.classList.add('dropdown-picker-checklist');
      container.appendChild(item);
      return;
    }
    const btn = document.createElement('button');
    btn.className = 'dropdown-picker-item';
    btn.type = 'button';
    btn.dataset.value = String(value);
    if (value === currentValue) btn.classList.add('active');
    btn.textContent = label;
    if (grouped) {
      const name = document.createElement('span');
      name.className = 'theme-name';
      name.textContent = label;
      btn.replaceChildren(name);
      btn.setAttribute('aria-pressed', String(value === currentValue));
      const palette = document.createElement('span');
      palette.className = 'theme-swatches';
      palette.setAttribute('aria-hidden', 'true');
      for (const color of swatches || []) {
        const swatch = document.createElement('span');
        swatch.className = 'theme-swatch';
        swatch.style.backgroundColor = color;
        palette.appendChild(swatch);
      }
      const mark = document.createElement('span');
      mark.className = 'theme-check';
      mark.textContent = value === currentValue ? '✓' : '';
      mark.setAttribute('aria-hidden', 'true');
      btn.append(palette, mark);
    }
    btn.addEventListener('click', () => {
      onSelect(value);
      close();
      if (grouped) triggerEl.focus({ preventScroll: true });
    });
    container.appendChild(btn);
  });

  if (custom) {
    const row = document.createElement('div');
    row.className = 'dropdown-picker-custom';
    const lbl = document.createElement('span');
    lbl.className = 'dropdown-picker-item' + (isPreset ? '' : ' active');
    lbl.textContent = 'Custom:';
    const input = document.createElement('input');
    input.type = 'number';
    input.className = 'dropdown-picker-input';
    if (custom.min != null) input.min = custom.min;
    if (custom.max != null) input.max = custom.max;
    input.step = custom.step || 'any';
    input.placeholder = custom.placeholder || '';
    if (!isPreset) input.value = currentValue;
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        const val = parseFloat(input.value);
        const lo = custom.min != null ? parseFloat(custom.min) : -Infinity;
        const hi = custom.max != null ? parseFloat(custom.max) : Infinity;
        if (!isNaN(val) && val >= lo && val <= hi) {
          onSelect(custom.type === 'int' ? Math.round(val) : val);
          close();
        }
      }
    });
    row.appendChild(lbl);
    row.appendChild(input);
    picker.appendChild(row);
  }

  document.body.appendChild(picker);

  const rect = triggerEl.getBoundingClientRect();
  picker.style.top = (rect.bottom + 4) + 'px';
  picker.style.left = rect.left + 'px';

  // Keep every picker within the screen, including long history-view lists.
  function positionPicker() {
    if (!picker.isConnected) return;
    const rect = triggerEl.getBoundingClientRect();
    // Measure at full available width before positioning: a cramped old left
    // offset can wrap rows and give the wrong height after a screen rotation.
    picker.style.left = '8px';
    const pr = picker.getBoundingClientRect();
    picker.style.left = Math.max(8, Math.min(rect.left, document.documentElement.clientWidth - pr.width - 8)) + 'px';
    picker.style.top = Math.max(8, Math.min(rect.bottom + 4, window.innerHeight - pr.height - 8)) + 'px';
    if (picker.contains(document.activeElement)) {
      document.activeElement.scrollIntoView({ block: 'nearest' });
    }
  }
  requestAnimationFrame(() => {
    positionPicker();
    if (grouped && picker.isConnected) {
      const selected = picker.querySelector('.dropdown-picker-item.active') || picker.querySelector('button');
      selected?.focus({ preventScroll: true });
      selected?.scrollIntoView({ block: 'nearest' });
    }
  });

  window.addEventListener('resize', positionPicker);
  if (grouped) {
    picker.addEventListener('keydown', event => {
      if (event.key === 'Escape') { event.preventDefault(); close(); triggerEl.focus(); return; }
      const buttons = [...picker.querySelectorAll('button.dropdown-picker-item')];
      if (event.key === 'Tab') {
        const edge = event.shiftKey ? buttons[0] : buttons[buttons.length - 1];
        if (document.activeElement === edge) {
          event.preventDefault();
          close();
          triggerEl.focus({ preventScroll: true });
        }
        return;
      }
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const index = buttons.indexOf(document.activeElement);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
        : (index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
      buttons[next]?.focus();
    });
    picker.addEventListener('focusout', event => {
      if (event.relatedTarget && !picker.contains(event.relatedTarget)) close();
    });
  }

  function onOutsideClick(e) {
    if (!picker.contains(e.target) && e.target !== triggerEl) close();
  }
  const outsideClickTimer = setTimeout(() => document.addEventListener('mousedown', onOutsideClick), 0);

  function close() {
    clearTimeout(outsideClickTimer);
    picker.remove();
    window.removeEventListener('resize', positionPicker);
    document.removeEventListener('mousedown', onOutsideClick);
    if (_activeDropdown?.picker === picker) _activeDropdown = null;
    if (grouped) triggerEl.setAttribute('aria-expanded', 'false');
  }

  _activeDropdown = { picker, close };
  return { close };
}
