// Shared dashboard constants and the cards that show one snapshot: load, CPU,
// GPU, system, IP, mail, Drive Health, ZFS and Drives. Hardware hints too.

// Every card in index.html has help here (or an .info-icon title): the ⓘ button
// shows it. tests/frontend/test_card_help.py checks that none is missing.
const CARD_HELP = {
  'system-info': 'Host name, operating system, kernel and uptime of this machine, as Glances reports them.',
  'cpu-info': 'CPU model, physical and logical core counts and cache size. Read once when the page loads.',
  cpu: 'Total CPU use across all cores at each poll. Orange above thresholds.cpu_percent in config.json.',
  'cpu-cores-spread': 'How evenly the work is spread across cores: the line is the median core, the band runs from the least to the most busy core at each poll. A wide band with a low median means a few cores do most of the work.',
  load: 'Load average over 1, 5 and 15 minutes: the number of processes running or waiting for a CPU. Above the number of cores means work is queuing.',
  mem: 'Memory in use, as Glances reports it, against the total. Orange above thresholds.memory_percent in config.json.',
  swap: 'Swap in use. Orange above thresholds.swap_percent in config.json. Swap that keeps growing means memory is short.',
  ping: 'Round-trip time to each ping_targets address in config.json, with packet loss. Orange above thresholds.ping_ms. A gap is a lost reply, not zero.',
  'gpu-info': 'Each NVIDIA GPU from nvidia-smi: model, driver and CUDA versions, temperature, fan, memory and power against its limit.',
  gpu: 'Utilization of each GPU at each poll. Orange above thresholds.gpu_util_percent in config.json.',
  'gpu-mem': 'GPU memory in use on each GPU. Orange above thresholds.gpu_memory_percent in config.json.',
  temps: 'Temperatures from Linux hwmon, the GPUs and, with the root collector, the BMC and drives. Each sensor is judged against its own limit (temp_thresholds in config.json, else the chip\u2019s). sensor_labels renames sensors and sensor_hide leaves them out.',
  fans: 'Fan speeds from Linux hwmon, the GPUs and, with the root collector, the BMC. The fans rules in config.json (min_rpm, on_low, hide_if_zero) decide when a slow or stopped fan is an alarm.',
  voltage: 'All available voltage channels from Linux hwmon and the BMC, including battery and USB-C sensors when exposed by their drivers. Values are volts, using the driver’s channel labels; unlabeled inputs are not assumed to be particular motherboard rails. History keeps each physical channel separate; channels without a stable identity are live-only. No generic voltage alarm limits are applied. The voltage include/exclude/labels settings affect display only. Explicit status flags are grouped; unavailable numeric channels remain listed. Hover readings for their original read time; cached history segments are dashed.',
  zfs: 'Each ZFS pool: health, capacity, scrub age and snapshot freshness. Capacity limits come from zfs_storage in config.json; a pool named in zfs_pools that is missing is an alarm.',
  'ip-info': 'This machine\u2019s LAN and Tailscale addresses, and its public address as api.ipify.org sees it.',
  hardware: 'Everything /api/alarms lists: the root collector\u2019s hardware findings, the server\u2019s own fan and host checks, down service checks (unless the target has "alarm": false), container expectation and collection faults, and plugin cards at warning or critical. Red is critical; orange is a warning, or a source that could not be checked, which is never read as clear. H opens the alarm event log.',
  containers: 'Docker supplies lifecycle and health. Resource readings come from Glances in direct mode or from the independent root collector in collector mode. Expected names match exactly. Missing means a successful complete inventory did not contain that name; collection failures are unknown. A running container without a health check satisfies its runtime expectation but is not health-tested. Paused, restarting, stopped, crash-looping and unhealthy expected containers fail strict checks. Health starting reads as starting up: neither good nor bad, until Docker reports healthy or unhealthy. Two or more automatic restarts observed within 10 minutes also fail the expectation. Alarms require two bad observations without an intervening good one, after a 60-second Horatio startup grace. Unknown preserves the bad count; recovery requires two consecutive good observations and unknown resets that recovery count. A collection gap over three check intervals resets both counts. State colors show running in green, transitional or unknown states in amber, stopped in muted text, and failures in red; configured expectation failures take precedence. CPU and RAM use the same color scales as Processes. CPU uses one core as 100% and can exceed 100%. RAM excludes inactive file cache when reported. Network and disk rates are bytes per second. Blank readings are unavailable, not zero. Direct-mode Glances may retain stats without a reliable sample timestamp. Collector mode uses its configured collection interval, counts each observation once, and retains original resource sample times; repeated history samples are marked retained. H shows resource history by Docker ID, so recreations are separate traces. Services independently checks application URLs.',
  services: 'Each http_targets URL in config.json: up or down at the last check, its response time, and uptime over 1 hour, 24 hours and 7 days. A down target is also an alarm unless it has "alarm": false. H opens the outage grid.',
  mail: 'Newest local system-mail subjects. Read full messages with mail(1) on the server. Mail is separate from hardware alarms.',
  disk: 'Total physical disk activity across the selected whole devices. Mirrors count each member’s I/O. This is not filesystem throughput; incomplete totals stay unavailable.',
  'disk-drives': 'Read and write rates for each selected physical device. Solid lines show reads; dashed lines show writes. Device identities are independent of mount points.',
  'drive-health': 'SMART health and self-test evidence for each physical drive. Test ages are lower bounds in powered-on days, not calendar days. Horatio reports tests; it never starts them. Click the status badge for test details. Last-observed evidence is not a current reading. Capacity bars show the associated filesystem or pool, not physical block allocation; shared storage is not a per-disk total.',
  power: 'The bar shows distinct CPU, DRAM and GPU components (power_components in config.json can include/exclude readings) and, when a whole-machine meter is available, its remaining unattributed power. Without that meter, ≥ marks the known component subtotal, not an exact total. Overlapping meters and PSU inputs are never added together. All individual readings and their sources are listed here in Info.',
  'drive-usage': 'Filesystem capacity and independently measured filesystem I/O. Missing I/O means no independent rate is known. ZFS datasets share pool space; pool capacity is shown on ZFS Pools.',
  network: 'Traffic entering or leaving this machine. The note below names the interfaces counted; the others carry the same bytes again and are not added. network_io in config.json changes the choice.',
  'network-interfaces': 'Each interface on its own, bridges and veths included. Those marked “not in total” are not added to the Network card.',
  'cpu-cores': 'Utilization per logical CPU core. Toggle between core number and highest usage; labels and tooltips always identify the original core.',
};

