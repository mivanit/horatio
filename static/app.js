// Load threshold constant
const LOAD_WARN_THRESHOLD = 0.7;

// Grid layout
const DEFAULT_MAX_COLUMNS = 3;

// Default ping targets (fallback when config.json doesn't define ping_targets)
const DEFAULT_PING_TARGETS = [
  { address: '8.8.8.8', label: 'WAN' },
  { address: '192.168.1.1', label: 'LAN' }
];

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
let processSort = { key: 'cpu_percent', dir: 'desc' };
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
    render: (p) => p[field] !== undefined ? formatNetworkRate(p[field]) : '',
    color: (p) => p[field] !== undefined ? getNetworkRateColor(p[field]) : null,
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
    width: '150px',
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
    width: 'auto',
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
    width: '70px',
    getValue: (p) => p.cpu_percent || 0,
    render: (p) => (p.cpu_percent || 0).toFixed(1) + '%',
    color: (p) => getCoreColor(Math.min(p.cpu_percent || 0, 100)),
    cssClass: 'num-cell'
  },
  {
    key: 'memory_rss',
    label: 'Mem',
    group: null,
    sortable: true,
    width: '80px',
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
    width: '90px',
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
    width: '60px',
    getValue: (p) => p.gpu_util_percent ?? -1,
    // SM utilization from nvidia-smi pmon, summed over the process's GPUs; the
    // hover lists each GPU's own figure. Empty when the driver had no sample for
    // this pid in the window (an idle process): unknown, not 0.
    render: (p) => {
      if (p.gpu_util_percent == null) return '';
      const per = (p.gpu_utils ?? []).filter(u => u.sm != null).map(u => `GPU ${u.gpu}: ${u.sm}% SM, ${u.mem ?? '-'}% mem bandwidth`);
      return `<span data-tip="${escapeHtml(per.join('; ') || 'SM utilization')}">${p.gpu_util_percent.toFixed(0)}%</span>`;
    },
    color: (p) => p.gpu_util_percent == null ? null : getCoreColor(Math.min(p.gpu_util_percent, 100)),
    cssClass: 'num-cell'
  },
  createRateColumn('net_up', 'Up', 'net_up', '98px', 'network'),
  createRateColumn('net_down', 'Down', 'net_down', '98px', 'network'),
  createRateColumn('disk_read', 'Read', 'disk_read', '93px', 'disk'),
  createRateColumn('disk_write', 'Write', 'disk_write', '93px', 'disk'),
  {
    key: 'cpu_time_user',
    label: 'User',
    group: 'cpu_time',
    sortable: true,
    width: '70px',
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
    width: '70px',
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
    width: '40px',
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
    width: '45px',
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
    width: '60px',
    getValue: (p) => p.username || '',
    render: (p) => {
      const user = p.username || '';
      return `<span data-tip="${escapeHtml(user)}">${escapeHtml(user)}</span>`;
    },
    cssClass: 'name-cell process-info-cell'
  }
];

// Get CSS class for load value based on core count
function getLoadClass(val, cores) {
  if (val >= cores) return 'load-crit';
  if (val >= cores * LOAD_WARN_THRESHOLD) return 'load-warn';
  return 'load-ok';
}

// Set the grid column count. The `.grid` spans ~90% of the available width in
// CSS; this just sets how many equal columns fill it (via the --grid-columns
// custom property that grid-template-columns reads).
function updateGridColumns(grid, maxCols) {
  grid.style.setProperty('--grid-columns', maxCols);
}

// Initialize max columns control
function initMaxColumns() {
  const btn = document.getElementById('max-columns');
  const grid = document.querySelector('.grid');
  const saved = lsGet('maxColumns');
  let maxCols = saved ? parseInt(saved) : DEFAULT_MAX_COLUMNS;

  btn.textContent = maxCols;
  updateGridColumns(grid, maxCols);

  btn.addEventListener('click', () => {
    createDropdownPicker(btn, {
      options: [1, 2, 3, 4, 5, 6].map(n => ({ value: n, label: String(n) })),
      currentValue: maxCols,
      onSelect: (val) => {
        maxCols = val;
        btn.textContent = val;
        lsSet('maxColumns', val);
        updateGridColumns(grid, val);
      },
      custom: { type: 'int', min: 1, max: 32, placeholder: 'cols' },
    });
  });
}

// Fill history arrays with nulls for gap periods
function fillHistoryGaps(count) {
  const arrays = [
    history.cpu, history.mem, history.swap,
    history.netIn, history.netOut,
    history.diskRead, history.diskWrite,
    history.cpuCoresMin, history.cpuCoresMedian, history.cpuCoresMax,
    ...(history.pings || [])
  ];

  for (let i = 0; i < count; i++) {
    // Gaps are unmeasured, so don't invent sample times for them. An in-flight
    // poll may have finished during the pause and already added a real sample.
    arrays.forEach(arr => pushHistory(arr, null, null));

    // Mark the slot as "not measured" so the ping loss band doesn't render the
    // gap as a 100%-loss outage.
    pushHistory(history.pingGap, true, null);

    // GPU and per-drive disk arrays (dynamic)
    [...history.gpus, ...history.gpuMems, ...history.diskDriveReads, ...history.diskDriveWrites,
      ...history.netIfaceIns, ...history.netIfaceOuts].forEach(arr => {
      pushHistory(arr, null, null);
    });
  }
  updatePingLossBand();
}

// Render functions for cached cards
function renderGpuInfo(data) {
  const gpuInfoCard = document.getElementById('gpu-info-card');
  const gpuInfoContent = document.getElementById('gpu-info-content');
  gpuInfoCard.style.display = '';

  // /api/gpu-info is always a list: empty when nvidia-smi is missing or failed.
  if (data && Array.isArray(data) && data.length > 0) {
    gpuInfoContent.innerHTML = data.map(g => {
      const shortName = escapeHtml(abbreviateGpuName(g.name));
      const utilization = Number.isFinite(g.utilization) ? Math.round(g.utilization) : '--';
      const temperature = Number.isFinite(g.temperature) ? Math.round(g.temperature) : '--';
      const memUsedGiB = Number.isFinite(g.memory_used) ? (g.memory_used / 1024).toFixed(1) : '--';
      const memTotalGiB = Number.isFinite(g.memory_total) ? (g.memory_total / 1024).toFixed(1) : '--';
      const powerStr = g.power_draw != null && g.power_limit != null
        ? `<span>${Math.round(g.power_draw)} / ${Math.round(g.power_limit)} W</span>` : '';
      return `<div class="info-item">
        <div class="info-name">GPU ${g.index}: ${shortName}</div>
        <div class="info-details">
          <span>Util: ${utilization}%</span>
          <span>Temp: ${temperature}°C</span>
          ${powerStr}
        </div>
        <div class="info-details">
          <span>Mem: ${memUsedGiB} / ${memTotalGiB} GB</span>
          <span>Driver: ${escapeHtml(g.driver_version)}</span>
          ${g.cuda_version ? `<span>CUDA: ${escapeHtml(g.cuda_version)}</span>` : ''}
        </div>
      </div>`;
    }).join('');
    updateCardNoData('gpu-info', true);
  } else {
    // No GPUs detected (empty array)
    gpuInfoContent.innerHTML = '<div class="info-item">No GPUs detected</div>';
    updateCardNoData('gpu-info', true);
  }
  updateCacheDisplay('gpu-info', 'gpuInfo');
}

function renderCpuInfo(data) {
  const cpuInfoCard = document.getElementById('cpu-info-card');
  const cpuInfoContent = document.getElementById('cpu-info-content');
  if (data && data.model) {
    cpuInfoCard.style.display = '';
    const cache = data.l3_cache ? `L3: ${escapeHtml(data.l3_cache)}` :
                  data.cache_size ? `Cache: ${escapeHtml(data.cache_size)}` : '';
    cpuInfoContent.innerHTML = `<div class="info-item">
      <div class="info-name">${escapeHtml(data.model)}</div>
      <div class="info-details">
        <span>${data.physical_cores} cores / ${data.logical_cores} threads</span>
        ${cache ? `<span>${cache}</span>` : ''}
      </div>
    </div>`;
    updateCardNoData('cpu-info', true);
  } else {
    updateCardNoData('cpu-info', true);   // hidden, not failed: must not count as "Partial"
    cpuInfoCard.style.display = 'none';
  }
  updateCacheDisplay('cpu-info', 'cpuInfo');
}

function renderSystemInfo(data, uptimeStr) {
  const systemInfoContent = document.getElementById('system-info-content');
  if (data) {
    const hostname = escapeHtml(data.hostname || 'Unknown');
    const osName = escapeHtml(data.linux_distro || data.os_name || 'Unknown OS');
    const kernel = escapeHtml(data.os_version || '');
    systemInfoContent.innerHTML = `<div class="info-item">
      <div class="system-info-hostname">${hostname}</div>
      <div class="info-details system-info-details">
        <span>${osName}</span>
        ${kernel ? `<span>Kernel: ${kernel}</span>` : ''}
      </div>
      <div class="system-info-uptime">Uptime: ${escapeHtml(uptimeStr || '--')}</div>
    </div>`;
    updateCardNoData('system-info', true);
  }
  updateCacheDisplay('system-info', 'systemInfo');
}

function renderIpInfo(data) {
  const content = document.getElementById('ip-info-content');
  if (!data || (!data.lan?.length && !data.public?.ipv4 && !data.tailscale?.ipv4)) {
    content.innerHTML = '<div class="info-item">No IP data available</div>';
    updateCardNoData('ip-info', false);
    updateCacheDisplay('ip-info', 'ipInfo');
    return;
  }

  function ipSpan(addr) {
    return `<span class="ip-copyable" data-ip="${escapeHtml(addr)}" title="Click to copy">${escapeHtml(addr)}</span>`;
  }

  function ipLines(label, addr) {
    if (!addr) return '';
    if (Array.isArray(addr)) return addr.map(a => ipLines(label, a)).join('');
    return `<div class="ip-line"><span class="ip-label">${escapeHtml(label)}</span>${ipSpan(addr)}</div>`;
  }

  function ipSection(name, v4, v6) {
    const lines = ipLines('IPv4', v4) + ipLines('IPv6', v6);
    if (!lines) return '';
    return `<div class="info-item"><div class="info-name">${escapeHtml(name)}</div>${lines}</div>`;
  }

  let html = '';

  // LAN interfaces
  if (data.lan && data.lan.length > 0) {
    html += data.lan.map(iface =>
      ipSection(`LAN (${iface.interface})`, iface.ipv4, iface.ipv6)
    ).join('');
  }

  // Public
  if (data.public) {
    if (data.public.error) {
      html += `<div class="info-item"><div class="info-name">Public</div>` +
        `<div class="ip-line"><span class="text-warning">${escapeHtml(data.public.error)}</span></div></div>`;
    } else {
      html += ipSection('Public', data.public.ipv4, data.public.ipv6);
    }
  }

  // Tailscale
  if (data.tailscale) {
    html += ipSection('Tailscale', data.tailscale.ipv4, data.tailscale.ipv6);
  }

  content.innerHTML = html;
  updateCardNoData('ip-info', true);
  updateCacheDisplay('ip-info', 'ipInfo');
}

// System Mail card. `data` is the HTTP 200 body of /api/mail: `status` is
// ok / missing / error, `messages` the newest 10 (subject + date only; the full
// text is read with mail(1) on the host). Alarms live in the Hardware card, so
// this card never turns orange.
function renderMail(data) {
  const content = document.getElementById('mail-content');
  const messages = Array.isArray(data?.messages) ? data.messages : [];
  const count = Number.isFinite(data?.count) ? data.count : messages.length;

  let html = '';
  let errored = false;

  if (data?.status === 'missing') {
    // Expected before the MTA is set up: not an error, nothing to alert on.
    html = `<div class="info-item mail-muted">No mail spool yet (${escapeHtml(data.path || '')})</div>`;
  } else if (data?.status === 'error') {
    // A malformed message is reported, never skipped: the spool itself is still
    // readable with mail(1), so say how.
    const detail = data.detail ? `: ${escapeHtml(data.detail)}` : '';
    html = `<div class="info-item text-error">Cannot read ${escapeHtml(data.path || 'the mail spool')}${detail}</div>` +
      '<div class="info-item mail-muted">read it directly: mail(1) on the server</div>';
    errored = true;
  } else if (count === 0) {
    html = '<div class="info-item text-success">No mail</div>';
  } else {
    // Readable spool. Any message the server could not parse is kept as a red row
    // (never dropped); if there are any, the whole card also goes red and the count
    // line says how many — but every readable message and the full count still show.
    // Goal: obvious, nothing hidden.
    const unreadable = Number.isFinite(data?.unreadable)
      ? data.unreadable
      : messages.filter(m => m.error).length;
    const lines = messages.map(m => {
      const when = m.date_epoch != null ? new Date(m.date_epoch * 1000).toLocaleString() : 'unknown date';
      return `<div class="mail-line${m.error ? ' text-error' : ''}"><span class="mail-date">${escapeHtml(when)}</span>` +
        `<span class="mail-subject">${escapeHtml(m.subject)}</span></div>`;
    }).join('');
    const countLine = `${count} message${count === 1 ? '' : 's'}` +
      (unreadable ? ` — ${unreadable} unreadable` : '');
    html = `<div class="info-item">
      <div class="${unreadable ? 'text-error' : ''}">${countLine}</div>
      ${lines}
      <div class="mail-line mail-muted">read the full text: mail(1) on the server</div>
    </div>`;
    if (unreadable > 0) errored = true;
  }

  content.innerHTML = html;
  // Flag the card red (and Partial in the header) on a real unreadable spool OR any
  // message the server could not parse — surfacing failures is the whole point.
  updateCardNoData('mail', !errored);
  // On a readable spool the auto "No data for Ns" corner label is false (the card
  // has data); replace it with the unreadable count.
  if (errored && data?.status !== 'error') {
    const nd = document.querySelector('[data-card-id="mail"] .no-data-text');
    if (nd) nd.textContent = `${messages.filter(m => m.error).length} unreadable`;
  }
  updateCacheDisplay('mail', 'mail');
}

// Older servers lack the normalized /api/alarms presentation. Keep their
// snapshot adaptation here; current servers own alarm grouping and source state.
function legacyHardwareAlarms(data) {
  data ??= {};
  const stateKnown = data.status === 'ok' || data.status === 'stale';
  // Each source contributes independently, even before the main collector is
  // installed or while its snapshot is unreadable.
  const serverAlarms = Array.isArray(data.sensor_alarms) ? data.sensor_alarms : [];
  const serverNotes = Array.isArray(data.sensor_notes) ? data.sensor_notes : [];
  // The sensors alarms count only from a fresh snapshot (same 5 min rule as the
  // fans / temps / power cards). Stale, missing, errored or never fetched means
  // its alarm list is unknown, not clear: flagged like a stale state.json.
  const sen = getFreshSnapshot('sensors', 300000);
  const sensorResponse = getFreshCache('sensors', 300000);
  // Each alarm with its entry: `alarm_items` runs parallel to `alarms`, and the
  // server adds since when from its alarm history. A collector that gives its
  // alarms no keys leaves the text alone.
  const withItems = snap => (Array.isArray(snap?.alarms) ? snap.alarms : []).map((text, i) => {
    const item = Array.isArray(snap.alarm_items) ? snap.alarm_items[i] : null;
    return { text, item: item?.text === text ? item : null };
  });
  // The server's own alarms (hwmon fan rules) come with the same kind of entry.
  const serverItems = Array.isArray(data?.sensor_alarm_items) ? data.sensor_alarm_items : [];
  const serverRows = serverAlarms.map((text, i) => ({ text, item: serverItems[i]?.text === text ? serverItems[i] : null }));
  // The collector can diagnose a driver mismatch independently. Prefer the
  // host's richer diagnosis when both sources identify this exact fault.
  const hostMismatch = serverRows.some(r => r.item?.key === 'gpu/driver-mismatch');
  const keepDiagnosis = row => !hostMismatch || row.item?.key !== 'gpu/driver-mismatch';
  const snapshots = [...(stateKnown ? [data] : []), ...(sen ? [sen] : [])];
  const rows = [...snapshots.flatMap(snap => withItems(snap).map(row => ({ ...row, source: snap === data ? 'state' : 'sensors' }))).filter(keepDiagnosis),
    ...serverRows.map(row => ({ ...row, source: 'dashboard' }))];
  // Retained faults that could not be checked are never treated as clear.
  const unchecked = snapshots.flatMap(snap => (Array.isArray(snap.alarm_held) ? snap.alarm_held : [])
    .map(h => ({ ...h, source: snap === data ? 'state' : 'sensors' })))
    .concat((Array.isArray(data.sensor_alarm_held) ? data.sensor_alarm_held : []).map(h => ({ ...h, source: 'dashboard' })))
    .filter(h => typeof h?.text === 'string' && h.unchecked_since != null &&
      (!hostMismatch || h.key !== 'gpu/driver-mismatch'));
  const info = [...snapshots.flatMap(snap => Array.isArray(snap.info) ? snap.info : []), ...serverNotes];
  const cachedAlarms = getCache('alarms');
  const reviewed = Array.isArray(data.alarm_reviewed) ? data.alarm_reviewed :
    Array.isArray(cachedAlarms?.reviewed) ? cachedAlarms.reviewed : [];

  return { state: data, sensor: sen || (sensorResponse ? { ...sensorResponse, status: sensorResponse.status === 'ok' ? 'stale' : sensorResponse.status } : {}), serverStatus: data.sensor_status || 'ok',
    rows, unchecked, info, reviewed, lastKnown: [], persistence: [] };
}

// Sources about this machine's hardware: their rows get diagnostic hints.
const HARDWARE_ALARM_SOURCES = new Set(['state', 'sensors', 'dashboard']);
// Rows from elsewhere say where they came from.
function alarmOriginTag(source) {
  return source === 'services' ? ' (service check)' : source === 'plugin_cards' ? ' (plugin)' : '';
}

function hardwareAlarms(data) {
  const current = getCache('alarms');
  if (current?.schema !== 1) return legacyHardwareAlarms(data);
  const fresh = !!getFreshCache('alarms', 300000);
  // Every row the server lists: hardware, opted-in service checks, plugin cards.
  const hardware = rows => rows || [];
  const state = { ...current.sources.state }, sensor = { ...current.sources.sensors };
  return { state, sensor, refreshUnavailable: !fresh,
    serverStatus: fresh ? current.sources.dashboard.partial ? 'partial' : current.sources.dashboard.status : 'unavailable',
    rows: fresh ? hardware(current.active).map(item => ({ text: item.text, source: item.source, item })) : [],
    unchecked: fresh ? hardware(current.held) : [], reviewed: fresh ? hardware(current.reviewed) : [],
    lastKnown: hardware([...(current.last_known || []), ...(!fresh ? [...current.active, ...current.held, ...current.reviewed].map(row =>
      ({ ...row, last_observed: current.sources[row.source]?.ts ?? current.now })) : [])]),
    info: current.notes || [], persistence: Object.values(current.persistence || {}) };
}

function renderHardware(data) {
  const content = document.getElementById('hardware-content');
  const collector = 'horatio-collect.timer';

  data ??= {};
  const view = hardwareAlarms(data);
  const { state, sensor, unchecked, info, reviewed, lastKnown, persistence } = view;
  const isJournal = row => row.item?.key?.startsWith('journal/') || row.item?.key === 'journal-more';
  const journalRows = view.rows.filter(isJournal);
  const rows = [...view.rows.filter(row => !isJournal(row)), ...journalRows];
  const foldAt = rows.length - Math.max(0, journalRows.length - 8);
  const stateKnown = state.status === 'ok' || state.status === 'stale';
  const stateAbsent = state.status === 'missing' && state.expected === false;
  const stateUnknown = !stateKnown && !stateAbsent;
  const stale = state.status === 'stale';
  const serverUnknown = view.serverStatus !== 'ok';
  const sensorsAbsent = sensor.status === 'missing' && sensor.expected === false;
  const sensorsUnknown = sensor.status !== 'ok' && !sensorsAbsent;
  const ageText = stateKnown ? snapshotAgeText(state) : '';
  const alarms = rows.map(row => row.text);
  // A row with warning severity (ZFS capacity, a plugin card at warning) is
  // orange; every other alarm is red.
  const isWarningRow = row => row.item?.severity === 'warning';
  const criticalCount = rows.filter(row => !isWarningRow(row)).length;
  const uncertain = lastKnown.length || persistence.length;

  // Header: the verdict, and the snapshot's OWN age (not when it was fetched).
  const valueEl = document.getElementById('hardware-value');
  valueEl.textContent = alarms.length ? `${alarms.length} issue${alarms.length === 1 ? '' : 's'}` :
    unchecked.length ? `${unchecked.length} unchecked` : stateUnknown ? 'snapshot unavailable' :
    uncertain ? (lastKnown.length ? `${lastKnown.length} last known` : 'history degraded') :
    stale ? 'stale' : serverUnknown ? `checks ${view.serverStatus}` : sensorsUnknown ? 'sensors stale' :
    reviewed.length ? `${reviewed.length} reviewed` :
    stateAbsent || sensorsAbsent ? 'no detected issues' : 'all clear';
  valueEl.className = 'value ' + (criticalCount ? 'text-error' : alarms.length ? 'text-warning' :
    stateUnknown || stale || serverUnknown || sensorsUnknown || unchecked.length || uncertain ? 'text-warning' :
    stateAbsent || sensorsAbsent || reviewed.length ? '' : 'text-success');
  document.querySelector('#hardware-card .cache-time').textContent = ageText;

  // Issues: alarms in red, then the collector's info notes in grey. A stale
  // snapshot means the alarm list is unknown, not clear: never say "no alarms".
  // Drive-specific notes ("sdb: no self-test on record") are on Drive Health.
  const issues = [], diagnostics = [];
  const moreOpen = content.querySelector?.('[data-more-issues]')?.open;
  const moreFocused = !!content.querySelector?.('[data-more-issues] > summary:focus');
  const cachedCurrent = getFreshCache('alarms', 300000);
  const current = cachedCurrent ? { ...cachedCurrent, sources: cachedCurrent.sources || { state, sensors: sensor, dashboard: { status: view.serverStatus } } } : null;
  if (view.refreshUnavailable) issues.push(hwRow('text-warning', 'Alarm refresh unavailable; showing the last received observations. Actions are disabled until refresh succeeds.'));
  if (stateUnknown) {
    const text = state.status === 'missing'
      ? `No health snapshot yet (${state.path || ''}); is ${collector} installed?`
      : `Cannot read the ${collector} snapshot${state.detail ? ': ' + state.detail : ''}`;
    issues.push(hwRow('text-warning', text));
  }
  if (stateAbsent) issues.push(hwRow('hw-note', 'Hardware collector not configured.'));
  if (sensorsAbsent) issues.push(hwRow('hw-note', 'Sensors collector not configured.'));
  if (stale) issues.push(hwRow('text-warning', `${ageText} (stale); is ${collector} running?`));
  if (sensorsUnknown) {
    const why = `sensors snapshot ${sensor.status || 'unavailable'}${sensor.age_sec != null ? ` (${Math.round(sensor.age_sec / 60)} min old)` : ''}`;
    issues.push(hwRow('text-warning', `${why}: fan / GPU alarms unknown; is horatio-sensors.timer running?`));
  }
  rows.forEach(({ text, item }, i) => {
    if (i === foldAt) issues.push('<details data-more-issues ' + (moreOpen ? 'open' : '') + '><summary>More journal issues (' + (rows.length - foldAt) + ')</summary>');
    issues.push(hwRow(isWarningRow(rows[i]) ? 'text-warning' : 'text-error', text + alarmOriginTag(rows[i].source)));
    // `initial`: already there when the server's alarm history began, so it may be older.
    const since = sinceText(item?.since);
    if (since) issues.push(hwRow('hw-note', `${item.initial ? 'seen since' : 'since'} ${since}`));
    const action = alarmAction({ ...item, source: rows[i].source, kind: 'active' }, current);
    if (action) issues.push(`<button class="history-settings-btn" data-review-alarm="${i}" data-alarm-id="${escapeHtml(JSON.stringify([rows[i].source, item.key, item.since]))}" ${action.enabled ? '' : 'disabled'} title="${escapeHtml(action.title)}">${action.label}</button>`);
    // Several lines of one kind in a row (journal messages) share one hint, after the last.
    // Hints are about this machine's hardware: none for services or plugins.
    const hintFor = row => HARDWARE_ALARM_SOURCES.has(row.source) ? hwHint(row.text, data) : null;
    const hint = hintFor(rows[i]);
    if (hint && hint !== (i + 1 < rows.length ? hintFor(rows[i + 1]) : null)) diagnostics.push(hwRow('hw-note', `check: ${hint}`));
  });
  if (journalRows.length > 8) issues.push('</details>');
  unchecked.forEach((h, index) => {
    const from = sinceText(h.since), last = sinceText(h.unchecked_since);
    const age = hardwareAgeText(h.unchecked_since);
    const title = [from ? `Alarm since ${from}` : '', last ? `Not re-checked since ${last}` : ''].filter(Boolean).join('; ');
    issues.push(`<div class="hw-row text-warning" title="${escapeHtml(title)}">${escapeHtml(h.text)}<br>Not re-checked${age ? ` for ${age}` : ''}</div>`);
    if (h.reviewed) {
      issues.push(hwRow('hw-note', 'Previously reviewed'));
      if (h.reviewed.note) issues.push(hwRow('hw-note', h.reviewed.note));
    }
    const action = alarmAction({ ...h, kind: 'held' }, current);
    if (action) issues.push(`<button class="history-settings-btn" data-retire-alarm="${index}" data-alarm-id="${escapeHtml(JSON.stringify([h.source, h.key, h.since]))}" ${action.enabled ? '' : 'disabled'} title="${escapeHtml(action.title)}">${action.label}</button>`);
  });
  lastKnown.forEach((row, index) => {
    issues.push(hwRow('text-warning', `${row.text}${alarmOriginTag(row.source)} — last known; not rechecked`));
    // An epoch, or an ISO time on service rows.
    const observed = typeof row.last_observed === 'string' ? Date.parse(row.last_observed) / 1000 : row.last_observed;
    if (Number.isFinite(observed)) issues.push(hwRow('hw-note', `Last observation: ${sinceText(observed)}`));
    const action = alarmAction({ ...row, kind: 'last_known' }, current);
    if (action) issues.push(`<button class="history-settings-btn" data-retire-collector="${index}" data-alarm-id="${escapeHtml(JSON.stringify([row.source, row.key, row.since]))}" ${action.enabled ? '' : 'disabled'}>${action.label}</button>`);
    if (row.reviewed) issues.push(hwRow('hw-note', 'Previously reviewed' + (row.reviewed.note ? ': ' + row.reviewed.note : '')));
  });
  persistence.forEach(error => issues.push(hwRow('text-warning', `Alarm history degraded: ${error}`)));
  if (stateKnown && !stale && !serverUnknown && !sensorsUnknown && !sensorsAbsent && alarms.length === 0 && unchecked.length === 0 && !uncertain) {
    issues.push(reviewed.length ? hwRow('hw-note', 'No unreviewed issues') : hwRow('text-success', 'no alarms'));
  }
  info.filter(i => !/^(sd[a-z]+|nvme\d+n\d+):/.test(i)).forEach(i => issues.push(hwRow('hw-note', i)));

  // Collector details are usable only with a valid snapshot timestamp.
  const memory = [];
  if (stateKnown && data.edac) {
    const hours = data.edac.uptime_seconds != null ? Math.round(data.edac.uptime_seconds / 3600) : null;
    memory.push(hwRow('', `ECC since boot${hours != null ? ` (${hours} h)` : ''}: ${data.edac.ce_total ?? '?'} corrected, ${data.edac.ue_total ?? '?'} uncorrectable`));
  }
  if (stateKnown && data.sel_memory) memory.push(hwRow('', `BMC log, memory events: ${data.sel_memory.count} lifetime, ${data.sel_memory.recent?.length ?? '?'} in the last 7 days`));
  if (stateKnown && data.sel_hardware) memory.push(hwRow('', `BMC log, hardware faults: ${data.sel_hardware.count} lifetime, ${data.sel_hardware.recent?.length ?? '?'} in the last 7 days`));
  // The hint names only the tools for what is present: no ipmitool line on a box without a BMC.
  const memCheck = [data.sel_memory || data.sel_hardware ? 'sudo ipmitool sel elist' : null,
                    data.edac ? 'sudo ras-mc-ctl --errors' : null].filter(Boolean);
  if (memory.length) memory.push(hwRow('hw-note', `check: ${memCheck.join('; ')}`));

  const backup = [];
  if (stateKnown && data.backup) {
    const b = data.backup;
    backup.push(hwRow('', b.age_hours != null ? `last run ${Math.round(b.age_hours)} h ago` : 'no run on record'));
    backup.push(hwRow('hw-note', `check: systemctl list-timers ${b.timer}; journalctl --unit ${backupService(b.timer)} --since -2days`));
  }

  const reviewOpen = content.querySelector?.('[data-reviewed]')?.open;
  const reviewedHTML = reviewed.length ? `<details data-reviewed ${reviewOpen ? 'open' : ''}><summary>Reviewed evidence (${reviewed.length})</summary>${reviewed.map(row => hwRow('hw-note', row.text) +
    (row.reviewed?.note ? hwRow('hw-note', row.reviewed.note) : '')).join('')}</details>` : '';

  const detailsOpen = content.querySelector?.('[data-hardware-details]')?.open;
  const details = hwSection('Checks', diagnostics) + hwSection('Memory', memory) + hwSection('Backup', backup);
  content.innerHTML = hwSection('Issues', issues) + hardwareAlarmHistoryHTML() + reviewedHTML +
    (details ? `<details data-hardware-details ${detailsOpen ? 'open' : ''}><summary>Hardware details</summary>${details}</details>` : '');
  if (moreFocused) content.querySelector('[data-more-issues] > summary')?.focus({ preventScroll: true });
  content.onclick = event => {
    const reviewButton = event.target.closest('[data-review-alarm]');
    if (reviewButton && !reviewButton.disabled) {
      const row = rows[Number(reviewButton.dataset.reviewAlarm)];
      if (row?.item) {
        const alarm = { ...row.item, source: row.source, kind: 'active' };
        const action = alarmAction(alarm, current);
        if (action) openAlarmRetirement(alarm, action.action);
      }
      return;
    }
    const removedButton = event.target.closest('[data-retire-collector]');
    if (removedButton && !removedButton.disabled) {
      openAlarmRetirement(lastKnown[Number(removedButton.dataset.retireCollector)]);
      return;
    }
    const button = event.target.closest('[data-retire-alarm]');
    if (button && !button.disabled) {
      const held = unchecked[Number(button.dataset.retireAlarm)];
      if (held) openAlarmRetirement(held);
    }
  };
  // no-data must be cleared first: updateCardWarning bails out (stripping
  // .warning) while .no-data is set, and nothing else ever clears .no-data.
  updateCardNoData('hardware', true);
  // A critical alarm is red; warning alarms only, or a stale snapshot (alarms
  // unknown, not clear), are orange.
  updateCardCritical('hardware', criticalCount > 0);
  updateCardWarning('hardware', (alarms.length && !criticalCount) || stateUnknown || stale || serverUnknown || sensorsUnknown || unchecked.length || uncertain ? 1 : 0, 0);
}

