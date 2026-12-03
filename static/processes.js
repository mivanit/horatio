// The process table: per-process capture (nethogs, pidstat), its column
// definitions, merging the sources and rendering the rows.

// Capture state factory (shared by network and disk capture)
function createCaptureState({ name, timestampId, headerSelector, durationFn }) {
  const state = {
    capturing: false, error: false, captureStart: null, captureInterval: null, lastCaptureTime: null,
    requestPending: false,   // this page's own capture request is still out
    start() {
      state.clearError();
      state.capturing = true;
      state.captureStart = Date.now();
      function tick() {
        const el = document.getElementById(timestampId);
        const hdr = document.querySelector(headerSelector);
        if (el) {
          const elapsed = Math.floor((Date.now() - state.captureStart) / 1000);
          el.textContent = `${elapsed}s/${durationFn()}s`;
        }
        if (hdr) hdr.classList.add('capturing');
      }
      tick();
      state.captureInterval = setInterval(tick, 200);
    },
    stop() {
      state.capturing = false;
      state.captureStart = null;
      if (state.captureInterval) { clearInterval(state.captureInterval); state.captureInterval = null; }
      const hdr = document.querySelector(headerSelector);
      if (hdr) hdr.classList.remove('capturing');
    },
    setError() {
      state.error = true;
      const hdr = document.querySelector(headerSelector);
      if (hdr) hdr.classList.add('error');
    },
    clearError() {
      state.error = false;
      const hdr = document.querySelector(headerSelector);
      if (hdr) hdr.classList.remove('error');
    },
    handleResponse(data, capturedAt = Date.now()) {
      if (data && data.status === 'in_progress') {
        if (!state.capturing) state.start();
        return;
      }
      if (state.capturing) state.stop();
      if (data && data.error) {
        console.warn(name + ' processes error:', data.error, data.detail || '');
        state.setError();
        return;
      }
      state.clearError();
      if (data && Array.isArray(data)) {
        state.lastCaptureTime = capturedAt;
        renderUnifiedProcesses();
      }
    },
    getTimestamp() {
      if (state.capturing && state.captureStart) {
        const elapsed = Math.floor((Date.now() - state.captureStart) / 1000);
        return `${elapsed}s/${durationFn()}s`;
      }
      if (state.lastCaptureTime) return formatTimeAgo(state.lastCaptureTime);
      return '--';
    }
  };
  return state;
}

function pollCapture(state, cacheKey, url, timeout, tickAt) {
  if (isCacheValid(cacheKey)) {
    guard('processes', () => state.handleResponse(getCache(cacheKey), dataCache[cacheKey].lastUpdate));
  } else if (cardStatus.processes && !state.requestPending) {
    state.requestPending = true;
    if (!state.capturing) state.start();
    // Detached from the slow poll. Cache age starts before metadata waits;
    // the UI capture timer starts when start() runs above.
    safeFetch(url, [], timeout).then(result => {
      if (result.ok) {
        if (Array.isArray(result.data)) updateCache(cacheKey, result.data, tickAt);
        state.handleResponse(result.data, tickAt);
      } else {
        console.error(cacheKey + ' processes fetch failed:', result);
        state.stop();
        state.setError();
      }
    }).catch(error => {
      console.error(cacheKey + ' processes fetch error:', error);
      state.stop();
      state.setError();
    }).finally(() => { state.requestPending = false; });
  }
}

const networkCapture = createCaptureState({
  name: 'Network', timestampId: 'network-timestamp',
  headerSelector: '.network-header-group', durationFn: () => nethogsDuration
});
const diskCapture = createCaptureState({
  name: 'Disk', timestampId: 'disk-timestamp',
  headerSelector: '.disk-header-group', durationFn: () => diskDuration
});

// Unified processes table state
// The sort column and direction this browser chose; Reset Layout clears it.
const DEFAULT_PROCESS_SORT = { key: 'cpu_percent', dir: 'desc' };
// Only a sortable column that still exists: a key saved by an older release
// would leave the table unsorted with no header marked.
function savedProcessSort() {
  try {
    const saved = JSON.parse(lsGet('processSort'));
    if (PROCESS_COLUMNS.some(c => c.sortable && c.key === saved?.key) && (saved.dir === 'asc' || saved.dir === 'desc')) return { key: saved.key, dir: saved.dir };
  } catch (e) { /* the default */ }
  return { ...DEFAULT_PROCESS_SORT };
}
// Column widths in px by key that this browser chose by dragging a header's
// edge; all columns or none. Reset Layout and the fit button clear them.
// Without them the columns are fitted to the card (processAutoWidths).
let processColWidths = {};
try { processColWidths = JSON.parse(lsGet('processColWidths')) || {}; } catch { /* the defaults */ }
if (typeof processColWidths !== 'object' || Array.isArray(processColWidths)) processColWidths = {};

let processAutoWidths = null;  // the last fit, in PROCESS_COLUMNS order
const processWidthsCustom = () => PROCESS_COLUMNS.every(c => processColWidths[c.key] > 0);

