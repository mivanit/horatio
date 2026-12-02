// Data stores (pre-filled with nulls so data appears at right edge "now")
const history = {
  cpu: Array(historyLength).fill(null),
  mem: Array(historyLength).fill(null),
  swap: Array(historyLength).fill(null),
  gpus: [],      // Array of arrays, one per GPU (initialized when detected)
  gpuMems: [],   // Array of arrays, one per GPU (initialized when detected)
  netIn: Array(historyLength).fill(null),
  netOut: Array(historyLength).fill(null),
  diskRead: Array(historyLength).fill(null),
  diskWrite: Array(historyLength).fill(null),
  diskDriveReads: [],   // Array of arrays, one per drive (initialized when detected)
  diskDriveWrites: [],  // Array of arrays, one per drive (initialized when detected)
  netIfaceIns: [],      // Array of arrays, one per network interface
  netIfaceOuts: [],
  pings: [],            // Array of arrays, one per ping target (initialized from config)
  // True for unmeasured slots: initial/resized padding and disconnect/pause
  // gaps. A measured failure can then stay null without losing its outage band.
  pingGap: Array(historyLength).fill(true),
  // Cross-core CPU spread: min/median/max across cores at each poll
  cpuCoresMin: Array(historyLength).fill(null),
  cpuCoresMedian: Array(historyLength).fill(null),
  cpuCoresMax: Array(historyLength).fill(null)
};

let gpuCount = 0;  // Track number of GPUs
let diskDriveCount = 0;  // Track number of disk drives
let diskDriveNames = [];  // Track drive names
let diskDriveIds = [];    // Identity survives label changes
let diskAccountingKey = null;
let liveDiskObservation = null;
let netIfaceIds = [];     // Accounting basis + interface name
let netIfaceNames = [];
let networkAccountingKey = null;

// Endpoints can miss polls independently. Keep each series' sample times with
// its values, so changing the polling interval cannot redate retained samples.
const historyTimes = new WeakMap();

function pushHistory(arr, value, timestamp = Date.now()) {
  let times = historyTimes.get(arr);
  if (!times) {
    times = Array(arr.length).fill(null);
    historyTimes.set(arr, times);
  }
  arr.push(value);
  times.push(timestamp);
  if (arr.length > historyLength) {
    arr.shift();
    times.shift();
  }
}

function resizeHistory(newLength) {
  const oldLength = historyLength;
  historyLength = newLength;

  const resizeArray = (arr) => {
    if (newLength > oldLength) {
      const padding = Array(newLength - arr.length).fill(arr === history.pingGap ? true : null);
      arr.unshift(...padding);
    } else {
      while (arr.length > newLength) arr.shift();
    }
    const times = historyTimes.get(arr);
    if (times) resizeArray(times);
  };

  resizeArray(history.cpu);
  resizeArray(history.mem);
  resizeArray(history.swap);
  resizeArray(history.netIn);
  resizeArray(history.netOut);
  resizeArray(history.diskRead);
  resizeArray(history.diskWrite);
  resizeArray(history.cpuCoresMin);
  resizeArray(history.cpuCoresMedian);
  resizeArray(history.cpuCoresMax);
  resizeArray(history.pingGap);
  history.pings.forEach(resizeArray);
  history.gpus.forEach(resizeArray);
  history.gpuMems.forEach(resizeArray);
  history.diskDriveReads.forEach(resizeArray);
  history.diskDriveWrites.forEach(resizeArray);
  history.netIfaceIns.forEach(resizeArray);
  history.netIfaceOuts.forEach(resizeArray);
  updatePingLossBand();
}

// Derived from the measured slots, so resizing and reconnect gaps must update
// the band too, even while polling is paused or the next ping request fails.
function updatePingLossBand() {
  const band = charts.ping.data.datasets[0];
  if (!band || band.label !== 'loss' || !history.pings.length) return;
  const targets = dashboardConfig.ping_targets || DEFAULT_PING_TARGETS;
  const colors = targets.map((_, i) => getCssColor('--color-ping-' + i) || GPU_COLORS[i % GPU_COLORS.length]);
  const slotLoss = i => targets.map((_, k) =>
    history.pings[k][i] == null && !history.pingGap[i] ? 1 : 0);
  band.data = history.pings[0].map((_, i) => slotLoss(i).some(loss => loss > 0) ? 1 : null);
  band.backgroundColor = history.pings[0].map((_, i) => {
    const losses = slotLoss(i);
    return losses.some(loss => loss > 0)
      ? pingBandPattern(targets.map((_, k) => ({ color: colors[k], loss: losses[k] })))
      : 'rgba(0,0,0,0)';
  });
}