let cardWidthChoices;
try { cardWidthChoices = JSON.parse(lsGet('cardWidths')) || {}; } catch { cardWidthChoices = {}; }
if (typeof cardWidthChoices !== 'object' || Array.isArray(cardWidthChoices)) cardWidthChoices = {};
function applyCardWidth(card) {
  const choice = cardWidthChoices[cardKey(card)];
  card.classList.toggle('card-width-wide', choice === true);
  card.classList.toggle('card-width-normal', choice === false);
  const wide = typeof choice === 'boolean' ? choice : card.classList.contains('card-full-width');
  const button = card.querySelector('.card-width-btn');
  if (button) {
    button.setAttribute('aria-pressed', String(wide));
    const label = wide ? 'Use one column' : 'Use full width';
    button.setAttribute('aria-label', label);
    button.title = `${label}; ctrl- or middle-click opens this card alone`;
  }
}

// The same two-row layout for static, plugin and history cards. Move existing
// controls so their listeners, IDs and availability rules remain intact.
function setupCardControls(card, closeAction) {
  if (card.querySelector(':scope > .card-toolbar')) return;
  const header = card.querySelector(':scope > .card-header');
  if (!header) return;
  const name = header.querySelector('h2')?.firstChild?.textContent.trim() || 'Card';
  if (SOLO_CARD && cardKey(card) === SOLO_CARD) {
    card.classList.add('solo-card');
    document.documentElement.dataset.soloName = name;
    updateDocumentTitle();
  }
  const toolbar = document.createElement('div');
  toolbar.className = 'card-toolbar';
  const left = document.createElement('div'), right = document.createElement('div');
  left.className = 'card-controls-left'; right.className = 'card-controls-right';
  toolbar.append(left, right);
  const drag = card.querySelector('.drag-handle') || document.createElement('div');
  drag.className = 'drag-handle'; drag.title = 'Drag to reorder'; drag.innerHTML = cardIcon('drag');
  left.appendChild(drag);
  header.querySelectorAll('.history-btn').forEach(button => {
    const label = button.textContent.trim();
    // Icon only, like the other card controls: a text label (ZFS "Snapshot
    // history") wrapped the toolbar to two rows. The name stays as the tooltip.
    button.setAttribute('aria-label', label === 'H' ? `${name} history` : label);
    if (label !== 'H' && !button.title) button.title = label;
    // Snapshot history gets its own icon so the two ZFS buttons differ without a tooltip.
    button.innerHTML = cardIcon(button.dataset.historyMetric === 'zfs-snapshots' ? 'snapshots' : 'history');
    left.appendChild(button);
  });
  const close = card.querySelector('.history-close-btn') || document.createElement('button');
  if (!close.classList.contains('history-close-btn')) {
    close.className = 'card-hide-btn'; close.textContent = '×';
    close.title = 'Hide card; show it again from Cards';
    close.addEventListener('click', closeAction);
  }
  close.innerHTML = cardIcon('close');
  close.setAttribute('aria-label', `Close ${name}`);
  left.appendChild(close);
  const info = document.createElement('button');
  info.className = 'card-info-btn'; info.innerHTML = cardIcon('info');
  info.title = `About ${name}`; info.setAttribute('aria-label', info.title);
  const panel = document.createElement('div');
  const panelKey = `info:${cardKey(card)}`;
  panel.className = 'card-info-panel'; panel.hidden = !panelOpen(panelKey);
  panel.id = `info-${card.dataset.cardId || card.dataset.historyId}`;
  info.setAttribute('aria-controls', panel.id);
  const existingInfo = header.querySelector('.info-icon');
  const explanation = document.createElement('p');
  explanation.textContent = existingInfo?.title || card.dataset.help || CARD_HELP[card.dataset.cardId]
    || (card.dataset.historyMetric ? 'Missing readings remain gaps. Use the legend to select traces.' : '');
  existingInfo?.remove();
  if (explanation.textContent) panel.appendChild(explanation);
  card.querySelectorAll('.card-note').forEach(note => panel.appendChild(note));
  info.setAttribute('aria-expanded', String(!panel.hidden));
  info.addEventListener('click', () => {
    panel.hidden = !panel.hidden;
    info.setAttribute('aria-expanded', String(!panel.hidden));
    setPanelOpen(panelKey, !panel.hidden);
  });
  info.hidden = !panel.childElementCount;
  left.appendChild(info);
  // Ctrl- or middle-click opens this card alone in a new tab (?card=, config.js).
  // A button, not a link: the themes style toolbar buttons.
  const width = document.createElement('button');
  width.className = 'card-width-btn'; width.innerHTML = cardIcon('width');
  const openAlone = () => window.open(`?card=${encodeURIComponent(cardKey(card))}`, '_blank', 'noopener');
  width.addEventListener('mousedown', e => { if (e.button === 1) e.preventDefault(); });  // no autoscroll
  width.addEventListener('auxclick', e => { if (e.button === 1) openAlone(); });
  width.addEventListener('click', e => {
    if (e.ctrlKey || e.metaKey) { openAlone(); return; }
    cardWidthChoices[cardKey(card)] = width.getAttribute('aria-pressed') !== 'true';
    lsSet('cardWidths', JSON.stringify(cardWidthChoices));
    applyCardWidth(card);
  });
  left.appendChild(width);
  if (card.dataset.cardId === 'processes') {
    const fit = document.createElement('button');
    fit.className = 'card-fit-btn'; fit.innerHTML = cardIcon('fit');
    fit.title = 'Fit the columns to the card again; drag a column header\u2019s edge to resize it';
    fit.setAttribute('aria-label', 'Fit columns to the card');
    fit.addEventListener('click', refitProcessColumns);
    left.appendChild(fit);
  }
  let cache = header.querySelector('.cache-info');
  if (!cache) {
    cache = document.createElement('div'); cache.className = 'cache-info';
    cache.innerHTML = '<span class="cache-time"></span>';
    const refresh = header.querySelector('.history-refresh-btn') || document.createElement('button');
    if (!refresh.classList.contains('history-refresh-btn')) {
      refresh.className = 'refresh-btn'; refresh.textContent = '↻'; refresh.dataset.refresh = card.dataset.cardId === 'zfs' ? 'storageHealth' : 'live';
    }
    cache.appendChild(refresh);
  } else if (card.classList.contains('plugin-card')) {
    // No refresh: the page cannot make a script run sooner, so a click would
    // only show the same values. The age still follows the page's fetches.
    toolbar.dataset.cacheKey = 'pluginCards';
  } else if (!cache.querySelector('button')) {
    const refresh = document.createElement('button');
    refresh.className = 'refresh-btn'; refresh.textContent = '↻'; refresh.dataset.refresh = 'live';
    cache.appendChild(refresh);
  }
  const sourceAge = cache.querySelector('.cache-time');
  if (sourceAge && ['drive-health', 'hardware', 'temps', 'fans', 'power', 'voltage', 'containers'].includes(card.dataset.cardId)) {
    sourceAge.className = 'snapshot-time';
    header.appendChild(sourceAge);
    const refreshAge = document.createElement('span'); refreshAge.className = 'cache-time';
    cache.prepend(refreshAge);
  }
  const refresh = cache.querySelector('button');
  if (refresh) {
    refresh.innerHTML = cardIcon('refresh');
    refresh.setAttribute('aria-label', `Refresh ${name}`);
    refresh.title = `Refresh ${name}`;
  }
  right.appendChild(cache);
  card.insertBefore(toolbar, header);
  header.after(panel);
  applyCardWidth(card);
}