// Dragged widths when every current column has one (a release may add a
// column), else the last fit, else the defaults. Fixed layout needs the table
// as wide as its columns.
function applyProcessColWidths(table) {
  const widths = processWidthsCustom() ? PROCESS_COLUMNS.map(c => processColWidths[c.key]) : processAutoWidths;
  table.querySelectorAll('col').forEach((el, i) => {
    el.style.width = widths ? widths[i] + 'px' : PROCESS_COLUMNS[i].width || 'auto';
  });
  table.style.width = widths ? widths.reduce((sum, w) => sum + w, 0) + 'px' : '';
  table.style.minWidth = widths ? '0' : '';
}

// Fit the columns unless this browser dragged its own widths: once, when the
// table first has rows. The card's fit button fits again (after a resize, or
// once values have grown); refitting by itself would make columns jump.
// A hidden card has no width to measure: the fit waits until it is shown.
function autoFitProcessColumns(table) {
  if (processWidthsCustom() || !table?.tBodies[0].rows.length || !table.parentElement?.clientWidth) return;
  processAutoWidths = fitProcessColumns(table);
  applyProcessColWidths(table);
}

// The card's fit button: drop dragged widths and fit again.
function refitProcessColumns() {
  processColWidths = {};
  lsRemove('processColWidths');
  autoFitProcessColumns(document.querySelector('#processes-table table.process-table'));
}

// Each text column as wide as most of its rows need: the 90th percentile of its
// cells' text, not the longest, so one long command line does not widen the
// column for every row (it ends in "…" and its full text is on hover). Never
// narrower than the column's header, and at most 480 px. Then the whole table
// is fitted to the card: the text columns give up space, down to their
// headers, until it fits (when it can); spare space goes to Path.
function fitProcessColumns(table) {
  const rows = [...table.tBodies[0].rows];
  table.classList.add('measuring');  // every cell on one line, as it is drawn
  // The text's own width plus the cell's padding, whatever width the cell has now.
  // A header's drag strip is positioned at its edge, so it is left out.
  const textWidth = el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const strip = el.querySelector(':scope > .col-resizer');
    if (strip) range.setEndBefore(strip);
    const style = getComputedStyle(el);
    return range.getBoundingClientRect().width + parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
  };
  const heads = PROCESS_COLUMNS.map(col => {
    const header = table.querySelector(`th[data-sort-key="${col.key}"]`);
    return header ? Math.ceil(textWidth(header)) : 0;
  });
  // The fit runs once, so a number column also fits its widest plausible value
  // (col.widest), measured in a real cell: later values can't outgrow it.
  const sampleWidth = (i, text) => {
    const cell = rows[0].cells[i], saved = cell.innerHTML;
    cell.textContent = text;
    const width = textWidth(cell);
    cell.innerHTML = saved;
    return width;
  };
  const widths = PROCESS_COLUMNS.map((col, i) => {
    const cells = rows.map(row => textWidth(row.cells[i])).sort((a, b) => a - b);
    // Numbers are never cut: their widest. Text ends in "…": what most rows need.
    const needed = col.cssClass.split(' ').includes('num-cell')
      ? Math.max(cells.at(-1), col.widest ? sampleWidth(i, col.widest) : 0)
      : cells[Math.min(cells.length - 1, Math.floor(cells.length * 0.9))];
    return Math.ceil(Math.min(480, Math.max(needed, heads[i])));
  });
  // A group header (the capture controls over Up/Down, Read/Write) needs its
  // columns wide enough together; any shortfall is shared between them.
  let first = 0;
  for (const th of table.tHead.rows[0].cells) {
    const span = th.colSpan;
    const have = widths.slice(first, first + span).reduce((sum, w) => sum + w, 0);
    const need = span > 1 ? textWidth(th) : 0;
    for (let i = first; i < first + span && need > have; i++) widths[i] += Math.ceil((need - have) / span);
    first += span;
  }
  table.classList.remove('measuring');
  // Fit the card. Only text columns shrink (they end in "…"), and only when
  // that makes the table fit: a card too narrow for that scrolls anyway, so
  // its text columns keep their width rather than shrink to their headers.
  const available = table.parentElement.clientWidth - 1;  // a collapsed border can add a pixel
  const text = ['name', 'path', 'username'].map(key => PROCESS_COLUMNS.findIndex(col => col.key === key)).filter(i => i >= 0);
  const total = () => widths.reduce((sum, w) => sum + w, 0);
  const slack = text.reduce((sum, i) => sum + widths[i] - heads[i], 0);
  const excess = total() - available;
  if (excess > 0 && excess <= slack) {
    const share = excess / slack;
    for (const i of text) widths[i] -= Math.ceil((widths[i] - heads[i]) * share);
  }
  const path = PROCESS_COLUMNS.findIndex(col => col.key === 'path');
  if (path >= 0 && total() < available) widths[path] += available - total();
  return widths;
}

let lastProcessRowsHtml = null; // the <tbody> markup last written; null when the table shell is gone
let lastGpuProcesses = []; // Cache GPU process data for joining
let lastGpuProcessesTime = null; // Track when GPU data was last fetched