// Generate time labels for x-axis (seconds ago). Padding has no sample time.
function generateTimeLabels(samples) {
  const now = Date.now();
  const times = historyTimes.get(samples) || Array(historyLength).fill(null);
  return times.map(time => time == null ? '' : Math.max(0, Math.round((now - time) / 1000)));
}

// Format time label (seconds ago -> human readable)
function formatTimeLabel(secsAgo) {
  if (secsAgo === '') return '';
  if (Number(secsAgo) === 0) return 'now';
  return secsAgo + 's';
}

// ============================================================================
// Shared chart styling (read from CSS variables, eliminates hex duplication)
// ============================================================================

const CHART_FONT_SIZE = getCssNumber('--chart-font-size', 16);
const CHART_RADIUS = getCssNumber('--chart-radius', 2);
const CHART_TOOLTIP = {
  enabled: true,
  backgroundColor: getCssColor('--bg-card'),
  borderColor: getCssColor('--border-color'),
  borderWidth: 1,
  titleColor: getCssColor('--text-secondary'),
  bodyColor: getCssColor('--text-primary'),
  bodyFont: { size: CHART_FONT_SIZE },
  cornerRadius: CHART_RADIUS,
  padding: 10,
};
const CHART_GRID = { color: getCssColor('--border-color') };
const CHART_TICK = { color: getCssColor('--text-muted'), font: { size: CHART_FONT_SIZE } };

// A y-axis number, short enough that axes of one width fit them all. A Chart.js
// tick callback: the decimals are those of the step between ticks, so ticks
// 0.002 apart (an idle box's MB/s) do not all read "0".
function axisNumber(v, i, ticks) {
  const size = Math.abs(v);
  if (size >= 1e6) return +(v / 1e6).toFixed(1) + 'M';
  if (size >= 1e4) return +(v / 1e3).toFixed(1) + 'k';
  const step = ticks && ticks.length > 1 ? Math.abs(ticks[1].value - ticks[0].value) : 1;
  const decimals = (String(+step.toPrecision(4)).split('.')[1] || '').length;
  return v.toLocaleString(undefined, { maximumFractionDigits: Math.min(decimals, 4) });
}

// Every history card keeps this much for its y axis (the unit and five-character
// numbers), so the plots, and the Services grid beside them, start at the same place.
const HISTORY_AXIS_WIDTH = Math.round(CHART_FONT_SIZE * 5.25);
// Room right of every history plot, so the newest point's marker is not cut off.
// Fixed, where Chart.js would size it by each chart's own markers.
const HISTORY_PLOT_INSET = 8;

// Ticks for a history time axis `width` px wide, from `min` to `max` (ms):
// [{ value, label }] at round local times, a whole number of steps from midnight.
// Midnight is labelled with its date. A tick whose label would reach past either
// end is left out, so the axis needs no room beyond the plot.
const HISTORY_TICK_MINUTES = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720];
const HISTORY_TICK_DAYS = [1, 2, 3, 7, 14, 30, 60, 90, 180, 365];
const HISTORY_TICK_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
function historyTicks(min, max, width) {
  const span = max - min;
  if (!(span > 0) || !(width > 0)) return [];
  const labelPx = CHART_FONT_SIZE * 0.6 * 6;  // "HH:mm", "MMM dd" in the chart font
  const most = Math.max(1, Math.floor(width / (labelPx * 1.6)));
  const minutes = HISTORY_TICK_MINUTES.find(m => span / (m * 60000) <= most);
  const days = minutes ? 0 : HISTORY_TICK_DAYS.find(d => span / (d * 86400000) <= most) || 365;
  const midnight = new Date(min);
  midnight.setHours(0, 0, 0, 0);
  const two = n => String(n).padStart(2, '0');
  const ticks = [];
  for (let k = 0; ; k++) {
    const at = new Date(midnight);
    if (minutes) at.setTime(midnight.getTime() + k * minutes * 60000);
    else at.setDate(at.getDate() + k * days);  // by calendar day: a DST day is not 24 h
    const value = at.getTime(), px = (value - min) / span * width;
    if (value > max) break;
    if (px < labelPx / 2 || px > width - labelPx / 2) continue;
    const dated = !minutes || (!at.getHours() && !at.getMinutes());
    ticks.push({ value, label: dated ? `${HISTORY_TICK_MONTHS[at.getMonth()]} ${at.getDate()}` : `${two(at.getHours())}:${two(at.getMinutes())}` });
  }
  // On a phone the only round tick may land too close to an edge. Keep one
  // centered label so both charts and state grids retain a readable time axis.
  if (!ticks.length && width >= labelPx) {
    const value = min + span / 2, at = new Date(value);
    ticks.push({ value, label: span > 86400000 ? `${HISTORY_TICK_MONTHS[at.getMonth()]} ${at.getDate()}` : `${two(at.getHours())}:${two(at.getMinutes())}` });
  }
  return ticks;
}
const CHART_X_AXIS = {
  display: true,
  ticks: {
    ...CHART_TICK,
    autoSkip: true,
    maxTicksLimit: 5,
    maxRotation: 0,
    minRotation: 0,
    callback: function(value, index) {
      const secs = this.chart.data.labels[index];
      return formatTimeLabel(secs);
    }
  },
  grid: { display: false },
  border: { display: false }
};
// Chart.js gives this axis at most half the canvas height and clips a rotated
// label that is longer from its start ("k10temp 0" drew as "0temp 0"), so a long
// name keeps its head and tail instead. The tooltip has the full name.
function barTickLabel(value) {
  const label = String(this.getLabelForValue(value));
  // 7 characters fit the shortest card; 8 can clip the first one on narrow cards.
  return label.length > 7 ? label.slice(0, 4) + '…' + label.slice(-2) : label;
}
const CHART_X_AXIS_BAR = {
  display: true,
  ticks: { ...CHART_TICK, autoSkip: false, maxRotation: 90, minRotation: 90, callback: barTickLabel },
  // drawTicks off: the 8 px Chart.js keeps for tick marks goes to the labels.
  grid: { display: false, drawTicks: false },
  border: { display: false }
};