// The observer's age keeps advancing between HTTP reads and on failed fetches.
function renderContainers() {
  const cache = dataCache.containers, data = cache.data;
  const age = Number.isFinite(data?.age_sec) && Number.isFinite(cache.lastUpdate)
    ? data.age_sec + Math.max(0, Date.now() - cache.lastUpdate) / 1000 : null;
  // Nothing observed yet is "unavailable", not "stale".
  const stale = (data && cache.failed) || (age !== null && age > 3 * (data?.every_s || dashboardConfig.containers?.check_interval || 15));
  const known = data?.status === 'ok' && !stale;
  const expected = Array.isArray(data?.expected) ? data.expected : [];
  const rows = (Array.isArray(data?.rows) ? data.rows : []).map(row => ({ ...row }));
  for (const item of expected) {
    if (!rows.some(row => row.engine === item.engine && row.name === item.name)) rows.push({ ...item, missing: true });
  }
  // Pending and failed first observations still show the configured expectations.
  if (!data) for (const item of dashboardConfig.containers?.expected || []) rows.push({ ...item, missing: true });
  rows.sort((a, b) => a.name.localeCompare(b.name));
  const bad = known ? expected.filter(item => item.outcome === 'violated').length : 0;
  const unknown = !known || expected.some(item => item.outcome === 'unknown');
  const header = document.getElementById('containers-value');
  header.textContent = !known ? (stale ? 'stale' : data?.status === 'pending' ? 'pending' : 'unavailable')
    : bad ? `${bad} failing` : unknown ? 'unknown'
    : `${rows.filter(row => !row.missing && row.state === 'running').length} / ${rows.length} running`;
  header.className = 'value ' + (bad ? 'text-error' : unknown ? 'text-warning' : '');
  header.title = data?.error ? 'Docker: ' + data.error : '';
  const ageEl = document.querySelector('#containers-card .snapshot-time');
  if (ageEl) ageEl.textContent = age === null ? '' : formatAgeSeconds(age);
  const content = rows.map(row => {
    const expectation = expected.find(e => e.engine === row.engine && e.name === row.name);
    // Docker keeps the last health status after a container stops; it is only
    // current while the container runs.
    const health = row.state === 'running' ? row.health : 'none';
    const state = !known ? 'unknown' : row.missing ? 'missing' : row.state;
    // Two badges: the state, then the HEALTHCHECK result while it runs. State
    // colors describe every discovered container; expectation faults take
    // precedence (for example, a paused container required to be running).
    const kind = !known ? 'warn'
      : expectation?.outcome === 'violated' || row.state === 'dead' ? 'bad'
      : expectation?.outcome === 'unknown' || row.missing ? 'warn'
      : row.state === 'exited' ? 'muted'
      : row.state === 'running' ? 'ok'
      : 'warn';
    const healthBadge = !known || row.missing || health === 'none' ? ''
      : badge(health === 'healthy' ? 'ok' : health === 'unhealthy' ? 'bad' : 'warn', health, 'Docker HEALTHCHECK');
    const measured = known && !row.missing && row.state === 'running' && ['ok', 'partial'].includes(data.metrics_status);
    const cpu = measured && Number.isFinite(row.cpu_percent) ? `${row.cpu_percent.toFixed(1)}%` : '--';
    const ram = measured && Number.isFinite(row.memory_bytes) ? `${(row.memory_bytes / 1048576).toFixed(0)} MiB` : '--';
    const cpuColor = measured && Number.isFinite(row.cpu_percent) ? getCoreColor(Math.min(row.cpu_percent, 100)) : null;
    const ramColor = measured && Number.isFinite(row.memory_bytes) ? getMemoryColor(row.memory_bytes) : null;
    // Under the name: how long it has run and how often Docker restarted it.
    const upSeconds = known && row.state === 'running' ? (Date.now() - Date.parse(row.started_at)) / 1000 : NaN;
    const details = [
      Number.isFinite(upSeconds) && upSeconds >= 0 ? 'up ' + formatDuration(upSeconds) : '',
      row.crash_loop ? '<span class="text-error">crash loop</span>' : '',
      row.restart_count > 0 ? `${row.restart_count} restart${row.restart_count === 1 ? '' : 's'}` : '',
    ].filter(Boolean).join(' · ');
    const rate = (a, b) => measured && Number.isFinite(row[a]) && Number.isFinite(row[b])
      ? `${formatNetworkRate(row[a] / 1000)}<br>${formatNetworkRate(row[b] / 1000)}` : '--';
    return `<tr><td title="${escapeHtml(row.container_id || 'Expected container')}">${escapeHtml(row.name)}${details ? `<div class="container-details">${details}</div>` : ''}</td>` +
      `<td><span class="badge-row">${badge(kind, state)}${healthBadge}</span></td>` +
      `<td${cpuColor ? ` style="color:${escapeHtml(cpuColor)}"` : ''}>${cpu}</td>` +
      `<td${ramColor ? ` style="color:${escapeHtml(ramColor)}"` : ''}>${ram}</td>` +
      `<td class="container-io">${rate('rx_bytes_s', 'tx_bytes_s')}</td><td class="container-io">${rate('read_bytes_s', 'write_bytes_s')}</td></tr>`;
  }).join('');
  setHtml(document.getElementById('containers-content'), rows.length
    ? `<table class="data-table containers-table"><thead><tr><th>Name</th><th>State</th><th>CPU</th><th>RAM</th>`
      + `<th class="container-io" title="Received, then sent">Net ↓↑</th><th class="container-io" title="Read, then written">Disk r/w</th></tr></thead><tbody>${content}</tbody></table>`
    : `<div class="info-item">${known ? 'No containers' : stale ? 'No containers in the last observation, which is stale' : data?.status === 'pending' || !data && !cache.failed ? 'Waiting for the first observation' : 'Containers unavailable'}</div>`);
  updateCardNoData('containers', !!data && !cache.failed);
  updateCardCritical('containers', bad > 0);
  updateCardWarning('containers', unknown || data?.metrics_status !== 'ok' ? 1 : 0, 0);
}