// Update process table max-height based on process count
function updateProcessTableHeight() {
  const rowHeight = 29;
  const headerHeight = 60;
  const calculatedHeight = headerHeight + (topProcessesLimit * rowHeight) + 20;
  const finalHeight = Math.max(200, Math.min(800, calculatedHeight));
  document.documentElement.style.setProperty('--table-max-height-large', finalHeight + 'px');
}

// GPU data TTL in milliseconds (30 seconds)
const GPU_PROCESS_TTL = 30000;

// Factory for rate columns (network/disk I/O)
// Note on fallback patterns:
// - getValue uses ?? 0 (nullish coalescing) for sorting, since 0 is a valid rate
// - render uses !== undefined check to distinguish "no data" from "0 rate"
// - color follows same pattern as render
function createRateColumn(key, label, field, width, group) {
  return {
    key,
    label,
    group,
    sortable: true,
    width,
    getValue: (p) => p[field] ?? 0,
    // nethogs, pidstat and Glances' per-process counters are KiB/s (1024-byte
    // KB); every rate on the page is shown in decimal KB/s and MB/s.
    render: (p) => p[field] !== undefined ? formatNetworkRate(p[field] * 1.024) : '',
    color: (p) => p[field] !== undefined ? getNetworkRateColor(p[field]) : null,
    widest: '999.9 MB/s',
    cssClass: 'num-cell'
  };
}

// Get column indices for a given group (e.g., 'network', 'disk', 'gpu')
function getColumnIndicesByGroup(group) {
  return PROCESS_COLUMNS
    .map((col, i) => col.group === group ? i : -1)
    .filter(i => i >= 0);
}

// Status code descriptions for tooltips
const STATUS_LABELS = {
  'R': 'Running - actively executing',
  'S': 'Sleeping - waiting for event',
  'I': 'Idle - kernel thread',
  'D': 'Disk sleep - uninterruptible I/O (may be stuck)',
  'T': 'Stopped - by signal',
  't': 'Tracing - being debugged',
  'Z': 'Zombie - dead but not reaped',
  'X': 'Dead'
};