function makeDataset(color, data, label) {
  const ds = {
    data: data,
    borderColor: color,
    backgroundColor: withAlpha(color, '20'),
    fill: true,
    tension: 0.4,
    pointRadius: 0,
    pointHoverRadius: 4,
    borderWidth: 2
  };
  if (label) ds.label = label;
  return ds;
}

function makeYAxis({ max, stepSize, precision, tickFormat }) {
  return {
    display: true, min: 0,
    ...(max !== undefined && { max }),
    ticks: { ...CHART_TICK, ...(stepSize && { stepSize }), ...(precision !== undefined && { precision }), callback: tickFormat },
    grid: CHART_GRID, border: { display: false }
  };
}

function buildChart({ type = 'line', data, tooltip, xAxis, yAxis }) {
  return {
    type,
    data: data || { labels: type === 'bar' ? [] : generateTimeLabels(), datasets: [] },
    plugins: type === 'bar' ? [] : [{
      id: 'sampleTimes',
      beforeUpdate(chart) {
        // Ping's first dataset is the derived loss band, not a sample series.
        const series = chart.data.datasets.find(dataset => historyTimes.has(dataset.data));
        chart.data.labels = generateTimeLabels(series?.data);
      }
    }],
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { intersect: false, mode: 'index' },
      plugins: { legend: { display: false }, tooltip: { ...CHART_TOOLTIP, ...tooltip } },
      scales: { x: xAxis || CHART_X_AXIS, y: yAxis },
      animation: { duration: 0 }
    }
  };
}

// Chart.js draws its tooltip inside the canvas, which cut off the long sensor notes
// on the short temps and fans charts. These use the page's HTML tooltip instead,
// kept on screen, and a left click copies its text.
function htmlTooltip(config) {
  const el = _ensurePingTooltip();
  config.options.plugins.tooltip.enabled = false;
  config.options.plugins.tooltip.external = ({ chart, tooltip }) => {
    if (tooltip.opacity === 0) { el.style.opacity = 0; chart._tooltipText = ''; return; }
    const lines = tooltip.body.flatMap(b => [...b.before, ...b.lines, ...b.after]).filter(Boolean);
    chart._tooltipText = [...tooltip.title, ...lines].join('\n');
    el.innerHTML = `<div class="ttl">${escapeHtml(tooltip.title.join(' '))}</div>`
      + lines.map(line => `<div class="line">${escapeHtml(line)}</div>`).join('');
    const r = chart.canvas.getBoundingClientRect();
    el.style.left = '0px';  // measure at full width, not squeezed against the right edge
    let left = r.left + tooltip.caretX + 14;
    if (left + el.offsetWidth > document.documentElement.clientWidth - 8) left = r.left + tooltip.caretX - 14 - el.offsetWidth;
    el.style.left = window.scrollX + Math.max(8, left) + 'px';
    el.style.top = window.scrollY + r.top + tooltip.caretY - 10 + 'px';
    el.style.opacity = 1;
  };
  config.options.onClick = (event, elements, chart) => {
    if (!chart._tooltipText) return;
    copyToClipboard(chart._tooltipText).then(() => el.insertAdjacentHTML('beforeend', '<div class="foot">Copied</div>'));
  };
  return config;
}

// Tooltip title helper (most charts use time labels)
const timeTitle = (ctx) => formatTimeLabel(ctx[0].label);