// Explicit retirement is for intentionally removed devices, not temporary
// read failures. The server checks both timestamps so an old dialog cannot
// retire a fault which has since returned or changed.
let alarmRetirementPopup = null;
function alarmReviewable(row) {
  return row?.source === 'state' && (row.key?.startsWith('journal/') || ['sel/memory', 'sel/hardware'].includes(row.key)) &&
    Array.isArray(row.evidence) && row.evidence.length > 0 && Number.isFinite(row.since);
}
// Shared UI eligibility; the server rechecks evidence and occurrence identity.
function alarmAction(row, current, stale = false) {
  if (!row) return null;
  const removed = row.retirement === 'collector' && ['state', 'sensors'].includes(row.source);
  if (row.kind === 'last_known' && !removed) return null;
  const pool = row.source === 'dashboard' && row.retirement === 'pool';
  const action = row.kind === 'held' && Number.isFinite(row.unchecked_since) || pool || removed ? 'retire' : row.kind === 'active' && alarmReviewable(row) ? 'review' : null;
  const capability = current?.[action === 'retire' ? 'retirement' : 'review'];
  if (!action || !capability?.supported || !Number.isFinite(row.since)) return null;
  const fresh = removed ? current.sources?.[row.source]?.status === 'missing' && current.sources[row.source].expected === false : action === 'retire' && !pool || current.sources?.[row.source]?.status === 'ok';
  return { action, enabled: !stale && fresh && capability.password_configured === true,
    label: removed ? 'Retire removed collector alarm' : pool ? 'Retire removed pool' : action === 'review' ? 'Mark reviewed' : 'Close unchecked alarm',
    title: !fresh ? 'Fresh evidence is required for this action' : !capability.password_configured ? 'Configure the settings password to make changes' : 'Requires the settings password' };
}
function openAlarmReview(alarm) { openAlarmRetirement(alarm, 'review'); }

function openAlarmRetirement(alarm, action = 'retire') {
  closeAlarmRetirement();
  const review = action === 'review';
  const pool = alarm.retirement === 'pool';
  const removed = alarm.retirement === 'collector';
  const title = review ? 'Mark evidence reviewed' : removed ? 'Retire removed collector alarm' : pool ? 'Retire removed pool' : 'Close unchecked alarm';
  const popup = document.createElement('div');
  popup.className = 'history-settings-popup alarm-action-popup';
  popup.returnFocus = document.activeElement;
  popup.returnAlarmId = popup.returnFocus?.dataset?.alarmId;
  popup.setAttribute('role', 'dialog');
  popup.setAttribute('aria-label', title);
  popup.style.left = '50%';
  popup.style.top = '25%';
  popup.style.transform = 'translateX(-50%)';
  popup.style.maxWidth = 'min(420px, calc(100vw - 32px))';
  popup.innerHTML = `
    <div class="history-settings-header">${title}</div>
    <div class="hw-note" id="ar-alarm"></div>
    <div class="hw-note">${review
      ? 'Move this evidence to reviewed. New evidence will bring it back.'
      : removed ? 'Close this occurrence after uninstalling the collector. Its history stays; future faults are still monitored.' : pool ? 'Stop expecting this removed pool. Configuration and discovered disks take precedence. Its history stays.' : 'Remove this unchecked alarm from current concerns. Its history stays.'}</div>
    <label class="history-settings-row">Note (optional)
      <textarea id="ar-note" maxlength="2000" rows="3" placeholder="What did you check or change?"></textarea>
    </label>
    <label class="history-settings-row">Settings password
      <input type="password" class="history-settings-input" id="ar-password" autocomplete="current-password">
    </label>
    <div class="history-settings-buttons">
      <button class="history-settings-btn" id="ar-cancel">Cancel</button>
      <button class="history-settings-btn" id="ar-confirm">${review ? 'Mark reviewed' : 'Close alarm'}</button>
    </div>
    <div class="history-settings-status" id="ar-status" role="status"></div>`;
  popup.action = action;
  popup.alarm = { source: alarm.source, key: alarm.key, since: alarm.since,
    ...(removed ? { retirement: 'collector' } : {}),
    ...(review ? { evidence: [...alarm.evidence] } : { unchecked_since: removed ? undefined : alarm.unchecked_since }) };
  popup.querySelector('#ar-alarm').textContent = alarm.text;
  popup.querySelector('#ar-cancel').addEventListener('click', () => closeAlarmRetirement(popup));
  popup.querySelector('#ar-confirm').addEventListener('click', () => submitAlarmRetirement(popup));
  popup.querySelector('#ar-password').addEventListener('keydown', event => {
    if (event.key === 'Enter') submitAlarmRetirement(popup);
  });
  popup.addEventListener('keydown', event => { if (event.key === 'Escape') closeAlarmRetirement(popup); });
  document.body.appendChild(popup);
  alarmRetirementPopup = popup;
  popup.querySelector('#ar-password').focus();
}

function closeAlarmRetirement(popup = alarmRetirementPopup) {
  if (popup && alarmRetirementPopup === popup) {
    popup.querySelector('#ar-password').value = '';
    popup.remove();
    alarmRetirementPopup = null;
    if (popup.returnFocus?.isConnected) popup.returnFocus.focus({ preventScroll: true });
    else if (popup.returnAlarmId) Array.from(document.querySelectorAll('[data-alarm-id]')).find(button => button.dataset.alarmId === popup.returnAlarmId)?.focus({ preventScroll: true });
  }
}

// Caller owns the slow-refresh queue. Apply dependencies before rendering Hardware.
async function refreshAlarmSources() {
  const [alarms, sensors, storage] = await Promise.all([
    safeFetch('/api/alarms', {}), safeFetch('/api/sensors', {}), safeFetch('/api/storage-health', {})
  ]);
  applyAlarms(alarms);
  if (sensors.ok) updateCache('sensors', sensors.data);
  applyStorageHealth(storage);
  return [alarms, sensors, storage].every(result => result.ok);
}
async function refreshAlarmViews() {
  const ok = await queueSlowRefresh(refreshAlarmSources);
  if (typeof historyCards !== 'undefined' && historyCards.has('alarms')) {
    const entry = historyCards.get('alarms');
    await loadHistoryData('alarms', Number(entry.card.querySelector('.history-range-input').value) || defaultHistoryHours);
  }
  return ok;
}

async function submitAlarmRetirement(popup = alarmRetirementPopup) {
  if (!popup || alarmRetirementPopup !== popup || popup.querySelector('#ar-confirm').disabled) return;
  const password = popup.querySelector('#ar-password');
  const confirm = popup.querySelector('#ar-confirm');
  const status = popup.querySelector('#ar-status');
  if (!password.value) {
    status.textContent = 'Settings password is required';
    password.focus();
    return;
  }
  confirm.disabled = password.disabled = true;
  const review = popup.action === 'review';
  const note = popup.querySelector('#ar-note').value.trim();
  status.textContent = review ? 'Saving review…' : 'Closing alarm…';
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 30000);
  let finished = false;
  try {
    const response = await fetch(review ? '/api/alarms/review' : '/api/alarms/retire', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
      body: JSON.stringify({ ...popup.alarm, password: password.value, ...(note ? { note } : {}) }),
    });
    const body = await response.json();
    if (response.ok || response.status === 409) {
      finished = true;
      password.value = '';
      const refreshed = await refreshAlarmViews();
      if (alarmRetirementPopup !== popup) return;
      if (response.ok && refreshed) { closeAlarmRetirement(popup); return; }
      status.textContent = response.ok ? 'Saved. Refresh failed; the next poll will retry.' :
        `${body.error || 'This alarm changed.'} Close this dialog and review its current state before trying again.`;
      popup.querySelector('#ar-cancel').textContent = 'Close';
    } else if (alarmRetirementPopup === popup) {
      status.textContent = body.error || 'Could not save this action';
    }
  } catch (error) {
    if (alarmRetirementPopup === popup) status.textContent = 'Could not confirm the action. Refresh before retrying.';
  } finally {
    clearTimeout(timeout);
    if (alarmRetirementPopup === popup && !finished) confirm.disabled = password.disabled = false;
  }
}

// One line of the event log (README: "What is kept in logs/") as text, or null for a kind
// not shown here (a gap in the snapshots) or a line that cannot be read.
function hwEventText(e, when = sinceText(Date.parse(e?.timestamp) / 1000)) {
  if (!when) return null;
  const span = s => !Number.isFinite(s) || s < 0 ? '' : s < 7200 ? ` after ${Math.round(s / 60)} min` : s < 172800 ? ` after ${Math.round(s / 3600)} h` : ` after ${Math.round(s / 86400)} d`;
  // A line about an alarm says which one; one that does not is not shown.
  if (e.event !== 'boot' && typeof e.text !== 'string') return null;
  switch (e.event) {
    case 'raised': return `${when} ${e.initial ? 'first seen' : 'raised'}: ${e.text}`;
    case 'changed': return e.reason === 'new_evidence' ? `${when} new evidence: ${e.text}` : `${when} ${e.was ?? '?'} -> ${e.value ?? '?'}: ${e.text}`;
    case 'cleared': return `${when} cleared${span(e.active_for_s)}${e.after_boot ? ' (reboot)' : ''}: ${e.text}`;
    case 'retired': return `${when} retired by operator: ${e.text}`;
    case 'reviewed': return `${when} reviewed by operator: ${e.text}`;
    case 'reopened': return `${when} ${e.reason === 'evidence_unavailable' ? 'evidence unavailable; review no longer applies' : 'new evidence'}: ${e.text}`;
    case 'expired': return `${when} dropped, unchecked for 30 days: ${e.text}`;
    case 'boot': return `${when} booted${e.kernel ? ` ${e.kernel}` : ''}` +
      (e.previous?.clean === false ? `; the boot before ended without a shutdown${e.previous.ended ? ` at ${e.previous.ended}` : ''}` : '');
    default: return null;
  }
}

function hardwareAgeText(epoch) {
  if (!Number.isFinite(epoch) || !Number.isFinite(new Date(epoch * 1000).getTime())) return '';
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - epoch));
  return seconds < 3600 ? `${Math.floor(seconds / 60)} min` : seconds < 172800 ? `${Math.floor(seconds / 3600)} h` : `${Math.floor(seconds / 86400)} d`;
}

function hardwareAlarmHistoryHTML() {
  // Recorded facts remain useful when current health cannot be fetched.
  const log = getCache('alarms')?.recent;
  const rows = (Array.isArray(log) ? log : [])
    .filter(e => ['raised', 'cleared', 'retired', 'expired', 'reviewed', 'reopened'].includes(e?.event) || e?.reason === 'new_evidence')
    .map(event => {
      const epoch = Date.parse(event.timestamp) / 1000, age = hardwareAgeText(epoch);
      const text = hwEventText(event, age ? `${age} ago` : '');
      return text ? `<div class="hw-row" title="${escapeHtml(alarmTime(epoch))}">${escapeHtml(text)}</div>` : null;
    }).filter(Boolean).slice(-3).reverse();
  if (rows.length && !getFreshCache('alarms', 300000)) rows.push(hwRow('hw-note', 'Showing previously fetched alarm history; newer events may be missing.'));
  if (typeof historyMetricAvailable === 'function' && historyMetricAvailable('alarms')) {
    rows.push('<button class="history-settings-btn" data-history-metric="alarms">Alarm history</button>');
  }
  return hwSection('Alarm history', rows);
}

function renderHardwareError() {
  const content = document.getElementById('hardware-content');
  content.innerHTML = '<div class="info-item text-error">Error loading alarms</div>' + hardwareAlarmHistoryHTML();
  content.onclick = null;
  resetHardwareHeader();
  updateCardNoData('hardware', false);
}

// The non-snapshot branches and a failed fetch reset what the last good snapshot
// may have set: the red border, the "N issues" header and the snapshot age.
function resetHardwareHeader() {
  updateCardCritical('hardware', false);
  const valueEl = document.getElementById('hardware-value');
  valueEl.textContent = '--';
  valueEl.className = 'value';
  document.querySelector('#hardware-card .cache-time').textContent = '';
}

// Services card. `data` is /api/services: each config.json http_targets entry
// with its newest check (`ok` null until the first one finishes), when its
// current outage began, and its {up, checks} counts over the last 1, 24 and 168 hours. The server decides
// what counts as up; this only prints it.
function renderServices(data) {
  const targets = Array.isArray(data?.targets) ? data.targets : [];
  const down = targets.filter(t => t.ok === false).length;
  const pending = targets.filter(t => t.ok == null).length;
  const valueEl = document.getElementById('services-value');
  // The server says the checker has stopped: the results below are the last
  // ones it got, not the present.
  const stale = data?.stale === true;
  valueEl.textContent = stale ? 'stale' : down ? `${down} down` : pending === targets.length ? '--' : 'all up';
  valueEl.className = 'value ' + (stale ? 'text-warning' : down ? 'text-error' : pending === targets.length ? '' : 'text-success');

  const rows = targets.map(t => {
    // down_since: the first failed check of this outage (at most a week back).
    const since = t.ok === false ? sinceText(t.down_since) : '';
    const last = t.ok == null ? 'pending' : t.ok ? 'up' : `down (${t.error || 'error'})${since ? ` since ${since}` : ''}`;
    const state = stale && t.ok != null ? `stale, was ${last}` : last;
    const cls = stale || t.ok == null ? 'svc-unknown' : t.ok ? 'svc-up' : 'svc-down';
    const uptime = [1, 24, 168].map(h => {
      const u = uptimeText(t.uptime?.[h]);
      return `<span class="svc-num${u.cls ? ' ' + u.cls : ''}" title="${escapeHtml(u.title)}">${u.text}</span>`;
    }).join('');
    return `<span class="svc-name"><span class="svc-dot ${cls}"></span>` +
      `<a href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(t.url)}">${escapeHtml(t.name)}</a></span>` +
      `<span class="svc-state ${cls}" title="${escapeHtml(state)}">${escapeHtml(state)}</span>` +
      `<span class="svc-num">${t.ok && t.ms != null ? `${t.ms} ms` : ''}</span>` + uptime;
  }).join('');
  const head = ['', '', '', '1h', '24h', '7d'].map(h => `<span class="svc-head">${h}</span>`).join('');
  setHtml(document.getElementById('services-content'),
    `<div class="info-item"><div class="svc-table">${head}${rows}</div></div>`);
  updateCardNoData('services', true);
  updateCardCritical('services', !stale && down > 0);
  updateCardWarning('services', stale ? 1 : 0, 0);
}

// A failed fetch resets what the last good answer may have set: the "all up"
// header and the red border of a target that was down.
function resetServicesHeader() {
  updateCardCritical('services', false);
  const valueEl = document.getElementById('services-value');
  valueEl.textContent = '--';
  valueEl.className = 'value';
}