// Process table column definitions (extensible - add new columns here)
// Each column can have a 'group' property for grouped header controls
// Order: Process, Path, CPU, Mem, GPU Mem, Network, Disk, CPU Time, Process Info
const PROCESS_COLUMNS = [
  {
    key: 'name',
    label: 'Process',
    group: null,
    sortable: true,
    width: '20ch',
    getValue: (p) => p.display_name || p.name || '',
    render: (p) => {
      const name = p.display_name || p.name || '';
      return `<span data-tip="${escapeHtml(name)}">${escapeHtml(name)}</span>`;
    },
    cssClass: 'name-cell'
  },
  {
    key: 'path',
    label: 'Path',
    group: null,
    sortable: false,
    width: '28ch',
    getValue: (p) => p.display_path || p.path || '',
    render: (p) => {
      const path = p.display_path || p.path || '';
      return `<span data-tip="${escapeHtml(path)}">${escapeHtml(path)}</span>`;
    },
    cssClass: 'path-cell'
  },
  {
    key: 'cpu_percent',
    label: 'CPU',
    group: null,
    sortable: true,
    width: '11ch',
    getValue: (p) => p.cpu_percent ?? -1,
    render: (p) => Number.isFinite(p.cpu_percent) ? p.cpu_percent.toFixed(1) + '%' : '',
    widest: '6400.0%',
    color: (p) => Number.isFinite(p.cpu_percent) ? getCoreColor(Math.min(p.cpu_percent, 100)) : null,
    cssClass: 'num-cell'
  },
  {
    key: 'memory_rss',
    label: 'Mem',
    group: null,
    sortable: true,
    width: '14ch',
    widest: '1023.9 MiB',
    getValue: (p) => p.memory_info?.rss || 0,
    render: (p) => {
      const rss = p.memory_info?.rss;
      if (!rss) return '';
      return formatBytes(rss);
    },
    color: (p) => getMemoryColor(p.memory_info?.rss),
    cssClass: 'num-cell'
  },
  {
    key: 'gpu_memory_mib',
    label: 'GPU',
    group: null,
    sortable: true,
    width: '14ch',
    widest: '1023.9 MiB',
    getValue: (p) => p.gpu_memory_mib || 0,
    render: (p) => {
      if (!p.gpu_memory_mib) return '';
      // Hover names the GPU(s) this process holds memory on; the cell is the
      // sum over them (gpu_indices is aggregated per pid in fetchDataOnce).
      const gpus = [...new Set(p.gpu_indices ?? [p.gpu_index])].filter(i => i != null).sort((a, b) => a - b);
      const tip = gpus.length ? `GPU ${gpus.join(', ')}` : 'GPU';
      return `<span data-tip="${escapeHtml(tip)}">${formatBytes(p.gpu_memory_mib * 1024 * 1024)}</span>`;
    },
    color: (p) => getMemoryColor(p.gpu_memory_mib * 1024 * 1024),  // MiB to bytes
    cssClass: 'num-cell'
  },
  {
    key: 'gpu_util_percent',
    label: 'GPU %',
    group: null,
    sortable: true,
    width: '10ch',
    widest: '800%',
    getValue: (p) => p.gpu_util_percent ?? -1,
    // SM utilization from nvidia-smi pmon, summed over the process's GPUs; the
    // hover lists each GPU's own figure. Empty when the driver had no sample for
    // this pid in the window (an idle process): unknown, not 0.
    render: (p) => {
      if (p.gpu_util_percent == null) return '';
      const per = (p.gpu_utils ?? []).filter(u => u.sm != null).map(u => `GPU ${u.gpu}: ${u.sm}% SM, ${u.mem != null ? u.mem + '%' : '--'} mem bandwidth`);
      return `<span data-tip="${escapeHtml(per.join('; ') || 'SM utilization')}">${p.gpu_util_percent.toFixed(0)}%</span>`;
    },
    color: (p) => p.gpu_util_percent == null ? null : getCoreColor(Math.min(p.gpu_util_percent, 100)),
    cssClass: 'num-cell'
  },
  createRateColumn('net_up', 'Up', 'net_up', '15ch', 'network'),
  createRateColumn('net_down', 'Down', 'net_down', '15ch', 'network'),
  createRateColumn('disk_read', 'Read', 'disk_read', '15ch', 'disk'),
  createRateColumn('disk_write', 'Write', 'disk_write', '15ch', 'disk'),
  {
    key: 'cpu_time_user',
    label: 'User',
    group: 'cpu_time',
    sortable: true,
    width: '15ch',
    widest: '999.9 Ks',
    getValue: (p) => p.cpu_times?.user || 0,
    render: (p) => {
      const val = p.cpu_times?.user;
      if (val === undefined) return '';
      if (val < 1000) return val.toFixed(0) + 's';
      return (val / 1000).toFixed(1) + ' Ks';
    },
    color: (p) => getInfoColor(p.cpu_times?.user, 10000),
    cssClass: 'num-cell'
  },
  {
    key: 'cpu_time_system',
    label: 'Sys',
    group: 'cpu_time',
    sortable: true,
    width: '15ch',
    widest: '999.9 Ks',
    getValue: (p) => p.cpu_times?.system || 0,
    render: (p) => {
      const val = p.cpu_times?.system;
      if (val === undefined) return '';
      if (val < 1000) return val.toFixed(0) + 's';
      return (val / 1000).toFixed(1) + ' Ks';
    },
    color: (p) => getInfoColor(p.cpu_times?.system, 10000),
    cssClass: 'num-cell'
  },
  {
    key: 'num_threads',
    label: 'Thr',
    group: 'process_info',
    sortable: true,
    width: '8ch',
    widest: '9999',
    getValue: (p) => p.num_threads || 0,
    render: (p) => p.num_threads || '',
    color: (p) => getInfoColor(p.num_threads, 100),
    cssClass: 'num-cell process-info-cell'
  },
  {
    key: 'status',
    label: 'State',
    group: 'process_info',
    sortable: true,
    width: '11ch',
    getValue: (p) => p.status || '',
    render: (p) => {
      const s = p.status || '';
      return `<span data-tip="${escapeHtml(STATUS_LABELS[s] || s)}">${escapeHtml(s)}</span>`;
    },
    color: (p) => {
      const s = p.status;
      if (s === 'R') return getCssColor('--color-proc-running');  // green - running
      if (s === 'Z' || s === 'X') return COLORS.error;  // red - problem
      if (s === 'D' || s === 'T' || s === 't') return COLORS.warning;  // orange - attention
      return null;  // S, I - no color (gray text)
    },
    cssClass: 'num-cell process-info-cell'
  },
  {
    key: 'username',
    label: 'Owner',
    group: 'process_info',
    sortable: true,
    width: '10ch',
    getValue: (p) => p.username || '',
    render: (p) => {
      const user = p.username || '';
      return `<span data-tip="${escapeHtml(user)}">${escapeHtml(user)}</span>`;
    },
    cssClass: 'name-cell process-info-cell'
  }
];
// After PROCESS_COLUMNS: savedProcessSort checks the saved key against it.
let processSort = savedProcessSort();

// Helper to enrich a process with data from network, disk, and GPU sources
function enrichProcessData(proc, networkByPid, diskByPid, gpuByPid) {
  const net = networkByPid[proc.pid];
  const disk = diskByPid[proc.pid];
  const gpu = gpuByPid[proc.pid];
  return {
    ...proc,
    net_up: net?.sent_kbps,
    net_down: net?.recv_kbps,
    disk_read: disk?.read_kbps,
    disk_write: disk?.write_kbps,
    gpu_index: gpu?.gpu_index,
    gpu_memory_mib: gpu?.gpu_memory_mib,
    gpu_indices: gpu?.gpu_indices,
    gpu_util_percent: gpu?.gpu_util_percent,
    gpu_utils: gpu?.gpu_utils
  };
}