// MB/s tick formatter (adaptive precision)
const mbpsTick = (v) => { if (v < 1) return v.toFixed(2) + ' MB/s'; if (v < 10) return v.toFixed(1) + ' MB/s'; return v.toFixed(0) + ' MB/s'; };

// ============================================================================
// Chart config factories
// ============================================================================

function chartConfig(color, data) {
  return buildChart({
    data: { labels: generateTimeLabels(), datasets: [makeDataset(color, data)] },
    tooltip: { displayColors: false, callbacks: { title: timeTitle, label: (ctx) => ctx.parsed.y.toFixed(1) + '%' } },
    yAxis: makeYAxis({ max: 100, stepSize: 25, tickFormat: (v) => v + '%' })
  });
}

function pingChartConfig() {
  return buildChart({
    tooltip: { callbacks: { title: timeTitle, label: (ctx) => ctx.parsed.y != null ? ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(1) + ' ms' : '' } },
    yAxis: makeYAxis({ tickFormat: (v) => v + ' ms' })
  });
}

// Memory chart config (totalGiB stored in chart._totalGiB for tooltip)
function memChartConfig(color, data, totalGiB = 16) {
  return buildChart({
    data: { labels: generateTimeLabels(), datasets: [makeDataset(color, data)] },
    tooltip: { displayColors: false, callbacks: { title: timeTitle, label: function(ctx) {
      const gb = ctx.parsed.y;
      const totalGiB = ctx.chart._totalGiB || 16;
      const pct = totalGiB > 0 ? (gb / totalGiB * 100) : 0;
      return gb.toFixed(1) + ' GiB (' + pct.toFixed(1) + '%)';
    }}},
    yAxis: makeYAxis({ max: totalGiB, precision: 0, tickFormat: (v) => v + ' GiB' })
  });
}

function chartConfigDual(color1, color2, data1, data2, label1, label2) {
  return buildChart({
    data: { labels: generateTimeLabels(), datasets: [makeDataset(color1, data1, label1), makeDataset(color2, data2, label2)] },
    tooltip: { callbacks: { title: timeTitle, label: (ctx) => ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(2) + ' MB/s' } },
    yAxis: makeYAxis({ tickFormat: mbpsTick })
  });
}

function cpuCoresConfig() {
  return buildChart({
    type: 'bar',
    data: { labels: [], datasets: [{ data: [], backgroundColor: [], borderWidth: 0, borderRadius: CHART_RADIUS }] },
    tooltip: { titleFont: { size: CHART_FONT_SIZE }, displayColors: false, callbacks: { title: (ctx) => 'Core ' + ctx[0].label, label: (ctx) => ctx.parsed.y.toFixed(1) + '%' } },
    xAxis: CHART_X_AXIS_BAR,
    yAxis: makeYAxis({ max: 100, stepSize: 25, tickFormat: (v) => v + '%' })
  });
}

// Cross-core spread: shaded min->max band (max fills down to min) + median line.
function cpuCoresSpreadConfig() {
  const color = getCssColor('--color-cpu-cores');
  return buildChart({
    data: { labels: generateTimeLabels(), datasets: [
      // Band floor (invisible line, just the fill target for max below)
      { label: 'min', data: history.cpuCoresMin, borderColor: 'transparent',
        backgroundColor: 'transparent', fill: false, tension: 0.4, pointRadius: 0, borderWidth: 0 },
      // Band ceiling, filled down to the min dataset (index -1) -> shaded region
      { label: 'max', data: history.cpuCoresMax, borderColor: withAlpha(color, '55'),
        backgroundColor: withAlpha(color, '22'), fill: '-1', tension: 0.4, pointRadius: 0, borderWidth: 1 },
      // Median line (solid)
      { label: 'median', data: history.cpuCoresMedian, borderColor: color,
        backgroundColor: 'transparent', fill: false, tension: 0.4, pointRadius: 0, pointHoverRadius: 4, borderWidth: 2 }
    ]},
    tooltip: { callbacks: { title: timeTitle, label: (ctx) => ctx.parsed.y != null ? ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(1) + '%' : '' } },
    yAxis: makeYAxis({ max: 100, stepSize: 25, tickFormat: (v) => v + '%' })
  });
}

