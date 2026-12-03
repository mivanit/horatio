// Polling: the slow poll (cards that change rarely) and the live poll, with the
// disk and network helpers they share.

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
    const previous = getCache('drives');
    if (previous?.length) {
      const stale = previous.map(row => ({ ...row, capacity_note: 'Capacity refresh failed; showing the last known reading.', read_mbps: null, write_mbps: null }));
      updateCache('drives', stale, dataCache.drives.lastUpdate, true);
      guard('drive-usage', () => renderDrives(stale, false));
      return;
    }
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
    const previous = getCache('storageHealth');
    const stale = previous && { ...previous, status: 'stale', detail: 'Refresh failed; showing last known observations.',
      physical_drives: (previous.physical_drives || previous.drives || []).map(d => ({ ...d, health_status: 'stale' })),
      zfs: previous.zfs?.status === 'absent' ? previous.zfs
        : previous.zfs && { ...previous.zfs, status: 'stale', error: 'Refresh failed; showing last known observations.' },
    };
    if (stale) updateCache('storageHealth', stale, dataCache.storageHealth.lastUpdate, true);
    guard('zfs', () => renderZfs(stale?.zfs || { status: 'error', error: 'Cannot fetch storage observations' }));
    guard('hardware', () => getCache('alarms')?.schema === 1 ? renderHardware({ status: 'error' }) : renderHardwareError());
    guard('drive-health', () => {
      if (stale) renderDriveHealth(stale, false);
      else {
        setHtml(document.getElementById('drive-health-content'), '<div class="info-item text-error">Error loading drive health</div>');
        updateCardNoData('drive-health', false);
      }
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

function applyContainers(response) {
  if (response.ok) {
    if (!response.cached) updateCache('containers', response.data);
  } else if (response.errorType !== 'unavailable') {
    updateCache('containers', getCache('containers'), dataCache.containers.lastUpdate, true);
  }
  if (response.errorType !== 'unavailable') guard('containers', renderContainers);
}

// Container observations can expire after only 30s. Fetch the cheap cached
// endpoint on the fast poll; the slow poll alone cannot keep a 10s observer fresh.
let containersFetchPending = null;
function fetchContainers(force = false) {
  if (!containersConfigured()) return Promise.resolve();
  if (containersFetchPending) return containersFetchPending;
  if (!force && isCacheValid('containers')) {
    applyContainers({ ok: true, cached: true, data: getCache('containers') });
    return Promise.resolve();
  }
  containersFetchPending = safeFetch('/api/containers', {})
    .then(applyContainers)
    .finally(() => { containersFetchPending = null; });
  return containersFetchPending;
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
// The poll running now, if any: a second caller (the live ↻ button) waits
// for it rather than starting another or returning before it is done.
let fetchInFlight = null;
function fetchData() {
  fetchInFlight ??= fetchDataOnce().finally(() => { fetchInFlight = null; });
  return fetchInFlight;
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
  const name = drive.name || drive.device || '--';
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
    const status = document.getElementById('disk-status');
    if (status) status.textContent = state.trim() + (io?.rate_capped?.length ? ' Rate cap applied.' : '');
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
  const name = row.name || row.interface || '--';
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
  const status = document.getElementById('net-status');
  if (status) {
    status.textContent = (!net ? 'Readings unavailable.'
      : !interfaces.some(row => row.counted) ? 'No selected interfaces.'
      : !net.in_complete || !net.out_complete ? 'Partial readings.' : '')
      + (net?.rate_capped?.length ? ' Rate cap applied.' : '');
  }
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
      : Promise.resolve(null),
    // Applies on arrival, without letting another live endpoint advance its age.
    fetchContainers()
  ];

  const [cpu, percpu, mem, swap, gpu, network, diskio, sensors, load, processlist, gpuProcesses, ping, pluginCards] = await Promise.all(fetchPromises);

  guard('cpu', () => {
    // CPU
    const cpuValueEl = document.getElementById('cpu-value');
    // A reply without the reading is no data, never 0%: the last value stays
    // on screen and the card says how long it has had none (as with a failed fetch).
    const cpuTotal = cpu.ok ? cpu.data?.total : undefined;
    if (Number.isFinite(cpuTotal)) {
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
      renderCpuCores(percpu.data);
      // A core without a reading is left out of the spread, not counted as idle.
      const values = percpu.data.map(core => core.total).filter(Number.isFinite);

      cpuCoresValueEl.style.color = '';
      cpuCoresValueEl.textContent = percpu.data.length + ' cores';
      // Cores without a single reading are no data, not idle.
      updateCardNoData('cpu-cores', values.length > 0);

      // Cross-core spread (live): min/median/max across cores this poll
      if (!values.length) { updateCardNoData('cpu-cores-spread', false); return; }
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
    const memUsed = mem.ok ? mem.data?.used : undefined, memTotal = mem.ok ? mem.data?.total : undefined;
    if (Number.isFinite(memUsed) && memTotal > 0) {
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
    const swapUsed = swap.ok ? swap.data?.used : undefined, swapTotal = swap.ok ? swap.data?.total : undefined;
    if (Number.isFinite(swapUsed) && Number.isFinite(swapTotal)) {
      const swapUsedGiB = swapUsed / 1024 / 1024 / 1024;
      const swapTotalGiB = swapTotal / 1024 / 1024 / 1024;
      // No swap configured (total 0) is 0% used, not no data.
      const swapPercent = swapTotal > 0 ? (swapUsed / swapTotal) * 100 : 0;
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
            `<span class="gpu-reading" data-tip="${escapeHtml(g._label)}"><span id="gpu-mem-used-${i}">--</span> / <span id="gpu-mem-total-${i}">--</span> GiB</span>`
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
          el.textContent = '--';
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
    // An interface without its rates makes the total unknown (no data), as on
    // the accounted path: never a partial sum or a 0.
    const ifaces = network.ok && Array.isArray(network.data)
      ? network.data.filter(iface => iface.interface_name && !iface.interface_name.startsWith('lo')) : null;
    const rated = iface => Number.isFinite(iface.bytes_recv_rate_per_sec) && Number.isFinite(iface.bytes_sent_rate_per_sec);
    if (ifaces?.length && ifaces.every(rated)) {
      // MB/s summed over interfaces, each capped on its own (config.json
      // limits; Glances' deltas occasionally come out absurd). The total is not
      // capped: bridges, veths and tunnels count the same traffic again.
      let inMBps = 0, outMBps = 0;
      ifaces.forEach(iface => {
        inMBps += clampRate(iface.bytes_recv_rate_per_sec / 1e6, limits.network_mbps);
        outMBps += clampRate(iface.bytes_sent_rate_per_sec / 1e6, limits.network_mbps);
      });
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
    const collectorSensors = getFreshSnapshot('sensors', 300000);
    const readings = liveSensorReadings(
      sensors.ok && Array.isArray(sensors.data) ? sensors.data : [],
      gpu.ok ? (Array.isArray(gpu.data) ? gpu.data : gpu.data ? [gpu.data] : []) : [],
      collectorSensors, getFreshSnapshot('storageHealth', 3600000),
      getFreshCache('gpuInfo', 300000) || [],
    );
    const temps = readings.filter(row => row.metric === 'temps' && Number.isFinite(row.value)).map(temperatureReading);
    const fans = readings.filter(row => row.metric === 'fans' && Number.isFinite(row.value));
    const power = readings.filter(row => row.metric === 'power');
    const voltage = readings.filter(row => row.metric === 'voltage');
    const sensorsAge = sensorsAgeText();
    ['fans-card', 'temps-card', 'power-card', 'voltage-card'].forEach(id => {
      const el = document.querySelector(`#${id} .snapshot-time`);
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
    charts.temps._sensorDetails = temps.map(t => [t.source, t.id || t.label, measurementReadNote(t)].filter(Boolean).join(' · '));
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
      charts.fans._sensorDetails = fans.map(f => [f.id || f.label, f.unit === '%' ? '%' : 'RPM', measurementReadNote(f)].filter(Boolean).join(' · '));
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
    renderVoltageReadings(voltage, {
      hwmon: sensors.ok && Array.isArray(sensors.data),
      bmc: collectorSensors !== null && collectorSensors.voltage_status !== 'error',
    });
  });

  guard('load', () => {
    // System Load
    const [load1, load5, load15] = load.ok ? [load.data?.min1, load.data?.min5, load.data?.min15] : [];
    if ([load1, load5, load15].every(Number.isFinite)) {
      // Without the core count the colors (load per core) are unknown, not 1-core.
      const cpuCores = load.data.cpucore > 0 ? load.data.cpucore : null;
      const loadClassFor = value => cpuCores ? getLoadClass(value, cpuCores) : '';

      const load1El = document.getElementById('load-1m');
      const load5El = document.getElementById('load-5m');
      const load15El = document.getElementById('load-15m');
      const loadValueEl = document.getElementById('load-value');

      load1El.textContent = load1.toFixed(2);
      load1El.className = 'load-num ' + loadClassFor(load1);
      load5El.textContent = load5.toFixed(2);
      load5El.className = 'load-num ' + loadClassFor(load5);
      load15El.textContent = load15.toFixed(2);
      load15El.className = 'load-num ' + loadClassFor(load15);

      loadValueEl.textContent = (cpuCores ?? '--') + ' cores';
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
        // No latency is "down", whatever the cause (no answer, not in the reply,
        // ping could not run), as in the tooltip and the loss band.
        if (el) el.textContent = ms != null ? ms.toFixed(1) : 'down';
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

  if (containersConfigured()) guard('containers', renderContainers);
  if (pluginCards && typeof applyPluginCards === 'function') applyPluginCards(pluginCards);

  // Update connection status based on all card states
  updateConnectionStatus();
}