// Helper to create a base process object from CPU data or fallback values
function createBaseProcess(pid, cpuProc, fallbackName, fallbackPath) {
  return {
    pid,
    name: cpuProc?.name || fallbackName || 'unknown',
    display_name: cpuProc?.display_name || cpuProc?.name || fallbackName || 'unknown',
    path: cpuProc?.path || fallbackPath || '',
    display_path: cpuProc?.display_path || cpuProc?.path || fallbackPath || '',
    // Only Glances' process list has these; a process found by nethogs, pidstat
    // or nvidia-smi alone has them unmeasured (a blank cell), not 0.
    cpu_percent: cpuProc?.cpu_percent ?? null,
    memory_percent: cpuProc?.memory_percent ?? null,
    memory_info: cpuProc?.memory_info || null,
    num_threads: cpuProc?.num_threads ?? null,
    status: cpuProc?.status || '',
    username: cpuProc?.username || '',
    cpu_times: cpuProc?.cpu_times || null
  };
}

// Helper to build a PID lookup map from an array of processes
function buildPidMap(arr) {
  const map = {};
  if (Array.isArray(arr)) {
    arr.forEach(p => { if (p.pid) map[p.pid] = p; });
  }
  return map;
}

// Set up event delegation for process table (called once at startup)
// This avoids adding new listeners on every render, preventing memory leaks
function initProcessTableListeners() {
  const processesTable = document.getElementById('processes-table');
  if (!processesTable) return;

  // Event delegation for sortable headers
  // Drag a header's right edge to resize that column. The first drag fixes
  // every column at its current width, so only the dragged one changes.
  processesTable.addEventListener('pointerdown', (e) => {
    const handle = e.target.closest('.col-resizer');
    const table = handle?.closest('table');
    const cells = table?.tBodies[0].rows[0]?.cells;
    if (!cells || e.button !== 0) return;
    e.preventDefault();
    // Widths become this browser's own only once the strip really moves: a
    // plain click on it (aiming for the sort) changes nothing.
    const widths = PROCESS_COLUMNS.map((col, i) => Math.round(cells[i].getBoundingClientRect().width));
    const key = handle.dataset.colKey, index = PROCESS_COLUMNS.findIndex(col => col.key === key), x0 = e.clientX;
    let moved = false;
    const move = ev => {
      if (!moved && Math.abs(ev.clientX - x0) < 2) return;
      if (!moved) PROCESS_COLUMNS.forEach((col, i) => { processColWidths[col.key] = widths[i]; });
      moved = true;
      processColWidths[key] = Math.max(32, Math.round(widths[index] + ev.clientX - x0));
      applyProcessColWidths(table);
    };
    handle.setPointerCapture(e.pointerId);
    handle.addEventListener('pointermove', move);
    handle.addEventListener('lostpointercapture', () => {
      handle.removeEventListener('pointermove', move);
      if (moved) lsSet('processColWidths', JSON.stringify(processColWidths));
    }, { once: true });
  });

  processesTable.addEventListener('click', (e) => {
    if (e.target.closest('.col-resizer')) return;  // the end of a resize, not a sort
    // Handle sort clicks
    const th = e.target.closest('th.sortable');
    if (th) {
      const key = th.dataset.sortKey;
      if (processSort.key === key) {
        processSort.dir = processSort.dir === 'asc' ? 'desc' : 'asc';
      } else {
        processSort.key = key;
        processSort.dir = 'desc';
      }
      lsSet('processSort', JSON.stringify(processSort));
      renderUnifiedProcesses();
      return;
    }

    // Handle network refresh button
    if (e.target.id === 'network-refresh-btn' || e.target.closest('#network-refresh-btn')) {
      dataCache.networkProcesses.data = null;
      dataCache.networkProcesses.lastUpdate = null;
      fetchSlowData();
      return;
    }

    // Handle disk refresh button
    if (e.target.id === 'disk-refresh-btn' || e.target.closest('#disk-refresh-btn')) {
      dataCache.diskProcesses.data = null;
      dataCache.diskProcesses.lastUpdate = null;
      fetchSlowData();
      return;
    }
  });

  // Event delegation for duration picker triggers
  processesTable.addEventListener('click', (e) => {
    const target = e.target.closest('#nethogs-duration-table');
    if (target) {
      createDropdownPicker(target, {
        options: [1, 3, 5, 10, 30, 60].map(n => ({ value: n, label: n + 's' })),
        currentValue: nethogsDuration,
        onSelect: (val) => {
          nethogsDuration = val;
          lsSet('nethogsDuration', nethogsDuration);
          target.textContent = val + 's';
        },
        custom: { type: 'int', min: 1, max: 60, placeholder: 'secs' },
      });
      return;
    }

    const diskTarget = e.target.closest('#disk-duration-table');
    if (diskTarget) {
      createDropdownPicker(diskTarget, {
        options: [1, 3, 5].map(n => ({ value: n, label: n + 's' })),
        currentValue: diskDuration,
        onSelect: (val) => {
          diskDuration = val;
          lsSet('diskDuration', diskDuration);
          diskTarget.textContent = val + 's';
        },
        custom: { type: 'int', min: 1, max: 10, placeholder: 'secs' },
      });
    }
  });
}