// "2026-11-21 17:50 (2 d)" for an epoch in seconds, in the browser's time zone;
// '' when there is none (an older backend or collector does not say since when).
// Shared by the Services and Hardware health cards.
function sinceText(epoch) {
  if (!Number.isFinite(epoch)) return '';
  const d = new Date(epoch * 1000), p = n => String(n).padStart(2, '0');
  if (!Number.isFinite(d.getTime())) return '';   // a number no date can hold
  const secs = Math.max(0, Math.floor(Date.now() / 1000 - epoch));
  const age = secs < 3600 ? `${Math.floor(secs / 60)} min` : secs < 172800 ? `${Math.floor(secs / 3600)} h` : `${Math.floor(secs / 86400)} d`;
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())} (${age})`;
}

// One uptime cell from {up, checks}: text, colour class and a tooltip with the
// counts. Never shows 100% unless every check passed.
function uptimeText(u) {
  if (!u || !u.checks) return { text: '--', cls: '', title: 'no checks in this window' };
  const title = `${u.up} of ${u.checks} checks passed`;
  if (u.up === u.checks) return { text: '100%', cls: '', title };
  if (u.up === 0) return { text: '0%', cls: 'text-error', title };
  const pct = Math.min(100 * u.up / u.checks, 99.99);
  return { text: pct.toFixed(pct >= 99.9 ? 2 : 1) + '%', cls: pct < 99 ? 'text-error' : 'text-warning', title };
}

// Outage grid for the Services history card. `d` is /api/services/history:
// per target, one [passed, failed] pair per `bucket_sec` from `start`. One row
// per target, one cell per bucket: green = every check passed, red (stronger
// with the failed share) = some failed, grey = no checks (Horatio was not
// running, or the target was not configured yet).
// The cells are laid out as the history charts' plots are: the last `hours` up to
// the server's clock, starting HISTORY_AXIS_WIDTH in (where a chart has its y
// axis, a row has its uptime) and `width` px wide, with the same time ticks.
// The buckets end on a round boundary just after the server's clock, so they
// begin up to one bucket into that window: the oldest sliver of a row is empty.
function servicesGridHTML(d, hours, width) {
  const names = Object.keys(d?.targets || {});
  if (!names.length) return '<div class="no-history-data"><p>No services configured</p></div>';
  // Buckets shorter than a minute need the seconds to tell their ends apart.
  const when = t => new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    ...(d.bucket_sec < 60 ? { second: '2-digit' } : {}) });
  const end = d.start + d.count * d.bucket_sec;
  const windowed = hours > 0 && typeof d.now === 'number';
  const to = windowed ? d.now : end, from = Number.isFinite(d.cutoff) ? d.cutoff : windowed ? to - hours * 3600 : d.start;
  const percent = seconds => (seconds / (to - from) * 100).toFixed(3) + '%';
  const track = `margin-left:${percent(d.start - from)};width:${percent(end - d.start)}`;
  // The history has names only; the addresses are in the config.
  const targets = Array.isArray(dashboardConfig.http_targets) ? dashboardConfig.http_targets : [];
  const urls = new Map(targets.map(t => [t.name, t.url]));
  // A link, as on the Services card: the browser's own menu copies the address.
  const label = name => urls.get(name)
    ? `<a class="svc-label" href="${escapeHtml(urls.get(name))}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(urls.get(name))}">${escapeHtml(name)}</a>`
    : `<span class="svc-label">${escapeHtml(name)}</span>`;
  const rows = names.map(name => {
    let up = 0, checks = 0;
    const cells = d.targets[name].map(([passed, failed], i) => {
      const total = passed + failed;
      up += passed; checks += total;
      const from = d.start + i * d.bucket_sec;
      // "checks" are this one target's, over the bucket: say so, or 1 of 5
      // reads as one target of five.
      const what = !total ? 'no checks' : total === 1 ? `its one check ${failed ? 'failed' : 'passed'}`
        : failed ? `${failed} of its ${total} checks failed` : `all ${total} checks passed`;
      const cls = !total ? 'svc-cell-none' : failed ? 'svc-cell-down' : 'svc-cell-up';
      // A bucket with one failed check in many is still visibly red.
      const style = failed ? ` style="opacity:${(0.45 + 0.55 * failed / total).toFixed(2)}"` : '';
      return `<span class="svc-cell ${cls}"${style} title="${escapeHtml(`${name}, ${when(from)} to ${when(from + d.bucket_sec)}: ${what}`)}"></span>`;
    }).join('');
    const u = uptimeText({ up, checks });
    // The name sits ON the bar, on purpose. The left column is exactly
    // HISTORY_AXIS_WIDTH wide so that the cells line up with the time axes of
    // the other history cards, and that is too narrow for a name. Do not move
    // the name into that column or widen it: the bar would stop lining up.
    return `<span class="svc-num${u.cls ? ' ' + u.cls : ''}" title="${escapeHtml(u.title)}">${u.text}</span>` +
      `<span class="svc-cells"><span class="svc-track" style="${track}">${cells}</span>` +
      label(name) + '</span>';
  }).join('');
  const ticks = historyTicks(from * 1000, to * 1000, width).map(tick =>
    `<span style="left:${((tick.value / 1000 - from) / (to - from) * 100).toFixed(3)}%">${tick.label}</span>`).join('');
  const note = d.truncated ? '<div class="hw-note">the log could not be read back this far: the oldest cells are empty</div>' : '';
  return `<div class="svc-hist" style="grid-template-columns:${HISTORY_AXIS_WIDTH}px minmax(0,1fr);padding-right:${HISTORY_PLOT_INSET}px">${rows}<span></span><span class="svc-axis">${ticks}</span></div>${note}`;
}

// Alarm history shows recorded observations, never inferred continuous health.
// Sources listed in /api/alarms without an event log here: service checks
// keep their own history (the Services card), plugin cards keep none.
const NO_EVENT_SOURCES = new Set(['services', 'plugin_cards']);
const ALARM_EVENT_LABELS = {
  raised: ['▲', 'Raised'], cleared: ['●', 'Cleared'],
  retired: ['■', 'Closed by operator'], expired: ['◇', 'Expired without re-check'],
  reviewed: ['✓', 'Reviewed by operator'], reopened: ['◆', 'New evidence'], changed: ['·', 'Value changed'],
};
const alarmIdentity = row => JSON.stringify([row.source, row.key]);
function alarmEventLabel(event) {
  if (event.event === 'reopened' && event.reason === 'evidence_unavailable') return 'Evidence unavailable; review no longer applies';
  if (event.reason === 'new_evidence') return 'New evidence';
  if (event.event === 'raised' && event.initial) return 'First observed';
  if (event.event === 'cleared' && event.after_boot) return 'Cleared after reboot';
  return ALARM_EVENT_LABELS[event.event]?.[1] || event.event;
}
function alarmTime(epoch) {
  return Number.isFinite(epoch) && Number.isFinite(new Date(epoch * 1000).getTime())
    ? new Date(epoch * 1000).toLocaleString() : 'Time unavailable';
}
function alarmInterval(seconds) {
  let remaining = Math.round(seconds);
  const parts = [];
  for (const [unit, size] of [['d', 86400], ['h', 3600], ['min', 60], ['s', 1]]) {
    const amount = Math.floor(remaining / size);
    if (amount) parts.push(`${amount} ${unit}`);
    remaining %= size;
  }
  return parts.join(' ') || '0 s';
}
function alarmHistoryGroups(data, current) {
  const groups = new Map();
  const add = row => {
    if (typeof row?.source !== 'string' || typeof row?.key !== 'string' || typeof row?.text !== 'string') return null;
    const id = alarmIdentity(row);
    if (!groups.has(id)) groups.set(id, { id, source: row.source, key: row.key, text: row.text, events: [], current: null });
    return groups.get(id);
  };
  const events = (Array.isArray(data?.events) ? data.events : []).filter(e => Array.isArray(ALARM_EVENT_LABELS[e?.event]) && Number.isFinite(Date.parse(e.timestamp)))
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  for (const event of events) {
    const group = add(event);
    if (group) { group.events.push(event); group.text = event.text; }
  }
  for (const [field, status] of [['active', 'Active'], ['held', 'Not re-checked'], ['reviewed', 'Reviewed'], ['last_known', 'Last known; not rechecked']]) {
    for (const row of Array.isArray(current?.[field]) ? current[field] : []) {
      if (NO_EVENT_SOURCES.has(row.source)) continue; // Services have their own history; plugins none.
      const group = add(row);
      if (group) {
        group.current = { ...row, status: field === 'held' && row.reviewed ? `${status} · Previously reviewed` : status, kind: field };
        group.text = row.text;
      }
    }
  }
  return [...groups.values()].sort((a, b) => {
    const newest = group => Date.parse(group.events.at(-1)?.timestamp) || 0;
    return newest(b) - newest(a) || a.id.localeCompare(b.id);
  });
}

function alarmHistoryHTML(entry, width) {
  const data = entry.alarmHistory;
  const current = entry.alarmCurrent;
  const groups = alarmHistoryGroups(data, current);
  entry.alarmGroups = groups;
  if (!entry.alarmSelectionInitialized) {
    entry.alarmSelection = groups[0]?.id ?? null;
    entry.alarmSelectionInitialized = true;
  } else if (!groups.some(group => group.id === entry.alarmSelection)) entry.alarmSelection = null;
  const selected = groups.find(group => group.id === entry.alarmSelection);
  const from = Number(data.cutoff), to = Number(data.now);
  const validRange = Number.isFinite(from) && Number.isFinite(to) && to > from;
  const position = epoch => Math.max(0, Math.min(100, (epoch - from) / (to - from) * 100));
  const notice = [];
  if (entry.alarmHistoryError) notice.push('History refresh failed. Showing saved events.');
  if (entry.alarmCurrentStale) notice.push('Current concerns are stale. Refresh to make changes.');
  Object.values(current?.persistence || {}).forEach(error => notice.push(`Alarm history degraded: ${error}`));
  if (data.truncated) notice.push('History is incomplete for this range.');
  if (data.skipped) notice.push(`${data.skipped} unreadable event record${data.skipped === 1 ? '' : 's'} skipped.`);
  const unknown = Object.entries(current?.sources || {}).filter(([source, value]) => !NO_EVENT_SOURCES.has(source) && value?.status !== 'ok' && !(value?.status === 'missing' && value.expected === false));
  if (unknown.length) notice.push(`Checks unavailable or stale: ${unknown.map(([source]) => source).join(', ')}.`);
  const partial = Object.entries(current?.sources || {}).filter(([source, value]) => !NO_EVENT_SOURCES.has(source) && value?.partial);
  if (partial.length) notice.push(`Checks incomplete: ${partial.map(([source]) => source).join(', ')}.`);
  // Unkeyed findings are real concerns, but cannot be linked across snapshots
  // or acted on. Show them without inventing a timeline identity.
  const untracked = [['active', 'Active'], ['last_known', 'Last known; not rechecked']].map(([field, label]) =>
    (Array.isArray(current?.[field]) ? current[field] : [])
      .filter(row => typeof row?.source === 'string' && !NO_EVENT_SOURCES.has(row.source) &&
        typeof row.key !== 'string' && typeof row.text === 'string')
      .map(row => `<div class="alarm-current-row alarm-current-${field}"><span>${label}</span> ${escapeHtml(row.text)}</div>`).join('')).join('');
  const currentRows = groups.map((group, i) => group.current && group.current.kind !== 'reviewed' ?
    `<button class="alarm-current-row alarm-current-${group.current.kind}" data-alarm-lane="${i}" aria-pressed="${group.id === entry.alarmSelection}"><span>${escapeHtml(group.current.status)}</span> ${escapeHtml(group.text)}${Number.isFinite(group.current.since) && group.current.since < from ? ' <small>First observed before this range</small>' : ''}</button>` : '').join('') + untracked;
  const reviewed = groups.map((group, i) => group.current?.kind === 'reviewed' ?
    `<button class="alarm-current-row" data-alarm-lane="${i}" aria-pressed="${group.id === entry.alarmSelection}">${escapeHtml(group.text)}</button>` : '').join('');
  const hasEvents = groups.some(group => group.events.length);
  const lanes = groups.map((group, i) => {
    if (!group.events.length) return '';
    const markers = group.events.map(event => {
      const epoch = Date.parse(event.timestamp) / 1000;
      if (!validRange || epoch < from || epoch > to) return '';
      return `<span class="alarm-marker alarm-marker-${event.event}" style="left:${position(epoch).toFixed(4)}%" aria-hidden="true"
        title="${escapeHtml(`${alarmEventLabel(event)} · ${alarmTime(epoch)}`)}">${ALARM_EVENT_LABELS[event.event][0]}</span>`;
    }).join('');
    return `<button class="alarm-lane${group.id === entry.alarmSelection ? ' selected' : ''}" data-alarm-lane="${i}" aria-pressed="${group.id === entry.alarmSelection}">
      <span class="alarm-lane-name" title="${escapeHtml(group.text)}">${escapeHtml(group.text)}</span>
      <span class="alarm-track" style="margin-left:${HISTORY_AXIS_WIDTH}px;margin-right:${HISTORY_PLOT_INSET}px">${markers}</span></button>`;
  }).join('');
  const ticks = validRange ? historyTicks(from * 1000, to * 1000, Math.max(1, width)).map(tick =>
    `<span style="left:${position(tick.value / 1000).toFixed(4)}%">${escapeHtml(tick.label)}</span>`).join('') : '';
  let details = '<p class="hw-note">Select an alarm for details.</p>';
  if (selected) {
    const row = selected.current;
    const action = alarmAction(row, current, entry.alarmCurrentStale);
    const button = action ? `<button class="history-settings-btn" data-alarm-action="${action.action}" ${action.enabled ? '' : 'disabled'} data-alarm-id="${escapeHtml(JSON.stringify([row.source, row.key, row.since]))}" title="${escapeHtml(action.title)}">${action.label}</button>` : '';
    const events = [...selected.events].reverse().map(event => {
      const observed = Number.isFinite(event.since) ? `<span>First observed: ${escapeHtml(alarmTime(event.since))}${event.since < from ? ' (before this range)' : ''}</span>` : '';
      const interval = Number.isFinite(event.active_for_s) && event.active_for_s >= 0 ? `<span>Observed interval: ${alarmInterval(event.active_for_s)}</span>` : '';
      const id = escapeHtml(JSON.stringify([selected.id, event.timestamp, event.event, event.since]));
      return `<li><details class="alarm-event" data-alarm-event="${id}">
        <summary><strong>${escapeHtml(alarmEventLabel(event))}</strong> <time>${escapeHtml(alarmTime(Date.parse(event.timestamp) / 1000))}</time></summary>
        <div class="alarm-event-meta"><div>${escapeHtml(event.text)}</div>${observed}${interval}</div></details>
        ${event.note ? `<p class="alarm-note">${escapeHtml(event.note)}</p>` : ''}</li>`;
    }).join('');
    details = `<h3>${escapeHtml(selected.text)}</h3>
      ${row ? `<div class="alarm-detail-status">${escapeHtml(row.status)} ${button}</div>` : ''}
      ${row?.reviewed?.note && !selected.events.some(event => event.event === 'reviewed' && event.note === row.reviewed.note) ? `<p class="alarm-note">${escapeHtml(row.reviewed.note)}</p>` : ''}
      ${events ? `<ol class="alarm-events">${events}</ol>` : '<p class="hw-note">No events in this range.</p>'}
      <details data-alarm-identity><summary>Technical details</summary><code>${escapeHtml(selected.source)} · ${escapeHtml(selected.key)}</code>
        ${Number.isFinite(row?.since) ? `<div>First observed: ${escapeHtml(alarmTime(row.since))}</div>` : ''}
        ${Number.isFinite(row?.unchecked_since) ? `<div>Not re-checked since: ${escapeHtml(alarmTime(row.unchecked_since))}</div>` : ''}
        ${Number.isFinite(row?.last_observed) ? `<div>Last source observation: ${escapeHtml(alarmTime(row.last_observed))}</div>` : ''}</details>`;
  }
  const contextEvents = (Array.isArray(data.events) ? data.events : []).filter(e => ['boot', 'gap'].includes(e?.event) && Number.isFinite(Date.parse(e.timestamp)));
  const context = contextEvents.length ? `<details><summary>Monitoring events (${contextEvents.length})</summary>${contextEvents.map(e =>
    `<div class="hw-note">${escapeHtml(alarmTime(Date.parse(e.timestamp) / 1000))} · ${escapeHtml(e.source || '')} · ${e.event === 'boot' ? 'Boot recorded' : `Monitoring gap${e.from && e.to ? `: ${escapeHtml(e.from)} to ${escapeHtml(e.to)}` : ''}`}</div>`).join('')}</details>` : '';
  return `<div class="alarm-history">
    <div class="alarm-history-notice" role="status">${notice.map(text => `<p>${escapeHtml(text)}</p>`).join('')}</div>
    <div class="alarm-current"><h3>Concerns</h3>
      <p class="hw-note">${Number.isFinite(current?.now) ? `As of ${escapeHtml(alarmTime(current.now))}` : 'Snapshot time unavailable'}. Refresh to update.</p>
      ${currentRows || `<p class="hw-note">${entry.alarmCurrentStale ? 'Current concerns unavailable.' : 'No concerns reported in this snapshot.'}</p>`}</div>
    ${reviewed ? `<details class="alarm-reviewed" ${entry.alarmReviewedOpen ? 'open' : ''}><summary>Reviewed (${groups.filter(group => group.current?.kind === 'reviewed').length})</summary>${reviewed}</details>` : ''}
    <div class="alarm-timeline-heading"><h3>Timeline</h3><details data-alarm-legend><summary>Symbols</summary>
      <div class="alarm-legend">${[['raised', 'Raised'], ['cleared', 'Cleared'], ['retired', 'Closed'], ['expired', 'Expired'], ['reviewed', 'Reviewed'], ['reopened', 'Review reopened'], ['changed', 'Updated']].map(([event, label]) =>
        `<span><span class="alarm-marker-${event}" aria-hidden="true">${ALARM_EVENT_LABELS[event][0]}</span> ${label}</span>`).join('')}</div></details></div>
    ${hasEvents ? `<div class="alarm-lanes">${lanes}</div>
      <div class="alarm-axis" style="margin-left:${HISTORY_AXIS_WIDTH}px;margin-right:${HISTORY_PLOT_INSET}px">${ticks}</div>` : '<p class="hw-note">No alarm events recorded in this range.</p>'}
    <div class="alarm-detail">${details}</div>${context}
  </div>`;
}

function renderAlarmHistory(entry) {
  const box = entry.card.querySelector('.chart-container');
  const scroll = box.querySelector('.alarm-lanes')?.scrollTop || 0;
  const focused = box.querySelector('[data-alarm-lane]:focus');
  const summary = box.querySelector('summary:focus')?.parentElement;
  const focusedEvent = summary?.dataset.alarmEvent;
  const focusedSection = ['.alarm-reviewed', '[data-alarm-identity]', '[data-alarm-legend]'].find(selector => summary?.matches(selector));
  const focusedId = focused ? entry.alarmGroups?.[Number(focused.dataset.alarmLane)]?.id : null;
  const focusedClass = focused?.classList.contains('alarm-lane') ? 'alarm-lane' : 'alarm-current-row';
  const reviewed = box.querySelector('.alarm-reviewed');
  if (reviewed) entry.alarmReviewedOpen = reviewed.open;
  const identityOpen = box.querySelector('[data-alarm-identity]')?.open;
  const legendOpen = box.querySelector('[data-alarm-legend]')?.open;
  const openEvents = new Set(Array.from(box.querySelectorAll?.('[data-alarm-event][open]') || [], event => event.dataset.alarmEvent));
  box.innerHTML = alarmHistoryHTML(entry, box.clientWidth - HISTORY_AXIS_WIDTH - HISTORY_PLOT_INSET);
  const identity = box.querySelector('[data-alarm-identity]');
  if (identity) identity.open = identityOpen === true;
  const legend = box.querySelector('[data-alarm-legend]');
  if (legend) legend.open = legendOpen === true;
  box.querySelectorAll?.('[data-alarm-event]').forEach(event => { event.open = openEvents.has(event.dataset.alarmEvent); });
  const lanes = box.querySelector('.alarm-lanes');
  if (lanes) {
    // Let the scrollbar occupy the card's right padding, not the shared plot.
    // The timeline and the axis then keep the numeric history charts' width.
    lanes.style.marginRight = `-${lanes.offsetWidth - lanes.clientWidth}px`;
    lanes.scrollTop = scroll;
  }
  const focusedIndex = entry.alarmGroups.findIndex(group => group.id === focusedId);
  if (focusedIndex >= 0) box.querySelector(`.${focusedClass}[data-alarm-lane="${focusedIndex}"]`)?.focus({ preventScroll: true });
  if (focusedSection) box.querySelector(focusedSection)?.querySelector('summary')?.focus({ preventScroll: true });
  if (focusedEvent) Array.from(box.querySelectorAll('[data-alarm-event]')).find(event => event.dataset.alarmEvent === focusedEvent)?.querySelector('summary')?.focus({ preventScroll: true });
  box.onclick = event => {
    const lane = event.target.closest('[data-alarm-lane]');
    if (lane) {
      entry.alarmSelection = entry.alarmGroups[Number(lane.dataset.alarmLane)]?.id ?? null;
      renderAlarmHistory(entry);
      return;
    }
    const action = event.target.closest('[data-alarm-action]');
    if (action && !action.disabled) {
      const row = entry.alarmGroups.find(group => group.id === entry.alarmSelection)?.current;
      if (row) action.dataset.alarmAction === 'review' ? openAlarmReview(row) : openAlarmRetirement(row);
    }
  };
}

// Shared by the Hardware health and Drive Health cards.
const hwRow = (cls, text) => `<div class="hw-row${cls ? ' ' + cls : ''}">${escapeHtml(text)}</div>`;
const hwSection = (title, rows) => rows.length ? `<div class="info-item"><div class="hw-heading">${title}</div>${rows.join('')}</div>` : '';
function snapshotAgeText(data) {
  if (data?.age_sec == null) return 'snapshot age unknown';
  const m = Math.round(data.age_sec / 60);
  return m < 1 ? 'snapshot <1 min ago' : `snapshot ${m} min ago`;
}
// Rewrite an element's HTML only when it changed. The poll loop re-renders every
// card every 2 s; replacing the DOM under the cursor kills the browser's native
// `title` tooltips before their hover delay elapses. Compare the source string,
// not el.innerHTML (its serialisation differs), and make this the ONLY writer of
// the element, or a direct write would be missed and the next equal string skipped.
const lastHtml = new Map();
function setHtml(el, html) {
  if (lastHtml.get(el.id) === html) return;
  lastHtml.set(el.id, html);
  el.innerHTML = html;
}

// The Fans card's header: the fastest RPM fan, then the GPU fans' percent
// ("1657 RPM max · GPU 28% max"); percent and RPM are never compared.
function fansHeader(fans) {
  const rpm = fans.filter(f => f.unit !== '%').map(f => f.value || 0);
  const pct = fans.filter(f => f.unit === '%').map(f => f.value);
  const parts = [];
  if (rpm.length) parts.push(Math.max(...rpm).toFixed(0) + ' RPM max');
  if (pct.length) parts.push('GPU ' + Math.max(...pct).toFixed(0) + '% max');
  return parts.join(' · ');
}

// The Python APIs supply these descriptors from the same normalizer as history.
// Older servers and Lua keep a conservative, explicitly legacy presentation.
function liveSensorReadings(hw, glances, snapshot, health, gpuInfo) {
  const rows = [];
  const add = (raw, metric, source, unit) => {
    const row = { ...raw, metric, source: raw.source || source, unit: raw.unit || unit };
    if (metric === 'temps') {
      row.warning ??= thresholds.temp_celsius;
      row.critical ??= 90;
    }
    rows.push(row);
  };
  for (const raw of hw || []) {
    const metric = { temperature_core: 'temps', fan_speed: 'fans', power: 'power' }[raw.type];
    if (!metric) continue;
    add(raw.measurement || { ...raw, role: raw.total === true ? 'total' : 'reading' }, metric, 'hwmon', metric === 'power' ? 'W' : metric === 'fans' ? 'RPM' : 'C');
  }
  if (snapshot) {
    if (Array.isArray(snapshot.measurements)) snapshot.measurements.forEach(row => add(row, row.metric, row.source, row.unit));
    else {
      for (const metric of ['temps', 'fans', 'power']) {
        for (const raw of snapshot[metric] || (metric === 'power' ? snapshot.power_rows : []) || []) {
          if (metric === 'power' && raw.unit !== 'W' && !(raw.unit === undefined && (String(raw.reading).endsWith('Watts') || !snapshot.power))) continue;
          const psu = raw.psu_input || /^(ps|psu|pws)[ _]?\d+.*\binput\b/i.test(raw.label || raw.name || '') || raw.label === 'PSU input';
          add({ ...raw, role: !psu && raw.total === true ? 'total' : psu ? 'psu_input' : 'reading' },
            metric, raw.entity === 'rapl' ? 'rapl' : 'bmc', metric === 'power' ? 'W' : metric === 'fans' ? 'RPM' : 'C');
        }
      }
    }
  }
  if (health) {
    if (Array.isArray(health.measurements)) health.measurements.forEach(row => add(row, row.metric, row.source, row.unit));
    else (health.drives || []).forEach(d => add(legacyDriveTemperature(d), 'temps', 'smart', 'C'));
  }
  const knownGpus = new Set();
  const normalizedGpus = new Set();
  for (const g of gpuInfo || []) {
    knownGpus.add(g.index);
    if (Array.isArray(g.measurements)) {
      normalizedGpus.add(g.index);
      g.measurements.forEach(row => add(row, row.metric, row.source, row.unit));
    } else {
      add({ label: `GPU ${g.index}`, value: g.temperature, gpu_index: g.index, kind: 'gpu_core', warning: 80, critical: 90 }, 'temps', 'nvidia', 'C');
      if (g.power_draw != null) add({ label: `GPU ${g.index}`, value: g.power_draw, role: 'reading' }, 'power', 'nvidia', 'W');
      if (g.fan_percent != null) add({ label: `GPU ${g.index} fan`, value: g.fan_percent }, 'fans', 'nvidia', '%');
    }
  }
  for (const [i, g] of (glances || []).entries()) {
    const index = Number(String(g.gpu_id ?? i).replace(/^nvidia/, ''));
    if (knownGpus.has(index)) continue;
    if (Array.isArray(g.measurements)) {
      normalizedGpus.add(index);
      g.measurements.forEach(row => add(row, row.metric, row.source, row.unit));
      continue;
    }
    const [warning, critical] = String(g.name || '').includes('P40') ? [85, 95] : [80, 90];
    add({ label: `GPU ${index}`, value: g.temperature, gpu_index: index, kind: 'gpu_core', warning, critical }, 'temps', 'glances', 'C');
  }
  for (const g of snapshot?.gpus || []) {
    // Modern descriptors already include the server's interpretation of limits.
    if (normalizedGpus.has(g.index)) continue;
    const core = rows.find(row => row.kind === 'gpu_core' && row.gpu_index === g.index);
    if (core) { core.warning = g.limits?.max_op ?? core.warning; core.critical = g.limits?.slowdown ?? core.critical; }
    if (!Array.isArray(snapshot.measurements) && g.mem_c != null && !rows.some(row => row.kind === 'gpu_memory' && row.gpu_index === g.index)) {
      add({ label: `GPU ${g.index} mem`, value: g.mem_c, kind: 'gpu_memory', gpu_index: g.index,
        warning: g.limits?.mem_max_op != null ? g.limits.mem_max_op - 3 : 80, critical: g.limits?.mem_max_op ?? 90 }, 'temps', 'collector-gpu', 'C');
    }
  }
  return rows;
}

// Only known CPU packages and discrete GPU boards contribute to the fallback.
// Duplicate meters for one component use the larger reading, never their sum.
function powerWarningWatts(rows, total) {
  if (total) return total.value;
  const parts = new Map();
  for (const row of rows) {
    if (!Number.isFinite(row.value) || row.value < 0 || row.role !== 'reading') continue;
    const cpu = ['rapl', 'hwmon'].includes(row.source) && /^CPU(?:\s+(\d+))?(?:\s*\([^)]*\))?$/.exec(row.label);
    const gpu = row.source === 'nvidia' && /^GPU\s+(\d+)$/.exec(row.label);
    const key = cpu ? `cpu:${cpu[1] || '0'}` : gpu ? `gpu:${row.gpu_index ?? gpu[1]}` : null;
    if (key) parts.set(key, Math.max(parts.get(key) || 0, row.value));
  }
  return [...parts.values()].reduce((sum, value) => sum + value, 0);
}

function renderPowerReadings(rows) {
  const card = document.getElementById('power-card');
  card.style.display = rows.length ? '' : 'none';
  if (!rows.length) return;
  const totals = rows.filter(row => row.role === 'total' && Number.isFinite(row.value));
  totals.sort((a, b) => Number(a.source !== 'bmc') - Number(b.source !== 'bmc') || (String(a.id || a.label) < String(b.id || b.label) ? -1 : String(a.id || a.label) > String(b.id || b.label) ? 1 : 0));
  const total = totals[0];
  const psu = thresholds.power_psu_watts || null, warning = thresholds.power_warn_fraction ?? 0.8;
  const max = thresholds.power_max_watts || Math.max(psu || 0, ...rows.map(row => Number.isFinite(row.value) ? row.value : 0), 50) * 1.1;
  setHtml(document.getElementById('power-bar'), rows.map(row => {
    const known = Number.isFinite(row.value), label = measurementDisplayLabel(row);
    const detail = [row.source, row === total ? 'selected whole-machine meter' : row.role === 'total' ? 'whole-machine meter' : row.role === 'psu_input' ? 'PSU input' : 'independent reading'].filter(Boolean).join(' · ');
    return `<div class="drive-usage-item" title="${escapeHtml(row.id || row.label)}"><div class="drive-usage-header"><span>${escapeHtml(label)}</span><span>${known ? row.value.toFixed(0) : '--'} W</span></div>`
      + `<div class="power-bar"><div class="power-seg" style="background:${getCssColor('--color-upload')};width:${known ? Math.max(0, Math.min(100, row.value / max * 100)) : 0}%"></div></div>`
      + `<div class="mail-muted">${escapeHtml(detail)}</div></div>`;
  }).join('') + '<div class="power-meta">Readings may overlap and are not summed.</div>');
  const value = document.getElementById('power-value');
  value.textContent = total ? `${Math.round(total.value)} W${psu ? ` (${(total.value / psu * 100).toFixed(0)}%)` : ''}` : 'Total unavailable';
  const warningWatts = powerWarningWatts(rows, total);
  const over = psu && warningWatts >= psu * warning;
  value.title = !total && psu ? `PSU warning uses measured CPU/GPU parts: at least ${Math.round(warningWatts)} W` : '';
  value.className = 'value' + (over ? ' text-warning' : '');
  updateCardWarning('power', over ? 1 : 0, 0);
  updateCardNoData('power', rows.some(row => Number.isFinite(row.value)));
}

// Hardware diagnostic hints
const HW_HINTS = [
  [/^SEL: .*memory/, 'sudo ipmitool sel elist | grep -i ecc'],
  [/^SEL: /, 'sudo ipmitool sel elist'],
  [/^ECC: /, 'sudo ras-mc-ctl --errors'],
  [/^(sd[a-z]+|nvme\d+n\d+)[ :(]/, m => `sudo smartctl --all /dev/${m[1]}`],
  [/^(md\d+): /, m => `cat /proc/mdstat; sudo mdadm --detail /dev/${m[1]}`],
  // The backup unit is whatever timer the collector's config names (state.json backup.timer).
  [/^backup: /, (m, data) => `journalctl --unit ${backupService(data?.backup?.timer)} --since -2days`],
  [/^journal: /, 'journalctl --priority err --since -24hours'],
  [/^unit failed: (\S+)/, m => `systemctl status ${m[1]}`],
  [/^collector: /, 'systemctl status horatio-collect.service horatio-sensors.service'],
  [/^fans: |: status /, 'sudo ipmitool sdr type fan; sudo ipmitool sdr type temperature'],
  [/^GPU \d+: /, 'nvidia-smi -q -d TEMPERATURE,PERFORMANCE'],
];
function hwHint(alarm, data) {
  for (const [re, hint] of HW_HINTS) {
    const m = alarm.match(re);
    if (m) return typeof hint === 'function' ? hint(m, data) : hint;
  }
  return '';
}
// "system-backup.timer" -> "system-backup.service" (the oneshot the timer fires).
function backupService(timer) {
  return (timer || 'backup.timer').replace(/\.timer$/, '.service');
}

// The sensors snapshot's own age: the collector's age_sec at fetch time plus the time since.
function sensorsAgeText() {
  const c = dataCache.sensors;
  if (!c?.data || c.data.age_sec == null || !c.lastUpdate) return '';
  return `sensors ${formatTimeAgo(c.lastUpdate - c.data.age_sec * 1000)}`;
}

// Drive Health card: one row per PHYSICAL drive from the same snapshot, with what
// it holds (a partition's mount, or "md0 -> /mnt/storage" for an array member),
// then the arrays. Mounts are on Drive Usage; this is the SMART side.
function renderDriveHealth(data) {
  const content = document.getElementById('drive-health-content');
  const collector = 'horatio-collect.timer';
  const ageEl = document.querySelector('#drive-health-card .cache-time');

  if (data?.status === 'missing' && !data.physical_drives?.length) {
    setHtml(content, `<div class="info-item mail-muted">${data.expected === false ? 'Hardware collector not configured.' : `No health snapshot yet; is ${collector} installed?`}</div>`);
    ageEl.textContent = '';
    updateCardNoData('drive-health', true);
    updateCardWarning('drive-health', data.expected === false ? 0 : 1, 0);
    updateCardCritical('drive-health', false);
    return;
  }
  if (data?.status === 'error' && !data.physical_drives?.length) {
    setHtml(content, `<div class="info-item text-error">Cannot read the ${collector} snapshot${data.detail ? `: ${escapeHtml(data.detail)}` : ''}</div>`);
    ageEl.textContent = '';
    updateCardNoData('drive-health', false);
    updateCardCritical('drive-health', false);
    return;
  }

  const info = Array.isArray(data?.info) ? data.info : [];
  const absent = data.status === 'missing' && data.expected === false;
  const stale = data.status !== 'ok' && !absent;
  ageEl.textContent = absent ? 'Collector not configured' : snapshotAgeText(data) + (stale ? ` (${data.status || 'unavailable'})` : '');
  let bad = 0;

  const gb = bytes => bytes >= 1e12 ? `${(bytes / 1e12).toFixed(1)} TB` : `${Math.round(bytes / 1e9)} GB`;
  const pill = (cls, text) => `<span class="hw-pill ${cls}">${escapeHtml(text)}</span>`;

  const drives = (Array.isArray(data.physical_drives) ? data.physical_drives : Array.isArray(data.drives) ? data.drives : []).map(d => {
    const old = d.health_status ? d.health_status !== 'ok' : stale;
    let verdict;
    if (old && (d.passed != null || d.self_tests)) verdict = pill('hw-pill-muted', 'last observed: ' + (d.self_tests?.failed ? 'test failed' : d.passed === false ? 'FAILED' : d.passed === true ? 'passed' : 'unknown'));
    else if (d.standby) verdict = pill('hw-pill-muted', 'asleep');
    else if (d.error) { verdict = pill('hw-pill-bad', 'error'); bad++; }
    else if (d.health_status && d.health_status !== 'ok') verdict = pill('hw-pill-muted', 'health ' + d.health_status);
    else if (d.self_tests?.failed) { verdict = pill('hw-pill-bad', 'test failed'); bad++; }
    else if (d.passed === true) verdict = pill('hw-pill-ok', 'passed');
    else if (d.passed === false) { verdict = pill('hw-pill-bad', 'FAILED'); bad++; }
    else verdict = pill('hw-pill-muted', 'unknown');
    const holds = Array.isArray(d.holds) ? d.holds : [];
    // physical_rows has already excluded stale or replaced-device temperatures.
    // Use the same descriptor and configured limit as the Temperatures card.
    const rawTemp = Array.isArray(data.measurements)
      ? data.measurements.find(row => row.source === 'smart' && row.metric === 'temps' && row.label === d.device)
      : legacyDriveTemperature(d);
    const tempReading = rawTemp && Number.isFinite(d.temperature_c) ? temperatureReading(rawTemp) : null;
    const temp = tempReading && Number.isFinite(tempReading.value)
      ? `<span class="${tempReading.value >= tempReading.warning ? 'text-bad' : ''}">${tempReading.value} °C</span>` : '';
    const usage = `<span id="drive-rate-${encodeURIComponent(d.id || d.device)}" title="Physical device activity">↑-- ↓-- MB/s</span>`;
    const model = [d.model, d.size_bytes ? gb(d.size_bytes) : ''].filter(Boolean).join(' · ');
    // Second line: what it holds, grown defects (SAS only, red past the config baseline),
    // and the collector's notes about this drive ("no self-test on record").
    const sub = [];
    if (d.collector_only) sub.push('Collector report; not associated with current inventory');
    if (holds.length) sub.push(escapeHtml(holds.join(', ')));
    else sub.push('Membership unavailable');
    const tests = d.self_tests;
    if (tests) {
      const last = tests.last_long || tests.last_successful_long;
      const testLabel = tests.last_long || !tests.last_successful_long ? 'Last long test' : 'Last observed successful long test';
      const age = Number.isFinite(tests.age_powered_hours) ? `at least ${(tests.age_powered_hours / 24).toFixed(1)} powered days since successful long test` : 'successful long-test age unknown';
      const policy = tests.max_days === null ? 'overdue warning disabled' : `limit ${tests.max_days}d`;
      sub.push(escapeHtml(`${old ? 'At last observation — ' : ''}${testLabel}: ${last?.result || (tests.empty ? 'none recorded' : 'unavailable')}; ${age}${tests.overdue ? ' · OVERDUE' : ''} (${policy})`));
      if (tests.in_progress) sub.push(old ? 'Self-test was in progress' : 'Self-test in progress');
      if (tests.overdue && !old) bad++;
    } else if (!d.standby) sub.push('Self-test evidence unavailable');
    if (d.grown_defect_list != null) {
      // SAS: sectors remapped since the factory, against the baseline recorded in the
      // collector's config; the alarm (and the red) is growth past that baseline.
      const base = d.grown_defect_baseline;
      const over = base != null && d.grown_defect_list > base;
      sub.push(`<span class="${over ? 'text-bad' : ''}">${d.grown_defect_list} grown defects (${
        over ? `+${d.grown_defect_list - base} over baseline ${base}` : `baseline ${base ?? '?'}`})</span>`);
    }
    info.filter(i => i.startsWith(`${d.device}: `) && !i.endsWith(': standby'))
      .forEach(i => sub.push(escapeHtml(i.slice(d.device.length + 2))));
    if (d.error) sub.push(escapeHtml(d.error));
    return `<div class="drive-tile" title="${escapeHtml(d.serial ? `serial ${d.serial}` : '')}">` +
      `<div class="drive-tile-main">` +
        `<span class="drive-tile-dev">${escapeHtml(diskDisplayName(d))}${d.kind ? `<span class="drive-kind">${escapeHtml(d.kind)}</span>` : ''}</span>` +
        `<span class="drive-tile-model" title="${escapeHtml(model)}">${escapeHtml(model)}</span>` +
        `<span>${temp}</span><span>${usage}</span><span>${verdict}</span>` +
      `</div>` +
      (sub.length ? `<div class="drive-tile-sub">${sub.join(' · ')}</div>` : '') +
      `</div>`;
  });

  const arrays = (Array.isArray(data.md) ? data.md : []).map(a => {
    const degraded = a.degraded != null && String(a.degraded) !== '0';
    if (degraded) bad++;
    let state = a.array_state ?? 'unknown';
    if (degraded) state += `, ${a.degraded} missing`;
    if (a.sync_action && a.sync_action !== 'idle') state += `, ${a.sync_action}`;
    const members = (Array.isArray(a.members) ? a.members : []).map(m => {
      const mstate = Array.isArray(m.state) ? m.state.join('+') : (m.state ?? '?');
      const errs = m.errors != null && String(m.errors) !== '0' ? ` errors ${m.errors}` : '';
      return `${m.name} ${mstate}${errs}`;
    }).join(', ');
    const ok = !degraded && (a.array_state === 'clean' || a.array_state === 'active');
    return `<div class="hw-row"><span class="drive-tile-dev">${escapeHtml(a.name)}</span> ${escapeHtml(a.level ?? '')} ` +
      pill(ok ? 'hw-pill-ok' : 'hw-pill-bad', state) + (members ? ` <span class="hw-holds">${escapeHtml(members)}</span>` : '') + '</div>';
  });

  setHtml(content, (drives.length ? `<div class="hw-heading">Drives</div>${drives.join('')}` : '') +
    hwSection('Arrays', arrays) ||
    '<div class="info-item mail-muted">no drives in the snapshot</div>');
  updateCardNoData('drive-health', true);
  // Bad drive or degraded array: red. Stale snapshot: orange.
  updateCardCritical('drive-health', bad > 0);
  updateCardWarning('drive-health', stale ? 1 : 0, 0);
  renderDriveRates(data);
}

function renderDriveRates(data = getCache('storageHealth')) {
  const rate = value => Number.isFinite(value) ? value.toFixed(2) : '--';
  for (const d of data?.physical_drives || data?.drives || []) {
    const el = document.getElementById(`drive-rate-${encodeURIComponent(d.id || d.device)}`);
    if (!el) continue;
    const io = !d.collector_only && liveDiskObservation?.drives?.find(row => d.id ? row.id === d.id : row.device === d.device);
    el.textContent = `↑${rate(io?.read_mbps)} ↓${rate(io?.write_mbps)} MB/s`;
  }
}

// Click-to-copy handler for IP addresses
function copyToClipboard(text) {
  if (navigator.clipboard) {
    return navigator.clipboard.writeText(text);
  }
  // Fallback for non-secure contexts (HTTP)
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
  return Promise.resolve();
}

document.addEventListener('click', (e) => {
  const el = e.target.closest('.ip-copyable');
  if (!el) return;
  const ip = el.dataset.ip;
  if (!ip) return;
  copyToClipboard(ip).then(() => {
    el.classList.add('copied');
    setTimeout(() => el.classList.remove('copied'), 600);
  });
});

function renderZfs(data) {
  const card = document.querySelector('[data-card-id="zfs"]');
  const content = document.getElementById('zfs-content');
  if (!card || !content) return;
  card.style.display = data?.status === 'absent' ? 'none' : '';
  if (data?.status === 'absent') { updateCardNoData('zfs', true); return; }
  const bytes = v => Number.isFinite(v) ? formatBytes(v) : '--';
  const rows = (data?.pools || []).map(p => {
    const percent = Number.isFinite(p.percent) ? `${p.percent}%` : '--';
    const severity = p.capacity_severity;
    const scan = p.scan ? `${p.scan.function || 'scan'} ${p.scan.state || 'unknown'}` : 'scrub evidence unavailable';
    return `<div class="drive-usage-item"><div class="drive-usage-header"><strong>${escapeHtml(p.name)}</strong><span>${escapeHtml(p.state || 'unknown')}</span></div>`
      + `<div class="${severity === 'critical' ? 'text-error' : severity === 'warning' ? 'text-warning' : ''}">${bytes(p.used_bytes)} allocated / ${bytes(p.size_bytes)} · ${percent}</div>`
      + `<div class="mail-muted">${bytes(p.free_bytes)} free · ${escapeHtml(scan)} · device errors ${Number.isFinite(p.errors) ? p.errors : '--'} · data errors ${Number.isFinite(p.data_errors) ? p.data_errors : '--'}</div></div>`;
  });
  const snapshots = (data?.snapshots || []).map(s => {
    const age = Number.isFinite(s.age_seconds) ? `${(s.age_seconds / 3600).toFixed(1)} h ago` : 'age unknown';
    return `<div class="hw-row"><strong>${escapeHtml(s.dataset)}</strong>: ${escapeHtml(s.status)} · ${age}`
      + `<div class="mail-muted">${escapeHtml(s.latest || 'No qualifying snapshot observed')} · limit ${s.max_age_hours} h + ${s.grace_minutes} min grace</div></div>`;
  });
  const state = data?.status || 'pending';
  const unknown = data?.partial || state !== 'ok' || data?.capacity_status !== 'ok' || data?.datasets_status !== 'ok';
  const note = unknown ? `<div class="text-warning">Observation ${escapeHtml(data?.partial ? 'partial' : state)}; capacity ${escapeHtml(data?.capacity_status || 'pending')}, datasets ${escapeHtml(data?.datasets_status || 'pending')}. ${escapeHtml(data?.error || data?.capacity_error || data?.datasets_error || '')}</div>` : '';
  const alarms = data?.alarms;
  const findings = (alarms || []).map(row => hwRow(row.severity === 'warning' ? 'text-warning' : 'text-error', row.text)).join('');
  setHtml(content, note + findings + rows.join('') + (snapshots.length ? '<div class="hw-heading">Snapshot freshness</div>' + snapshots.join('') : '') || '<div class="mail-muted">No imported pools</div>');
  updateCardNoData('zfs', !!data);
  updateCardCritical('zfs', Array.isArray(alarms) ? alarms.some(row => row.severity !== 'warning') : (data?.pools || []).some(p => p.capacity_severity === 'critical' || p.state !== 'ONLINE'));
  updateCardWarning('zfs', unknown || (Array.isArray(alarms) ? alarms.some(row => row.severity === 'warning') : (data?.pools || []).some(p => p.capacity_severity === 'warning') || (data?.snapshots || []).some(s => s.status !== 'ok')) ? 1 : 0, 0);
}

function renderDrives(data) {
  const driveUsageCard = document.getElementById('drive-usage-card');
  const driveUsageContent = document.getElementById('drive-usage-content');
  if (data && Array.isArray(data) && data.length > 0) {
    driveUsageCard.style.display = '';
    driveUsageContent.innerHTML = data.map(drive => {
      const usedBytes = drive.used;
      const totalBytes = drive.size;
      const percent = Number.isFinite(drive.percent) ? drive.percent : null;
      const bytes = v => Number.isFinite(v) ? formatBytes(v) : '--';
      const zfs = drive.fs_type === 'zfs';
      const space = zfs ? `${bytes(usedBytes)} referenced · ${bytes(drive.free)} available` : `${bytes(usedBytes)} / ${bytes(totalBytes)} · ${bytes(drive.free)} available`;
      const mountPoint = escapeHtml(drive.name || drive.mnt_point || 'Unknown');
      const color = getDriveUsageColor(percent);
      return `<div class="drive-usage-item">
        <div class="drive-usage-header">
          <span class="drive-usage-mount">${mountPoint}</span>
          <span class="drive-usage-stats">${space}</span>
        </div>
        ${percent == null ? '' : `<div class="drive-usage-bar-container"><div class="drive-usage-bar" style="width: ${percent}%; background: ${color};"></div></div>`}
        <div class="drive-usage-percent">${percent == null ? 'Capacity % unavailable' : percent.toFixed(1) + '%'}${Number.isFinite(drive.inodes_percent) ? ` · inodes ${drive.inodes_percent.toFixed(1)}%` : ''}</div>
        <div class="mail-muted">${escapeHtml(drive.device_name || '')} · ${escapeHtml((drive.mounts || [drive.mnt_point || '']).join(', '))}${zfs ? ` · pool ${escapeHtml(drive.pool || drive.device_name?.split('/')[0] || '')}; shared space, see ZFS Pools` : ''}</div>
        <div class="mail-muted">Filesystem I/O: ${Number.isFinite(drive.read_mbps) || Number.isFinite(drive.write_mbps)
          ? `↑${Number.isFinite(drive.read_mbps) ? drive.read_mbps.toFixed(2) : '--'} ↓${Number.isFinite(drive.write_mbps) ? drive.write_mbps.toFixed(2) : '--'} MB/s (dataset counters)`
          : escapeHtml(drive.io_status || 'unsupported') + ' (no current independent reading)'}</div>
      </div>`;
    }).join('');
    updateCardNoData('drive-usage', true);
    // Running out of inodes fails writes just like running out of space.
    const maxDrivePercent = Math.max(...data.map(d => Math.max(d.percent || 0, d.inodes_percent || 0)));
    updateCardWarning('drive-usage', maxDrivePercent, thresholds.disk_percent);
  } else {
    updateCardNoData('drive-usage', true);   // hidden, not failed: must not count as "Partial"
    driveUsageCard.style.display = 'none';
  }
  updateCacheDisplay('drive-usage', 'drives');
}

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
    cpu_percent: cpuProc?.cpu_percent || 0,
    memory_percent: cpuProc?.memory_percent || 0,
    memory_info: cpuProc?.memory_info || null,
    num_threads: cpuProc?.num_threads || 0,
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
  processesTable.addEventListener('click', (e) => {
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

  // Limit display
  procs = procs.slice(0, topProcessesLimit);

  if (procs.length === 0) {
    processesTable.innerHTML = '<div class="empty-state">No active processes</div>';
    lastProcessRowsHtml = null;
    processesValueEl.textContent = '0';
  } else {
    processesValueEl.textContent = 'shown';

    // The shell (colgroup and header) is built once and kept: the header holds
    // live state — the buttons' tooltips, the capture pulse and spinner, the
    // duration picker's label — that replacing it every tick would reset. Only
    // the rows are rewritten, and only when they changed.
    let table = processesTable.querySelector('table.data-table');
    if (!table) {
      processesTable.innerHTML = buildProcessTableShell();
      table = processesTable.querySelector('table.data-table');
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
    return `<th class="${sortClass} ${sortDir} ${numHeader} ${processInfoSubheader}" data-sort-key="${col.key}" ${rowspanAttr}${titleAttr}>${col.label}${indicator}</th>`;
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

  return `<table class="data-table"><colgroup>${colgroup}</colgroup><thead><tr>${headerRow1}</tr><tr>${headerRow2}</tr></thead><tbody></tbody></table>`;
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

// Fetch slow-changing data; CPU/System Info retry until their permanent caches fill.
async function fetchSlowData() {
  if (slowPollPending) return slowPollPending;
  slowPollPending = queueSlowRefresh(fetchSlowDataOnce);
  try { await slowPollPending; } finally { slowPollPending = null; }
}
let slowRefreshTail = Promise.resolve();
let slowPollPending = null;
const manualRefreshPending = new Map();
// Scheduled polls coalesce; explicit refreshes run after the current observation.
// A late response can never overwrite a newer manual refresh of the same card.
function queueSlowRefresh(work) {
  const pending = slowRefreshTail.then(work);
  slowRefreshTail = pending.catch(() => {});
  return pending;
}
function applyAlarms(result) {
  if (result.ok) {
    if (!result.cached) updateCache('alarms', result.data);
  } else if (dataCache.alarms) {
    dataCache.alarms.lastUpdate = 0;
  }
}
// Shared slow-response handlers: scheduled, manual, and post-action refreshes.
function applyGpuInfo(gpuInfo) {
  guard('gpu-info', () => {
    if (gpuInfo.ok && !gpuInfo.cached) {
      updateCache('gpuInfo', gpuInfo.data);
      renderGpuInfo(gpuInfo.data);
    } else if (!gpuInfo.ok && !getCache('gpuInfo')) {
      document.getElementById('gpu-info-content').innerHTML = '<div class="info-item text-error">Error loading GPU info</div>';
      updateCardNoData('gpu-info', false);
    }
  });
}
function applyCpuInfo(cpuInfo) {
  guard('cpu-info', () => {
    if (cpuInfo.ok) {
      if (!cpuInfo.cached) {
        updateCache('cpuInfo', cpuInfo.data);
        renderCpuInfo(cpuInfo.data);
      }
    } else {
      if (!getCache('cpuInfo')) document.getElementById('cpu-info-content').innerHTML = '<div class="info-item text-error">Error loading CPU info</div>';
      dataCache.cpuInfo.lastUpdate = null; // Retry on the next slow poll, even with an infinite TTL.
      updateCardNoData('cpu-info', false);
    }
  });
}
function applySystemInfo(systemInfo, uptime) {
  guard('system-info', () => {
    if (systemInfo.ok) {
      if (!systemInfo.cached) updateCache('systemInfo', systemInfo.data);
      if (!systemInfo.cached || (uptime.ok && uptime.data)) {
        renderSystemInfo(systemInfo.data, uptime.ok && uptime.data ? uptime.data.replace(/"/g, '') : '--');
      }
    } else {
      document.getElementById('system-info-content').innerHTML = '<div class="info-item text-error">Error loading system info</div>';
      updateCardNoData('system-info', false);
    }
  });
}
function applyIpInfo(ipInfo) {
  guard('ip-info', () => {
    if (ipInfo.ok) {
      if (!ipInfo.cached) {
        updateCache('ipInfo', ipInfo.data);
      }
      renderIpInfo(ipInfo.data);
    } else {
      const ipContent = document.getElementById('ip-info-content');
      ipContent.innerHTML = '<div class="info-item text-error">Error loading IP info</div>';
      updateCardNoData('ip-info', false);
    }
  });
}
function applyDrives(fs) {
  // Handle drives
  if (fs.ok && Array.isArray(fs.data)) {
    if (!fs.cached) {
      updateCache('drives', fs.data);
    }
    guard('drive-usage', () => renderDrives(fs.data));   // an empty list hides the card (Glances could not read the mounts)
  } else if (!fs.ok) {
    const driveUsageContent = document.getElementById('drive-usage-content');
    driveUsageContent.innerHTML = '<div class="drive-usage-item text-error">Error loading drive info</div>';
    document.getElementById('drive-usage-card').style.display = '';   // an empty list hid it; show the error
    updateCardNoData('drive-usage', false);
  }
}
function applyMail(mail) {
  // Handle mail ('unavailable' means the backend lacks the endpoint and the
  // card is hidden, so there is nothing to report)
  if (mail.ok) {
    if (!mail.cached) {
      updateCache('mail', mail.data);
    }
    guard('mail', () => renderMail(mail.data));
  } else if (mail.errorType !== 'unavailable') {
    const mailContent = document.getElementById('mail-content');
    mailContent.innerHTML = '<div class="info-item text-error">Error loading mail</div>';
    updateCardNoData('mail', false);
  }
}
function applyStorageHealth(storageHealth) {
  // Handle the hardware snapshot (same 'unavailable' rule as mail)
  if (storageHealth.ok) {
    if (!storageHealth.cached) {
      updateCache('storageHealth', storageHealth.data);
    }
    guard('hardware', () => renderHardware(storageHealth.data));
    guard('drive-health', () => renderDriveHealth(storageHealth.data));
    guard('zfs', () => renderZfs(storageHealth.data?.zfs));
  } else if (storageHealth.errorType !== 'unavailable') {
    updateCache('storageHealth', null);
    guard('zfs', () => renderZfs({ status: 'error', error: 'Cannot fetch storage observations' }));
    guard('hardware', () => getCache('alarms')?.schema === 1 ? renderHardware({ status: 'error' }) : renderHardwareError());
    guard('drive-health', () => {
      setHtml(document.getElementById('drive-health-content'), '<div class="info-item text-error">Error loading drive health</div>');
      updateCardNoData('drive-health', false);
    });
  }
}
function applyServices(services) {
  // Handle the service checks (same 'unavailable' rule as mail)
  if (services.ok) {
    if (!services.cached) updateCache('services', services.data);
    guard('services', () => renderServices(services.data));
  } else if (services.errorType !== 'unavailable') {
    setHtml(document.getElementById('services-content'), '<div class="info-item text-error">Error loading services</div>');
    resetServicesHeader();
    updateCardNoData('services', false);
  }
}

async function fetchSlowDataOnce() {
  // Taken before any await: the capture stamps below must not drift with how
  // long this tick's other fetches (the public-IP lookup) took.
  const tickAt = Date.now();
  const cpuInfoPromise = isCacheValid('cpuInfo')
    ? Promise.resolve({ data: getCache('cpuInfo'), ok: true, cached: true })
    : safeFetch('/api/cpu-info', {});
  const systemInfoPromise = isCacheValid('systemInfo')
    ? Promise.resolve({ data: getCache('systemInfo'), ok: true, cached: true })
    : safeFetch(API_BASE + '/system', {});

  const drivesPromise = isCacheValid('drives')
    ? Promise.resolve({ data: getCache('drives'), ok: true, cached: true })
    : safeFetch(API_BASE + '/fs', []);

  const ipPromise = isCacheValid('ipInfo')
    ? Promise.resolve({ data: getCache('ipInfo'), ok: true, cached: true })
    : safeFetch('/api/ip-info', {}, IP_INFO_TIMEOUT_MS);

  // /api/mail is a dashboard endpoint (not under the API_BASE Glances proxy);
  // CARD_ENDPOINT_DEPS lists it as '/mail', which is what safeFetch checks.
  const mailPromise = isCacheValid('mail')
    ? Promise.resolve({ data: getCache('mail'), ok: true, cached: true })
    : safeFetch('/api/mail', {});

  const storageHealthPromise = isCacheValid('storageHealth')
    ? Promise.resolve({ data: getCache('storageHealth'), ok: true, cached: true })
    : safeFetch('/api/storage-health', {});

  // The 60 s sensors snapshot (fans, temps, power) and nvidia-smi's GPU info
  // (power draw): both feed the fast-poll sensors block through the cache.
  const sensorsPromise = isCacheValid('sensors')
    ? Promise.resolve({ data: getCache('sensors'), ok: true, cached: true })
    : safeFetch('/api/sensors', {});
  const gpuInfoPromise = isCacheValid('gpuInfo')
    ? Promise.resolve({ data: getCache('gpuInfo'), ok: true, cached: true })
    : safeFetch('/api/gpu-info', []);
  // The alarm log's newest lines, for the Hardware card's "Recent changes".
  // safeFetch asks nothing of a backend that does not list the endpoint.
  const alarmsPromise = isCacheValid('alarms')
    ? Promise.resolve({ data: getCache('alarms'), ok: true, cached: true })
    : safeFetch('/api/alarms', {});
  // No http_targets: the card is hidden and nothing is fetched.
  const servicesPromise = !servicesConfigured()
    ? Promise.resolve({ data: null, ok: false, errorType: 'unavailable' })
    : isCacheValid('services')
      ? Promise.resolve({ data: getCache('services'), ok: true, cached: true })
      : safeFetch('/api/services', {});

  // Metadata must not wait for the longer public-IP lookup. Uptime is read
  // once per slow poll and shares the metadata update. safeFetch never
  // rejects, and guard() keeps one card's render error from rejecting this
  // promise and skipping every card below.
  const infoPromise = Promise.all([
    gpuInfoPromise, cpuInfoPromise, systemInfoPromise, safeFetch(API_BASE + '/uptime', '')
  ]).then(([gpuInfo, cpuInfo, systemInfo, uptime]) => {
    applyGpuInfo(gpuInfo);
    applyCpuInfo(cpuInfo);
    applySystemInfo(systemInfo, uptime);
  });

  // Not awaited with the rest: the public-IP lookup can take its whole timeout
  // when the WAN is down, and nothing below depends on it.
  const ipRender = ipPromise.then(applyIpInfo);

  const [fs, mail, storageHealth, sensorsSnap, services, alarmsLog] = await Promise.all([
    drivesPromise, mailPromise, storageHealthPromise, sensorsPromise, servicesPromise, alarmsPromise, infoPromise
  ]);
  if (sensorsSnap.ok && !sensorsSnap.cached) updateCache('sensors', sensorsSnap.data);
  applyAlarms(alarmsLog);

  // === PROCESS FAST RESULTS IMMEDIATELY ===

  applyDrives(fs);
  applyMail(mail);
  applyStorageHealth(storageHealth);
  applyServices(services);

  pollCapture(diskCapture, 'diskProcesses', `/api/disk-processes?duration=${diskDuration}`, getDiskTimeout(), tickAt);
  pollCapture(networkCapture, 'networkProcesses', `/api/network-processes?duration=${nethogsDuration}`, getNethogsTimeout(), tickAt);
  // Rendering the other cards happens above; retain ownership until the
  // independent IP request also finishes, so it cannot race the next refresh.
  await ipRender;
}

// One poll at a time: safeFetch's 5 s timeout is longer than the 2 s poll, so a
// slow backend would otherwise stack overlapping polls and push the live-chart
// samples out of order.
let fetchInFlight = false;
async function fetchData() {
  if (fetchInFlight) return;
  fetchInFlight = true;
  try { await fetchDataOnce(); } finally { fetchInFlight = false; }
}
// One card's processing bug must not skip the cards after it. The card goes
// red like a failed fetch (header shows Partial); the error still hits the console.
function guard(cardId, fn) {
  try { fn(); } catch (err) {
    console.error(`${cardId}: processing error`, err);
    updateCardNoData(cardId, false);
  }
}
// Labels are presentation only. Legacy mount series never inherit device IDs.
function diskSeriesKey(io, drive) {
  return JSON.stringify([io?.accounting_basis || 'legacy', drive.id || drive.name]);
}
function diskScopeKey(io) {
  return JSON.stringify([io?.accounting_basis || 'legacy',
    (io?.drives || []).map(d => diskSeriesKey(io, d)).sort()]);
}
function diskDisplayName(drive) {
  const name = drive.name || drive.device || 'Unknown';
  return drive.device && name !== drive.device ? `${name} (${drive.device})` : name;
}
// A total that is unknown reads "--", never a stale or zero value.
function showRate(id, value) {
  const el = document.getElementById(id);
  if (!el) return;
  if (value !== null) animateValue(el, value, '', 2);
  else {
    if (el.valueAnimation != null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(el.valueAnimation);
    el.valueAnimation = null;
    el.textContent = '--';
    delete el.dataset.value;
  }
}
function renderDiskActivity(sample) {
  const io = sample?.accounting_basis === 'whole_devices_v1' ? sample : null;
  liveDiskObservation = io;
  const drives = Array.isArray(io?.drives) ? io.drives : [];
  const finite = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
  const read = io?.read_complete ? finite(io.read_mbps) : null;
  const write = io?.write_complete ? finite(io.write_mbps) : null;
  const scope = io ? diskScopeKey(io) : null;
  if (scope && diskAccountingKey && scope !== diskAccountingKey) {
    // A selection change starts a new total, even when all readings are valid.
    pushHistory(history.diskRead, null, Date.now() - 1);
    pushHistory(history.diskWrite, null, Date.now() - 1);
  }
  if (scope) diskAccountingKey = scope;
  pushHistory(history.diskRead, read);
  pushHistory(history.diskWrite, write);
  showRate('disk-read-value', read);
  showRate('disk-write-value', write);
  const useful = drives.some(d => finite(d.read_mbps) !== null || finite(d.write_mbps) !== null);
  updateCardNoData('disk', useful);
  updateCardWarning('disk', Math.max(read ?? 0, write ?? 0), thresholds.disk_io_mbps);
  const note = document.getElementById('disk-accounting-note');
  if (note) {
    const state = !io || io.status === 'unavailable' ? 'Readings unavailable. '
      : io.status === 'empty' ? 'No selected devices. '
      : io.status === 'partial' ? 'Partial readings; incomplete totals are unavailable. ' : '';
    note.textContent = state + 'Whole-device activity; mirror writes count each member.'
      + (io?.rate_capped?.length ? ' Rate cap applied.' : '');
    note.title = (io?.issues || []).join('\n');
  }
  charts.disk.update();

  // Keep surviving devices' history through additions, removals and label edits.
  // A failed fetch adds gaps to the existing series without throwing them away.
  if (io) {
    const ids = drives.map(d => diskSeriesKey(io, d));
    const names = drives.map(diskDisplayName);
    if (JSON.stringify(ids) !== JSON.stringify(diskDriveIds) || JSON.stringify(names) !== JSON.stringify(diskDriveNames)) {
      const old = new Map(diskDriveIds.map((id, i) => [id, [history.diskDriveReads[i], history.diskDriveWrites[i]]]));
      history.diskDriveReads = ids.map(id => old.get(id)?.[0] || Array(historyLength).fill(null));
      history.diskDriveWrites = ids.map(id => old.get(id)?.[1] || Array(historyLength).fill(null));
      diskDriveIds = ids;
      diskDriveNames = names;
      diskDriveCount = drives.length;
      charts.diskDrives.data.datasets = drives.flatMap((d, i) => {
        const color = GPU_COLORS[i % GPU_COLORS.length];
        return ['Read', 'Write'].map((direction, j) => ({
          label: names[i] + ' ' + direction,
          data: j ? history.diskDriveWrites[i] : history.diskDriveReads[i],
          borderColor: color, backgroundColor: withAlpha(color, '20'),
          fill: false, tension: 0, pointRadius: 0, pointHoverRadius: 4,
          borderWidth: 2, borderDash: j ? [5, 5] : [], spanGaps: false,
        }));
      });
      updateDiskDrivesLegend('disk-drives-legend', names);
    }
  }
  diskDriveIds.forEach((id, i) => {
    const drive = drives.find(d => diskSeriesKey(io, d) === id);
    pushHistory(history.diskDriveReads[i], finite(drive?.read_mbps));
    pushHistory(history.diskDriveWrites[i], finite(drive?.write_mbps));
  });
  charts.diskDrives.update();
  updateCardNoData('disk-drives', useful);
  renderDriveRates();
}
// Network accounting is the server's (/api/network-io): it says which interfaces
// make up the total. Nothing is added up here.
function networkSeriesKey(net, row) {
  return JSON.stringify([net?.accounting_basis || 'legacy', row.interface || row.name]);
}
// What a total covers: its basis and the interfaces counted in it.
function networkScopeKey(net) {
  return JSON.stringify([net?.accounting_basis || 'legacy',
    (Array.isArray(net?.interfaces) ? net.interfaces : []).filter(row => row.counted).map(row => row.interface).sort()]);
}
// config.json network_io.hide: shell-style patterns (* and ?) of interfaces the
// Network Interfaces card and its history leave out. Display only: hidden
// interfaces are still measured, recorded, and counted if they are counted.
function networkInterfaceHidden(name) {
  const patterns = dashboardConfig.network_io?.hide;
  return Array.isArray(patterns) && patterns.some(pattern => typeof pattern === 'string'
    && new RegExp('^' + pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$').test(name));
}
function networkDisplayName(row) {
  const name = row.name || row.interface || 'Unknown';
  return (row.interface && name !== row.interface ? `${name} (${row.interface})` : name)
    + (row.counted ? '' : ' (not in total)');
}
function networkAccountingText(net) {
  if (!net?.accounting_basis) return 'All interfaces summed; traffic crossing a bridge, veth or tunnel is counted again';
  const counted = (Array.isArray(net.interfaces) ? net.interfaces : []).filter(row => row.counted).map(row => row.name || row.interface);
  return counted.length ? `Total covers ${counted.join(', ')}; other interfaces are not added`
    : 'No interface is counted; the total is unavailable';
}
function renderNetworkActivity(sample) {
  const net = sample?.accounting_basis ? sample : null;
  const interfaces = Array.isArray(net?.interfaces) ? net.interfaces : [];
  const finite = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
  const rateIn = net?.in_complete ? finite(net.in_mbps) : null;
  const rateOut = net?.out_complete ? finite(net.out_mbps) : null;
  const scope = net ? networkScopeKey(net) : null;
  if (scope && networkAccountingKey && scope !== networkAccountingKey) {
    // A different set of counted interfaces starts a new total.
    pushHistory(history.netIn, null, Date.now() - 1);
    pushHistory(history.netOut, null, Date.now() - 1);
  }
  if (scope) networkAccountingKey = scope;
  pushHistory(history.netIn, rateIn);
  pushHistory(history.netOut, rateOut);
  showRate('net-in-value', rateIn);
  showRate('net-out-value', rateOut);
  updateCardNoData('network', rateIn !== null || rateOut !== null);
  updateCardWarning('network', Math.max(rateIn ?? 0, rateOut ?? 0), thresholds.network_mbps);
  const note = document.getElementById('net-accounting-note');
  if (note) {
    note.textContent = (net ? networkAccountingText(net) : 'Readings unavailable') + '.'
      + (net?.rate_capped?.length ? ' Rate cap applied.' : '');
    note.title = (net?.issues || []).join('\n');
  }
  charts.net.update();

  // Keep surviving interfaces' history through additions, removals and label edits.
  const shown = interfaces.filter(row => !networkInterfaceHidden(row.interface));
  if (net) {
    const ids = shown.map(row => networkSeriesKey(net, row));
    const names = shown.map(networkDisplayName);
    if (JSON.stringify(ids) !== JSON.stringify(netIfaceIds) || JSON.stringify(names) !== JSON.stringify(netIfaceNames)) {
      const old = new Map(netIfaceIds.map((id, i) => [id, [history.netIfaceIns[i], history.netIfaceOuts[i]]]));
      history.netIfaceIns = ids.map(id => old.get(id)?.[0] || Array(historyLength).fill(null));
      history.netIfaceOuts = ids.map(id => old.get(id)?.[1] || Array(historyLength).fill(null));
      netIfaceIds = ids;
      netIfaceNames = names;
      charts.netInterfaces.data.datasets = shown.flatMap((row, i) => {
        const color = GPU_COLORS[i % GPU_COLORS.length];
        return ['In', 'Out'].map((direction, j) => ({
          label: names[i] + ' ' + direction,
          data: j ? history.netIfaceOuts[i] : history.netIfaceIns[i],
          borderColor: color, backgroundColor: withAlpha(color, '20'),
          fill: false, tension: 0, pointRadius: 0, pointHoverRadius: 4,
          borderWidth: 2, borderDash: j ? [5, 5] : [], spanGaps: false,
        }));
      });
      updateDiskDrivesLegend('net-interfaces-legend', names, ['↓', '↑']);
    }
  }
  netIfaceIds.forEach((id, i) => {
    const row = shown.find(candidate => networkSeriesKey(net, candidate) === id);
    pushHistory(history.netIfaceIns[i], finite(row?.in_mbps));
    pushHistory(history.netIfaceOuts[i], finite(row?.out_mbps));
  });
  charts.netInterfaces.update();
  updateCardNoData('network-interfaces', shown.some(row => finite(row.in_mbps) !== null || finite(row.out_mbps) !== null));
}
async function fetchDataOnce() {
  // Servers without /api/network-io (older ones) leave the summing to this page.
  const networkAccounted = availableEndpoints !== null && availableEndpoints.has('/network-io');
  // Build fetch promises - skip cached endpoints
  const fetchPromises = [
    safeFetch(API_BASE + '/cpu', {}),
    safeFetch(API_BASE + '/percpu', []),
    safeFetch(API_BASE + '/mem', {}),
    safeFetch(API_BASE + '/memswap', {}),
    safeFetch(API_BASE + '/gpu', []),
    networkAccounted ? safeFetch('/api/network-io', {}) : safeFetch(API_BASE + '/network', []),
    safeFetch('/api/disk-io', {}),
    safeFetch(API_BASE + '/sensors', []),
    safeFetch(API_BASE + '/load', {}),
    isCacheValid('processes') ? Promise.resolve({ data: getCache('processes'), ok: true, cached: true }) : safeFetch('/api/processlist', []),
    safeFetch('/api/gpu-processes', []),
    safeFetch('/api/ping', {}),
    // Plugin cards (static/plugincards.js): only with plugin_cards configured.
    typeof pluginCardsConfigured === 'function' && pluginCardsConfigured()
      ? safeFetch('/api/plugin-cards', null)
      : Promise.resolve(null)
  ];

  const [cpu, percpu, mem, swap, gpu, network, diskio, sensors, load, processlist, gpuProcesses, ping, pluginCards] = await Promise.all(fetchPromises);

  guard('cpu', () => {
    // CPU
    const cpuValueEl = document.getElementById('cpu-value');
    if (cpu.ok) {
      const cpuTotal = cpu.data.total || 0;
      pushHistory(history.cpu, cpuTotal);
      cpuValueEl.style.color = '';
      animateValue(cpuValueEl, cpuTotal, '%');
      charts.cpu.update();
      updateCardNoData('cpu', true);
      updateCardWarning('cpu', cpuTotal, thresholds.cpu_percent);
    } else {
      // Don't plot anything - skip history update
      updateCardNoData('cpu', false);
    }
  });

  guard('cpu-cores', () => {
    // Per-CPU cores
    const cpuCoresValueEl = document.getElementById('cpu-cores-value');
    if (percpu.ok && Array.isArray(percpu.data) && percpu.data.length > 0) {
      const coreCount = percpu.data.length;
      const hideLabels = coreCount > 32;

      // Create array of {index, value} pairs
      let coreData = percpu.data.map((core, i) => ({
        index: i,
        value: core.total || 0
      }));

      // Sort by usage descending if >32 cores
      if (hideLabels) {
        coreData.sort((a, b) => b.value - a.value);
      }

      const labels = coreData.map(c => c.index.toString());
      const values = coreData.map(c => c.value);
      const colors = values.map(v => getCoreColor(v));

      charts.cpuCores.data.labels = labels;
      charts.cpuCores.data.datasets[0].data = values;
      charts.cpuCores.data.datasets[0].backgroundColor = colors;
      charts.cpuCores.options.scales.x.ticks.display = !hideLabels;
      charts.cpuCores.update();

      cpuCoresValueEl.style.color = '';
      cpuCoresValueEl.textContent = percpu.data.length + ' cores';
      updateCardNoData('cpu-cores', true);

      // Cross-core spread (live): min/median/max across cores this poll
      const { min: coreMin, median: coreMedian, max: coreMax } = rangeStats(values);
      pushHistory(history.cpuCoresMin, coreMin);
      pushHistory(history.cpuCoresMedian, coreMedian);
      pushHistory(history.cpuCoresMax, coreMax);
      charts.cpuCoresSpread.update();
      const spreadValueEl = document.getElementById('cpu-cores-spread-value');
      spreadValueEl.style.color = '';
      spreadValueEl.textContent = coreMin.toFixed(0) + '–' + coreMax.toFixed(0) + '%';
      updateCardNoData('cpu-cores-spread', true);
    } else {
      // Covers both a failed fetch and ok-but-empty (Lua returns "[]" with
      // HTTP 200 when /proc/stat is unreadable) — otherwise the cards keep
      // showing stale cores with no no-data marker.
      updateCardNoData('cpu-cores', false);
      updateCardNoData('cpu-cores-spread', false);
    }
  });

  guard('mem', () => {
    // Memory
    const memUsedEl = document.getElementById('mem-used-value');
    const memTotalEl = document.getElementById('mem-total-value');
    if (mem.ok) {
      const memUsed = mem.data.used || 0;
      const memTotal = mem.data.total || 1;
      const memUsedGiB = memUsed / 1024 / 1024 / 1024;
      const memTotalGiB = memTotal / 1024 / 1024 / 1024;
      pushHistory(history.mem, memUsedGiB);
      // Update chart Y-axis max and store total for tooltip
      charts.mem.options.scales.y.max = Math.ceil(memTotalGiB);
      charts.mem._totalGiB = memTotalGiB;
      animateValue(memUsedEl, memUsedGiB, '', 1);
      memTotalEl.textContent = memTotalGiB.toFixed(1);
      charts.mem.update();
      updateCardNoData('mem', true);
      const memPercent = (memUsed / memTotal) * 100;
      updateCardWarning('mem', memPercent, thresholds.memory_percent);
    } else {
      updateCardNoData('mem', false);
    }
  });

  guard('swap', () => {
    // Swap
    const swapUsedEl = document.getElementById('swap-used-value');
    const swapTotalEl = document.getElementById('swap-total-value');
    if (swap.ok) {
      const swapUsed = swap.data.used || 0;
      const swapTotal = swap.data.total || 1;
      const swapUsedGiB = swapUsed / 1024 / 1024 / 1024;
      const swapTotalGiB = swapTotal / 1024 / 1024 / 1024;
      const swapPercent = (swapUsed / swapTotal) * 100;
      pushHistory(history.swap, swapPercent);
      animateValue(swapUsedEl, swapUsedGiB, '', 1);
      swapTotalEl.textContent = swapTotalGiB.toFixed(1);
      charts.swap.update();
      updateCardNoData('swap', true);
      updateCardWarning('swap', swapPercent, thresholds.swap_percent);
    } else {
      updateCardNoData('swap', false);
    }
  });

  guard('gpu', () => {
    const showGpuCards = on => ['gpu-card', 'gpu-mem-card'].forEach(id => {
      const card = document.getElementById(id);
      if (card) card.style.display = on ? '' : 'none';
    });
    // GPU (handle multiple GPUs)
    if (gpu.ok) {
      const gpuArray = Array.isArray(gpu.data) ? gpu.data : (gpu.data ? [gpu.data] : []);
      const validGpus = gpuArray.filter(g => g && (g.proc !== undefined || g.mem !== undefined)).map(g => {
        const raw = g.index ?? g.gpu_id;
        const match = String(raw ?? '').match(/^(?:nvidia)?(\d+)$/);
        const index = match ? Number(match[1]) : null;
        return { ...g, _index: index, _key: g.uuid || g.gpu_id || (index != null ? `index:${index}` : Symbol()),
          _label: index != null ? `GPU ${index}` : g.gpu_id || 'GPU (unidentified)' };
      });

      if (validGpus.length > 0) {
        showGpuCards(true);
        const oldKeys = charts.gpu.data.datasets.map(ds => ds.gpuKey);
        const changed = validGpus.length !== gpuCount || validGpus.some((g, i) => g._key !== oldKeys[i] || g._label !== charts.gpu.data.datasets[i]?.label);
        if (changed) {
          gpuCount = validGpus.length;
          history.gpus = validGpus.map(g => history.gpus[oldKeys.indexOf(g._key)] || Array(historyLength).fill(null));
          history.gpuMems = validGpus.map(g => history.gpuMems[oldKeys.indexOf(g._key)] || Array(historyLength).fill(null));

          // Recreate chart datasets
          charts.gpu.data.datasets = validGpus.map((g, i) => ({
            label: g._label,
            gpuKey: g._key,
            data: history.gpus[i],
            borderColor: GPU_COLORS[i % GPU_COLORS.length],
            backgroundColor: withAlpha(GPU_COLORS[i % GPU_COLORS.length], '20'),
            fill: true,
            tension: 0.4,
            pointRadius: 0,
            pointHoverRadius: 4,
            borderWidth: 2
          }));
          charts.gpuMem.data.datasets = validGpus.map((g, i) => ({
            label: g._label,
            gpuKey: g._key,
            data: history.gpuMems[i],
            borderColor: GPU_COLORS[i % GPU_COLORS.length],
            backgroundColor: withAlpha(GPU_COLORS[i % GPU_COLORS.length], '20'),
            fill: true,
            tension: 0.4,
            pointRadius: 0,
            pointHoverRadius: 4,
            borderWidth: 2
          }));

          // Update legends with GPU names
          updateGpuLegend('gpu-legend', validGpus);
          updateGpuLegend('gpu-mem-legend', validGpus);
        }

        // Rebuild GPU value spans if GPU count changed
        const gpuValueEl = document.getElementById('gpu-value');
        const gpuMemValueEl = document.getElementById('gpu-mem-value');
        if (changed || validGpus.length !== Number(gpuValueEl.dataset.gpuCount)) {
          gpuValueEl.dataset.gpuCount = validGpus.length;
          gpuMemValueEl.dataset.gpuCount = validGpus.length;
          // Each GPU is one group with its own unit. A slash is reserved for
          // used/total memory; middle dots separate independent GPU readings.
          gpuValueEl.innerHTML = validGpus.map((g, i) =>
            `<span class="gpu-reading" data-tip="${escapeHtml(g._label)}"><span id="gpu-usage-${i}">--</span>%</span>`
          ).join(' · ');
          gpuMemValueEl.innerHTML = validGpus.map((g, i) =>
            `<span class="gpu-reading" data-tip="${escapeHtml(g._label)}"><span id="gpu-mem-used-${i}">--</span> / <span id="gpu-mem-total-${i}">--</span> GB</span>`
          ).join(' · ');
        }

        // Update GPU labels immediately: an older animation must not restore a
        // numeric label after a newer poll marks that reading unavailable.
        const gpuInfoData = getCache('gpuInfo') || [];
        const gpuMemTotals = [];
        let maxGpuMemGiB = 0;
        let maxGpuUtil = null, maxGpuMem = null;
        validGpus.forEach((g, i) => {
          // Glances uses null when an NVML field is unavailable. Keep each
          // metric independent: a missing reading is a gap, never idle/empty.
          const proc = Number.isFinite(g.proc) ? g.proc : null;
          const memPercent = Number.isFinite(g.mem) ? g.mem : null;
          pushHistory(history.gpus[i], proc);
          document.getElementById(`gpu-usage-${i}`).textContent = proc != null ? proc.toFixed(0) : '--';
          if (proc != null) {
            maxGpuUtil = Math.max(maxGpuUtil ?? proc, proc);
          }
          // Compute memory GiB from Glances mem% and cached nvidia-smi total
          const gpuInfoEntry = gpuInfoData.find(gi => g._index != null && gi.index === g._index);
          const totalMiB = gpuInfoEntry?.memory_total;
          const totalGiB = Number.isFinite(totalMiB) && totalMiB > 0 ? totalMiB / 1024 : null;
          if (totalGiB != null) {
            gpuMemTotals[i] = totalGiB;
            if (totalGiB > maxGpuMemGiB) maxGpuMemGiB = totalGiB;
          }
          const usedGiB = memPercent != null && totalGiB != null ? memPercent / 100 * totalGiB : null;
          pushHistory(history.gpuMems[i], usedGiB);
          document.getElementById(`gpu-mem-used-${i}`).textContent = usedGiB != null ? usedGiB.toFixed(1) : '--';
          document.getElementById(`gpu-mem-total-${i}`).textContent = totalGiB != null ? totalGiB.toFixed(1) : '--';
          if (usedGiB != null) {
            maxGpuMem = Math.max(maxGpuMem ?? memPercent, memPercent);
          }
        });
        // Update GPU memory chart Y-axis max and store totals for tooltip
        charts.gpuMem.options.scales.y.max = Math.ceil(maxGpuMemGiB) || 24;
        charts.gpuMem._gpuMemTotals = gpuMemTotals;

        updateCardNoData('gpu', maxGpuUtil != null);
        updateCardNoData('gpu-mem', maxGpuMem != null);
        // Warn from available readings only; partial multi-GPU data stays useful.
        updateCardWarning('gpu', maxGpuUtil ?? 0, thresholds.gpu_util_percent);
        updateCardWarning('gpu-mem', maxGpuMem ?? 0, thresholds.gpu_memory_percent);
      } else {
        for (const id of ['gpu-value', 'gpu-mem-value']) {
          const el = document.getElementById(id);
          el.textContent = 'N/A';
          // textContent removes the spans; rebuild them when GPUs return.
          el.dataset.gpuCount = '0';
        }
        // No GPU ever seen: a GPU-less box, hide the cards (as fans and power do).
        // GPUs that were here and are gone (driver crash): an error, and a gap
        // in the lines instead of a frozen chart.
        const gone = gpuCount > 0;
        if (gone) [...history.gpus, ...history.gpuMems].forEach(arr => pushHistory(arr, null));
        showGpuCards(gone);
        updateCardNoData('gpu', !gone);
        updateCardNoData('gpu-mem', !gone);
        updateCardWarning('gpu', 0, 0);
        updateCardWarning('gpu-mem', 0, 0);
      }
      charts.gpu.update();
      charts.gpuMem.update();
    } else {
      // Don't plot anything on failure. A failure is shown, never counted on a
      // hidden card ('unavailable' is the router, where the cards stay hidden).
      if (gpu.errorType !== 'unavailable') showGpuCards(true);
      updateCardNoData('gpu', false);
      updateCardNoData('gpu-mem', false);
    }
  });

  guard('network', () => {
    if (networkAccounted) return renderNetworkActivity(network.ok ? network.data : null);
    // Network (sum all interfaces, use rate)
    const netInEl = document.getElementById('net-in-value');
    const netOutEl = document.getElementById('net-out-value');
    if (network.ok) {
      // MB/s summed over interfaces, each capped on its own (config.json
      // limits; Glances' deltas occasionally come out absurd). The total is not
      // capped: bridges, veths and tunnels count the same traffic again.
      let inMBps = 0, outMBps = 0;
      if (Array.isArray(network.data)) {
        network.data.forEach(iface => {
          if (iface.interface_name && !iface.interface_name.startsWith('lo')) {
            inMBps += clampRate((iface.bytes_recv_rate_per_sec || 0) / 1e6, limits.network_mbps);
            outMBps += clampRate((iface.bytes_sent_rate_per_sec || 0) / 1e6, limits.network_mbps);
          }
        });
      }
      pushHistory(history.netIn, inMBps);
      pushHistory(history.netOut, outMBps);
      animateValue(netInEl, inMBps, '', 2);
      animateValue(netOutEl, outMBps, '', 2);
      charts.net.update();
      updateCardNoData('network', true);
      updateCardWarning('network', Math.max(inMBps, outMBps), thresholds.network_mbps);
    } else {
      updateCardNoData('network', false);
    }
  });

  guard('disk', () => renderDiskActivity(diskio.ok ? diskio.data : null));

  // Temps, fans and power share the collected arrays, so they are one unit.
  guard('temps', () => {
    // Sensors (temperatures and fans). Three independent sources feed these two
    // cards: Glances core sensors, GPU temps (/api/gpu), and the root
    // collector's IPMI snapshot. Each contributes only if it has data, and each
    // card is driven purely by whether its array ended up non-empty -- so a
    // failure of one source (e.g. Glances /sensors returns empty) never hides
    // the IPMI-only fan card when the snapshot is fresh.
    const readings = liveSensorReadings(
      sensors.ok && Array.isArray(sensors.data) ? sensors.data : [],
      gpu.ok ? (Array.isArray(gpu.data) ? gpu.data : gpu.data ? [gpu.data] : []) : [],
      getFreshSnapshot('sensors', 300000), getFreshSnapshot('storageHealth', 3600000),
      getFreshCache('gpuInfo', 300000) || [],
    );
    const temps = readings.filter(row => row.metric === 'temps' && Number.isFinite(row.value)).map(temperatureReading);
    const fans = readings.filter(row => row.metric === 'fans' && Number.isFinite(row.value));
    const power = readings.filter(row => row.metric === 'power');
    const sensorsAge = sensorsAgeText();
    ['fans-card', 'temps-card', 'power-card'].forEach(id => {
      const el = document.querySelector(`#${id} .cache-time`);
      if (el) el.textContent = sensorsAge;
    });

    // The per-core readings (e.g. 36 on a two-socket box) collapse into one "Cores" entry whose value
    // is the [min, max] span (a floating bar; tempsChartConfig); the rest stays.
    const { cores, rest: nonCores } = aggregateCoreTemps(temps);
    if (cores) {
      const worst = worstCoreTemperature(temps);
      temps.length = 0;
      temps.push({ label: 'Cores', coreBand: true, value: [cores.min, cores.max], colorValue: worst.value, warning: worst.warning, critical: worst.critical }, ...nonCores);
    }
    charts.temps._cores = cores;
    charts.temps._coreBandIndex = temps.findIndex(t => t.coreBand);
    charts.temps._sensorDetails = temps.map(t => [t.source, t.id || t.label].filter(Boolean).join(' · '));
    const hi = t => Array.isArray(t.value) ? t.value[1] : (t.value || 0);   // the reading that colours and warns

    // Temperatures chart
    const tempsValueEl = document.getElementById('temps-value');
    const tempsCard = document.getElementById('temps-card');
    if (temps.length > 0) {
      tempsCard.style.display = '';
      charts.temps.data.labels = temps.map(t => t.id ? measurementDisplayLabel(t) : abbreviateSensorLabel(t.label));
      charts.temps.data.datasets[0].data = temps.map(t => t.value ?? 0);
      charts.temps.data.datasets[0].backgroundColor = temps.map(t => getTempColor(t.colorValue ?? hi(t), t.warning, t.critical));
      charts.temps.data.datasets[1].data = temps.map(t => t.coreBand ? cores.median : null);   // the median tick
      charts.temps.update();
      const maxTemp = Math.max(...temps.map(hi));
      tempsValueEl.style.color = '';
      tempsValueEl.textContent = maxTemp.toFixed(0) + '°C max';
      updateCardNoData('temps', true);
      // Orange when any sensor is at or over ITS OWN line (>= matches getTempColor),
      // not when the hottest sensor (usually a GPU under load) is over the chassis line.
      updateCardWarning('temps', temps.filter(t => (t.colorValue ?? hi(t)) >= t.warning).length, 0);
    } else if (sensors.ok && (gpu.ok || gpu.errorType === 'unavailable') &&
               !getCache('sensors')?.temps?.length &&
               !getCache('storageHealth')?.drives?.some(d => d.temperature_c != null)) {
      // No source has any temperature (a router without thermal zones): hidden,
      // not failed, as fans and power. A failed or stale source stays red.
      tempsCard.style.display = 'none';
      updateCardNoData('temps', true);
    } else {
      tempsCard.style.display = '';   // a failure is shown, never counted on a hidden card
      updateCardNoData('temps', false);
    }

    // Fans chart (show the card only if some source produced fan data)
    const fansCard = document.getElementById('fans-card');
    if (fans.length > 0) {
      fansCard.style.display = '';
      // RPM bars on the left axis, percent bars (GPU fans) on the right one: each
      // dataset holds its own unit's values and null elsewhere, so every bar has
      // exactly one, measured against its own axis.
      const pct = f => f.unit === '%';
      charts.fans.data.labels = fans.map(measurementDisplayLabel);
      charts.fans._sensorDetails = fans.map(f => `${f.id || f.label} · ${f.unit === '%' ? '%' : 'RPM'}`);
      charts.fans.data.datasets[0].data = fans.map(f => pct(f) ? null : f.value || 0);
      charts.fans.data.datasets[1].data = fans.map(f => pct(f) ? f.value : null);
      charts.fans.options.scales.y1.display = fans.some(pct);
      charts.fans.update();
      document.getElementById('fans-value').textContent = fansHeader(fans);
      updateCardNoData('fans', true);
    } else {
      // Hidden, not failed: a hidden card must not count in the header's "Partial" tooltip.
      fansCard.style.display = 'none';
    }

    renderPowerReadings(power);
  });

  guard('load', () => {
    // System Load
    if (load.ok && load.data) {
      const cpuCores = load.data.cpucore || 1;
      const load1 = load.data.min1 || 0;
      const load5 = load.data.min5 || 0;
      const load15 = load.data.min15 || 0;

      const load1El = document.getElementById('load-1m');
      const load5El = document.getElementById('load-5m');
      const load15El = document.getElementById('load-15m');
      const loadValueEl = document.getElementById('load-value');

      load1El.textContent = load1.toFixed(2);
      load1El.className = 'load-num ' + getLoadClass(load1, cpuCores);
      load5El.textContent = load5.toFixed(2);
      load5El.className = 'load-num ' + getLoadClass(load5, cpuCores);
      load15El.textContent = load15.toFixed(2);
      load15El.className = 'load-num ' + getLoadClass(load15, cpuCores);

      loadValueEl.textContent = cpuCores + ' cores';
      updateCardNoData('load', true);
    } else {
      updateCardNoData('load', false);
    }
  });

  guard('ping', () => {
    // Ping (config-driven targets)
    const cfgTargets = dashboardConfig.ping_targets || DEFAULT_PING_TARGETS;
    const pingCard = document.querySelector('[data-card-id="ping"]');
    if (ping.ok && ping.data.disabled) {
      // Turned off in the settings (or no targets on the router): not a failure.
      if (pingCard) pingCard.style.display = 'none';
      updateCardNoData('ping', true);
    } else if (ping.ok && ping.data.targets) {
      if (pingCard) pingCard.style.display = '';
      const targets = ping.data.targets;
      let worstMs = 0;
      cfgTargets.forEach((t, i) => {
        const data = targets[t.address];
        const ms = data?.latency_ms;
        if (history.pings[i]) pushHistory(history.pings[i], ms ?? null);
        const el = document.getElementById('ping-value-' + i);
        if (el) el.textContent = ms != null ? ms.toFixed(1) : '--';
        if (ms != null) worstMs = Math.max(worstMs, ms);
      });
      // This slot was actually measured (see history.pingGap).
      pushHistory(history.pingGap, false);
      updatePingLossBand();
      charts.ping.update();
      updateCardNoData('ping', true);
      updateCardWarning('ping', worstMs, thresholds.ping_ms);
    } else {
      if (pingCard) pingCard.style.display = '';   // a failure is shown, never counted on a hidden card
      updateCardNoData('ping', false);
    }
  });

  guard('processes', () => {
    // Store GPU processes for unified table joining
    if (gpuProcesses.ok && Array.isArray(gpuProcesses.data)) {
      lastGpuProcesses = gpuProcesses.data;
      lastGpuProcessesTime = Date.now();
    }

    // Unified Processes table (CPU, Memory, Network, GPU combined)
    if (processlist.ok && Array.isArray(processlist.data)) {
      if (!processlist.cached) {
        updateCache('processes', processlist.data);
      }
      renderUnifiedProcesses();
    } else {
      updateCardNoData('processes', false);
    }
  });

  if (pluginCards && typeof applyPluginCards === 'function') applyPluginCards(pluginCards);

  // Update connection status based on all card states
  updateConnectionStatus();
}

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
  document.title = cfg.title || cfg.title_emoji || 'Unknown Server, no config';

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