let cpuCoreRows = [];
// Highest usage first by default; this browser can choose core order instead.
let cpuCoresSorted = lsGet('cpuCoresSorted') !== 'false';
function renderCpuCores(rows = cpuCoreRows) {
  cpuCoreRows = rows;
  const ordered = rows.map((core, index) => ({ index, value: Number.isFinite(core.total) ? core.total : null }));
  if (cpuCoresSorted) ordered.sort((a, b) => (b.value ?? -1) - (a.value ?? -1) || a.index - b.index);
  charts.cpuCores.data.labels = ordered.map(core => String(core.index));
  charts.cpuCores.data.datasets[0].data = ordered.map(core => core.value);
  charts.cpuCores.data.datasets[0].backgroundColor = ordered.map(core => getCoreColor(core.value));
  charts.cpuCores.options.scales.x.ticks.display = rows.length <= 32;
  charts.cpuCores.update();
  const toggle = document.getElementById('cpu-cores-sort');
  if (toggle) {
    toggle.textContent = cpuCoresSorted ? 'Highest usage' : 'Core order';
  }
}

// Load threshold constant
const LOAD_WARN_THRESHOLD = 0.7;

// Grid layout
const DEFAULT_MAX_COLUMNS = 3;

// Default ping targets (fallback when config.json doesn't define ping_targets)
const DEFAULT_PING_TARGETS = [
  { address: '8.8.8.8', label: 'WAN' },
  { address: '192.168.1.1', label: 'LAN' }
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
  // Reset Layout (resetSavedViews) returns to the default column count.
  globalThis.resetMaxColumns = () => {
    maxCols = DEFAULT_MAX_COLUMNS;
    btn.textContent = maxCols;
    lsRemove('maxColumns');
    updateGridColumns(grid, maxCols);
  };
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
          <span>Mem: ${memUsedGiB} / ${memTotalGiB} GiB</span>
          <span>Driver: ${escapeHtml(g.driver_version || '--')}</span>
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
    const hostname = escapeHtml(data.hostname || '--');
    const osName = escapeHtml(data.linux_distro || data.os_name || '--');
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
    html = `<div class="info-item text-error">Cannot read ${escapeHtml(data.path || 'the mail spool')}${detail}</div>`;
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
      const when = m.date_epoch != null ? new Date(m.date_epoch * 1000).toLocaleString() : '--';
      return `<div class="mail-line${m.error ? ' text-error' : ''}"><span class="mail-date">${escapeHtml(when)}</span>` +
        `<span class="mail-subject">${escapeHtml(m.subject)}</span></div>`;
    }).join('');
    const countLine = `${count} message${count === 1 ? '' : 's'}` +
      (unreadable ? ` — ${unreadable} unreadable` : '');
    html = `<div class="info-item">
      <div class="${unreadable ? 'text-error' : ''}">${countLine}</div>
      ${lines}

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
function renderDriveHealth(data, fetchOk = true) {
  const content = document.getElementById('drive-health-content');
  const lastReadings = document.getElementById('drive-health-last-readings');
  if (lastReadings) setHtml(lastReadings, '');
  const healthSummaries = [];
  const collector = 'horatio-collect.timer';
  const ageEl = document.querySelector('#drive-health-card .snapshot-time');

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
  ageEl.textContent = absent ? 'Hardware collector not configured' : snapshotAgeText(data) + (stale ? ` (${data.status || 'unavailable'})` : '');
  let bad = 0;

  const gb = bytes => formatBytes(bytes);
  const pill = (cls, text) => `<span class="hw-pill ${cls}">${escapeHtml(text)}</span>`;

  const drives = (Array.isArray(data.physical_drives) ? data.physical_drives : Array.isArray(data.drives) ? data.drives : []).map(d => {
    const snapshotOld = stale || (d.health_status && d.health_status !== 'ok');
    const old = snapshotOld || d.standby || d.smart_retained;
    const readAt = d.smart_observed_at ?? (!d.standby ? d.observed_at : null);
    const readTime = Number.isFinite(readAt) && readAt > 0
      ? `${formatAgeSeconds(Date.now() / 1000 - readAt)} (${new Date(readAt * 1000).toLocaleString()})` : null;
    const lastHealth = d.passed === true ? 'passed' : d.passed === false ? 'FAILED' : 'unknown';
    const healthSummary = `Last SMART health check: ${lastHealth}; ${readTime ? 'read ' + readTime : 'no previous read time available'}`;
    const powerState = d.standby ? snapshotOld ? 'Last observed asleep' : 'Asleep'
      : d.power_mode ? `${snapshotOld ? 'Last observed power mode' : 'Power mode'}: ${d.power_mode}` : '';
    const statusSummary = [powerState, healthSummary].filter(Boolean).join('; ');
    const counters = [['start_stop_count', 'Start/stop count'], ['power_cycle_count', 'Power-cycle count'], ['load_cycle_count', 'Head-load count']]
      .filter(([key]) => Number.isFinite(d[key])).map(([key, label]) => `<div><dt>${label}</dt><dd>${d[key]}</dd></div>`).join('');
    let verdict;
    // A failure seen while awake stays red after spin-down; the hover says it is asleep.
    const failed = d.self_tests?.failed || d.passed === false;
    if (d.standby && !failed) verdict = pill('hw-pill-muted', snapshotOld ? 'last observed asleep' : 'asleep');
    else if (d.standby && !snapshotOld) { verdict = pill('hw-pill-bad', d.self_tests?.failed ? 'test failed' : 'FAILED'); bad++; }
    else if (old && (d.passed != null || d.self_tests)) verdict = pill('hw-pill-muted', 'last observed: ' + (d.self_tests?.failed ? 'test failed' : d.passed === false ? 'FAILED' : d.passed === true ? 'passed' : 'unknown'));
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
    const tempReading = !old && rawTemp && Number.isFinite(d.temperature_c) ? temperatureReading(rawTemp) : null;
    const temp = tempReading && Number.isFinite(tempReading.value)
      ? `<span class="${tempReading.value >= tempReading.warning ? 'text-bad' : ''}">${tempReading.value} °C</span>` : '';
    const usage = `<span class="drive-rate" id="drive-rate-${encodeURIComponent(d.id || d.device)}" title="Physical device activity">${ioRateHTML()}</span>`;
    const size = d.size_bytes ? gb(d.size_bytes) : '';
    const model = [d.model, size].filter(Boolean).join(' · ');
    // Details for Info: what it holds, grown defects (SAS only), powered-on hours
    // and the collector's notes about this drive ("no self-test on record").
    // Only what is wrong stays on the tile: a read error, defects past baseline.
    const sub = [], tile = [];
    if (d.standby) sub.push(escapeHtml(readTime ? `Health last read ${formatAgeSeconds(Date.now() / 1000 - readAt)}` : 'No previous health reading available'));
    if (d.collector_only) sub.push('Collector report; not associated with current inventory');
    if (holds.length) sub.push(escapeHtml(holds.join(', ')));
    else sub.push('Membership unavailable');
    // From the drive's own counter, as of the collector's last read.
    let poweredOn = '';
    if (Number.isFinite(d.power_on_hours) && d.power_on_hours >= 0) {
      const seconds = d.power_on_hours * 3600;
      const [divisor, unit] = seconds >= 1e9 ? [1e9, 'Gs'] : seconds >= 1e6 ? [1e6, 'Ms'] : [1e3, 'ks'];
      const tip = `Powered on: ${(d.power_on_hours / 8766).toFixed(1)} years · ${(seconds / divisor).toFixed(1)} ${unit}`;
      poweredOn = `<span class="drive-powered-on" title="${tip}">${Math.round(d.power_on_hours)} h</span>`;
    }
    const tests = d.self_tests;
    if (tests?.overdue && !old && !d.error && d.passed !== false && !tests.failed) verdict = pill('hw-pill-bad', 'test overdue');
    else if (tests?.in_progress && !old && !d.error && d.passed !== false && !tests.failed) verdict = pill('hw-pill-muted', 'test running');
    let testSummary = '';
    if (tests) {
      const last = tests.last_long || tests.last_successful_long;
      const result = last?.result || (tests.empty ? 'none recorded' : 'unavailable');
      const age = Number.isFinite(tests.age_powered_hours) ? `≥${formatDuration(tests.age_powered_hours * 3600)}` : '--';
      const limit = tests.max_days === null ? 'off' : Number.isFinite(tests.max_days) ? formatDuration(tests.max_days * 86400) : '--';
      const resultClass = old ? 'hw-pill-muted' : result === 'passed' ? 'hw-pill-ok' : result === 'failed' ? 'hw-pill-bad' : 'hw-pill-muted';
      testSummary = `<dl class="drive-tests"><div><dt>${old ? 'Last observed test' : tests.last_long ? 'Last long test' : 'Observed long test'}</dt><dd>${pill(resultClass, result)}</dd></div>`
        + `<div><dt>Since long test passed</dt><dd title="Lower bound in powered-on days, not calendar days">${age} <small>powered</small></dd></div>`
        + `<div><dt>Due after</dt><dd>${limit}${tests.overdue ? ' ' + pill(old ? 'hw-pill-muted' : 'hw-pill-bad', old ? 'was overdue' : 'overdue') : ''}</dd></div>`
        + (tests.in_progress ? `<div><dt>Self-test</dt><dd>${pill('hw-pill-muted', old ? 'Was running' : 'Running')}</dd></div>` : '') + '</dl>';
      if (tests.overdue && !old) bad++;
    } else if (!d.standby) testSummary = '<div class="drive-tile-sub">Self-test evidence unavailable</div>';
    if (d.grown_defect_list != null) {
      // SAS: sectors remapped since the factory, against the baseline recorded in the
      // collector's config; the alarm (and the red) is growth past that baseline.
      const base = d.grown_defect_baseline;
      const over = base != null && d.grown_defect_list > base;
      (over ? tile : sub).push(`<span class="${over ? 'text-bad' : ''}">${d.grown_defect_list} grown defects (${
        over ? `+${d.grown_defect_list - base} over baseline ${base}` : base != null ? `baseline ${base}` : 'no baseline'})</span>`);
    }
    info.filter(i => i.startsWith(`${d.device}: `) && !i.endsWith(': standby'))
      .forEach(i => {
        const note = escapeHtml(i.slice(d.device.length + 2));
        if (/self.test|long test/i.test(i)) testSummary += `<div class="drive-tile-sub">${note}</div>`;
        else sub.push(note);
      });
    if (d.error) tile.push(`<span class="text-bad">${escapeHtml(d.error)}</span>`);
    const details = [...sub, poweredOn].filter(Boolean).join(' · ');
    healthSummaries.push(`<div class="hw-row"><strong>${escapeHtml(diskDisplayName(d))}</strong>: ${escapeHtml(statusSummary)}`
      + (details ? `<div class="drive-tile-sub">${details}</div>` : '') + (counters ? `<dl class="drive-tests">${counters}</dl>` : '') + '</div>');
    const detailId = `drive-tests-${encodeURIComponent(d.id || d.device)}`;
    // The panel as the page shows it; on the first draw, as this browser left it.
    const shown = document.getElementById(detailId);
    const expanded = shown ? shown.hidden === false : panelOpen(detailId);
    return `<div class="drive-tile" title="${escapeHtml(d.serial ? `serial ${d.serial}` : '')}">` +
      `<div class="drive-tile-main">` +
        `<span class="drive-tile-dev">${escapeHtml(diskDisplayName(d))}${d.kind ? `<span class="drive-kind">${escapeHtml(d.kind)}</span>` : ''}</span>` +
        `<span>${temp}</span><span><button class="drive-test-toggle" aria-controls="${detailId}" aria-expanded="${expanded}" title="${escapeHtml(statusSummary)}">${verdict}</button></span>` +
      `</div>` +
      `<div class="drive-tile-description"><span class="drive-tile-model" title="${escapeHtml(model)}"><span>${escapeHtml(d.model || '')}</span>${size ? `<span class="drive-tile-size">${escapeHtml(size)}</span>` : ''}</span>${usage}</div>` +
      `<div id="${detailId}" class="drive-test-panel"${expanded ? '' : ' hidden'}><div class="drive-tile-sub">${escapeHtml(statusSummary)}</div>${testSummary || '<div class="drive-tile-sub">Self-test evidence unavailable</div>'}</div>` +
      driveCapacityHTML(d, data) +
      (tile.length ? `<div class="drive-tile-sub drive-tile-footer"><span>${tile.join(' · ')}</span></div>` : '') +
      `</div>`;
  });

  if (lastReadings) setHtml(lastReadings, healthSummaries.join(''));
  const arrays = (Array.isArray(data.md) ? data.md : []).map(a => {
    const degraded = a.degraded != null && String(a.degraded) !== '0';
    if (degraded) bad++;
    let state = a.array_state ?? 'unknown';
    if (degraded) state += `, ${a.degraded} missing`;
    if (a.sync_action && a.sync_action !== 'idle') state += `, ${a.sync_action}`;
    const members = (Array.isArray(a.members) ? a.members : []).map(m => {
      const mstate = Array.isArray(m.state) ? m.state.join('+') : (m.state ?? '--');
      const errs = m.errors != null && String(m.errors) !== '0' ? ` errors ${m.errors}` : '';
      return `${m.name} ${mstate}${errs}`;
    }).join(', ');
    const ok = !degraded && (a.array_state === 'clean' || a.array_state === 'active');
    return `<div class="hw-row"><span class="drive-tile-dev">${escapeHtml(a.name)}</span> ${escapeHtml(a.level ?? '')} ` +
      pill(ok ? 'hw-pill-ok' : 'hw-pill-bad', state) + (members ? ` <span class="hw-holds">${escapeHtml(members)}</span>` : '') + '</div>';
  });

  setHtml(content, (data.detail ? `<div class="text-warning">${escapeHtml(data.detail)}</div>` : '') + (drives.length ? `<div class="hw-heading">Drives</div>${drives.join('')}` : '') +
    hwSection('Arrays', arrays) ||
    '<div class="info-item mail-muted">no drives in the snapshot</div>');
  // Bad drive or degraded array: red. Stale snapshot: orange.
  updateCardNoData('drive-health', fetchOk);
  updateCardCritical('drive-health', bad > 0);
  updateCardWarning('drive-health', stale ? 1 : 0, 0);
  renderDriveRates(data);
}

function renderDriveRates(data = getCache('storageHealth')) {
  for (const d of data?.physical_drives || data?.drives || []) {
    const el = document.getElementById(`drive-rate-${encodeURIComponent(d.id || d.device)}`);
    if (!el) continue;
    const io = !d.collector_only && liveDiskObservation?.drives?.find(row => d.id ? row.id === d.id : row.device === d.device);
    setHtml(el, ioRateHTML(io?.read_mbps, io?.write_mbps));
  }
}

// Read and write rates in the Disk I/O card's colors.
function ioRateHTML(read, write) {
  const rate = value => Number.isFinite(value) ? value.toFixed(2) : '--';
  return `<span class="color-read">↑${rate(read)}</span> <span class="color-write">↓${rate(write)}</span> MB/s`;
}

// These are explicitly associated filesystem/pool bars, never a disk-used total.
function driveCapacityRows(drive, filesystems, zfs, filesystemsFresh = true) {
  const membershipNote = drive.collector_only || drive.health_status !== 'ok'
    ? 'Drive association unverified; using last known membership.' : '';
  const mounts = new Set((drive.holds || []).map(hold => hold.split(/ (?:->|→) /).at(-1)).filter(mount => mount.startsWith('/')));
  const rows = (filesystems || [])
    .filter(fs => fs.fs_type !== 'zfs' && (fs.mounts || [fs.mnt_point]).some(mount => mounts.has(mount)))
    .map(fs => ({ id: JSON.stringify([drive.id, 'filesystem', fs.id || fs.mnt_point]), label: fs.mnt_point,
      association_unverified: !!membershipNote,
      capacity_note: [membershipNote, fs.capacity_note || (filesystemsFresh ? '' : 'Capacity reading is stale.')].filter(Boolean).join(' '),
      percent: fs.percent, used_gb: Number.isFinite(fs.used) ? fs.used / 1024**3 : null,
      size_gb: Number.isFinite(fs.size) ? fs.size / 1024**3 : null }));
  if (zfs) {
    for (const pool of zfs.pools || []) {
      if ((drive.zfs_pools || []).includes(pool.name)) rows.push({
        id: JSON.stringify([drive.id, 'pool', pool.id || pool.name]), label: `${pool.name} (pool)`,
        association_unverified: !!membershipNote,
        capacity_note: [membershipNote, zfs.status === 'ok' ? '' : 'Capacity reading is stale.'].filter(Boolean).join(' '),
        percent: pool.percent, used_gb: Number.isFinite(pool.used_bytes) ? pool.used_bytes / 1024**3 : null,
        size_gb: Number.isFinite(pool.size_bytes) ? pool.size_bytes / 1024**3 : null,
      });
    }
  }
  return rows.map(row => ({ ...row, name: `${drive.name || drive.device} · ${row.label}` }));
}

// "(unverified)" only when the drive's link to this filesystem or pool is not
// current; a current link with an old capacity reading is "(stale)".
function capacityFlagHTML(note, associationUnverified) {
  return note ? ` <span class="text-warning" title="${escapeHtml(note)}">${associationUnverified ? '(unverified)' : '(stale)'}</span>` : '';
}

function driveCapacityHTML(drive, health) {
  return driveCapacityRows(drive, getCache('drives'), health.zfs, !!getFreshCache('drives', 120000))
    .filter(row => Number.isFinite(row.percent) && row.percent >= 0 && row.percent <= 100).map(row => {
    // One unit for both numbers, from the size: TiB from 1 TiB up.
    const tib = Number.isFinite(row.size_gb) && row.size_gb >= 1024;
    const show = value => Number.isFinite(value) ? (tib ? value / 1024 : value).toFixed(1) : '--';
    return `<div class="drive-capacity"><div class="drive-usage-header"><span>${escapeHtml(row.label)}${capacityFlagHTML(row.capacity_note, row.association_unverified)}</span><span>${show(row.used_gb)} / ${show(row.size_gb)} ${tib ? 'TiB' : 'GiB'} · ${row.percent.toFixed(1)}%</span></div>`
    + `<div class="drive-usage-bar-container"><div class="drive-usage-bar" style="width:${row.percent}%;background:${getDriveUsageColor(row.percent)}"></div></div></div>`;
  }).join('');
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
    const severity = p.capacity_severity;
    const fill = severity === 'critical' ? 'text-error' : severity === 'warning' ? 'text-warning' : '';
    // Errors only when there are some (red) or they could not be read (amber).
    const errors = [['device error', p.errors], ['data error', p.data_errors]].map(([what, n]) =>
      !Number.isFinite(n) ? badge('warn', `${what}s unknown`) : n > 0 ? badge('bad', `${n} ${what}${n === 1 ? '' : 's'}`) : '').join('');
    return `<div class="drive-usage-item zfs-pool"><div class="drive-usage-header"><strong>${escapeHtml(p.name)}</strong>`
      + badge(p.state === 'ONLINE' ? 'ok' : 'bad', p.state || 'unknown') + '</div>'
      + `<div class="drive-usage-header ${fill}"><span>${bytes(p.used_bytes)} / ${bytes(p.size_bytes)}</span><span>${Number.isFinite(p.percent) ? p.percent + '%' : '--'}</span></div>`
      + zfsPoolBar(p, data?.datasets_status === 'ok' ? data.datasets || [] : [])
      + `<div class="badge-row">${zfsScanBadge(p, data?.alarms)}${errors}</div></div>`;
  });
  const snapshots = (data?.snapshots || []).map(s => {
    // No age when there is no qualifying snapshot to be old.
    const age = Number.isFinite(s.age_seconds) ? ` · ${formatDuration(s.age_seconds)} ago` : '';
    return `<div class="drive-usage-item zfs-snapshot"><div class="drive-usage-header"><span>${escapeHtml(s.dataset)}</span>${badge(s.status === 'ok' ? 'ok' : 'warn', s.status)}</div>`
      + `<div class="mail-muted">${escapeHtml(s.latest || 'No qualifying snapshot')}${age} · limit ${formatDuration(s.max_age_hours * 3600)}${s.grace_minutes > 0 ? ` + ${formatDuration(s.grace_minutes * 60)} grace` : ''}</div></div>`;
  });
  const state = data?.status || 'pending';
  const unknown = data?.partial || state !== 'ok' || data?.capacity_status !== 'ok' || data?.datasets_status !== 'ok';
  const note = unknown ? `<div class="text-warning">Observation ${escapeHtml(data?.partial ? 'partial' : state)}; capacity ${escapeHtml(data?.capacity_status || 'pending')}, datasets ${escapeHtml(data?.datasets_status || 'pending')}. ${escapeHtml(data?.error || data?.capacity_error || data?.datasets_error || '')}</div>` : '';
  const alarms = data?.alarms;
  // Header: the fullest pool, in its capacity color.
  const fullest = (data?.pools || []).filter(p => Number.isFinite(p.percent)).sort((a, b) => b.percent - a.percent)[0];
  const value = document.getElementById('zfs-value');
  if (value) {
    value.textContent = fullest ? `${fullest.percent}% used` : '--';
    value.className = 'value' + (fullest?.capacity_severity === 'critical' ? ' text-error' : fullest?.capacity_severity === 'warning' ? ' text-warning' : '');
  }
  const findings = (alarms || []).map(row => hwRow(row.severity === 'warning' ? 'text-warning' : 'text-error', row.text)).join('');
  setHtml(content, note + findings + rows.join('') + (snapshots.length ? '<div class="hw-heading">Snapshot freshness</div>' + snapshots.join('') : '') || '<div class="mail-muted">No imported pools</div>');
  updateCardNoData('zfs', !!data);
  updateCardCritical('zfs', Array.isArray(alarms) ? alarms.some(row => row.severity !== 'warning') : (data?.pools || []).some(p => p.capacity_severity === 'critical' || p.state !== 'ONLINE'));
  updateCardWarning('zfs', unknown || (Array.isArray(alarms) ? alarms.some(row => row.severity === 'warning') : (data?.pools || []).some(p => p.capacity_severity === 'warning') || (data?.snapshots || []).some(s => s.status !== 'ok')) ? 1 : 0, 0);
}

// The last scrub or resilver as a badge. The backend's alarms decide red
// (never scrubbed, overdue), so the badge never says green while the card is
// red; blue while one runs, amber when it was cancelled; grey without details
// (ZFS before 2.3 or a failed zpool status sends none: unknown, not "never").
function zfsScanBadge(pool, alarms) {
  const alarmed = what => (alarms || []).some(row => row.key === `zfs/${pool.name}/${what}`);
  if (alarmed('never-scrubbed')) return badge('bad', 'never scrubbed');
  const scan = pool.scan;
  if (!scan) return badge('muted', 'scrub unknown', 'zpool gave no scrub details (ZFS before 2.3, or zpool status failed)');
  const what = String(scan.function || 'scan').toLowerCase();
  const state = String(scan.state || 'unknown').toUpperCase();
  if (state === 'FINISHED') {
    const ago = Number.isFinite(scan.end_time) ? ` ${formatDuration(Date.now() / 1000 - scan.end_time)} ago` : '';
    return alarmed('scrub-overdue') ? badge('bad', `${what} overdue, last${ago}`) : badge('ok', `${what} finished${ago}`);
  }
  if (state === 'SCANNING') return badge('info', `${what} running`);
  return badge('warn', `${what} ${state.toLowerCase()}`);
}

// A pool's space as one bar, split like Google Drive's: its largest top-level
// datasets, everything else, then free. ZFS dataset space is after redundancy,
// so it sums to used + available, not to zpool's raw size in the line above.
// Without dataset space, the bar is zpool's allocated and free alone.
function zfsPoolBar(pool, datasets) {
  const root = datasets.find(d => d.name === pool.name);
  const share = (n, total) => `${(n / total * 100).toFixed(1)}%`;
  if (!root) {
    const total = pool.size_bytes;
    if (!(total > 0 && Number.isFinite(pool.used_bytes))) return '';
    const free = Number.isFinite(pool.free_bytes) ? pool.free_bytes : total - pool.used_bytes;
    return segmentBarHTML([
      { label: 'allocated', value: pool.used_bytes, text: formatBytes(pool.used_bytes),
        // The pool's own capacity severity (its configured thresholds), as on the text line.
        color: getCssColor(pool.capacity_severity === 'critical' ? '--color-error' : pool.capacity_severity === 'warning' ? '--color-warning' : '--color-success'),
        tip: [`${pool.name}: allocated`, `${formatBytes(pool.used_bytes)} · ${share(pool.used_bytes, total)}`, 'Dataset space unavailable, so no breakdown'] },
      { label: 'free', value: free, text: formatBytes(free), tip: [`${pool.name}: free`, `${formatBytes(free)} · ${share(free, total)}`] },
    ], { max: total });
  }
  const total = root.used_bytes + root.available_bytes;
  if (!(total > 0)) return '';
  // Dataset colors: no red, amber or green, which mean alarm states here.
  const colors = ['--color-accent', '--color-gpu', '--color-gpu-mem', '--color-download', '--color-upload', '--color-cpu-cores'].map(getCssColor);
  const children = datasets.filter(d => d.pool === pool.name && d.name.split('/').length === 2)
    .sort((a, b) => b.used_bytes - a.used_bytes);
  const shown = children.slice(0, colors.length);
  const part = (label, value, color, ...notes) => ({ label, value, color, text: formatBytes(value),
    tip: [label, `${formatBytes(value)} · ${share(value, total)} of the pool`, ...notes] });
  const parts = shown.map((d, i) => part(d.name.slice(pool.name.length + 1), d.used_bytes, colors[i], d.name,
    ...(d.usedbysnapshots_bytes > 0 ? [`${formatBytes(d.usedbysnapshots_bytes)} of it in snapshots`] : [])));
  parts.push(part('other', root.used_bytes - shown.reduce((sum, d) => sum + d.used_bytes, 0), getCssColor('--text-dim'),
    `Data in ${pool.name} itself, its snapshots, volumes${children.length > shown.length ? ' and the smaller datasets' : ''}`));
  parts.push(part('free', root.available_bytes, null, 'Shared by every dataset without a quota'));
  return segmentBarHTML(parts.filter(p => p.value > 0), { max: total });
}

function renderDrives(data, fetchOk = true) {
  const driveUsageCard = document.getElementById('drive-usage-card');
  const driveUsageContent = document.getElementById('drive-usage-content');
  if (data && Array.isArray(data) && data.length > 0) {
    driveUsageCard.style.display = '';
    // The card: name, fill and I/O. Everything else is in Info (drive-usage-details).
    const bytes = v => Number.isFinite(v) ? formatBytes(v) : '--';
    const name = drive => drive.name || drive.mnt_point || '--';
    driveUsageContent.innerHTML = data.map(drive => {
      const percent = Number.isFinite(drive.percent) ? drive.percent : null;
      const zfs = drive.fs_type === 'zfs';
      const fill = percent == null ? '' : percent >= 90 ? 'text-error' : percent >= 75 ? 'text-warning' : '';
      const space = zfs
        ? `${bytes(drive.dataset_used_bytes)} used${drive.usedbysnapshots_bytes > 0 ? ` · ${bytes(drive.usedbysnapshots_bytes)} in snapshots` : ''}`
        : `${bytes(drive.used)} / ${bytes(drive.size)}`;
      const inodes = Number.isFinite(drive.inodes_percent) && drive.inodes_percent >= thresholds.disk_percent
        ? badge('warn', `inodes ${drive.inodes_percent.toFixed(0)}%`, 'Out of inodes, writes fail even with free space') : '';
      const io = Number.isFinite(drive.read_mbps) || Number.isFinite(drive.write_mbps)
        ? `<span class="drive-rate" title="Filesystem I/O, from dataset counters">${ioRateHTML(drive.read_mbps, drive.write_mbps)}</span>` : '';
      return `<div class="drive-usage-item">
        <div class="drive-usage-header">
          <span class="drive-usage-mount">${escapeHtml(name(drive))}${drive.capacity_note ? ' ' + badge('warn', 'stale', drive.capacity_note) : ''}${inodes ? ' ' + inodes : ''}</span>
          <span class="${fill}">${percent == null ? zfs ? '' : '--' : percent.toFixed(1) + '%'}</span>
        </div>
        ${percent == null ? '' : `<div class="drive-usage-bar-container"><div class="drive-usage-bar" style="width: ${percent}%; background: ${getDriveUsageColor(percent)};"></div></div>`}
        <div class="drive-usage-footer"><span class="mail-muted">${space}</span>${io}</div>
      </div>`;
    }).join('');
    const details = document.getElementById('drive-usage-details');
    if (details) setHtml(details, '<div class="hw-heading">Filesystems</div>' + data.map(drive => {
      const zfs = drive.fs_type === 'zfs';
      const facts = [drive.device_name, (drive.mounts || [drive.mnt_point]).filter(Boolean).join(', '),
        zfs ? `${bytes(drive.used)} referenced` : '',
        `${bytes(drive.free)} available${zfs ? ` (shared with pool ${drive.pool || drive.device_name?.split('/')[0] || ''}; see ZFS Pools)` : ''}`,
        Number.isFinite(drive.inodes_percent) ? `inodes ${drive.inodes_percent.toFixed(1)}%` : ''].filter(Boolean);
      return `<div class="hw-row"><strong>${escapeHtml(name(drive))}</strong>: ${escapeHtml(facts.join(' · '))}</div>`;
    }).join(''));
    // Running out of inodes fails writes just like running out of space.
    const maxDrivePercent = Math.max(...data.map(d => Math.max(d.percent || 0, d.inodes_percent || 0)));
    // Header: the fullest filesystem (space; inodes are badges on their rows).
    const known = data.filter(d => Number.isFinite(d.percent)).map(d => d.percent);
    const value = document.getElementById('drive-usage-value');
    if (value) {
      const top = known.length ? Math.max(...known) : null;
      value.textContent = top == null ? '--' : `fullest ${top.toFixed(1)}%`;  // as the rows, so text and colour agree
      value.className = 'value' + (top >= 90 ? ' text-error' : top >= 75 ? ' text-warning' : '');
    }
    updateCardNoData('drive-usage', fetchOk);
    updateCardWarning('drive-usage', maxDrivePercent, thresholds.disk_percent);
  } else {
    updateCardNoData('drive-usage', true);   // hidden, not failed: must not count as "Partial"
    driveUsageCard.style.display = 'none';
  }
  updateCacheDisplay('drive-usage', 'drives');
}