function renderUnifiedProcesses() {
  const processesTable = document.getElementById('processes-table');
  const processesValueEl = document.getElementById('processes-value');

  // Get data from all sources
  const processList = getCache('processes') || [];
  const networkProcesses = getCache('networkProcesses') || [];
  const diskProcesses = getCache('diskProcesses') || [];
  // Use GPU data only if it's not stale (within TTL)
  const gpuDataFresh = lastGpuProcessesTime && (Date.now() - lastGpuProcessesTime < GPU_PROCESS_TTL);
  const gpuProcesses = gpuDataFresh ? (lastGpuProcesses || []) : [];

  // Only show "no data" if ALL sources are empty
  const hasAnyData =
    (Array.isArray(processList) && processList.length > 0) ||
    gpuProcesses.length > 0 ||
    (Array.isArray(networkProcesses) && networkProcesses.length > 0) ||
    (Array.isArray(diskProcesses) && diskProcesses.length > 0);

  if (!hasAnyData) {
    processesTable.innerHTML = '<div class="empty-state">No process data</div>';
    lastProcessRowsHtml = null;
    processesValueEl.textContent = 'of --';  // not the last count
    updateCardNoData('processes', false);
    return;
  }

  // Build lookup maps by PID
  const processListByPid = buildPidMap(processList);
  const networkByPid = buildPidMap(networkProcesses);
  const diskByPid = buildPidMap(diskProcesses);

  // Aggregate GPU data by PID (handles multi-GPU processes)
  const gpuByPid = {};
  gpuProcesses.forEach(p => {
    if (!p.pid) return;

    if (!gpuByPid[p.pid]) {
      // Create a clean aggregation object with explicit properties
      gpuByPid[p.pid] = {
        pid: p.pid,
        name: p.name,
        process_name: p.process_name,
        path: p.path,
        gpu_indices: [p.gpu_index],
        gpu_memory_mib: p.gpu_memory_mib || 0,
        // SM % summed over GPUs (null until one GPU reports a sample); per-GPU detail for the hover
        gpu_util_percent: p.gpu_util_percent ?? null,
        gpu_utils: [{ gpu: p.gpu_index, sm: p.gpu_util_percent ?? null, mem: p.gpu_mem_util_percent ?? null }]
      };
    } else {
      // Aggregate into existing object
      const agg = gpuByPid[p.pid];
      agg.gpu_memory_mib += p.gpu_memory_mib || 0;
      agg.gpu_indices.push(p.gpu_index);
      if (p.gpu_util_percent != null) agg.gpu_util_percent = (agg.gpu_util_percent ?? 0) + p.gpu_util_percent;
      agg.gpu_utils.push({ gpu: p.gpu_index, sm: p.gpu_util_percent ?? null, mem: p.gpu_mem_util_percent ?? null });
    }
  });

  // True union of all process sources
  // 1. Start with CPU/memory processes (enriched with other data)
  let procs = processList
    .filter(p => p.cpu_percent > 0 || p.memory_percent > 0)
    .map(p => enrichProcessData(p, networkByPid, diskByPid, gpuByPid));

  // Track which PIDs we've already included
  const includedPids = new Set(procs.map(p => p.pid));

  // 2. Add GPU-only processes (not in CPU list)
  gpuProcesses.forEach(gpu => {
    if (gpu.pid && !includedPids.has(gpu.pid)) {
      includedPids.add(gpu.pid);
      const cpuProc = processListByPid[gpu.pid];
      const base = createBaseProcess(gpu.pid, cpuProc, gpu.name || gpu.process_name, gpu.path);
      const enriched = enrichProcessData(base, networkByPid, diskByPid, gpuByPid);
      procs.push(enriched);
    }
  });

  // 3. Add Network-only processes (not in CPU or GPU list)
  networkProcesses.forEach(net => {
    if (net.pid && !includedPids.has(net.pid)) {
      includedPids.add(net.pid);
      const cpuProc = processListByPid[net.pid];
      const base = createBaseProcess(net.pid, cpuProc, net.name, net.path);
      const enriched = enrichProcessData(base, networkByPid, diskByPid, gpuByPid);
      // Override with actual network data from this source
      enriched.net_up = net.sent_kbps;
      enriched.net_down = net.recv_kbps;
      procs.push(enriched);
    }
  });

  // 4. Add Disk-only processes (not in any other list)
  diskProcesses.forEach(disk => {
    if (disk.pid && !includedPids.has(disk.pid)) {
      includedPids.add(disk.pid);
      const cpuProc = processListByPid[disk.pid];
      const base = createBaseProcess(disk.pid, cpuProc, disk.name, disk.path);
      const enriched = enrichProcessData(base, networkByPid, diskByPid, gpuByPid);
      // Override with actual disk data from this source
      enriched.disk_read = disk.read_kbps;
      enriched.disk_write = disk.write_kbps;
      procs.push(enriched);
    }
  });

  // Sort by current sort column (with null/undefined guards)
  const sortCol = PROCESS_COLUMNS.find(c => c.key === processSort.key);
  if (sortCol) {
    procs.sort((a, b) => {
      const aVal = sortCol.getValue(a) ?? '';
      const bVal = sortCol.getValue(b) ?? '';
      // String comparison (coerce both to string if either is string)
      if (typeof aVal === 'string' || typeof bVal === 'string') {
        const aStr = String(aVal);
        const bStr = String(bVal);
        return processSort.dir === 'asc'
          ? aStr.localeCompare(bStr)
          : bStr.localeCompare(aStr);
      }
      // Numeric comparison (treat non-finite values as 0)
      const aNum = Number.isFinite(aVal) ? aVal : 0;
      const bNum = Number.isFinite(bVal) ? bVal : 0;
      return processSort.dir === 'asc' ? aNum - bNum : bNum - aNum;
    });
  }

  // Limit display; the header says out of how many.
  const totalProcesses = procs.length;
  procs = procs.slice(0, topProcessesLimit);

  if (procs.length === 0) {
    processesTable.innerHTML = '<div class="empty-state">No active processes</div>';
    lastProcessRowsHtml = null;
    processesValueEl.textContent = 'of 0';
  } else {
    processesValueEl.textContent = `of ${totalProcesses}`;

    // The shell (colgroup and header) is built once and kept: the header holds
    // live state — the buttons' tooltips, the capture pulse and spinner, the
    // duration picker's label — that replacing it every tick would reset. Only
    // the rows are rewritten, and only when they changed.
    let table = processesTable.querySelector('table.data-table');
    if (!table) {
      processesTable.innerHTML = buildProcessTableShell();
      table = processesTable.querySelector('table.data-table');
      applyProcessColWidths(table);
      lastProcessRowsHtml = null;
    }
    syncProcessTableHeader(table);

    const rows = procs.map(p => {
      const cells = PROCESS_COLUMNS.map(col => {
        const value = col.render(p);
        const color = col.color ? col.color(p) : null;
        const style = color ? `style="color: ${color}"` : '';
        return `<td class="${col.cssClass}" ${style}>${value}</td>`;
      }).join('');
      return `<tr>${cells}</tr>`;
    }).join('');
    if (rows !== lastProcessRowsHtml) {
      table.tBodies[0].innerHTML = rows;
      lastProcessRowsHtml = rows;
      if (!processAutoWidths) autoFitProcessColumns(table);  // once; the fit button does it again
    }
    // Event handlers are set up via delegation in initProcessTableListeners()
  }

  updateCardNoData('processes', true);
  updateCacheDisplay('processes', 'processes');
}