// Load config, discover endpoints, then start fetching data
loadConfig().then(async () => {
  applyConfigToDom();
  await fetchEndpointList();
  hideUnavailableCards();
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
const themeSelectBtn = document.getElementById('theme-select');
// Names in themes/ (themes/index.json), or null when the list can't be read.
async function fetchThemeNames() {
  try {
    const response = await fetch('themes/index.json', { cache: 'no-store' });
    const names = response.ok ? await response.json() : null;
    return Array.isArray(names)
      ? names.filter(n => typeof n === 'string' && /^[A-Za-z0-9_-]+$/.test(n) && n !== 'default')
      : null;
  } catch (e) {
    return null;
  }
}
function selectTheme(name) {
  if (name === (lsGet(THEME_KEY) || 'default')) return;
  if (name === 'default') lsRemove(THEME_KEY);
  else lsSet(THEME_KEY, name);
  location.reload();
}
themeSelectBtn.textContent = lsGet(THEME_KEY) || 'default';
// A stored theme that was deleted draws the default look; forget it and say so.
if (lsGet(THEME_KEY)) {
  fetchThemeNames().then(names => {
    if (names && !names.includes(lsGet(THEME_KEY))) {
      lsRemove(THEME_KEY);
      themeSelectBtn.textContent = 'default';
    }
  });
}
themeSelectBtn.addEventListener('click', async () => {
  const names = await fetchThemeNames() || [];
  createDropdownPicker(themeSelectBtn, {
    options: ['default', ...names].map(n => ({ value: n, label: n })),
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

  // Capture default card order from HTML
  const defaultCardOrder = Array.from(document.querySelectorAll('.grid .card[data-card-id]'))
    .map(c => c.dataset.cardId);

  // Restore saved card order
  function restoreCardOrder() {
    const saved = lsGet('cardOrder');
    if (!saved) return;
    try {
      const order = JSON.parse(saved);
      const grid = document.querySelector('.grid');
      const cards = Array.from(grid.querySelectorAll('.card[data-card-id]'));
      const cardMap = {};
      cards.forEach(c => cardMap[c.dataset.cardId] = c);
      order.forEach(id => {
        if (cardMap[id]) grid.appendChild(cardMap[id]);
      });
      // Cards added since the layout was saved keep their HTML position (at the
      // end), instead of being left in front of every re-appended card.
      cards.filter(c => !order.includes(c.dataset.cardId)).forEach(c => grid.appendChild(c));
    } catch (e) {
      console.warn('Failed to restore card order:', e);
    }
  }

  // Save current card order
  function saveCardOrder() {
    const cards = document.querySelectorAll('.grid .card[data-card-id]');
    const order = Array.from(cards).map(c => c.dataset.cardId);
    lsSet('cardOrder', JSON.stringify(order));
  }

  // Reset card order to default and reset history length
  function resetCardOrder() {
    lsRemove('cardOrder');
    const grid = document.querySelector('.grid');
    const cards = Array.from(grid.querySelectorAll('.card[data-card-id]'));
    const cardMap = {};
    cards.forEach(c => cardMap[c.dataset.cardId] = c);
    defaultCardOrder.forEach(id => {
      if (cardMap[id]) grid.appendChild(cardMap[id]);
    });

    // Reset history length to default
    const historyLengthInput = document.getElementById('history-length');
    historyLengthInput.textContent = DEFAULT_HISTORY_LENGTH;
    lsRemove('historyLength');
    resizeHistory(DEFAULT_HISTORY_LENGTH);

    const timeCharts = [charts.cpu, charts.cpuCoresSpread, charts.mem, charts.swap, charts.gpu, charts.gpuMem, charts.net, charts.netInterfaces, charts.disk, charts.diskDrives, charts.ping];
    timeCharts.forEach(chart => chart.update());

    // Shown cards go back to config.json's hidden_cards as well.
    resetCardVisibility();
  }

  // Reset layout button handler
  document.getElementById('reset-layout-btn').addEventListener('click', resetCardOrder);

  // Card visibility: an X on every card, beside its history button, and the top
  // bar's Cards checklist to bring cards back.
  function addHideButton(card) {
    const header = card.querySelector(':scope > .card-header');
    if (!header || header.querySelector(':scope > .card-hide-btn')) return;
    const button = document.createElement('button');
    button.className = 'card-hide-btn';
    button.textContent = '\u00d7';
    button.title = 'Hide this card (Cards in the top bar shows it again)';
    button.setAttribute('aria-label', 'Hide this card');
    button.addEventListener('click', () => setCardShown(card.dataset.cardId, false));
    const historyButtons = header.querySelectorAll(':scope > .history-btn');
    if (historyButtons.length) historyButtons[historyButtons.length - 1].after(button);
    else if (header.querySelector(':scope > .cache-info')) header.appendChild(button);
    else {
      // Nothing else pushes right here: sit where a history button would.
      button.classList.add('card-hide-btn--push');
      header.querySelector(':scope > h2').after(button);
    }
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
    const cards = document.querySelectorAll('.grid .card[data-card-id]');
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
    if (!defaultCardOrder.includes(card.dataset.cardId)) {
      const at = defaultCardOrder.indexOf(beforeId);
      defaultCardOrder.splice(at < 0 ? defaultCardOrder.length : at, 0, card.dataset.cardId);
    }
    addHideButton(card);
    card.querySelectorAll('.drag-handle').forEach(bindDragHandle);
  };
  globalThis.unregisterCard = cardId => {
    const at = defaultCardOrder.indexOf(cardId);
    if (at >= 0) defaultCardOrder.splice(at, 1);
  };

  restoreCardOrder();
  applyCardVisibility();   // this browser's choices now; config.json's defaults once it loads
  initMaxColumns();

  // Set card-specific tooltips on history and refresh buttons
  document.querySelectorAll('.card').forEach(card => {
    const name = card.querySelector('h2')?.textContent?.trim();
    if (!name) return;
    card.querySelectorAll('.history-btn').forEach(btn => {
      btn.title = `Show ${name} history`;
    });
    card.querySelectorAll('.refresh-btn').forEach(btn => {
      btn.title = `Refresh ${name}`;
    });
  });

  // Instant tooltips for [data-tip] elements (JS-positioned to escape overflow:hidden)
  const tipEl = document.createElement('div');
  tipEl.id = 'data-tip-tooltip';
  document.body.appendChild(tipEl);

  document.addEventListener('mouseenter', (e) => {
    // Capture-phase enter/leave also fire on document, which has no closest().
    const target = e.target instanceof Element ? e.target.closest('[data-tip]') : null;
    if (!target || !target.dataset.tip) return;
    tipEl.textContent = target.dataset.tip;
    tipEl.style.display = 'block';
    const rect = target.getBoundingClientRect();
    tipEl.style.left = rect.left + 'px';
    tipEl.style.top = (rect.top - tipEl.offsetHeight - 4) + 'px';
  }, true);

  document.addEventListener('mouseleave', (e) => {
    if (e.target instanceof Element && e.target.closest('[data-tip]')) tipEl.style.display = 'none';
  }, true);
})();

// Manual refresh handlers
async function refreshData(cacheKey, btn) {
  if (manualRefreshPending.has(cacheKey)) return manualRefreshPending.get(cacheKey);
  btn.classList.add('refreshing');
  const pending = queueSlowRefresh(() => refreshDataOnce(cacheKey));
  manualRefreshPending.set(cacheKey, pending);
  try { await pending; } finally {
    manualRefreshPending.delete(cacheKey);
    btn.classList.remove('refreshing');
  }
}
async function refreshDataOnce(cacheKey) {
  // Keep prior data while fetching; fast sensor cards consume this cache.
  switch (cacheKey) {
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

// Set up refresh button handlers
document.querySelectorAll('.refresh-btn').forEach(btn => {
  btn.addEventListener('click', (e) => {
    e.preventDefault();
    const cacheKey = btn.dataset.refresh;
    if (cacheKey) {
      refreshData(cacheKey, btn);
    }
  });
});

// Update cache timestamps periodically
const cacheDisplayInterval = setInterval(() => {
  Object.keys(dataCache).forEach(key => {
    const cardMap = {
      gpuInfo: 'gpu-info',
      cpuInfo: 'cpu-info',
      systemInfo: 'system-info',
      drives: 'drive-usage',
      processes: 'processes',
      ipInfo: 'ip-info',
      mail: 'mail',
      services: 'services'
      // not storageHealth: the hardware card's header shows the SNAPSHOT's age
      // (renderHardware), which this fetch-age ticker would overwrite every second.
    };
    const cardId = cardMap[key];
    if (cardId) {
      updateCacheDisplay(cardId, key);
    }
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

// ============================================================================
// History Feature
// ============================================================================

// Fetch history data from the server.
// Concurrent calls for the same time range share one request (e.g. "show all
// history" creates many cards at once — only one fetch should hit the server).
const historyFetchInflight = new Map();  // key -> Promise<data>  (concurrent-dedup)
// Per-range cache so multiple cards at the same range fetch once and share the
// result (every record carries all metrics). Shared object — READ ONLY across
// cards; never mutate data.records. Every fetch tops a cached window up
// (`since=`, only what is newer), so nothing drawn from the cache is stale.
const historyCache = new Map();          // key -> data
const HISTORY_CACHE_MAX = 16;            // bound growth from the free-form range input
// History reads can be larger/slower than a live poll (a long range over a big
// file), so allow more time than safeFetch's 5s default before giving up.
const HISTORY_FETCH_TIMEOUT_MS = 15000;
// A top-up asks from the server's clock at the last fetch minus this. A record's
// timestamp is taken before the GPU/sensor/process collection, so the manual and
// periodic recorders can append out of timestamp order by that collection time
// (seconds); the overlap re-asks for that stretch and the merge drops duplicates.
const HISTORY_SINCE_OVERLAP_SEC = 300;
let historyStaleWarned = false;      // stalled recorder: toast once, re-arm on recovery
let historyTruncatedWarned = false;  // truncated/skipped: toast once, re-armed by a forced refresh
let historySkippedWarned = false;

function _historyCacheSet(key, data) {
  historyCache.delete(key); historyCache.set(key, data);    // LRU: most recent last
  while (historyCache.size > HISTORY_CACHE_MAX) {
    historyCache.delete(historyCache.keys().next().value);  // evict oldest
  }
}

// Splice an incremental (`since=`) response onto the cached window: drop held
// records that aged out of the server's window (its cutoff, so clock skew is
// moot), add the new ones (skipping any already held), and sort by time. A new
// object: cards share the cached one. A truncated prefix stays relevant until
// it ages out of the requested window. A response without a cutoff
// did not honour since= (an older server process): it is the full window.
function mergeHistoryDelta(base, delta) {
  if (typeof delta.cutoff !== 'number') return delta;
  const cutoffMs = delta.cutoff * 1000;
  const held = new Set(base.records.map(r => r.timestamp));
  const records = base.records
    .filter(r => Date.parse(r.timestamp) >= cutoffMs)
    .concat((delta.records || []).filter(r => !held.has(r.timestamp)))
    .map(r => [Date.parse(r.timestamp), r])
    .sort((a, b) => a[0] - b[0])
    .map(([, r]) => r);
  // Once a held record predates the new cutoff, the omitted prefix is outside
  // the window. An empty cache cannot establish that boundary.
  const truncated = !!base.truncated && !base.records.some(r => Date.parse(r.timestamp) <= cutoffMs);
  return { ...delta, records, count: records.length, truncated };
}

// One history request, with success/failure preserved so callers can tell a
// real fetch failure apart from genuinely-empty history (both would otherwise
// look like records: []).
function requestHistory(hours, field, since) {
  let url = field ? `/api/history/field/${encodeURIComponent(field)}?hours=${hours}` : `/api/history?hours=${hours}`;
  if (since) url += `&since=${encodeURIComponent(since)}`;
  return safeFetch(url, { records: [], count: 0 }, HISTORY_FETCH_TIMEOUT_MS).then(response => {
    const data = response.data || { records: [], count: 0 };
    data.ok = response.ok;
    data.errorType = response.errorType;
    return data;
  });
}

// field: a heavy record field /api/history leaves out (HISTORY_METRICS[..].sideField);
// fetched alone from /api/history/field/<name>, cached under its own key.
// force (Refresh): don't join a fetch already in flight, and re-show the
// truncated / corrupt-lines toasts.
function fetchHistoryData(hours = defaultHistoryHours, { force = false, field = null } = {}) {
  const key = field ? `${field}:${hours}` : hours;
  // Share the request, not its failure policy: a toggle joining Refresh still
  // draws cached data on failure, while the Refresh caller sees the error.
  const forCaller = promise => force ? promise : promise.then(data =>
    data.ok ? data : (historyCache.get(key) || data));
  if (force) {
    historyTruncatedWarned = false;  // an explicit refresh re-surfaces a persistent truncation/skip
    historySkippedWarned = false;
  } else if (historyFetchInflight.has(key)) {
    // A card opened during a Refresh waits for the fresh data.
    return forCaller(historyFetchInflight.get(key));
  }
  const base = historyCache.get(key);
  // An older backend that reports no clock can't be topped up: serve the
  // cached window; Refresh still refetches it in full.
  if (!force && base && typeof base.now !== 'number') return Promise.resolve(base);
  // Top up a cached window. Fetch in full when there is none, when the backend
  // doesn't report its clock (`now`), or when the window has
  // corrupt lines (their count is only right for a whole-window read).
  const since = base && typeof base.now === 'number' && !(base.skipped_lines > 0)
    ? new Date((base.now - HISTORY_SINCE_OVERLAP_SEC) * 1000).toISOString() : null;
  const promise = requestHistory(hours, field, since)
    .then(data => {
      if (!data.ok || !since) return data;
      // A truncated delta leaves a gap; a clock rewind can also add an older
      // edge to the window that `since` excludes. Both need a full read.
      const rewound = (typeof data.now === 'number' && data.now < base.now) ||
        (typeof data.cutoff === 'number' && data.cutoff < base.cutoff);
      if (data.truncated || rewound) return requestHistory(hours, field, null);
      return mergeHistoryDelta(base, data);
    })
    .then(data => {
      // The toasts below are about the file as a whole; the main fetch raises them.
      if (data.ok && !field) {
        // Latch the corrupt-lines / truncated toasts so cache-miss refreshes
        // don't re-spam; reset when the condition clears (and on a forced refresh).
        if (data.skipped_lines > 0) {
          if (!historySkippedWarned) {
            console.warn(`History file has ${data.skipped_lines} corrupt lines (skipped)`);
            showError(`History: ${data.skipped_lines} unreadable lines in scanned history`);
            historySkippedWarned = true;
          }
        } else historySkippedWarned = false;
        if (data.truncated) {
          if (!historyTruncatedWarned) {
            showError(`History range too large — showing the most recent ${data.count} points`);
            historyTruncatedWarned = true;
          }
        } else historyTruncatedWarned = false;
        // Recorder-health: warn once if recording has stalled (so a dead recorder
        // is visible), and re-arm the warning once it recovers.
        if (data.recording) {
          if (data.recording.stale && !historyStaleWarned) {
            historyStaleWarned = true;
            const since = data.recording.last_success
              ? new Date(data.recording.last_success).toLocaleString()
              : 'never';
            const detail = data.recording.last_error ? `: ${data.recording.last_error}` : '';
            showError(`History recording stalled (last success ${since})${detail}`);
          } else if (!data.recording.stale) {
            historyStaleWarned = false;
          }
        }
      }
      // Cache successful reads only, and only while this is still the current
      // fetch for its key: one superseded by a Refresh, or dropped when the last
      // card closed (removeHistoryCard clears the in-flight map), must not
      // overwrite newer data or refill a cleared cache.
      if (data.ok && historyFetchInflight.get(key) === promise) _historyCacheSet(key, data);
      return data;
    })
    // Identity check: a forced refresh replaces the map entry with a newer
    // promise, and an older one settling later must not delete it.
    .finally(() => { if (historyFetchInflight.get(key) === promise) historyFetchInflight.delete(key); });
  historyFetchInflight.set(key, promise);
  return forCaller(promise);
}

// Markup for a failed history fetch — visibly distinct from the "No history
// data" empty state so a fetch failure never masquerades as "no data".
function historyErrorHTML(errorType) {
  const reason = errorType === 'unavailable'
    ? 'This backend does not provide this history metric.'
    : errorType === 'timeout' ? 'The request timed out (the range may be very large).'
    : 'Could not reach the server.';
  return `
    <div class="no-history-data history-error">
      <p>History unavailable</p>
      <p class="hint">${reason}${errorType === 'unavailable' ? '' : ' It will retry on the next refresh.'}</p>
    </div>
  `;
}

// Extract metric value from a history record
// rangeType: 'avg' | 'min' | 'max' - for metrics with hasMinMax
function extractHistoryValue(record, metric, rangeType = 'avg', sensorEntries = null) {
  switch (metric) {
    case 'cpu':
      return record.cpu?.[rangeType] ?? null;
    case 'cpu_cores': {
      // Cross-core spread reuses the min/max-band renderer; the solid line
      // (rangeType 'avg') maps to the median.
      const c = record.cpu_cores;
      if (!c) return null;
      return rangeType === 'avg' ? (c.median ?? null) : (c[rangeType] ?? null);
    }
    case 'cpu_freq': {
      // Per-core clocks pooled over the burst: median line, min/max band (MHz).
      const f = record.cpu_freq;
      if (!f) return null;
      return rangeType === 'avg' ? (f.median ?? null) : (f[rangeType] ?? null);
    }
    case 'memory':
      return record.memory ? {
        percent: record.memory.percent,
        gb: record.memory.used_gb
      } : null;
    case 'network':
      // Return both in and out for dual charts
      return {
        in: record.network?.in_mbps?.[rangeType] ?? null,
        out: record.network?.out_mbps?.[rangeType] ?? null
      };
    case 'disk':
      return {
        read: record.disk_io?.read_mbps?.[rangeType] ?? null,
        write: record.disk_io?.write_mbps?.[rangeType] ?? null
      };
    case 'gpu':
      // Per-GPU utilization (dict like temps: { "GPU 0": value, ... })
      if (record.gpus && record.gpus.length > 0) {
        const result = {};
        record.gpus.forEach(g => {
          // ?? not || so an unavailable metric is a null gap, not a fake 0
          result[g.id || 'GPU ' + (g.index ?? 0)] = g.util_percent ?? null;
        });
        return result;
      }
      return null;
    case 'gpu-mem':
      // Per-GPU memory (array like drive-usage: [{ name, percent, gb }])
      if (record.gpus && record.gpus.length > 0) {
        return record.gpus.map(g => ({
          id: g.id || 'GPU ' + (g.index ?? 0),
          name: 'GPU ' + (g.index ?? 0),
          percent: g.mem_percent ?? null,
          gb: g.mem_used_gb ?? null
        }));
      }
      return null;
    case 'temps': {
      if (!record.temps) return null;
      const entries = sensorEntries || sensorRecordEntries(record, metric);
      const { cores, rest } = aggregateCoreTemps(entries);
      const out = cores ? { 'Cores min': cores.min, 'Cores max': cores.max, 'Cores median': cores.median, 'Cores mean': cores.mean } : {};
      rest.forEach(row => { out[row.key] = row.value; });
      const all = entries.map(row => row.value).filter(Number.isFinite);
      out.Max = all.length ? Math.max(...all) : null;
      return out;
    }
    case 'fans':
    case 'power':
      return record[metric] || (metric === 'fans' && record.gpu_fans)
        ? Object.fromEntries((sensorEntries || sensorRecordEntries(record, metric)).map(row => [row.key, row.value])) : null;
    case 'load':
      return record.load ? {
        min1: record.load.min1,
        min5: record.load.min5,
        min15: record.load.min15
      } : null;
    case 'swap':
      return record.swap ? {
        percent: record.swap.percent,
        gb: record.swap.used_gb
      } : null;
    case 'disk-drives':
      return record.disk_io?.drives ?? null;  // array of {name, read_mbps, write_mbps}
    case 'network-interfaces':
      return record.network?.interfaces ?? null;  // array of {interface, name, counted, in_mbps, out_mbps}
    case 'processes':
      return record.processes ?? null;  // array of {pid, name, cpu_percent, rss_mb, ...}, only when logging is on
    case 'drive-usage':
      return Array.isArray(record.filesystems) ? record.filesystems.map(d => ({
        id: d.id, name: d.name || d.mnt_point, mount: d.mnt_point, percent: d.percent,
        gb: Number.isFinite(d.used) ? d.used / 1024**3 : null,
        free_gb: Number.isFinite(d.free) ? d.free / 1024**3 : null,
        total_gb: Number.isFinite(d.size) ? d.size / 1024**3 : null,
        inodes_percent: d.inodes_percent, inodes_used: d.inodes_used,
        read_mbps: d.read_mbps ?? null, write_mbps: d.write_mbps ?? null,
      })) : record.drives?.map(d => ({ ...d, id: 'legacy:' + d.mount, name: d.mount + ' (legacy)', gb: d.used_gb })) ?? null;
    case 'physical-drives':
      return record.physical_drives?.map(d => ({ ...d,
        size_gb: Number.isFinite(d.size_bytes) ? d.size_bytes / 1024**3 : null,
        read_mbps: d.read_mbps?.avg ?? null, write_mbps: d.write_mbps?.avg ?? null,
        test_age_days: (!d.health_status || d.health_status === 'ok') && Number.isFinite(d.self_tests?.age_powered_hours) ? d.self_tests.age_powered_hours / 24 : null,
      })) ?? null;
    case 'zfs':
      return record.zfs?.status === 'stale' ? [] : record.zfs?.pools?.map(p => ({ ...p, id: p.id || 'legacy:' + p.name,
        percent: Number.isFinite(p.percent) ? p.percent : null,
        used_gb: Number.isFinite(p.used_bytes) ? p.used_bytes / 1024**3 : null,
        free_gb: Number.isFinite(p.free_bytes) ? p.free_bytes / 1024**3 : null,
        size_gb: Number.isFinite(p.size_bytes) ? p.size_bytes / 1024**3 : null,
      })) ?? null;
    case 'zfs-snapshots':
      return record.zfs?.status === 'stale' ? [] : record.zfs?.snapshots?.map(s => ({
        id: JSON.stringify([s.dataset, s.pattern]), name: s.dataset,
        age_hours: ['ok', 'overdue'].includes(s.status) && Number.isFinite(s.age_seconds) ? s.age_seconds / 3600 : null,
      })) ?? null;
    case 'ping': {
      if (!record.ping) return null;
      const result = {};
      for (const [addr, data] of Object.entries(record.ping)) {
        result[addr] = data?.[rangeType] ?? null;
      }
      return result;
    }
    default:
      // A plugin card (static/plugincards.js): its entry in the record's
      // plugin_cards block, a reading or a failure; absent is no new reading.
      if (typeof metric === 'string' && metric.startsWith('plugin-')) {
        return record.plugin_cards?.cards?.[metric.slice('plugin-'.length)] ?? null;
      }
      return null;
  }
}

// Create a history chart
// unitType: 'percent' | 'gb' for hasUnitToggle metrics, the selected field's key for fieldSelect ones
// Prefer explicit metadata. Old records remain readable without a migration:
// recognize only known whole-machine labels, leaving unfamiliar readings as parts.
const LEGACY_POWER_TOTAL_KEYS = /^(?:(?:Pwr|Power)[ _]?Consumption|Sys(?:tem)?[ _]?Power|Total[ _]?Power|Power[ _]?Meter|System \(ACPI\))(?: \([\d.]+\))?$/i;
function powerTotalKeys(record) {
  const keys = Array.isArray(record?.power_totals) ? record.power_totals :
    Object.keys(record?.power ?? {}).filter(k => LEGACY_POWER_TOTAL_KEYS.test(k))
      .sort((a, b) => Number(a === 'System (ACPI)') - Number(b === 'System (ACPI)'));
  return [...new Set([record?.power_total, ...keys].filter(k => typeof k === 'string'))];
}
function powerTotalKey(record) {
  return powerTotalKeys(record).find(k => Number.isFinite(record?.power?.[k])) ?? null;
}
function historyRangeDatasets(label, color, min, max, avg, showBand = false, centerLabel = label) {
  const edge = { borderColor: color, pointRadius: 0, pointHoverRadius: 4, borderWidth: 1, hidden: !showBand };
  return [
    { ...edge, label: label + ' Min', data: min, backgroundColor: 'transparent', borderDash: [4, 4], rangeType: 'min' },
    { ...edge, label: label + ' Max', data: max, backgroundColor: withAlpha(color, '15'), borderDash: [4, 4], fill: showBand ? '-1' : false, rangeType: 'max' },
    { label: centerLabel, data: avg, borderColor: color, backgroundColor: 'transparent', rangeType: 'avg' }
  ];
}

// History charts with more records than this draw no per-point markers (see createHistoryChart).
const HISTORY_MARKER_MAX = 500;   // about 3.5 days of 10-minute records

// mode: the card's modeToggle (config.js HISTORY_METRICS) when it is on, else ''.
// 'range' draws fans as one min/max band; power meters always remain independent.
function createHistoryChart(canvasId, metric, records, unitType = 'percent', hours = 24, mode = '', range = null) {
  const ctx = document.getElementById(canvasId);
  const metricInfo = HISTORY_METRICS[metric];
  const isDual = metricInfo.dual;
  const isTriple = metricInfo.triple;
  const isMultiLine = metricInfo.multiLine;
  const isPerDevice = metricInfo.perDevice;
  const selectedField = metricInfo.fieldSelect
    ? (metricInfo.fieldSelect.find(f => f.key === unitType) || metricInfo.fieldSelect[0]) : null;
  const displayUnit = selectedField ? selectedField.unit
    : metricInfo.hasUnitToggle ? (unitType === 'gb' ? metricInfo.altUnit : metricInfo.unit) : metricInfo.unit;

  const descriptors = new Map(), pctSensors = new Set();
  let hasIdentified = false;
  const values = records.map(record => {
    const entries = ['temps', 'fans', 'power'].includes(metric) ? sensorRecordEntries(record, metric) : null;
    for (const row of entries || []) {
      descriptors.set(row.key, row);
      hasIdentified ||= !row.legacy;
      if (metric === 'fans' && row.unit === '%') pctSensors.add(row.key);
    }
    return extractHistoryValue(record, metric, 'avg', entries);
  });
  const minValues = metricInfo.hasMinMax ? records.map(r => extractHistoryValue(r, metric, 'min')) : null;
  const maxValues = metricInfo.hasMinMax ? records.map(r => extractHistoryValue(r, metric, 'max')) : null;

  // Extract data
  const labels = records.map(r => new Date(r.timestamp));
  const gpuLabels = new Map();
  if (metric === 'gpu' || metric === 'gpu-mem') {
    records.forEach(record => {
      const at = Date.parse(record.timestamp);
      for (const gpu of record.gpus || []) {
        if (gpu.id && Number.isFinite(at) && (!gpuLabels.has(gpu.id) || at >= gpuLabels.get(gpu.id).at)) {
          gpuLabels.set(gpu.id, { at, label: 'GPU ' + gpu.index });
        }
      }
    });
  }

  let datasets;
  // Set when a series is in percent on a chart whose unit is not (GPU fans on
  // the Fans chart): it then gets a second, 0-100 % axis.
  let historyPercentAxis = false;
  let showLegend = isDual || isTriple || isMultiLine || isPerDevice;

  if (isTriple) {
    // Triple-line chart (e.g., system load with 1m/5m/15m)
    const tripleLabels = metricInfo.labels || ['Line 1', 'Line 2', 'Line 3'];
    const tripleColors = metricInfo.colors || ['--color-warning', '--color-load-5m', '--color-load-15m'].map(getCssColor);
    datasets = tripleLabels.map((label, i) => {
      const data = values.map(v => {
        if (!v) return null;
        // For load: min1, min5, min15
        if (metric === 'load') {
          return i === 0 ? v.min1 : i === 1 ? v.min5 : v.min15;
        }
        return null;
      });
      return {
        label: label,
        data: data,
        borderColor: tripleColors[i],
        backgroundColor: withAlpha(tripleColors[i], '20'),
      };
    });
  } else if (isPerDevice) {
    // Per-device charts (disk-drives, drive-usage)
    // Collect all device names across all records
    const deviceNames = new Set(), diskLabels = new Map();
    const indexed = ['disk-drives', 'network-interfaces', 'drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots', 'gpu-mem'].includes(metric) ? values.map((rows, i) => {
      const byId = new Map();
      if (Array.isArray(rows)) for (const row of rows) {
        if (metric === 'network-interfaces' && networkInterfaceHidden(row.interface)) continue;
        const id = metric === 'disk-drives' ? diskSeriesKey(records[i].disk_io, row)
          : metric === 'network-interfaces' ? networkSeriesKey(records[i].network, row) : row.id || row.mount;
        if (!byId.has(id)) byId.set(id, row); // Preserve array.find's first match.
        if (['disk-drives', 'network-interfaces', 'drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots'].includes(metric)) {
          diskLabels.set(id, metric === 'disk-drives' ? diskDisplayName(row) + (records[i].disk_io?.accounting_basis ? '' : ' (legacy)')
            : metric === 'network-interfaces' ? networkDisplayName(row) : row.name || row.mount || id);
          if (id) deviceNames.add(id);
        }
      }
      return byId;
    }) : [];
    const labelCounts = new Map();
    for (const label of diskLabels.values()) labelCounts.set(label, (labelCounts.get(label) || 0) + 1);

    const devices = Array.from(deviceNames);
    const colors = GPU_COLORS; // Reuse GPU colors for variety

    if (metric === 'disk-drives' || metric === 'network-interfaces') {
      // Two lines per drive (read/write) or per interface (in/out)
      const pair = metric === 'disk-drives' ? [['Read', 'read'], ['Write', 'write']] : [['In', 'in'], ['Out', 'out']];
      datasets = [];
      devices.forEach((device, i) => {
        let label = diskLabels.get(device);
        if (labelCounts.get(label) > 1) label += ` [${i + 1}]`;
        pair.forEach(([word, direction], j) => datasets.push({
          label: `${label} ${word}`,
          sensorKey: JSON.stringify([device, direction]),
          data: indexed.map(rows => rows.get(device)?.[direction + '_mbps']?.avg ?? null),
          borderColor: colors[i % colors.length],
          backgroundColor: 'transparent',
          ...(j ? { borderDash: [5, 5] } : {}),
        }));
      });
    } else if (['drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots'].includes(metric)) {
      // One line per drive, field from the dropdown (space %/GB, inodes %/count).
      // Drives with no value in range (btrfs/vfat have no inodes; older records
      // predate the field) are dropped so they don't leave empty legend entries.
      datasets = devices.map((device, i) => {
        const data = indexed.map(rows => rows.get(device)?.[selectedField?.key || unitType] ?? null);
        return {
          sensorKey: device,
          label: (diskLabels.get(device) || device) + (labelCounts.get(diskLabels.get(device)) > 1 ? ` [${i + 1}]` : ''),
          data: data,
          borderColor: colors[i % colors.length],
          backgroundColor: withAlpha(colors[i % colors.length], '20'),
        };
      }).filter(ds => ds.data.some(v => v != null));
    } else if (metric === 'processes') {
      // One line per process NAME (same-named pids summed: two wasmtime workers
      // are one line), for the 8 names with the largest total over the range;
      // more would only bury the legend. A record where the name is not among
      // the logged top-N is a gap, not a zero. The field comes from the card's
      // dropdown (its key rides in unitType); rows are sparse, a missing key is a gap.
      const key = selectedField.key;
      const perRecord = values.map(v => {
        if (!Array.isArray(v)) return null;
        const sums = {};
        v.forEach(p => { if (p?.name && p[key] != null) sums[p.name] = (sums[p.name] || 0) + p[key]; });
        return sums;
      });
      const totals = {};
      perRecord.forEach(s => s && Object.entries(s).forEach(([n, x]) => { totals[n] = (totals[n] || 0) + x; }));
      const names = Object.keys(totals).sort((a, b) => totals[b] - totals[a]).slice(0, 8);
      datasets = names.map((name, i) => ({
        label: name,
        data: perRecord.map(s => s ? (s[name] ?? null) : null),
        borderColor: colors[i % colors.length],
        backgroundColor: 'transparent',
      }));
    } else if (metricInfo.seriesDict) {
      // A plugin card: one line per series and unit, joined across records
      // that hold no new reading (static/plugincards.js).
      datasets = typeof pluginHistoryDatasets === 'function'
        ? pluginHistoryDatasets(values, labels, historyGapMs(dashboardConfig.history?.max_gap_seconds), metric) : [];
    } else if (metric === 'gpu') {
      // One line per GPU (dict format like temps: { "GPU 0": value, ... })
      const gpuNames = new Set();
      values.forEach(v => {
        if (v && typeof v === 'object' && !Array.isArray(v)) {
          Object.keys(v).forEach(k => gpuNames.add(k));
        }
      });
      const gpus = Array.from(gpuNames);
      datasets = gpus.map((gpuName, i) => {
        const data = values.map(v => {
          return v?.[gpuName] ?? null;
        });
        return {
          label: gpuLabels.get(gpuName)?.label || gpuName + ' (legacy)',
          sensorKey: gpuName,
          data: data,
          borderColor: colors[i % colors.length],
          backgroundColor: withAlpha(colors[i % colors.length], '20'),
        };
      });
    } else if (metric === 'gpu-mem') {
      // One line per GPU (array format like drive-usage: [{ name, percent, gb }])
      const gpuNames = new Set();
      values.forEach(v => {
        if (v && Array.isArray(v)) {
          v.forEach(g => { if (g.id) gpuNames.add(g.id); });
        }
      });
      const gpus = Array.from(gpuNames);
      datasets = gpus.map((gpuName, i) => {
        const data = indexed.map(rows => rows.get(gpuName)?.[unitType] ?? null);
        return {
          label: gpuLabels.get(gpuName)?.label || gpuName + ' (legacy)',
          sensorKey: gpuName,
          data: data,
          borderColor: colors[i % colors.length],
          backgroundColor: withAlpha(colors[i % colors.length], '20'),
        };
      });
    } else if (metric === 'temps' || metric === 'fans' || metric === 'power') {
      // One line per sensor. Temps: extractHistoryValue has already collapsed
      // the CPU cores into Cores min/max/median/mean, drawn as a band (min and
      // max dashed with a fill between, median solid, mean dotted). Fans in
      // range mode: the same band over all fans (Fans min/max/median/mean).
      // Extract each record once (temps sorts ~40 core readings per call) and
      // index the result per dataset, instead of sensors x records extractions.
      // Power meters remain independent even if a caller supplies an obsolete mode.
      let sensorValues = values;
      const band = metric === 'temps' ? 'Cores' : metric === 'fans' && mode === 'range' ? 'Fans' : null;
      if (band === 'Fans') {
        sensorValues = values.map(v => {
          if (!v) return null;
          const rpm = Object.entries(v).filter(([k]) => !pctSensors.has(k)).map(([, x]) => x);
          const pct = Object.fromEntries(Object.entries(v).filter(([k]) => pctSensors.has(k)));
          const s = rangeStats(rpm);
          return s ? { 'Fans min': s.min, 'Fans max': s.max, 'Fans median': s.median, 'Fans mean': s.mean, ...pct } : pct;
        });
      }
      const sensorNames = new Set();
      sensorValues.forEach(v => {
        if (v && typeof v === 'object' && !Array.isArray(v)) {
          Object.keys(v).forEach(k => sensorNames.add(k));
        }
      });
      let sensors = Array.from(sensorNames);
      // Band traces first, max right after min: its fill targets the previous dataset.
      const BAND_ORDER = band ? ['min', 'max', 'median', 'mean'].map(s => `${band} ${s}`) : [];
      if (band) sensors = BAND_ORDER.filter(s => sensorNames.has(s)).concat(sensors.filter(s => !BAND_ORDER.includes(s)));
      const BAND_STYLE = band ? {
        [`${band} min`]: { borderDash: [4, 4], borderWidth: 1, pointRadius: 0 },
        [`${band} max`]: { borderDash: [4, 4], borderWidth: 1, pointRadius: 0, fill: '-1' },
        [`${band} mean`]: { borderDash: [2, 3], borderWidth: 1, pointRadius: 0 },
      } : {};
      const metadata = metric === 'fans' ? Object.fromEntries(records.flatMap(r => Object.entries(r.fan_labels || {}))) : {};
      const legacyLabels = historySensorLabels(sensors, metadata);
      const displayLabels = sensors.map((key, i) => {
        const row = descriptors.get(key);
        return row && !row.legacy ? measurementDisplayLabel(row)
          : legacyLabels[i] + (row?.legacy && hasIdentified ? ' (legacy)' : '');
      });
      datasets = sensors.map((sensor, i) => {
        const data = sensorValues.map(v => v?.[sensor] ?? null);
        const color = band && sensor.startsWith(band + ' ') ? colors[0] : colors[i % colors.length];
        return {
          label: displayLabels[i],
          sensorKey: sensor,
          sensorDetail: descriptors.get(sensor),
          data: data,
          borderColor: color,
          backgroundColor: sensor === `${band} max` ? withAlpha(color, '15') : 'transparent',
          ...(BAND_STYLE[sensor] || {}),
          // A GPU fan: percent against the right-hand axis, dashed so it does not
          // read as one more RPM line.
          ...(pctSensors.has(sensor) ? { yAxisID: 'y1', borderDash: [6, 3], unitSuffix: '%' } : {})
        };
      });
      if (pctSensors.size) historyPercentAxis = true;
    }
  } else if (isDual) {
    const label1 = metric === 'network' ? 'In' : 'Read';
    const label2 = metric === 'network' ? 'Out' : 'Write';
    const key1 = metric === 'network' ? 'in' : 'read';
    const key2 = metric === 'network' ? 'out' : 'write';

    const data1 = values.map(v => {
      return v ? v[key1] : null;
    });
    const data2 = values.map(v => {
      return v ? v[key2] : null;
    });

    if (metricInfo.hasMinMax) {
      // Extract min/max for both lines
      const min1 = minValues.map(v => {
        return v ? v[key1] : null;
      });
      const max1 = maxValues.map(v => {
        return v ? v[key1] : null;
      });
      const min2 = minValues.map(v => {
        return v ? v[key2] : null;
      });
      const max2 = maxValues.map(v => {
        return v ? v[key2] : null;
      });

      datasets = [
        ...historyRangeDatasets(label1, metricInfo.colors[0], min1, max1, data1),
        ...historyRangeDatasets(label2, metricInfo.colors[1], min2, max2, data2)
      ];
    } else {
      datasets = [
        {
          label: label1,
          data: data1,
          borderColor: metricInfo.colors[0],
          backgroundColor: withAlpha(metricInfo.colors[0], '20'),
          fill: true,
        },
        {
          label: label2,
          data: data2,
          borderColor: metricInfo.colors[1],
          backgroundColor: withAlpha(metricInfo.colors[1], '20'),
          fill: true,
        }
      ];
    }
  } else if (isMultiLine) {
    // N-line chart (e.g., ping with config-driven targets)
    const pt = dashboardConfig.ping_targets || DEFAULT_PING_TARGETS;
    const colors = pt.map((_, i) => getCssColor('--color-ping-' + i) || GPU_COLORS[i % GPU_COLORS.length]);

    if (metricInfo.hasMinMax) {
      datasets = [];
      pt.forEach((t, i) => {
        const avg = values.map(v => { return v ? v[t.address] : null; });
        const min = minValues.map(v => { return v ? v[t.address] : null; });
        const max = maxValues.map(v => { return v ? v[t.address] : null; });
        datasets.push(...historyRangeDatasets(t.address, colors[i], min, max, avg));
      });
    } else {
      datasets = pt.map((t, i) => {
        const data = values.map(v => { return v ? v[t.address] : null; });
        return { label: t.address, data, borderColor: colors[i], backgroundColor: withAlpha(colors[i], '20'), fill: true, };
      });
    }
    // Ping loss band: faint fill (partial) + colored stripes (full outage), one
    // colour per target. Read the RAW record (extractHistoryValue drops loss);
    // absent targets contribute no loss (a plain gap, not a false failure).
    if (metric === 'ping') {
      const slotLosses = records.map(r =>
        pt.map(t => pingLoss(r && r.ping ? r.ping[t.address] : undefined) || 0)
      );
      datasets.push({
        label: 'loss', type: 'bar', yAxisID: 'yBand', order: 99,
        borderWidth: 0, barPercentage: 1, categoryPercentage: 1,
        data: slotLosses.map(ls => ls.some(l => l > 0) ? 1 : null),
        backgroundColor: slotLosses.map(ls => ls.some(l => l > 0)
          ? pingBandPattern(pt.map((t, i) => ({ color: colors[i], loss: ls[i] })))
          : 'rgba(0,0,0,0)')
      });
    }
  } else {
    // For metrics with unit toggle, extract the selected unit (percent or gb)
    const data = values.map(v => {
      if (metricInfo.hasUnitToggle && v && typeof v === 'object') {
        return v[unitType] ?? null;
      }
      return v;
    });

    if (metricInfo.hasMinMax) {
      // For metrics with min/max, create three datasets: min, max (with fill to min), avg
      const minData = minValues;
      const maxData = maxValues;
      // Some metrics (e.g. cpu_cores) name their centre line (median) and show
      // the min/max band by default rather than hiding it behind the toggles.
      const showBand = !!metricInfo.showMinMaxByDefault;
      const centerLabel = metricInfo.centerLabel
        ? metricInfo.name + ' ' + metricInfo.centerLabel
        : metricInfo.name;
      datasets = historyRangeDatasets(metricInfo.name, metricInfo.color, minData, maxData, data, showBand, centerLabel);
      showLegend = true;
    } else {
      datasets = [{
        label: metricInfo.name,
        data: data,
        borderColor: metricInfo.color,
        backgroundColor: withAlpha(metricInfo.color, '20'),
        fill: true,
      }];
    }
  }

  datasets = datasets.map(ds => ds.type === 'bar' ? ds : ({
    fill: false, tension: 0, pointRadius: 2, pointHoverRadius: 6,
    borderWidth: 2, spanGaps: false, ...ds
  }));

  // On a long range the point markers merge into the line and cost more to draw
  // than the line does. Past HISTORY_MARKER_MAX records only a point with no
  // neighbour keeps its marker: with nothing to join it to, the line alone
  // would not show it. A neighbour across a gap (below) is no neighbour: the
  // segment to it is not drawn.
  const gapMs = historyGapMs(dashboardConfig.history?.max_gap_seconds);
  // A total is one line only while it means the same thing: same accounting
  // basis, same devices or interfaces counted.
  const scopes = metric === 'disk' ? records.map(r => diskScopeKey(r.disk_io))
    : metric === 'network' ? records.map(r => networkScopeKey(r.network)) : null;
  if (records.length > HISTORY_MARKER_MAX) {
    for (const ds of datasets) {
      const radius = ds.pointRadius, values = ds.data;
      if (ds.type === 'bar' || typeof radius !== 'number' || !radius || !Array.isArray(values)) continue;
      ds.pointRadius = point => (historyPointAlone(values, labels, point.dataIndex, gapMs, scopes) ? radius : 0);
    }
  }

  let xTicks = [];
  const options = {
    responsive: true,
    maintainAspectRatio: false,
    // Hover picks the nearest time and lists every visible trace there (the band
    // lines have no points to hit, so a point-based hit
    // test could never show them).
    interaction: { mode: metric === 'temps' ? 'nearest' : 'index', intersect: false },
    plugins: {
      legend: { display: showLegend, position: 'top', labels: { color: CHART_TICK.color, boxWidth: 12 } },
      tooltip: {
        filter: (item) => item.parsed.y != null,
        callbacks: {
          title: (ctx) => new Date(ctx[0].parsed.x).toLocaleString(),
          label: (ctx) => `${ctx.dataset.label}: ${ctx.parsed.y.toFixed(ctx.dataset.decimals ?? (ctx.dataset.unitSuffix ? 0 : selectedField?.decimals ?? 1))}${ctx.dataset.unitSuffix ?? displayUnit}`,
          afterLabel: (ctx) => {
            const notes = [];
            const row = metric === 'temps' ? sensorRecordEntries(records[ctx.dataIndex], metric).find(r => r.key === ctx.dataset.sensorKey) : ctx.dataset.sensorDetail;
            if (ctx.dataset.sensorKey && datasets.some(d => d !== ctx.dataset && d.label === ctx.dataset.label)) {
              notes.push(row ? `${row.source || 'unknown'} · ${row.id} · ${row.unit || ''}` : sensorReadingDescriptor(ctx.dataset.sensorKey).filter(Boolean).join(' · '));
            }
            if (metric === 'temps' && Number.isFinite(row?.warning)) notes.push(`Recorded warning limit: ${row.warning}°C`);
            if (metric === 'temps' && Number.isFinite(row?.critical)) notes.push(`Recorded critical limit: ${row.critical}°C`);
            return notes.join('\n');
          },
          afterBody: items => {
            if (!items.length) return [];
            const record = records[items[0].dataIndex], notes = [];
            const failed = Object.keys(record.collection?.failed || {});
            if (failed.length) notes.push('Collection incomplete: ' + failed.join(', '));
            if (metric === 'cpu' && record.collection) notes.push(`CPU samples: ${record.collection.cpu_samples}/${record.collection.samples}`);
            if (metric === 'network' && record.collection?.network_complete) notes.push(`Complete interface samples: in ${record.collection.network_complete.in}/${record.collection.samples}, out ${record.collection.network_complete.out}/${record.collection.samples}`);
            const prefix = ['network', 'network-interfaces'].includes(metric) ? 'network.' : ['disk', 'disk-drives'].includes(metric) ? 'disk_io.' : null;
            const driveRate = metric === 'physical-drives' && ['read_mbps', 'write_mbps'].includes(selectedField?.key)
              ? 'disk_io.' + selectedField.key : null;
            for (const cap of record.rate_capped || []) {
              if (prefix && cap.metric.startsWith(prefix) || driveRate && cap.metric === driveRate) notes.push(`Rate capped: ${cap.interface || cap.drive || cap.device || cap.metric}, ${cap.samples}/${cap.of} samples; cap ${cap.cap} MB/s`);
            }
            return notes;
          },
          // Power: name the measured total without adding overlapping meters.
          footer: (items) => {
            if (!items.length) return '';
            if (metric === 'disk' || metric === 'disk-drives') {
              const io = records[items[0].dataIndex].disk_io;
              if (!io?.accounting_basis) return 'Legacy disk accounting (mount-selected or fallback)';
              const coverage = metric === 'disk' && io.samples ? `; complete readings: read ${io.read_samples}/${io.samples}, write ${io.write_samples}/${io.samples}` : '';
              return 'Whole-device activity; mirror writes count each member' + coverage;
            }
            if (metric === 'network' || metric === 'network-interfaces') {
              const net = records[items[0].dataIndex].network;
              return net ? [networkAccountingText(net), ...(Array.isArray(net.issues) ? net.issues : [])].join('\n') : '';
            }
            if (metric !== 'power') return '';
            const record = records[items[0].dataIndex], key = powerTotalKey(record);
            return key ? record.sensor_schema === 1 ? `Measured total ${record.power[key].toFixed(0)} W; other readings may overlap` : `Legacy total ${record.power[key].toFixed(0)} W (accounting unverified); readings are not summed` : 'No measured total; readings may overlap';
          }
        }
      }
    },
    // Every history card has the same plot: the whole requested range (`range`,
    // when the server reports its clock), a y axis of one width, one inset on the
    // right and no room kept beside the plot for labels. The same moment is then
    // at the same place on every card, the Services grid included (servicesGridHTML).
    layout: { autoPadding: false, padding: { right: HISTORY_PLOT_INSET, top: showLegend ? 0 : HISTORY_PLOT_INSET } },
    scales: {
      x: {
        type: 'time',
        ...(range && { min: range.min, max: range.max }),
        // Chart.js would pad both ends for the ping loss bars.
        offset: false,
        time: { unit: hours > 48 ? 'day' : 'hour' },
        ticks: { ...CHART_TICK, maxRotation: 0, autoSkip: false, callback: (value, i) => xTicks[i]?.label },
        afterBuildTicks: scale => {
          xTicks = historyTicks(scale.min, scale.max, scale.width);
          scale.ticks = xTicks.map(tick => ({ value: tick.value }));
        },
        afterFit: scale => { scale.paddingLeft = scale.paddingRight = 0; },
        // offset: the ping loss bars would also move the grid lines off the ticks.
        grid: { ...CHART_GRID, offset: false }
      },
      y: {
        // A plugin's series may be negative: its axis follows the data.
        min: metricInfo.seriesDict ? undefined : 0, stacked: false,
        ticks: { ...CHART_TICK, callback: axisNumber },
        title: { display: !!displayUnit.trim(), text: displayUnit.trim(), color: CHART_TICK.color, font: { size: Math.max(10, CHART_FONT_SIZE - 4) }, padding: 0 },
        afterFit: scale => { scale.width = HISTORY_AXIS_WIDTH; },
        grid: CHART_GRID
      }
    },
    animation: { duration: 0 }
  };
  // The percent axis is drawn inside the plot (mirrored ticks, no width), so the
  // plot keeps the same width as every other history card and a moment stays at
  // the same place on all of them.
  if (historyPercentAxis) {
    options.scales.y1 = {
      position: 'right', min: 0, max: 100,
      ticks: { ...CHART_TICK, mirror: true, stepSize: 50, callback: v => v + '%' },
      afterFit: scale => { scale.width = 0; },
      grid: { drawOnChartArea: false },
    };
  }
  // Ping: hidden band axis + shared colored-stripe tooltip (loss/latency table).
  if (metric === 'ping') {
    options.scales.yBand = { display: false, min: 0, max: 1 };
    options.plugins.legend.labels.filter = (it) => it.text !== 'loss';
    const ptp = dashboardConfig.ping_targets || DEFAULT_PING_TARGETS;
    const cols = ptp.map((_, i) => getCssColor('--color-ping-' + i) || GPU_COLORS[i % GPU_COLORS.length]);
    options.plugins.tooltip = pingTooltipCfg(
      (i) => ptp.map((t, k) => {
        const e = records[i] && records[i].ping ? records[i].ping[t.address] : undefined;
        const loss = pingLoss(e);
        return {
          name: t.address, color: cols[k], down: loss >= 1,
          cur: e && e.avg != null ? e.avg : null, min: e ? e.min : null, max: e ? e.max : null,
          pct: loss == null ? null : Math.round((1 - loss) * 100)
        };
      }),
      null,
      (i) => new Date(records[i].timestamp).toLocaleString()
    );
  }
  // No records for longer than the gap limit means nothing was measured (the
  // box or the recorder was off): leave the stretch empty instead of joining
  // its two ends. The points and their indexes are untouched.
  const skipGap = ctx => {
    const changed = scopes && scopes[ctx.p0DataIndex] !== scopes[ctx.p1DataIndex];
    return changed || ctx.p1.parsed.x - ctx.p0.parsed.x > gapMs ? 'transparent' : undefined;
  };
  datasets.forEach(ds => {
    // A dataset that decided its own joins (plugin cards) keeps them.
    if (ds.type !== 'bar' && !ds.segment) ds.segment = { borderColor: skipGap, backgroundColor: skipGap };
  });
  return new Chart(ctx, { type: 'line', data: { labels, datasets }, options });
}

// The longest stretch between two history records that still counts as joined,
// in ms (config history.max_gap_seconds, default one hour); 0 turns the rule
// off: every record is joined as before (Infinity).
function historyGapMs(maxGapSeconds) {
  const seconds = Number(maxGapSeconds ?? 3600);
  return seconds > 0 ? seconds * 1000 : Infinity;
}

// Whether point i of a history line has no line to either side: each neighbour
// is absent, null, or more than gapMs away. `times` are
// the chart's labels (Dates).
function historyPointAlone(values, times, i, gapMs, scopes = null) {
  const missing = j => values[j] == null || Math.abs(times[j] - times[i]) > gapMs || (scopes !== null && scopes[j] !== scopes[i]);
  return missing(i - 1) && missing(i + 1);
}

// Create a history card for a metric
async function createHistoryCard(metric, hours = defaultHistoryHours) {
  // Check if card already exists
  if (historyCards.has(metric)) {
    // Just update the data
    await loadHistoryData(metric, hours);
    return;
  }

  const metricInfo = HISTORY_METRICS[metric];
  if (!metricInfo || !historyMetricAvailable(metric)) return;

  const cardId = `history-${metric}-${Date.now()}`;
  const canvasId = `chart-${cardId}`;

  // Create card element
  const card = document.createElement('div');
  card.className = 'card card-full-width history-card loading';
  card.dataset.historyMetric = metric;
  card.dataset.historyId = cardId;

  // Build datalist options for presets
  const datalistId = `history-presets-${cardId}`;
  const presetOptions = HISTORY_TIME_RANGES.map(r =>
    `<option value="${r.value}" label="${r.label}">`
  ).join('');

  // Build min/max toggles if applicable
  const rangeChecked = metricInfo.showMinMaxByDefault ? ' checked' : '';
  const rangeToggles = metricInfo.hasMinMax ? `
        <span class="history-range-toggles">
          <label class="range-toggle"><input type="checkbox" data-range="min"${rangeChecked}> min</label>
          <label class="range-toggle"><input type="checkbox" data-range="max"${rangeChecked}> max</label>
        </span>` : '';

  // Build unit toggle if applicable (GB/% toggle for memory metrics)
  const unitToggle = metricInfo.hasUnitToggle ? `
        <button class="unit-toggle-btn" data-unit="percent" title="Toggle ${escapeHtml(metricInfo.altUnit.trim())}/${escapeHtml(metricInfo.unit.trim())}">${escapeHtml(metricInfo.unit.trim())}</button>` : '';
  const modeToggle = metricInfo.modeToggle ? `
        <button class="mode-toggle-btn" title="${escapeHtml(metricInfo.modeToggle.title)}">${escapeHtml(metricInfo.modeToggle.mode)}</button>` : '';
  // Which per-process stat to draw (HISTORY_METRICS[..].fieldSelect).
  const fieldSelect = metricInfo.fieldSelect ? `
        <select class="field-select" title="Which stat to draw">${metricInfo.fieldSelect.map(f =>
          `<option value="${escapeHtml(f.key)}">${escapeHtml(f.label)}</option>`).join('')}</select>` : '';
  // Trace selection: "none" then a legend click is the quick way to look at one trace.
  const traceButtons = metricInfo.grid ? '' : `
        <button class="trace-btn" data-traces="none" title="Hide every trace (click a legend entry to show one)">none</button>
        <button class="trace-btn" data-traces="all" title="Show every trace">all</button>`;

  card.innerHTML = `
    <div class="card-header">
      <h2>${escapeHtml(metricInfo.name)} History</h2>
      <div class="history-controls">
        ${rangeToggles}${unitToggle}${modeToggle}${fieldSelect}${traceButtons}<label class="history-range-label">hours:</label>
        <input type="number" class="history-range-input" data-metric="${metric}"
               value="${hours}" min="0.1" step="any" max="8760" list="${datalistId}" title="Time range in hours">
        <datalist id="${datalistId}">${presetOptions}</datalist>
        <button class="history-refresh-btn" title="Refresh">
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 2.5v4h-4"/><path d="M2.5 13.5v-4h4"/><path d="M3.5 6a5.5 5.5 0 0 1 9.2-1.5l.8 1"/><path d="M12.5 10a5.5 5.5 0 0 1-9.2 1.5l-.8-1"/></svg>
        </button>
        <button class="history-close-btn" title="Close">×</button>
      </div>
    </div>
    <div class="chart-container history-chart-container${metricInfo.grid ? ' history-grid-container' : ''}">
      ${metricInfo.grid ? '' : `<canvas id="${canvasId}"></canvas>`}
    </div>
  `;

  // Append to grid
  document.querySelector('.grid').appendChild(card);

  // Set up event listeners
  card.querySelector('.history-close-btn').addEventListener('click', () => {
    removeHistoryCard(metric);
  });

  card.querySelector('.history-refresh-btn').addEventListener('click', refreshAllHistory);

  // Debounced input handler for custom time range
  // Create entry early so we can store debounce timer for cleanup.
  // loadSeq: monotonic per-card counter; loadHistoryData drops any response
  // that is no longer the newest request for this card (see there).
  // unitType: 'percent' | 'gb' for hasUnitToggle metrics, the selected field's key for fieldSelect ones.
  const entry = { card, chart: null, debounceTimer: null, unitType: metricInfo.fieldSelect ? metricInfo.fieldSelect[0].key : 'percent', mode: '', loadSeq: 0 };
  historyCards.set(metric, entry);

  const rangeInput = card.querySelector('.history-range-input');

  const handleRangeChange = async () => {
    const value = parseFloat(rangeInput.value);
    if (isNaN(value) || value < 0.1) {
      rangeInput.classList.add('invalid');
      return;
    }
    rangeInput.classList.remove('invalid');
    const clampedValue = Math.min(Math.max(value, 0.1), 8760);
    if (clampedValue !== value) {
      rangeInput.value = clampedValue;
    }
    await loadHistoryData(metric, clampedValue);
  };

  // A change (Enter / blur) also cancels the pending debounced load of the same value.
  rangeInput.addEventListener('change', () => { clearTimeout(entry.debounceTimer); handleRangeChange(); });

  rangeInput.addEventListener('input', () => {
    clearTimeout(entry.debounceTimer);
    entry.debounceTimer = setTimeout(handleRangeChange, 500);
  });

  // Set up min/max toggle handlers if applicable
  if (metricInfo.hasMinMax) {
    const toggles = card.querySelectorAll('.range-toggle input');

    toggles.forEach(toggle => {
      toggle.addEventListener('change', () => applyHistoryRangeVisibility(entry));
    });
  }

  // Set up unit toggle handler if applicable (GB/% toggle)
  if (metricInfo.hasUnitToggle) {
    const unitBtn = card.querySelector('.unit-toggle-btn');
    unitBtn.addEventListener('click', async () => {
      // Toggle between percent and gb
      const currentUnit = unitBtn.dataset.unit;
      const newUnit = currentUnit === 'percent' ? 'gb' : 'percent';
      unitBtn.dataset.unit = newUnit;
      unitBtn.textContent = (newUnit === 'percent' ? metricInfo.unit : metricInfo.altUnit).trim();
      entry.unitType = newUnit;
      // loadHistoryData reads entry.unitType when it rebuilds the chart.
      const hours = parseFloat(card.querySelector('.history-range-input').value) || defaultHistoryHours;
      await loadHistoryData(metric, hours);
    });
  }

  if (metricInfo.fieldSelect) {
    card.querySelector('.field-select').addEventListener('change', async (e) => {
      entry.unitType = e.target.value;
      const hours = parseFloat(card.querySelector('.history-range-input').value) || defaultHistoryHours;
      await loadHistoryData(metric, hours);
    });
  }

  if (metricInfo.modeToggle) {
    const modeBtn = card.querySelector('.mode-toggle-btn');
    modeBtn.addEventListener('click', async () => {
      entry.mode = entry.mode ? '' : metricInfo.modeToggle.mode;
      modeBtn.classList.toggle('active', !!entry.mode);
      const hours = parseFloat(rangeInput.value) || defaultHistoryHours;
      await loadHistoryData(metric, hours);
    });
  }

  card.querySelectorAll('.trace-btn').forEach(btn => btn.addEventListener('click', () => {
    if (!entry.chart) return;
    const show = btn.dataset.traces === 'all';
    entry.chart.data.datasets.forEach((_, i) => entry.chart.setDatasetVisibility(i, show));
    card.querySelectorAll('.range-toggle input').forEach(cb => { cb.checked = show; });
    applyHistoryRangeVisibility(entry);

  }));

  // Initial load. Marking the button active here (not inside loadHistoryData)
  // keeps it tied to "card exists", which removeHistoryCard undoes.
  await loadHistoryData(metric, hours);
  if (historyCards.get(metric) !== entry) return;   // closed while the first fetch was in flight
  card.classList.remove('loading');
  const historyBtn = document.querySelector(`[data-history-metric="${metric}"]`);
  if (historyBtn) historyBtn.classList.add('active');
}

function applyHistoryRangeVisibility(entry) {
  if (!entry.chart) return;
  const min = entry.card.querySelector('.range-toggle input[data-range="min"]');
  const max = entry.card.querySelector('.range-toggle input[data-range="max"]');
  if (min || max) entry.chart.data.datasets.forEach((ds, i) => {
    if (ds.rangeType === 'min') entry.chart.setDatasetVisibility(i, !!min?.checked);
    else if (ds.rangeType === 'max') {
      entry.chart.setDatasetVisibility(i, !!max?.checked);
      ds.fill = min?.checked && max?.checked ? '-1' : false;
    }
  });
  entry.chart.update();
}

// Load/refresh history data for an existing card. This is the ONLY place a
// history chart is created or destroyed, so the staleness gate below covers
// every path (initial load, hours input, unit toggle, refresh).
async function loadHistoryData(metric, hours, data) {
  const entry = historyCards.get(metric);
  if (!entry) return;
  const mySeq = ++entry.loadSeq;

  // Custom history cards have their own endpoints and no numeric chart: fetch, then
  // replace the markup, under the same stale-response gate as below.
  const gridUrl = HISTORY_METRICS[metric].grid;
  if (gridUrl) {
    const [grid, current] = await Promise.all([
      safeFetch(`${gridUrl}?hours=${encodeURIComponent(hours)}`, null, 30000),
      metric === 'alarms' ? safeFetch('/api/alarms', null, 30000) : null,
    ]);
    if (historyCards.get(metric) !== entry || entry.loadSeq !== mySeq) return;
    const box = entry.card.querySelector('.chart-container');
    if (metric === 'alarms') {
      if (current?.ok) entry.alarmCurrent = current.data;
      entry.alarmCurrentStale = !current?.ok;
      if (grid.ok && grid.data) {
        entry.alarmHistory = grid.data;
        entry.alarmHistoryError = false;
        renderAlarmHistory(entry);
        entry.hasGrid = true;
      } else if (entry.hasGrid) {
        entry.alarmHistoryError = true;
        renderAlarmHistory(entry);
      } else box.innerHTML = historyErrorHTML(grid.errorType);
      return;
    }
    if (grid.ok && grid.data) {
      entry.renderGrid = () => {
        entry.gridWidth = box.clientWidth;
        box.innerHTML = servicesGridHTML(grid.data, hours, box.clientWidth - HISTORY_AXIS_WIDTH - HISTORY_PLOT_INSET);
      };
      entry.renderGrid();
      if (!entry.gridObserver && typeof ResizeObserver !== 'undefined') {
        entry.gridObserver = new ResizeObserver(() => {
          if (box.clientWidth !== entry.gridWidth) entry.renderGrid();
        });
        entry.gridObserver.observe(box);
      }
      entry.hasGrid = true;
    } else if (entry.hasGrid) {
      showError(`History refresh failed (${grid.errorType || 'error'}) — showing last data`);
    } else {
      box.innerHTML = historyErrorHTML(grid.errorType);
    }
    return;
  }

  if (!data) data = await fetchHistoryData(hours, { field: HISTORY_METRICS[metric].sideField || null });

  // Stale-response gate. Requests for one card can resolve out of order (a
  // 720 h fetch is slower than the 1 h fetch typed after it), and a load that
  // started before the card was closed/reopened must not touch the new card.
  // A per-`hours` counter cannot express this — each request is the newest for
  // its own range — so the counter is per card.
  if (historyCards.get(metric) !== entry || entry.loadSeq !== mySeq) return;

  // Transient fetch failure: keep the existing chart (don't flash an error box
  // over good data on a periodic refresh) and just toast; only show the error
  // box when there's no chart to preserve.
  if (!data.ok) {
    if (entry.chart) {
      showError(`History refresh failed (${data.errorType || 'error'}) — showing last data`);
    } else {
      entry.card.querySelector('.chart-container').innerHTML = historyErrorHTML(data.errorType);
    }
    return;
  }

  // Trace selections intentionally live only in the current chart. A sensor
  // that leaves the range returns with default visibility; an empty range resets
  // all selections. Avoid a separate cache for sensors absent from the chart.
  if (data.records.length === 0) {
    entry.card.querySelector('.chart-container').innerHTML = `
      <div class="no-history-data">
        <p>No history data for this time range</p>
        <p class="hint">Data is recorded periodically. Use POST /api/history/record to trigger a manual recording.</p>
      </div>
    `;
    if (entry.chart) {
      entry.chart.destroy();
      entry.chart = null;
    }
    return;
  }

  // Destroy and recreate chart to ensure all datasets, axes, and scales
  // are correct for the new time range. The user's trace selection (legend
  // clicks, "none") is kept by sensor identity; fixed traces use their labels.
  const hiddenByKey = new Map();
  if (entry.chart) {
    entry.chart.data.datasets.forEach((ds, i) => hiddenByKey.set(ds.sensorKey ?? ds.label, !entry.chart.isDatasetVisible(i)));
    entry.chart.destroy();
  }
  const canvasId = `chart-${entry.card.dataset.historyId}`;
  entry.card.querySelector('.chart-container').innerHTML = `<canvas id="${canvasId}"></canvas>`;
  const range = typeof data.cutoff === 'number' && typeof data.now === 'number'
    ? { min: data.cutoff * 1000, max: data.now * 1000 } : null;
  entry.chart = createHistoryChart(canvasId, metric, data.records, entry.unitType || 'percent', hours, entry.mode, range);
  if (hiddenByKey.size) {
    entry.chart.data.datasets.forEach((ds, i) => {
      const key = ds.sensorKey ?? ds.label;
      if (hiddenByKey.has(key)) entry.chart.setDatasetVisibility(i, !hiddenByKey.get(key));
    });
  }
  if ((HISTORY_METRICS[metric].fieldSelect || HISTORY_METRICS[metric].seriesDict) && !entry.chart.data.datasets.length) {
    entry.chart.destroy();
    entry.chart = null;
    entry.card.querySelector('.chart-container').innerHTML = '<div class="no-history-data"><p>No readings for this field in this time range</p></div>';
  }

  // Restore min/max toggle state. The rebuilt chart starts from the metric's
  // config default (metrics with showMinMaxByDefault start VISIBLE), so this
  // must run unconditionally — gating it on "a box is checked" let an
  // unchecked-by-the-user band reappear on every refresh.
  applyHistoryRangeVisibility(entry);

}

// Remove a history card
function removeHistoryCard(metric) {
  const entry = historyCards.get(metric);
  if (entry) {
    // Clear pending debounce timer to prevent memory leak
    if (entry.debounceTimer) clearTimeout(entry.debounceTimer);
    if (entry.chart) entry.chart.destroy();
    entry.gridObserver?.disconnect();
    entry.card.remove();
    historyCards.delete(metric);
    // Last card closed → drop the shared cache so a later "show" refetches.
    // In-flight fetches go too, so a card reopened meanwhile starts a fresh
    // fetch that is cached, instead of joining one whose result is discarded.
    if (historyCards.size === 0) { historyCache.clear(); historyFetchInflight.clear(); }

    // Remove active state from history button
    const historyBtn = document.querySelector(`[data-history-metric="${metric}"]`);
    if (historyBtn) historyBtn.classList.remove('active');
  }
}

// Show history for all metrics
function showAllHistory() {
  const metrics = Object.keys(HISTORY_METRICS).filter(historyMetricAvailable);
  metrics.forEach(metric => {
    if (!historyCards.has(metric)) {
      createHistoryCard(metric);
    }
  });
}

// Hide all history cards
function hideAllHistory() {
  const metrics = Array.from(historyCards.keys());
  metrics.forEach(metric => {
    removeHistoryCard(metric);
  });
}

// Set up history button handlers (event delegation)
document.querySelector('.grid').addEventListener('click', (e) => {
  const historyBtn = e.target.closest('button[data-history-metric]');
  if (historyBtn) {
    const metric = historyBtn.dataset.historyMetric;

    // Alarm browsing reads its existing log; it must not trigger metric recording.
    if (metric !== 'alarms') fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));

    if (historyCards.has(metric)) {
      removeHistoryCard(metric);
    } else {
      createHistoryCard(metric);
    }
  }
});

// Set up global history controls
document.getElementById('show-all-history-btn')?.addEventListener('click', () => {
  // Fire-and-forget: record current data (server rate-limits to 1/min)
  fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));
  showAllHistory();
});
document.getElementById('hide-all-history-btn')?.addEventListener('click', hideAllHistory);
async function refreshAllHistory() {
  const toolbarBtn = document.getElementById('refresh-history-btn');
  const cardBtns = document.querySelectorAll('.history-refresh-btn');
  const allBtns = [toolbarBtn, ...cardBtns].filter(Boolean);

  allBtns.forEach(b => {
    b.classList.remove('refresh-error');
    if (b.dataset.originalTitle) { b.title = b.dataset.originalTitle; delete b.dataset.originalTitle; }
    b.classList.add('refreshing');
  });

  try {
    fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));
    // One fetch per distinct (range, side field): a side-field card cannot share
    // the main result, which leaves its field out.
    const groups = new Map();
    const gridLoads = [];
    for (const [metric, entry] of historyCards) {
      const hours = parseFloat(entry.card.querySelector('.history-range-input')?.value) || defaultHistoryHours;
      // A grid card fetches its own endpoint; it takes no part in the shared history fetch.
      if (HISTORY_METRICS[metric].grid) { gridLoads.push(loadHistoryData(metric, hours)); continue; }
      const field = HISTORY_METRICS[metric].sideField || null;
      const key = `${field || ''}|${hours}`;
      if (!groups.has(key)) groups.set(key, { hours, field, cards: [] });
      groups.get(key).cards.push({ metric, entry, loadSeq: ++entry.loadSeq });
    }
    await Promise.all([...groups.values()].map(async ({ hours, field, cards }) => {
      // Top the cached window up from the server (only records newer than it
      // holds), then redraw every card in the group from the one shared result.
      const data = await fetchHistoryData(hours, { force: true, field });
      // A reopened card or a newer load/Refresh owns its own result. Also skip
      // ranges edited while their debounced load is still pending.
      const current = cards.filter(({ metric, entry, loadSeq }) =>
        historyCards.get(metric) === entry && entry.loadSeq === loadSeq &&
        (parseFloat(entry.card.querySelector('.history-range-input')?.value) || defaultHistoryHours) === hours);
      await Promise.all(current.map(({ metric }) => loadHistoryData(metric, hours, data)));
    }));
    await Promise.all(gridLoads);
  } catch (err) {
    console.error('History refresh failed:', err);
    const msg = `Refresh failed: ${err.message || err}`;
    allBtns.forEach(b => { b.classList.add('refresh-error'); b.dataset.originalTitle = b.title; b.title = msg; });
  } finally {
    allBtns.forEach(b => b.classList.remove('refreshing'));
  }
}
document.getElementById('refresh-history-btn')?.addEventListener('click', refreshAllHistory);

// History Default Time Range Picker (clock button)
document.getElementById('history-default-time-btn')?.addEventListener('click', (e) => {
  createDropdownPicker(e.currentTarget, {
    options: HISTORY_TIME_RANGES.map(r => ({ value: r.value, label: r.label })),
    currentValue: defaultHistoryHours,
    onSelect: (val) => {
      defaultHistoryHours = val;
      lsSet('defaultHistoryHours', val);
      // And every open card follows (the shared fetch cache dedupes the request).
      for (const [metric, entry] of historyCards) {
        const input = entry.card.querySelector('.history-range-input');
        if (input) input.value = val;
        loadHistoryData(metric, val);
      }
    },
    custom: { type: 'number', min: 0.1, max: 8760, placeholder: 'hours' },
  });
});

// ============================================================================
// History Settings Menu (middle-click on "History" label)
// ============================================================================

let historySettingsPopup = null;

function createHistorySettingsPopup() {
  if (historySettingsPopup) {
    closeHistorySettingsPopup();
    return;
  }

  const popup = document.createElement('div');
  popup.className = 'history-settings-popup';
  popup.innerHTML = `
    <div class="history-settings-header">History Settings</div>
    <div class="history-settings-row">
      <label class="history-settings-label">Record every (s)</label>
      <input type="number" class="history-settings-input" id="hs-interval"
             min="10" max="86400" placeholder="600">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label">Sample duration (s)</label>
      <input type="number" class="history-settings-input" id="hs-duration"
             min="1" max="300" placeholder="10">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label" title="Each record averages this many samples taken over the sample duration">Samples per record</label>
      <input type="number" class="history-settings-input" id="hs-count"
             min="1" max="100" placeholder="5">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label">Min between rec. (s)</label>
      <input type="number" class="history-settings-input" id="hs-min-interval"
             min="0" max="3600" placeholder="60">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label">Ping enabled</label>
      <input type="checkbox" class="history-settings-checkbox" id="hs-ping-enabled" checked>
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label" title="Record the top N processes by CPU and by memory (plus any using a GPU) in each history record">Log top processes</label>
      <input type="checkbox" class="history-settings-checkbox" id="hs-processes-enabled">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label">Top N processes</label>
      <input type="number" class="history-settings-input" id="hs-process-count"
             min="1" max="50" placeholder="10">
    </div>
    <div class="history-settings-row">
      <label class="history-settings-label">Password</label>
      <input type="password" class="history-settings-input" id="hs-password"
             placeholder="Required">
    </div>
    <div class="history-settings-buttons">
      <button class="history-settings-btn history-settings-btn--reset" id="hs-reset">
        Reset to Default
      </button>
      <button class="history-settings-btn history-settings-btn--confirm" id="hs-confirm">
        Confirm
      </button>
    </div>
    <div class="history-settings-status" id="hs-status"></div>
    <div class="hw-note" id="hs-storage"></div>
  `;

  document.body.appendChild(popup);
  historySettingsPopup = popup;

  // Position below the History label
  const label = document.querySelector('.history-controls-label');
  const rect = label.getBoundingClientRect();
  popup.style.top = (rect.bottom + 6) + 'px';
  popup.style.left = rect.left + 'px';

  // Defaults in the HTML are not the server's settings. Keep the form disabled
  // until this popup's read succeeds so an early Confirm cannot overwrite them.
  setHistorySettingsDisabled(popup, true);
  popup.querySelector('#hs-status').textContent = 'Loading settings...';
  loadHistorySettings(popup);

  // Wire up buttons
  popup.querySelector('#hs-confirm').addEventListener('click', () => submitHistorySettings(popup));
  popup.querySelector('#hs-reset').addEventListener('click', () => resetHistorySettings(popup));

  // Close on outside click (delayed to avoid immediate trigger)
  setTimeout(() => {
    if (historySettingsPopup === popup) document.addEventListener('mousedown', historySettingsOutsideClick);
  }, 0);
}

function closeHistorySettingsPopup(popup = historySettingsPopup) {
  if (popup && historySettingsPopup === popup) {
    popup.remove();
    historySettingsPopup = null;
    document.removeEventListener('mousedown', historySettingsOutsideClick);
  }
}

function historySettingsOutsideClick(e) {
  if (historySettingsPopup && !historySettingsPopup.contains(e.target)) {
    closeHistorySettingsPopup();
  }
}

function setHistorySettingsDisabled(popup, disabled) {
  popup.querySelectorAll('input, button').forEach(el => { el.disabled = disabled; });
}

function fillHistorySettings(popup, data) {
  popup.querySelector('#hs-interval').value = data.record_interval;
  popup.querySelector('#hs-duration').value = data.sample_duration;
  popup.querySelector('#hs-count').value = data.sample_count ?? '';
  popup.querySelector('#hs-min-interval').value = data.min_record_interval;
  popup.querySelector('#hs-ping-enabled').checked = data.ping_enabled;
  popup.querySelector('#hs-processes-enabled').checked = !!data.processes_enabled;
  popup.querySelector('#hs-process-count').value = data.process_count ?? '';
  const storage = popup.querySelector('#hs-storage');
  if (storage) storage.textContent = data.storage ? (data.storage.error ? 'History storage measurement incomplete: ' + data.storage.error : `${(data.storage.bytes / 1048576).toFixed(1)} MiB in ${data.storage.files} history files and archives. Kept indefinitely.`) : '';
}

async function loadHistorySettings(popup = historySettingsPopup) {
  if (!popup) return;
  const { data, ok } = await safeFetch('/api/history/settings', {});
  if (historySettingsPopup !== popup) return;
  const status = popup.querySelector('#hs-status');
  if (!ok) {
    status.textContent = 'Could not load settings. Close and reopen to retry.';
    status.className = 'history-settings-status history-settings-status--error';
    return;
  }
  fillHistorySettings(popup, data);
  popup.settingsDefaults = data.defaults;
  if (data.editable === false) {
    setHistorySettingsDisabled(popup, true);
    status.textContent = data.detail || 'Settings are read-only on this backend. Edit its config file to change them.';
    status.className = 'history-settings-status';
    return;
  }
  setHistorySettingsDisabled(popup, false);
  status.textContent = '';

  if (!data.password_configured) {
    status.textContent = 'No password configured on server';
    status.className = 'history-settings-status history-settings-status--error';
  }
}

async function submitHistorySettings(popup = historySettingsPopup) {
  if (!popup || historySettingsPopup !== popup || popup.querySelector('#hs-confirm').disabled) return;
  const interval = popup.querySelector('#hs-interval').value;
  const duration = popup.querySelector('#hs-duration').value;
  const count = popup.querySelector('#hs-count').value;
  const minInterval = popup.querySelector('#hs-min-interval').value;
  const password = popup.querySelector('#hs-password').value;
  const status = popup.querySelector('#hs-status');

  if (!password) {
    status.textContent = 'Password is required';
    status.className = 'history-settings-status history-settings-status--error';
    return;
  }

  const body = { password };
  if (interval) body.record_interval = parseInt(interval);
  if (duration) body.sample_duration = parseInt(duration);
  if (count) body.sample_count = parseInt(count);
  if (minInterval !== '') body.min_record_interval = parseInt(minInterval);
  body.ping_enabled = popup.querySelector('#hs-ping-enabled').checked;
  body.processes_enabled = popup.querySelector('#hs-processes-enabled').checked;
  const processCount = popup.querySelector('#hs-process-count').value;
  if (processCount) body.process_count = parseInt(processCount);

  setHistorySettingsDisabled(popup, true);
  status.textContent = 'Saving settings...';
  status.className = 'history-settings-status history-settings-status--info';
  let saved = false;
  try {
    const resp = await fetch('/api/history/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (historySettingsPopup !== popup) return;

    if (resp.ok) {
      saved = true;
      status.textContent = 'Settings updated';
      status.className = 'history-settings-status history-settings-status--success';
      popup.querySelector('#hs-password').value = '';
      fillHistorySettings(popup, data);
      setTimeout(() => closeHistorySettingsPopup(popup), 1200);
    } else {
      const msg = data.details ? data.details.join(', ') : data.error;
      status.textContent = msg;
      status.className = 'history-settings-status history-settings-status--error';
    }
  } catch (e) {
    if (historySettingsPopup !== popup) return;
    status.textContent = 'Network error';
    status.className = 'history-settings-status history-settings-status--error';
  } finally {
    if (historySettingsPopup === popup && !saved) setHistorySettingsDisabled(popup, false);
  }
}

function resetHistorySettings(popup = historySettingsPopup) {
  if (!popup || historySettingsPopup !== popup || popup.querySelector('#hs-confirm').disabled || !popup.settingsDefaults) return;
  // The initial GET includes defaults, so Reset needs no second request that
  // could finish after the user edits or closes this form.
  fillHistorySettings(popup, popup.settingsDefaults);
  const status = popup.querySelector('#hs-status');
  status.textContent = 'Defaults loaded \u2014 enter password and confirm';
  status.className = 'history-settings-status history-settings-status--info';
}

// Middle-click on History label opens settings popup
document.querySelector('.history-controls-label')?.addEventListener('auxclick', (e) => {
  if (e.button === 1) {
    e.preventDefault();
    createHistorySettingsPopup();
  }
});

// Suppress browser auto-scroll on middle-click
document.querySelector('.history-controls-label')?.addEventListener('mousedown', (e) => {
  if (e.button === 1) {
    e.preventDefault();
  }
});

// The running version (/api/version) in the footer; the build is the installed commit.
safeFetch('/api/version', null).then(r => {
  if (!r.ok || typeof r.data?.version !== 'string') return;
  const label = document.getElementById('version-label');
  label.textContent = 'horatio ' + (/^\d/.test(r.data.version) ? 'v' : '') + r.data.version;  // 'demo' stays
  label.title = r.data.build ? 'build ' + r.data.build : '';
});