// Value scales (CPU core bars, process table). Their colors are --scale-* in
// style.css, read on first use; the fallbacks are the default theme's.
const MEMORY_STEPS_MB = [100, 512, 1024, 2048, 4096, 8192, 16384];
let _scales;
function scaleColors() {
  if (_scales) return _scales;
  const rgb = (name, fallback) => cssRgb(getCssColor(name)) || fallback;
  const defaultMemory = ['#628e70', '#5a9a5a', '#7ab856', '#eed535', '#ffb020', '#ff8830', '#ff5540', '#ff3030'];
  _scales = {
    low: rgb('--scale-low', [34, 197, 94]),
    mid: rgb('--scale-mid', [245, 158, 11]),
    high: rgb('--scale-high', [239, 68, 68]),
    idle: getCssColor('--scale-idle') || '#6b9979',
    infoLow: rgb('--scale-info-low', [148, 163, 184]),
    infoHigh: rgb('--scale-info-high', [59, 130, 246]),
    memory: defaultMemory.map((fallback, i) => getCssColor(`--scale-mem-${i}`) || fallback),
  };
  return _scales;
}

function mixRgb(from, to, ratio) {
  return `rgb(${[0, 1, 2].map(i => Math.round(from[i] + (to[i] - from[i]) * ratio)).join(', ')})`;
}

// Low to mid to high (green, yellow, red by default)
function getCoreColor(percent) {
  const s = scaleColors();
  return percent < 50 ? mixRgb(s.low, s.mid, percent / 50) : mixRgb(s.mid, s.high, (percent - 50) / 50);
}

function getNetworkRateColor(kbps) {
  // Idle color for very low rates (< 1 KB/s)
  if (kbps < 1) return scaleColors().idle;
  // Map network rate to 0-100 scale: 1 KB/s = 0%, 10 MB/s+ = 100%
  const percent = Math.min(100, (kbps / 10000) * 100);
  return getCoreColor(percent);
}

// Muted to vivid (gray-blue to blue by default) for informational metrics
// (threads, cpu time): not the low-to-high scale, since high isn't bad here.
function getInfoColor(value, maxValue) {
  if (!value) return null;
  const s = scaleColors();
  return mixRgb(s.infoLow, s.infoHigh, Math.min(100, (value / maxValue) * 100) / 100);
}

// Memory color in 8 steps of absolute size (same for RAM and GPU)
function getMemoryColor(bytes) {
  if (!bytes) return null;
  const mb = bytes / (1024 * 1024);
  const step = MEMORY_STEPS_MB.findIndex(limit => mb < limit);
  return scaleColors().memory[step === -1 ? MEMORY_STEPS_MB.length : step];
}

function gpuChartConfig() {
  return buildChart({
    tooltip: { callbacks: { title: timeTitle, label: (ctx) => ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(1) + '%' } },
    yAxis: makeYAxis({ max: 100, stepSize: 25, tickFormat: (v) => v + '%' })
  });
}

// GPU memory chart (totalGiB per GPU stored in chart._gpuMemTotals)
function gpuMemChartConfig() {
  return buildChart({
    tooltip: { callbacks: { title: timeTitle, label: function(ctx) {
      const gb = ctx.parsed.y;
      const totals = ctx.chart._gpuMemTotals || [];
      const totalGiB = totals[ctx.datasetIndex] || 0;
      const pct = totalGiB > 0 ? (gb / totalGiB * 100) : 0;
      return ctx.dataset.label + ': ' + gb.toFixed(1) + ' GiB (' + pct.toFixed(1) + '%)';
    }}},
    yAxis: makeYAxis({ max: 24, precision: 0, tickFormat: (v) => v + ' GiB' })
  });
}

function diskDrivesChartConfig() {
  return buildChart({
    tooltip: { callbacks: { title: timeTitle, label: (ctx) => ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(2) + ' MB/s' } },
    yAxis: makeYAxis({ tickFormat: mbpsTick })
  });
}

// The CPU cores are one floating bar [min, max] (dataset 0, a [lo, hi] datum) with a
// white median tick from dataset 1; the stats behind it sit in chart._cores for the tooltip.
function tempsChartConfig() {
  return htmlTooltip(buildChart({
    type: 'bar',
    data: { labels: [], datasets: [
      { data: [], backgroundColor: [], borderWidth: 0, borderRadius: CHART_RADIUS },
      { type: 'line', data: [], showLine: false, pointStyle: 'line', pointRadius: 10, pointHoverRadius: 10,
        pointBorderWidth: 2, pointBorderColor: getCssColor('--text-title'), pointHoverBorderColor: getCssColor('--text-title') },
    ] },
    tooltip: { displayColors: false, filter: (item) => item.datasetIndex === 0, callbacks: { label: (ctx) => {
      const c = ctx.chart._cores;
      if (c && ctx.dataIndex === ctx.chart._coreBandIndex) return `min ${c.min} · median ${c.median} · mean ${c.mean} · max ${c.max} °C (${c.n} cores)`;
      return ctx.parsed.y.toFixed(0) + '°C';
    }, afterLabel: ctx => ctx.chart._sensorDetails?.[ctx.dataIndex] || '' } },
    xAxis: CHART_X_AXIS_BAR,
    yAxis: makeYAxis({ max: 100, stepSize: 25, tickFormat: (v) => v + '°C' })
  }));
}