// The process table's markup minus its rows: fixed column widths and the two
// header rows (group controls, then column headers), rendered from the current
// sort and capture state. Built once per table; syncProcessTableHeader keeps it
// current afterwards.
function buildProcessTableShell() {
  // Build two-row header: row 1 has group controls (network, disk, cpu_time, process_info), row 2 has individual column headers
  const networkColIndices = getColumnIndicesByGroup('network');
  const diskColIndices = getColumnIndicesByGroup('disk');
  const cpuTimeColIndices = getColumnIndicesByGroup('cpu_time');
  const processInfoColIndices = getColumnIndicesByGroup('process_info');
  // Track which columns are part of a group (for skipping in row 1)
  const groupedColIndices = new Set([...networkColIndices, ...diskColIndices, ...cpuTimeColIndices, ...processInfoColIndices]);

  // Helper to build a standard header cell
  const buildHeaderCell = (col, rowspan = 1) => {
    const sortClass = col.sortable ? 'sortable' : '';
    const sortDir = col.key === processSort.key ? (processSort.dir === 'asc' ? 'sort-asc' : 'sort-desc') : '';
    const indicator = col.sortable ? `<span class="sort-indicator">${col.key === processSort.key ? (processSort.dir === 'asc' ? '▲' : '▼') : '⇅'}</span>` : '';
    const numHeader = col.cssClass === 'num-cell' ? 'num-header' : '';
    const rowspanAttr = rowspan > 1 ? `rowspan="${rowspan}"` : '';
    // Smaller text for process_info subheaders (row 2 only, not group header)
    const processInfoSubheader = col.group === 'process_info' && rowspan === 1 ? 'process-info-subheader' : '';
    const titleAttr = col.sortable ? ' title="Click to sort"' : '';
    const resizer = `<span class="col-resizer" data-col-key="${col.key}" title="Drag to resize"></span>`;
    return `<th class="${sortClass} ${sortDir} ${numHeader} ${processInfoSubheader}" data-sort-key="${col.key}" ${rowspanAttr}${titleAttr}>${col.label}${indicator}${resizer}</th>`;
  };

  // Build network controls cell content
  const netCapturingClass = networkCapture.capturing ? 'capturing' : '';
  const netButtonClass = networkCapture.capturing ? 'refresh-btn refresh-btn-small capturing' : 'refresh-btn refresh-btn-small';
  const networkControlsCell = `
    <th colspan="${networkColIndices.length}" class="network-header-group ${netCapturingClass} ${networkCapture.error ? 'error' : ''}">
      <div class="network-header-controls">
        <button class="${netButtonClass}" id="network-refresh-btn" title="Capture network data">${networkCapture.capturing ? '' : '▷'}</button>
        <button class="dropdown-trigger dropdown-trigger-small" id="nethogs-duration-table" title="Network capture duration">${nethogsDuration}s</button>
        <span class="network-timestamp" id="network-timestamp">${networkCapture.getTimestamp()}</span>
      </div>
    </th>`;

  // Build disk controls cell content
  const diskCapturingClass = diskCapture.capturing ? 'capturing' : '';
  const diskButtonClass = diskCapture.capturing ? 'refresh-btn refresh-btn-small capturing' : 'refresh-btn refresh-btn-small';
  const diskControlsCell = `
    <th colspan="${diskColIndices.length}" class="disk-header-group ${diskCapturingClass} ${diskCapture.error ? 'error' : ''}">
      <div class="disk-header-controls">
        <button class="${diskButtonClass}" id="disk-refresh-btn" title="Sample disk I/O">${diskCapture.capturing ? '' : '▷'}</button>
        <button class="dropdown-trigger dropdown-trigger-small" id="disk-duration-table" title="Disk sample duration">${diskDuration}s</button>
        <span class="disk-timestamp" id="disk-timestamp">${diskCapture.getTimestamp()}</span>
      </div>
    </th>`;

  // Build CPU time header cell (simple label, no controls)
  const cpuTimeCell = `<th colspan="${cpuTimeColIndices.length}" class="cpu-time-header-group">CPU Time</th>`;

  // Build process info header cell (simple label, smaller text)
  const processInfoCell = `<th colspan="${processInfoColIndices.length}" class="process-info-header-group">Info</th>`;

  // Row 1: non-grouped columns with rowspan=2, group controls with colspan
  let headerRow1 = '';
  for (let i = 0; i < PROCESS_COLUMNS.length; i++) {
    if (i === networkColIndices[0]) {
      // Insert network controls cell (spans network columns)
      headerRow1 += networkControlsCell;
    } else if (i === diskColIndices[0]) {
      // Insert disk controls cell (spans disk columns)
      headerRow1 += diskControlsCell;
    } else if (i === cpuTimeColIndices[0]) {
      // Insert CPU time header cell (spans cpu_time columns)
      headerRow1 += cpuTimeCell;
    } else if (i === processInfoColIndices[0]) {
      // Insert process info header cell (spans process_info columns)
      headerRow1 += processInfoCell;
    } else if (groupedColIndices.has(i)) {
      // Skip - covered by colspan
      continue;
    } else {
      headerRow1 += buildHeaderCell(PROCESS_COLUMNS[i], 2);
    }
  }

  // Row 2: just the grouped column headers (sortable)
  const headerRow2 = [...cpuTimeColIndices, ...networkColIndices, ...diskColIndices, ...processInfoColIndices]
    .sort((a, b) => a - b)
    .map(i => buildHeaderCell(PROCESS_COLUMNS[i]))
    .join('');

  // Build colgroup for fixed column widths
  const colgroup = PROCESS_COLUMNS.map(col => {
    return `<col style="width: ${col.width || 'auto'}">`;
  }).join('');

  return `<table class="data-table process-table"><colgroup>${colgroup}</colgroup><thead><tr>${headerRow1}</tr><tr>${headerRow2}</tr></thead><tbody></tbody></table>`;
}

// Bring a kept header up to date in place: sort indicators, the capture groups'
// capturing/error state, button faces, duration labels and timestamps. Writes
// only what differs, so a running CSS animation is not restarted.
function syncProcessTableHeader(table) {
  const setText = (el, text) => { if (el && el.textContent !== text) el.textContent = text; };
  table.querySelectorAll('th[data-sort-key]').forEach(th => {
    const active = th.dataset.sortKey === processSort.key;
    th.classList.toggle('sort-asc', active && processSort.dir === 'asc');
    th.classList.toggle('sort-desc', active && processSort.dir === 'desc');
    setText(th.querySelector('.sort-indicator'), active ? (processSort.dir === 'asc' ? '▲' : '▼') : '⇅');
  });
  const groups = [
    [networkCapture, '.network-header-group', 'network-refresh-btn', 'nethogs-duration-table', 'network-timestamp', nethogsDuration],
    [diskCapture, '.disk-header-group', 'disk-refresh-btn', 'disk-duration-table', 'disk-timestamp', diskDuration],
  ];
  for (const [capture, groupSelector, buttonId, durationId, timestampId, duration] of groups) {
    const header = table.querySelector(groupSelector);
    if (header) {
      header.classList.toggle('capturing', capture.capturing);
      header.classList.toggle('error', capture.error);
    }
    const button = table.querySelector('#' + buttonId);
    if (button) {
      button.classList.toggle('capturing', capture.capturing);
      setText(button, capture.capturing ? '' : '▷');
    }
    setText(table.querySelector('#' + durationId), duration + 's');
    setText(table.querySelector('#' + timestampId), capture.getTimestamp());
  }
}