// Fans: RPM bars against the left axis and, when there are any, GPU fans (percent
// of their maximum; nvidia-smi gives no RPM) against a 0-100 % axis on the right,
// in their own colour so a bar's axis is plain. Each dataset is null where the
// other has the bar; grouped: false keeps every bar centred on its label.
function fansChartConfig() {
  const pctColor = getCssColor('--color-upload');
  const config = buildChart({
    type: 'bar',
    data: { labels: [], datasets: [
      { data: [], yAxisID: 'y', backgroundColor: getCssColor('--color-download'), borderWidth: 0, borderRadius: CHART_RADIUS, grouped: false },
      { data: [], yAxisID: 'y1', backgroundColor: pctColor, borderWidth: 0, borderRadius: CHART_RADIUS, grouped: false },
    ] },
    tooltip: { displayColors: false, filter: (item) => item.parsed.y != null, callbacks: {
      label: (ctx) => ctx.parsed.y.toFixed(0) + (ctx.datasetIndex === 1 ? '% of max' : ' RPM'),
      afterLabel: (ctx) => ctx.chart._sensorDetails?.[ctx.dataIndex] || '' } },
    xAxis: CHART_X_AXIS_BAR,
    // Not axisNumber: fans run in the low thousands, where it writes "1,500".
    yAxis: makeYAxis({ tickFormat: (v) => v >= 1000 ? (v/1000).toFixed(1) + 'k' : v })
  });
  config.options.scales.y1 = {
    display: false, position: 'right', min: 0, max: 100,
    ticks: { ...CHART_TICK, color: pctColor, stepSize: 50, callback: (v) => v + '%' },
    grid: { drawOnChartArea: false },
  };
  return htmlTooltip(config);
}

function getTempColor(temp, warning = 70, critical = 90) {
  if (temp >= critical) return COLORS.error;
  if (temp >= warning) return COLORS.warning;
  if (temp >= warning * 0.7) return getCssColor('--color-temp-mid');
  return COLORS.success;
}

function getDriveUsageColor(percent) {
  if (percent >= 90) return COLORS.error;
  if (percent >= 75) return COLORS.warning;
  return COLORS.success;
}

// config.json temp_labels / sensor_labels (the newer name, any sensor: temperature,
// fan, power): a display name, e.g. {"loc1": "I350 NIC", "f71889ed fan1": "CPU fan"};
// sensor_labels wins where both name a sensor. Display only: aliases never
// change the recorded identity or join unrelated series.
// Labels are derived from the record being plotted, never a live inventory cache.
// Generated chart rows and percentage fans have their own keys even when a real
// sensor happens to be named "Max", "Cores min", "other" or "GPU 0 fan".
function sensorReadingKey(label, unit = '') {
  return unit || label.startsWith('\0') || /^(Max|Cores (min|max|median|mean)|Fans (min|max|median|mean)|other)$/.test(label)
    ? '\0sensor:' + JSON.stringify([label, unit]) : label;
}
function sensorReadingDescriptor(key) {
  if (key.startsWith('\0sensor:')) {
    try {
      const value = JSON.parse(key.slice(8));
      if (Array.isArray(value) && value.length === 2 && value.every(v => typeof v === 'string')) return value;
    } catch (_) { /* an older raw label can contain any text */ }
  }
  return [key, ''];
}
// Normalized history keys occupy a separate namespace from every legacy label.
function sensorRecordEntries(record, metric) {
  if (record.sensor_schema === 1) return Object.entries(record[metric] || {}).map(([id, value]) => ({
    kind: 'sensor', ...record.sensor_meta?.[metric]?.[id], id, metric, key: '\0reading:' + JSON.stringify(id), value,
    label: record.sensor_meta?.[metric]?.[id]?.label || 'Unknown sensor',
  }));
  const entries = Object.entries(record[metric] || {}).map(([id, value]) => ({
    id, metric, key: sensorReadingKey(id), value, source: 'legacy',
    // Lua keeps channel IDs and original labels separately. Rules must see the
    // recorded label before filtering; series identity still comes from the ID.
    label: metric === 'voltage' && typeof record.voltage_labels?.[id] === 'string'
      ? record.voltage_labels[id] || id : id,
    unit: metric === 'temps' ? 'C' : metric === 'power' ? 'W' : metric === 'voltage' ? 'V' : 'RPM', legacy: true,
  }));
  if (metric === 'fans') entries.push(...Object.entries(record.gpu_fans || {}).map(([id, value]) => ({
    id, key: sensorReadingKey(id, '%'), label: id, value, unit: '%', source: 'legacy', legacy: true,
  })));
  return entries;
}
// History recorded before rows carried `selector` still has it as the locator
// inside the normalized ID: ["sensor-v1", source, metric, locator, ...].
// Parsed once per ID: history matches every rule against every row.
const voltageSelectors = new Map();
function voltageSelector(row) {
  if (typeof row.selector === 'string') return row.selector;
  if (typeof row.id !== 'string' || row.id[0] !== '[') return null;  // live or legacy ID
  if (!voltageSelectors.has(row.id)) {
    let selector = null;
    try {
      const id = JSON.parse(row.id);
      if (Array.isArray(id) && id[0] === 'sensor-v1' && typeof id[3] === 'string') selector = id[3];
    } catch (_) { /* not a normalized ID */ }
    voltageSelectors.set(row.id, selector);
  }
  return voltageSelectors.get(row.id);
}
// Display rules never change collection, history storage, or alarm coverage.
// History tests every rule against every row of every record: compile once.
const voltagePatterns = new Map();
function voltagePatternMatches(pattern, row) {
  if (typeof pattern !== 'string') return false;
  let re = voltagePatterns.get(pattern);
  if (!re) voltagePatterns.set(pattern, re = new RegExp('^' + pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$'));
  return [row.id, voltageSelector(row), row.label].some(value => typeof value === 'string' && re.test(value));
}
function voltageVisible(row) {
  const rules = dashboardConfig.voltage || {};
  const matches = list => Array.isArray(list) && list.some(pattern => voltagePatternMatches(pattern, row));
  return (!Array.isArray(rules.include) || matches(rules.include)) && !matches(rules.exclude);
}
function measurementDisplayLabel(row) {
  if (row.metric === 'voltage') {
    const labels = dashboardConfig.voltage?.labels;
    const label = labels && Object.entries(labels).find(([pattern, label]) =>
      typeof label === 'string' && voltagePatternMatches(pattern, row))?.[1];
    if (label) return label;
  }
  const alias = [row.id, row.selector, row.label].filter(Boolean).flatMap(key =>
    [dashboardConfig.sensor_labels?.[key], dashboardConfig.temp_labels?.[key]]).find(v => typeof v === 'string' && v);
  return alias || row.label;
}
function measurementReadNote(row) {
  return Number.isFinite(row.observed_at)
    ? `Read ${new Date(row.observed_at * 1000).toLocaleString()}${row.retained ? ' (cached)' : ''}` : '';
}
function measurementTempLimit(row) {
  const limits = dashboardConfig.temp_thresholds;
  const original = !row.id || row.legacy ? sensorOriginalLabel(row.label) : null;
  for (const key of [row.id, row.selector, row.label, original].filter(Boolean)) {
    const alias = dashboardConfig.sensor_labels?.[key] || dashboardConfig.temp_labels?.[key];
    for (const name of [key, alias]) if (name && Number.isFinite(limits?.[name])) return limits[name];
  }
  return null;
}

// Apply display overrides without mutating cached source descriptors.
function temperatureReading(row) {
  const result = { ...row, warning: row.warning ?? thresholds.temp_celsius, critical: row.critical ?? 90 };
  const own = measurementTempLimit(row);
  if (own != null) {
    result.warning = own;
    if (!(result.critical > own)) result.critical = own + 10;
  }
  return result;
}

// Compatibility for older servers with no normalized SMART descriptors.
function legacyDriveTemperature(drive) {
  return { label: drive.device, value: drive.temperature_c, source: 'smart', metric: 'temps', unit: 'C',
    warning: Number.isFinite(drive.drive_trip_c) ? drive.drive_trip_c - 5 : 50,
    critical: drive.drive_trip_c ?? 60 };
}

function sensorOriginalLabel(label) {
  const fan = /^@(.+)\/([^/]+)\/(fan\d+)$/.exec(label);
  return fan ? `${fan[2]} ${fan[3]}` : label.replace(/ \[[^\]]+\]$/, '');
}
function tempDisplayLabel(label, originalLabel) {
  const inferred = originalLabel === undefined;
  originalLabel ??= sensorOriginalLabel(label);
  const alias = [dashboardConfig.sensor_labels?.[label], dashboardConfig.temp_labels?.[label],
    dashboardConfig.sensor_labels?.[originalLabel], dashboardConfig.temp_labels?.[originalLabel]]
    .find(a => typeof a === 'string' && a);
  if (alias) return alias;
  const fan = /^@(.+)\/([^/]+)\/(fan\d+)$/.exec(label);
  if (fan && inferred) return `${originalLabel} (${fan[1].split('/').at(-1)})`;
  return originalLabel;
}

// Metadata belongs to this metric/window. A matching label in another metric or
// a sensor observed by an unrelated live poll cannot mark a series as legacy.
function historySensorLabels(keys, metadata = {}) {
  const originals = keys.map(key => {
    const [label] = sensorReadingDescriptor(key);
    const recorded = Object.prototype.hasOwnProperty.call(metadata, label) ? metadata[label] : null;
    return typeof recorded === 'string' && recorded ? recorded : sensorOriginalLabel(label);
  });
  const replaced = new Set(keys.flatMap((key, i) => {
    const [label] = sensorReadingDescriptor(key);
    return originals[i] !== label ? [originals[i]] : [];
  }));
  return keys.map(key => {
    const [label, unit] = sensorReadingDescriptor(key);
    const reserved = /^(Max|Cores (min|max|median|mean)|Fans (min|max|median|mean)|other)$/.test(label);
    if (reserved && key === label) return label; // a generated series has no sensor alias
    const recorded = Object.prototype.hasOwnProperty.call(metadata, label) ? metadata[label] : null;
    const display = replaced.has(label) ? label : tempDisplayLabel(label, typeof recorded === 'string' && recorded ? recorded : undefined);
    return reserved && !unit && display === label ? display + ' (sensor)' : display;
  });
}

function abbreviateSensorLabel(label) {
  const display = tempDisplayLabel(label);
  if (display !== sensorOriginalLabel(label)) return display;
  return display.replace(/^Package id \d+$/i, 'Pkg').replace(/^Core (\d+)$/i, 'C$1').replace(/^Composite$/i, 'NVMe');
}

function abbreviateGpuName(name) {
  if (!name) return '';
  return name.replace(/^NVIDIA\s+(GeForce\s+)?/i, '');
}

function updateGpuLegend(elementId, gpus) {
  const container = document.getElementById(elementId);
  if (gpus.length <= 1) {
    container.innerHTML = '';
    return;
  }
  let html = '';
  gpus.forEach((gpu, i) => {
    const color = GPU_COLORS[i % GPU_COLORS.length];
    const name = abbreviateGpuName(gpu.name);
    const label = (gpu._label || `GPU ${gpu.index ?? gpu.gpu_id ?? '?'}`) + (name ? `: ${name}` : '');
    html += `<span class="legend-item"><span class="legend-dot" style="background: ${color};"></span>${escapeHtml(label)}</span>`;
  });
  container.innerHTML = html;
}

function updateDiskDrivesLegend(elementId, driveNames, suffixes = ['R', 'W']) {
  const container = document.getElementById(elementId);
  if (!container) return;
  let html = '';
  driveNames.forEach((name, i) => {
    const escaped = escapeHtml(name);
    const color = GPU_COLORS[i % GPU_COLORS.length];
    html += `<span class="legend-item"><span class="legend-dot" style="background: ${color};"></span>${escaped} ${suffixes[0]}</span>`;
    html += `<span class="legend-item"><span class="legend-dot" style="background: ${color}; opacity: 0.5;"></span>${escaped} ${suffixes[1]}</span>`;
  });
  container.innerHTML = html;
}

// Initialize charts (colors read from CSS variables)
const charts = {
  cpu: new Chart(document.getElementById('cpu-chart'), chartConfig(getCssColor('--color-accent'), history.cpu)),
  cpuCores: new Chart(document.getElementById('cpu-cores-chart'), cpuCoresConfig()),
  cpuCoresSpread: new Chart(document.getElementById('cpu-cores-spread-chart'), cpuCoresSpreadConfig()),
  mem: new Chart(document.getElementById('mem-chart'), memChartConfig(getCssColor('--color-success'), history.mem, 16)),
  swap: new Chart(document.getElementById('swap-chart'), chartConfig(getCssColor('--color-warning'), history.swap)),
  gpu: new Chart(document.getElementById('gpu-chart'), gpuChartConfig()),
  gpuMem: new Chart(document.getElementById('gpu-mem-chart'), gpuMemChartConfig()),
  net: new Chart(document.getElementById('net-chart'), chartConfigDual(getCssColor('--color-download'), getCssColor('--color-upload'), history.netIn, history.netOut, '↓ In', '↑ Out')),
  disk: new Chart(document.getElementById('disk-chart'), chartConfigDual(getCssColor('--color-read'), getCssColor('--color-write'), history.diskRead, history.diskWrite, '↑ Read', '↓ Write')),
  diskDrives: new Chart(document.getElementById('disk-drives-chart'), diskDrivesChartConfig()),
  netInterfaces: new Chart(document.getElementById('net-interfaces-chart'), diskDrivesChartConfig()),
  temps: new Chart(document.getElementById('temps-chart'), tempsChartConfig()),
  fans: new Chart(document.getElementById('fans-chart'), fansChartConfig()),
  ping: new Chart(document.getElementById('ping-chart'), pingChartConfig())
};
