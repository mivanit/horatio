// History: fetching and caching records, charts, history cards and their
// controls, and the History Settings popup.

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
// A record's sensor rows as history charts them: voltage display rules applied.
// Status flags are not recorded; older records' flags have no number in any
// record and are dropped with the other empty voltage series.
function historySensorEntries(record, metric) {
  const entries = sensorRecordEntries(record, metric);
  return metric === 'voltage' ? entries.filter(voltageVisible) : entries;
}
function extractHistoryValue(record, metric, rangeType = 'avg', sensorEntries = null) {
  switch (metric) {
    case 'containers': {
      if (record.containers?.status !== 'ok' || !['ok', 'partial'].includes(record.containers?.metrics_status)) return [];
      // The chart/guard pass the selected field as rangeType. Skip missing
      // measurements before copying rows or allocating per-record indexes.
      const sourceField = {cpu_percent: 'cpu_percent', memory_gib: 'memory_bytes', rx_mbps: 'rx_bytes_s',
        tx_mbps: 'tx_bytes_s', read_mbps: 'read_bytes_s', write_mbps: 'write_bytes_s'}[rangeType];
      return (record.containers.rows || []).filter(row => !sourceField ||
        (row.state === 'running' && Number.isFinite(row[sourceField]) && row[sourceField] >= 0)).map(row => {
        const value = key => row.state === 'running' && Number.isFinite(row[key]) && row[key] >= 0 ? row[key] : null;
        const divided = (key, divisor) => value(key) === null ? null : value(key) / divisor;
        return { id: row.id, name: row.name, container_id: row.container_id,
          observed_at: row.metrics_observed_at, sample_id: record.containers.sample_id,
          cpu_percent: value('cpu_percent'), memory_gib: divided('memory_bytes', 1073741824),
          rx_mbps: divided('rx_bytes_s', 1000000), tx_mbps: divided('tx_bytes_s', 1000000),
          read_mbps: divided('read_bytes_s', 1000000), write_mbps: divided('write_bytes_s', 1000000) };
      });
    }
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
    case 'voltage':
    case 'power':
      return record[metric] || (metric === 'fans' && record.gpu_fans)
        ? Object.fromEntries((sensorEntries || historySensorEntries(record, metric)).map(row => [row.key, row.value])) : null;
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
      return filesystemHistoryRows(record);
    case 'physical-drives':
      return record.physical_drives?.flatMap(d => [{ ...d,
        size_gb: Number.isFinite(d.size_bytes) ? d.size_bytes / 1024**3 : null,
        read_mbps: d.read_mbps?.avg ?? null, write_mbps: d.write_mbps?.avg ?? null,
        test_age_days: !d.standby && !d.smart_retained && (!d.health_status || d.health_status === 'ok') && Number.isFinite(d.self_tests?.age_powered_hours) ? d.self_tests.age_powered_hours / 24 : null,
        ...Object.fromEntries(['start_stop_count', 'power_cycle_count', 'load_cycle_count'].map(key => [key,
          !d.standby && !d.smart_retained && d.health_status === 'ok' && !d.collector_only && !d.error && Number.isFinite(d[key]) ? d[key] : null])),
      }, ...driveCapacityRows(d, record.filesystems, record.zfs).map(row => ({
        id: row.id, name: row.name, resource_used_gb: row.used_gb,
        resource_size_gb: row.size_gb, resource_percent: row.percent, capacity_note: row.capacity_note,
      }))]) ?? null;
    case 'zfs':
      return record.zfs?.pools?.map(p => ({ ...p, id: p.id || 'legacy:' + p.name,
        capacity_note: record.zfs.status === 'ok' ? '' : 'Capacity reading is stale or unverified.',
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

function filesystemHistoryRows(record) {
  const gib = value => Number.isFinite(value) ? value / 1024**3 : null;
  // Legacy reported usage remains a separate, explicitly labelled series. No
  // inference of dataset-inclusive usage or modern identity from old mount names.
  const rows = Array.isArray(record.filesystems) ? record.filesystems.map(d => ({
    id: d.id, name: d.name || d.mnt_point, mount: d.mnt_point, percent: d.percent,
    dataset_name: d.fs_type === 'zfs' ? d.device_name : null,
    gb: gib(d.used),
    used_gb: gib(d.fs_type === 'zfs' ? d.dataset_used_bytes : d.used),
    snapshots_gb: gib(d.usedbysnapshots_bytes),
    free_gb: gib(d.free), total_gb: gib(d.size),
    inodes_percent: d.inodes_percent, inodes_used: d.inodes_used,
    read_mbps: d.read_mbps ?? null, write_mbps: d.write_mbps ?? null,
  })) : record.drives?.map(d => ({ ...d, id: 'legacy:' + d.mount,
    name: d.mount + ' (legacy)', gb: d.used_gb, used_gb: d.used_gb })) || [];
  const indexed = new Map(rows.map(row => [row.id, row]));
  if (record.zfs?.datasets) {
    const capacity_note = record.zfs.status === 'ok' && record.zfs.datasets_status === 'ok' ? '' : 'Capacity reading is stale or unverified.';
    for (const d of record.zfs.datasets || []) {
      const row = indexed.get(d.id);
      if (row) Object.assign(row, { dataset_name: d.name, used_gb: gib(d.used_bytes), snapshots_gb: gib(d.usedbysnapshots_bytes),
        capacity_note, capacity_note_fields: ['used_gb', 'snapshots_gb'] });
      else rows.push({ id: d.id, name: d.name, dataset_name: d.name,
        capacity_note,
        gb: gib(d.referenced_bytes), used_gb: gib(d.used_bytes),
        snapshots_gb: gib(d.usedbysnapshots_bytes), free_gb: gib(d.available_bytes) });
    }
  }
  return rows;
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
  const sensorDetails = [];
  let hasIdentified = false;
  const values = records.map(record => {
    const entries = ['temps', 'fans', 'power', 'voltage'].includes(metric) ? historySensorEntries(record, metric) : null;
    if (entries) {
      const details = new Map(entries.map(row => [row.key, row]));
      if (metric === 'temps' || metric === 'fans' && mode === 'range') {
        const contributing = entries.filter(row => Number.isFinite(row.value) && (metric !== 'fans' || row.unit !== '%'));
        const times = contributing.map(row => row.observed_at).filter(Number.isFinite);
        const aggregate = {aggregate: true, retained: contributing.some(row => row.retained === true),
          observed_at: times.length ? Math.min(...times) : null};
        const keys = metric === 'temps' ? ['Max'] : ['Fans min', 'Fans max', 'Fans median', 'Fans mean'];
        keys.forEach(key => details.set(key, aggregate));
      }
      sensorDetails.push(details);
    }
    for (const row of entries || []) {
      descriptors.set(row.key, row);
      hasIdentified ||= !row.legacy;
      if (metric === 'fans' && row.unit === '%') pctSensors.add(row.key);
    }
    return extractHistoryValue(record, metric, metric === 'containers' ? selectedField.key : 'avg', entries);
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
    const indexed = ['disk-drives', 'network-interfaces', 'drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots', 'gpu-mem', 'containers'].includes(metric) ? values.map((rows, i) => {
      const byId = new Map();
      if (Array.isArray(rows)) for (const row of rows) {
        if (metric === 'network-interfaces' && networkInterfaceHidden(row.interface)) continue;
        const id = metric === 'disk-drives' ? diskSeriesKey(records[i].disk_io, row)
          : metric === 'network-interfaces' ? networkSeriesKey(records[i].network, row) : row.id || row.mount;
        if (!byId.has(id)) byId.set(id, row); // Preserve array.find's first match.
        if (['disk-drives', 'network-interfaces', 'drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots', 'containers'].includes(metric)) {
          diskLabels.set(id, metric === 'disk-drives' ? diskDisplayName(row) + (records[i].disk_io?.accounting_basis ? '' : ' (legacy)')
            : metric === 'network-interfaces' ? networkDisplayName(row)
            : metric === 'drive-usage' && ['used_gb', 'snapshots_gb'].includes(selectedField?.key) && row.dataset_name ? row.dataset_name
            : metric === 'containers' ? `${row.name} [${row.container_id.slice(0, 12)}]`
            : row.name || row.mount || id);
          if (id && (metric !== 'containers' || Number.isFinite(row[selectedField.key]))) deviceNames.add(id);
        }
      }
      return byId;
    }) : [];
    if (metric === 'containers' && deviceNames.size) {
      // A rename still applies when the latest selected reading is missing.
      // Scan raw metadata only for measured IDs, without indexing empty rows.
      for (const record of records) {
        if (record.containers?.status !== 'ok' || !['ok', 'partial'].includes(record.containers?.metrics_status)) continue;
        for (const row of record.containers.rows || []) {
          if (deviceNames.has(row.id)) diskLabels.set(row.id, `${row.name} [${row.container_id.slice(0, 12)}]`);
        }
      }
    }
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
    } else if (['drive-usage', 'physical-drives', 'zfs', 'zfs-snapshots', 'containers'].includes(metric)) {
      // One line per drive, field from the dropdown (space %/GB, inodes %/count).
      // Drives with no value in range (btrfs/vfat have no inodes; older records
      // predate the field) are dropped so they don't leave empty legend entries.
      datasets = devices.map((device, i) => {
        const data = indexed.map(rows => rows.get(device)?.[selectedField?.key || unitType] ?? null);
        let previousSample = null;
        const retainedPoints = metric === 'containers' ? indexed.map(rows => {
          const row = rows.get(device);
          const sample = row?.sample_id;
          const retained = !!sample && sample === previousSample;
          if (sample) previousSample = sample;
          return retained;
        }) : null;
        const capacityNotes = indexed.map(rows => {
          const row = rows.get(device);
          return !row?.capacity_note_fields || row.capacity_note_fields.includes(selectedField?.key || unitType) ? row?.capacity_note || '' : '';
        });
        return {
          sensorKey: device,
          label: (diskLabels.get(device) || device) + (labelCounts.get(diskLabels.get(device)) > 1 ? ` [${i + 1}]` : ''),
          data: data,
          ...(retainedPoints ? {
            retainedPoints,
            sensorNotes: indexed.map((rows, index) => {
              const at = rows.get(device)?.observed_at;
              return Number.isFinite(at) ? `${retainedPoints[index] ? 'Last known reading' : 'Read'}: ${new Date(at * 1000).toLocaleString()}` : '';
            }),
            pointStyle: ctx => retainedPoints[ctx.dataIndex] ? 'triangle' : 'circle',
          } : {}),
          ...(capacityNotes.some(Boolean) ? {
            capacityNotes,
            pointStyle: ctx => capacityNotes[ctx.dataIndex] ? 'triangle' : 'circle',
          } : {}),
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
    } else if (metric === 'temps' || metric === 'fans' || metric === 'power' || metric === 'voltage') {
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
      // A voltage series with no number anywhere in the range (a status flag
      // recorded before flags left history, a disabled slot) is an empty legend entry.
      if (metric === 'voltage') sensors = sensors.filter(key => sensorValues.some(v => Number.isFinite(v?.[key])));
      // Band traces first, max right after min: its fill targets the previous dataset.
      const BAND_ORDER = band ? ['min', 'max', 'median', 'mean'].map(s => `${band} ${s}`) : [];
      if (band) sensors = BAND_ORDER.filter(s => sensorNames.has(s)).concat(sensors.filter(s => !BAND_ORDER.includes(s)));
      const BAND_STYLE = band ? {
        [`${band} min`]: { borderDash: [4, 4], borderWidth: 1, pointRadius: 0 },
        [`${band} max`]: { borderDash: [4, 4], borderWidth: 1, pointRadius: 0, fill: '-1' },
        [`${band} mean`]: { borderDash: [2, 3], borderWidth: 1, pointRadius: 0 },
      } : {};
      const metadata = ['fans', 'voltage'].includes(metric)
        ? Object.fromEntries(records.flatMap(r => Object.entries(r[metric === 'fans' ? 'fan_labels' : 'voltage_labels'] || {}))) : {};
      const legacyLabels = historySensorLabels(sensors, metadata);
      const displayLabels = sensors.map((key, i) => {
        const row = descriptors.get(key);
        return row && !row.legacy ? measurementDisplayLabel(row)
          : legacyLabels[i] + (row?.legacy && hasIdentified ? ' (legacy)' : '');
      });
      datasets = sensors.map((sensor, i) => {
        const data = sensorValues.map(v => v?.[sensor] ?? null);
        const color = band && sensor.startsWith(band + ' ') ? colors[0] : colors[i % colors.length];
        const retainedPoints = sensorDetails.length ? sensorDetails.map(rows => rows.get(sensor)?.retained === true) : null;
        return {
          label: displayLabels[i],
          sensorKey: sensor,
          sensorDetail: descriptors.get(sensor),
          ...(sensorDetails.length ? {
            ...(metric === 'voltage' ? { decimals: 3 } : {}), retainedPoints,
            sensorNotes: sensorDetails.map(rows => {
              const row = rows.get(sensor);
              if (row?.aggregate) return [row.retained ? 'Includes cached readings' : '',
                Number.isFinite(row.observed_at) ? `Oldest contributing reading: ${new Date(row.observed_at * 1000).toLocaleString()}` : '',
              ].filter(Boolean).join('\n');
              return Number.isFinite(row?.observed_at)
                ? `${row.retained ? 'Last known reading' : 'Read'}: ${new Date(row.observed_at * 1000).toLocaleString()}` : '';
            }),
            pointStyle: ctx => retainedPoints[ctx.dataIndex] ? 'triangle' : 'circle',
          } : {}),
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
      legend: { display: showLegend && metric !== 'containers', position: 'top', labels: { color: CHART_TICK.color, boxWidth: 12 } },
      tooltip: {
        filter: (item) => item.parsed.y != null,
        callbacks: {
          title: (ctx) => new Date(ctx[0].parsed.x).toLocaleString(),
          label: (ctx) => `${ctx.dataset.label}: ${ctx.parsed.y.toFixed(ctx.dataset.decimals ?? (ctx.dataset.unitSuffix ? 0 : selectedField?.decimals ?? 1))}${ctx.dataset.unitSuffix ?? displayUnit}`,
          afterLabel: (ctx) => {
            const notes = [];
            if (ctx.dataset.capacityNotes?.[ctx.dataIndex]) notes.push(ctx.dataset.capacityNotes[ctx.dataIndex]);
            if (ctx.dataset.sensorNotes?.[ctx.dataIndex]) notes.push(ctx.dataset.sensorNotes[ctx.dataIndex]);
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
        min: metricInfo.seriesDict || metric === 'voltage' ? undefined : 0, stacked: false,
        ticks: { ...CHART_TICK, callback: axisNumber },
        title: { display: !!displayUnit.trim(), text: displayUnit.trim(), color: CHART_TICK.color, font: { size: Math.max(10, CHART_FONT_SIZE - 4) }, padding: 0 },
        afterDataLimits: scale => {
          // Choose round ticks in the display unit; data and tooltips keep theirs.
          // Re-evaluate when the range or visible series changes.
          const unit = displayUnit.trim();
          const base = unit === 'GiB' ? 1024 : unit === 'GB' ? 1000 : 0;
          const divisor = base && scale.max > 2 * base ? base : 1;
          // Aim for six intervals, using the usual 1/2/5 steps. Chart.js can
          // skip labels on short charts, and still positions ticks in GiB/GB.
          let stepSize;
          if (divisor !== 1) {
            const target = ((scale.max - scale.min) || Math.abs(scale.max)) / divisor / 6;
            const magnitude = 10 ** Math.floor(Math.log10(target));
            stepSize = [1, 2, 5, 10].find(n => n * magnitude >= target) * magnitude * divisor;
          }
          scale.options.ticks.stepSize = stepSize;
          scale.options.title.text = divisor === 1 ? unit : unit === 'GiB' ? 'TiB' : 'TB';
          scale.options.ticks.callback = divisor === 1 ? axisNumber
            : (value, i, ticks) => axisNumber(value / divisor, i,
              ticks.map(tick => ({ value: tick.value / divisor })));
        },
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
    if (ds.type !== 'bar' && !ds.segment) ds.segment = {
      borderColor: skipGap, backgroundColor: skipGap,
      ...(ds.capacityNotes || ds.retainedPoints ? { borderDash: ctx => {
        const retained = ds.capacityNotes || ds.retainedPoints;
        return retained[ctx.p0DataIndex] || retained[ctx.p1DataIndex] ? [5, 5] : undefined;
      } } : {}),
    };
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

// Create a history card for a metric. `saved`: the settings this browser kept
// for a card it reopens (restoreHistoryCards), which also goes back to its place.
async function createHistoryCard(metric, hours = defaultHistoryHours, saved = null, placement = {}) {
  const id = placement.id || metric;
  // Check if card already exists
  if (historyCards.has(id)) {
    // Just update the data
    await loadHistoryData(id, hours);
    return;
  }

  const metricInfo = HISTORY_METRICS[metric];
  if (!metricInfo || !historyMetricAvailable(metric)) return;
  const fields = metricInfo.fieldSelect?.filter(field => !field.requires || historyMetricAvailable(field.requires));

  const cardId = `history-${id}`;
  const canvasId = `chart-${cardId}`;

  // Create card element
  const card = document.createElement('div');
  card.className = 'card card-full-width history-card loading';
  card.dataset.historyMetric = metric;
  card.dataset.historyInstance = id;
  card.dataset.historyId = cardId;
  const after = placement.after ? cardKey(placement.after) : saved?.after;
  if (normalizeCardOrder([after])[0]?.startsWith('history:') && after !== `history:${id}`) card.dataset.historyAfter = after;
  card.dataset.help = (metricInfo.help || 'Missing readings remain gaps. Use the legend to select traces.')
    + (metricInfo.grid ? '' : ' Data is recorded periodically. Use POST /api/history/record to trigger a manual recording.');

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
        <select class="field-select" title="Which stat to draw">${fields.map(f =>
          `<option value="${escapeHtml(f.key)}">${escapeHtml(f.label)}</option>`).join('')}</select>` : '';
  // Trace selection: "none" then a legend click is the quick way to look at one trace.
  const traceButtons = metricInfo.grid ? '' : `
        <button class="trace-btn" data-traces="none" title="Hide every trace (click a legend entry to show one)">none</button>
        <button class="trace-btn" data-traces="all" title="Show every trace">all</button>`;

  card.innerHTML = `
    <div class="card-header">
      <h2 tabindex="-1">${escapeHtml(metricInfo.name)} History</h2>
      <div class="history-controls">
        ${rangeToggles}${unitToggle}${modeToggle}${fieldSelect}<button type="button" class="history-add-view-btn" title="Add another history view" aria-label="Add view">+ view</button>${traceButtons}<label class="history-range-label">hours:</label>
        <input type="number" class="history-range-input" data-metric="${metric}"
               value="${hours}" min="0.1" step="any" max="8760" list="${datalistId}" title="Time range in hours">
        <datalist id="${datalistId}">${presetOptions}</datalist>
        <button class="history-refresh-btn" title="Refresh">
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 2.5v4h-4"/><path d="M2.5 13.5v-4h4"/><path d="M3.5 6a5.5 5.5 0 0 1 9.2-1.5l.8 1"/><path d="M12.5 10a5.5 5.5 0 0 1-9.2 1.5l-.8-1"/></svg>
        </button>
        <button class="history-close-btn" title="Close">×</button>
      </div>
    </div>
    ${metric === 'containers' ? '<div class="container-history-legend" role="group" aria-label="Container traces" hidden></div>' : ''}
    <div class="chart-container history-chart-container${metricInfo.grid ? ' history-grid-container' : ''}">
      ${metricInfo.grid ? '' : `<canvas id="${canvasId}"></canvas>`}
    </div>
  `;

  // Append to grid
  document.querySelector('.grid').appendChild(card);

  registerHistoryCard(card);

  // Set up event listeners
  card.querySelector('.history-close-btn').addEventListener('click', () => {
    removeHistoryCard(id, true);
    saveHistoryCards();
  });

  card.querySelector('.history-refresh-btn').addEventListener('click', () => refreshHistoryCard(id));

  // Debounced input handler for custom time range
  // Create entry early so we can store debounce timer for cleanup.
  // loadSeq: monotonic per-card counter; loadHistoryData drops any response
  // that is no longer the newest request for this card (see there).
  // unitType: 'percent' | 'gb' for hasUnitToggle metrics, the selected field's key for fieldSelect ones.
  const entry = { id, metric, card, chart: null, debounceTimer: null, unitType: fields ? fields[0].key : 'percent', mode: '', loadSeq: 0 };
  historyCards.set(id, entry);
  card.querySelector('.history-add-view-btn').addEventListener('click', event => {
    const views = historyViewOptions(metric);
    if (views.length === 1) { addHistoryView(id, views[0]); return; }
    createDropdownPicker(event.currentTarget, {
      options: views.map((view, index) => ({ value: index, label: view.label })),
      // Selecting the current view is useful too: compare two time ranges.
      onSelect: index => addHistoryView(id, views[index]),
    });
  });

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
    saveHistoryCards();
    await loadHistoryData(id, clampedValue);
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
      toggle.addEventListener('change', () => { applyHistoryRangeVisibility(entry); saveHistoryCards(); });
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
      updateHistoryViewTitle(entry);
      saveHistoryCards();
      // loadHistoryData reads entry.unitType when it rebuilds the chart.
      const hours = parseFloat(card.querySelector('.history-range-input').value) || defaultHistoryHours;
      await loadHistoryData(id, hours);
    });
  }

  if (metricInfo.fieldSelect) {
    card.querySelector('.field-select').addEventListener('change', async (e) => {
      entry.unitType = e.target.value;
      updateHistoryViewTitle(entry);
      saveHistoryCards();
      const hours = parseFloat(card.querySelector('.history-range-input').value) || defaultHistoryHours;
      await loadHistoryData(id, hours);
    });
  }

  if (metricInfo.modeToggle) {
    const modeBtn = card.querySelector('.mode-toggle-btn');
    modeBtn.addEventListener('click', async () => {
      entry.mode = entry.mode ? '' : metricInfo.modeToggle.mode;
      updateHistoryViewTitle(entry);
      modeBtn.classList.toggle('active', !!entry.mode);
      saveHistoryCards();
      const hours = parseFloat(rangeInput.value) || defaultHistoryHours;
      await loadHistoryData(id, hours);
    });
  }

  card.querySelectorAll('.trace-btn').forEach(btn => btn.addEventListener('click', () => {
    if (!entry.chart) return;
    const show = btn.dataset.traces === 'all';
    entry.chart.data.datasets.forEach((_, i) => entry.chart.setDatasetVisibility(i, show));
    card.querySelectorAll('.range-toggle input').forEach(cb => { cb.checked = show; });
    applyHistoryRangeVisibility(entry);
    saveHistoryCards();

  }));

  if (saved) {
    if (metricInfo.hasUnitToggle && saved.unit === 'gb') {
      const unitBtn = card.querySelector('.unit-toggle-btn');
      unitBtn.dataset.unit = 'gb';
      unitBtn.textContent = metricInfo.altUnit.trim();
      entry.unitType = 'gb';
    }
    if (fields?.some(f => f.key === saved.unit)) {
      card.querySelector('.field-select').value = saved.unit;
      entry.unitType = saved.unit;
    }
    if (metricInfo.modeToggle && saved.mode === metricInfo.modeToggle.mode) {
      entry.mode = saved.mode;
      card.querySelector('.mode-toggle-btn').classList.add('active');
    }
    ['min', 'max'].forEach(range => {
      const box = card.querySelector(`.range-toggle input[data-range="${range}"]`);
      if (box && typeof saved[range] === 'boolean') box.checked = saved[range];
    });
  }
  placeCardBySavedOrder(card);
  updateHistoryViewTitle(entry);
  saveHistoryCards();
  updateHistoryButtons();

  // Initial load. Marking the button active here (not inside loadHistoryData)
  // keeps it tied to "card exists", which removeHistoryCard undoes.
  await loadHistoryData(id, hours);
  if (historyCards.get(id) !== entry) return;   // closed while the first fetch was in flight
  card.classList.remove('loading');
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
  renderContainerHistoryLegend(entry);
}

// A canvas legend clips large inventories. Keep every container selectable in
// a bounded, keyboard-accessible list without taking height from the plot.
function renderContainerHistoryLegend(entry) {
  if (entry.card.dataset.historyMetric !== 'containers') return;
  const legend = entry.card.querySelector('.container-history-legend');
  if (!legend) return;
  const chart = entry.chart;
  const scroll = legend.scrollTop;
  const focusedKey = legend.contains(document.activeElement) ? document.activeElement.dataset.traceKey : null;
  legend.replaceChildren();
  legend.hidden = !chart?.data.datasets.length;
  if (!chart) return;
  chart.data.datasets.forEach((dataset, i) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.dataset.traceKey = dataset.sensorKey ?? dataset.label;
    button.setAttribute('aria-pressed', String(chart.isDatasetVisible(i)));
    const swatch = document.createElement('span');
    swatch.className = 'history-trace-swatch';
    swatch.style.borderColor = dataset.borderColor;
    swatch.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = dataset.label;
    button.append(swatch, label);
    button.addEventListener('click', () => {
      chart.setDatasetVisibility(i, !chart.isDatasetVisible(i));
      chart.update();
      button.setAttribute('aria-pressed', String(chart.isDatasetVisible(i)));
    });
    legend.appendChild(button);
    if (focusedKey === button.dataset.traceKey) button.focus({ preventScroll: true });
  });
  legend.scrollTop = scroll;
}

// A successful SMART read is evidence of an awake drive even when smartctl
// doesn't report a power mode. standby:false alone is only a schema default.
function drivePowerState(d) {
  if (d.health_status !== 'ok' || d.collector_only || d.error) return 'Unknown';
  const mode = String(d.power_mode || '').trim().toUpperCase();
  if (d.standby === true || /^(STANDBY|SLEEP)/.test(mode)) return 'Asleep';
  // EPC drives report IDLE_A/B/C, IDLE_C BY TIMER, ACTIVE_NV_* and so on.
  if (/^(ACTIVE|IDLE)/.test(mode)) return 'Awake';
  if (!mode && !d.smart_retained && Number.isFinite(d.smart_observed_at) && d.smart_observed_at > 0) return 'Awake';
  return 'Unknown';
}

function drivePowerGridData(data, hours) {
  const now = Number.isFinite(data.now) ? data.now : Date.now() / 1000;
  const cutoff = Number.isFinite(data.cutoff) ? data.cutoff : now - hours * 3600;
  const span = Math.max(1, now - cutoff);
  // The collector runs every 15 min plus drift and run time; 15-min cells would
  // leave regular empty cells on a healthy drive.
  const count = Math.min(240, Math.max(1, Math.ceil(span / 1800)));
  const bucket = span / count;
  const targets = Object.create(null), seen = new Map();
  const records = [...data.records].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  for (const record of records) {
    const recorded = Date.parse(record.timestamp) / 1000;
    if (!Number.isFinite(recorded) || recorded < cutoff || recorded > now) continue;
    for (const d of record.physical_drives || []) {
      if (!d.id) continue; // Device names alone cannot establish continuity.
      const row = targets[d.id] ||= { name: '', buckets: Array.from({ length: count }, () => []), latest: null };
      row.name = d.name || d.device || d.id;
      const observed = d.observed_at;
      const validTime = Number.isFinite(observed) && observed > 0 && observed <= recorded;
      const state = validTime ? drivePowerState(d) : 'Unknown';
      // Unknown describes this history sample. Known states belong only to the
      // collector observation, never every later copy of that observation.
      const at = state === 'Unknown' ? recorded : observed;
      if (at < cutoff || at > now) continue;
      const key = JSON.stringify([d.id, at, state]);
      if (seen.has(key)) continue;
      seen.set(key, true);
      const sample = { at, state };
      row.buckets[Math.min(count - 1, Math.floor((at - cutoff) / bucket))].push(sample);
      if (!row.latest || at >= row.latest.at) row.latest = sample;
    }
  }
  return { start: cutoff, cutoff, now, count, bucket_sec: bucket, targets };
}

function drivePowerGridHTML(d, hours, width) {
  const colors = { Awake: 'var(--color-success)', Asleep: 'var(--color-download)', Unknown: 'var(--bg-bar)' };
  const grid = stateHistoryGridHTML(d, hours, width, id => {
    const row = d.targets[id];
    const cells = row.buckets.map((samples, i) => {
      const states = [...new Set(samples.map(s => s.state))];
      const cls = states.length > 1 ? 'svc-cell-mixed' : states[0] === 'Awake' ? 'svc-cell-up' : states[0] === 'Asleep' ? 'svc-cell-asleep' : 'svc-cell-none';
      const stops = states.flatMap((state, j) => [`${colors[state]} ${j / states.length * 100}%`, `${colors[state]} ${(j + 1) / states.length * 100}%`]);
      const style = states.length > 1 ? ` style="background:linear-gradient(to bottom,${stops.join(',')})"` : '';
      // Keep long-range hover text bounded while preserving every state's count
      // and observation range. The bands indicate presence, not time asleep.
      const details = states.length ? states.map(state => {
        const times = samples.filter(s => s.state === state).map(s => s.at);
        const first = Math.min(...times), last = Math.max(...times);
        return `${state} observed ${historyObservationTime(first, 1)}` +
          (times.length > 1 ? ` to ${historyObservationTime(last, 1)} (${times.length} observations)` : '');
      }).join('; ') : 'Unknown: no observation';
      const title = `${row.name} (${id}), ${historyObservationTime(d.start + i * d.bucket_sec, d.bucket_sec)}: ${details}`;
      return `<span class="svc-cell ${cls}"${style} title="${escapeHtml(title)}"></span>`;
    }).join('');
    return { cells, summary: { text: row.latest?.state || 'Unknown', title: row.latest ? `Last observation in range: ${historyObservationTime(row.latest.at, 1)}` : 'No observation in range' },
      label: `<span class="svc-label" title="${escapeHtml(id)}">${escapeHtml(row.name)}</span>` };
  }, 'No drive observations in this time range');
  const legend = Object.entries(colors).map(([state, color]) => `<span class="drive-state-key"><i style="background:${color}"></i>${state}</span>`).join(' ');
  return grid + `<div class="hw-note">${legend}</div>`;
}

function renderHistoryGrid(entry, box, render) {
  entry.renderGrid = () => {
    entry.gridWidth = box.clientWidth;
    box.innerHTML = render(box.clientWidth - HISTORY_AXIS_WIDTH - HISTORY_PLOT_INSET);
  };
  entry.renderGrid();
  if (!entry.gridObserver && typeof ResizeObserver !== 'undefined') {
    entry.gridObserver = new ResizeObserver(() => {
      if (box.clientWidth !== entry.gridWidth) entry.renderGrid?.();
    });
    entry.gridObserver.observe(box);
  }
  entry.hasGrid = true;
}

// Load/refresh history data for an existing card. This is the ONLY place a
// history chart is created or destroyed, so the staleness gate below covers
// every path (initial load, hours input, unit toggle, refresh).
function containerHistoryTooLarge(records, field) {
  const ids = new Set();
  for (const record of records) {
    for (const row of extractHistoryValue(record, 'containers', field)) {
      if (row.id && Number.isFinite(row[field])) ids.add(row.id);
    }
    if (ids.size > 100 || ids.size * records.length > 1000000) return true;
  }
  return false;
}

async function loadHistoryData(id, hours, data, force = false) {
  const entry = historyCards.get(id);
  if (!entry) return;
  const metric = entry.metric;
  const mySeq = ++entry.loadSeq;

  // Custom history cards have their own endpoints and no numeric chart: fetch, then
  // replace the markup, under the same stale-response gate as below.
  const gridUrl = HISTORY_METRICS[metric].grid;
  if (gridUrl) {
    const [grid, current] = await Promise.all([
      safeFetch(`${gridUrl}?hours=${encodeURIComponent(hours)}`, null, 30000),
      metric === 'alarms' ? safeFetch('/api/alarms', null, 30000) : null,
    ]);
    if (historyCards.get(id) !== entry || entry.loadSeq !== mySeq) return;
    if (grid.ok && grid.data) entry.card.dataset.refreshedAt = Date.now();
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
      renderHistoryGrid(entry, box, width => servicesGridHTML(grid.data, hours, width));
    } else if (entry.hasGrid) {
      showError(`History refresh failed (${grid.errorType || 'error'}) — showing last data`);
    } else {
      box.innerHTML = historyErrorHTML(grid.errorType);
    }
    return;
  }

  if (!data) data = await fetchHistoryData(hours, { force, field: HISTORY_METRICS[metric].sideField || null });

  // Stale-response gate. Requests for one card can resolve out of order (a
  // 720 h fetch is slower than the 1 h fetch typed after it), and a load that
  // started before the card was closed/reopened must not touch the new card.
  // A per-`hours` counter cannot express this — each request is the newest for
  // its own range — so the counter is per card.
  if (historyCards.get(id) !== entry || entry.loadSeq !== mySeq) return;

  // Transient fetch failure: keep the existing chart (don't flash an error box
  // over good data on a periodic refresh) and just toast; only show the error
  // box when there's no chart to preserve.
  if (!data.ok) {
    if (entry.chart || entry.hasGrid) {
      showError(`History refresh failed (${data.errorType || 'error'}) — showing last data`);
    } else {
      entry.card.querySelector('.chart-container').innerHTML = historyErrorHTML(data.errorType);
    }
    return;
  }

  entry.card.dataset.refreshedAt = Date.now();

  const driveGrid = metric === 'physical-drives' && entry.unitType === 'power_state';
  const box = entry.card.querySelector('.chart-container');
  if (metric === 'physical-drives') {
    box.classList.toggle('history-grid-container', driveGrid);
    entry.card.querySelectorAll('.trace-btn').forEach(button => { button.hidden = driveGrid; });
  }
  if (driveGrid) {
    if (entry.chart) entry.chart.destroy();
    entry.chart = null;
    const grid = drivePowerGridData(data, hours);
    renderHistoryGrid(entry, box, width => drivePowerGridHTML(grid, hours, width));
    return;
  }
  entry.gridObserver?.disconnect();
  entry.gridObserver = null;
  entry.renderGrid = null;
  entry.hasGrid = false;

  // Trace selections intentionally live only in the current chart. A sensor
  // that leaves the range returns with default visibility; an empty range resets
  // all selections. Avoid a separate cache for sensors absent from the chart.
  if (data.records.length === 0) {
    entry.card.querySelector('.chart-container').innerHTML = `
      <div class="no-history-data">
        <p>No history data for this time range</p>
      </div>
    `;
    if (entry.chart) {
      entry.chart.destroy();
      entry.chart = null;
    }
    renderContainerHistoryLegend(entry);
    return;
  }

  if (metric === 'containers' && containerHistoryTooLarge(data.records, entry.unitType || 'cpu_percent')) {
    if (entry.chart) entry.chart.destroy();
    entry.chart = null;
    box.innerHTML = '<div class="no-history-data"><p>Too many container instances for this range. Choose fewer hours.</p></div>';
    renderContainerHistoryLegend(entry);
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
    renderContainerHistoryLegend(entry);
  }

  // Restore min/max toggle state. The rebuilt chart starts from the metric's
  // config default (metrics with showMinMaxByDefault start VISIBLE), so this
  // must run unconditionally — gating it on "a box is checked" let an
  // unchecked-by-the-user band reappear on every refresh.
  applyHistoryRangeVisibility(entry);

}

// Remove a history card
function removeHistoryCard(id, forget = true) {
  const entry = historyCards.get(id);
  if (entry) {
    // Clear pending debounce timer to prevent memory leak
    if (entry.debounceTimer) clearTimeout(entry.debounceTimer);
    if (entry.chart) entry.chart.destroy();
    entry.gridObserver?.disconnect();
    entry.card.remove();
    historyCards.delete(id);
    if (forget && id.includes('~')) forgetHistoryView(id);
    // Last card closed → drop the shared cache so a later "show" refetches.
    // In-flight fetches go too, so a card reopened meanwhile starts a fresh
    // fetch that is cached, instead of joining one whose result is discarded.
    if (historyCards.size === 0) { historyCache.clear(); historyFetchInflight.clear(); }

    // Remove active state from history button
    updateHistoryButtons();
    globalThis.applyCardOrder?.();
  }
}

// Only explicit removal of an extra view forgets its local layout. A plugin
// temporarily disappearing retains every saved view and its position.
function forgetHistoryView(id) {
  const key = `history:${id}`;
  globalThis.forgetCardOrder?.(key);
  delete cardWidthChoices[key];
  lsSet('cardWidths', JSON.stringify(cardWidthChoices));
  setPanelOpen(`info:${key}`, false);
  const saved = savedHistoryCards();
  delete saved[id];
  for (const settings of Object.values(saved)) if (settings.after === key) delete settings.after;
  for (const entry of historyCards.values()) if (entry.card.dataset.historyAfter === key) delete entry.card.dataset.historyAfter;
  lsSet('historyCards', JSON.stringify(saved));
}

// Show history for all metrics
function showAllHistory() {
  // Current inventory guides automatic selection, never access to old history.
  const metrics = Object.keys(HISTORY_METRICS).filter(historyMetricAvailable)
    .filter(metric => !['zfs', 'zfs-snapshots'].includes(metric) || getCache('storageHealth')?.zfs?.status !== 'absent');
  metrics.forEach(metric => {
    if (![...historyCards.values()].some(entry => entry.metric === metric)) {
      createHistoryCard(metric);
    }
  });
}

// Hide all history cards
function hideAllHistory() {
  const ids = Array.from(historyCards.keys());
  ids.forEach(id => {
    removeHistoryCard(id, true);
  });
  saveHistoryCards();
}

// The open history cards and their settings, so a reload reopens them (their
// explicit drag order is in cardOrder; extra views may keep an `after` anchor).
// Saved at every open, close and change of setting;
// not by removeHistoryCard alone, which also runs when a plugin card goes away.
function savedHistoryCards() {
  try {
    const saved = JSON.parse(lsGet('historyCards'));
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return {};
    // Old saves used the metric as the key. Keep that ID so their position,
    // width and Info state survive; extra views explicitly store their metric.
    return Object.fromEntries(Object.entries(saved).flatMap(([id, value]) => {
      const settings = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
      const metric = settings.metric ?? id;
      if (typeof metric !== 'string' || !/^[a-z0-9][a-z0-9_.-]*$/.test(metric)) return [];
      if (id !== metric && !(id.startsWith(metric + '~') && /^[a-z0-9-]+$/.test(id.slice(metric.length + 1)))) return [];
      const clean = { ...settings, metric };
      if (!normalizeCardOrder([clean.after])[0]?.startsWith('history:') || clean.after === `history:${id}`) delete clean.after;
      return [[id, clean]];
    }));
  } catch (e) {
    return {};
  }
}

function historyCardShowable(metric) {
  return Object.hasOwn(HISTORY_METRICS, metric) && historyMetricAvailable(metric);
}

function saveHistoryCards() {
  const out = {};
  // A saved card this page cannot show yet (a plugin card still to arrive) stays saved.
  for (const [id, saved] of Object.entries(savedHistoryCards())) {
    if (!historyCards.has(id) && !historyCardShowable(saved.metric)) out[id] = saved;
  }
  for (const [id, entry] of historyCards) {
    out[id] = historyViewSettings(entry);
  }
  lsSet('historyCards', JSON.stringify(out));
}

// Reopen the saved history cards. Runs once config and endpoints are known, and
// again whenever plugin cards arrive (their history metrics exist only then).
function restoreHistoryCards() {
  const saved = savedHistoryCards();
  // A single-card tab (?card=history:<id>) opens just that view, with defaults
  // where this browser never saved it, so the link works anywhere.
  const soloId = SOLO_CARD?.startsWith('history:') ? SOLO_CARD.slice('history:'.length) : null;
  if (soloId && !Object.hasOwn(saved, soloId)) saved[soloId] = { metric: soloId.split('~')[0] };
  for (const [id, settings] of Object.entries(saved)) {
    if (SOLO_CARD && id !== soloId) continue;
    const metric = settings.metric;
    if (historyCards.has(id) || !historyCardShowable(metric)) continue;
    const hours = Number.isFinite(settings.hours) ? Math.min(Math.max(settings.hours, 0.1), 8760) : defaultHistoryHours;
    createHistoryCard(metric, hours, settings, { id });
  }
}

function historyViewSettings(entry) {
  const settings = {
    metric: entry.metric,
    hours: parseFloat(entry.card.querySelector('.history-range-input')?.value) || defaultHistoryHours,
    unit: entry.unitType, mode: entry.mode,
    ...(entry.card.dataset?.historyAfter ? { after: entry.card.dataset.historyAfter } : {}),
  };
  ['min', 'max'].forEach(range => {
    const box = entry.card.querySelector(`.range-toggle input[data-range="${range}"]`);
    if (box) settings[range] = box.checked;
  });
  return settings;
}

function historyViewOptions(metric) {
  const info = HISTORY_METRICS[metric];
  if (info.fieldSelect) return info.fieldSelect
    .filter(field => !field.requires || historyMetricAvailable(field.requires))
    .map(field => ({ label: field.label, unit: field.key, mode: '' }));
  if (info.hasUnitToggle) return [
    { label: 'Percent (%)', unit: 'percent', mode: '' },
    { label: info.altUnit.trim(), unit: 'gb', mode: '' },
  ];
  if (info.modeToggle) return [
    { label: 'Individual sensors', unit: 'percent', mode: '' },
    { label: 'Range across sensors', unit: 'percent', mode: info.modeToggle.mode },
  ];
  return [{ label: info.name, unit: 'percent', mode: '' }];
}

function updateHistoryViewTitle(entry) {
  const info = HISTORY_METRICS[entry.metric], views = historyViewOptions(entry.metric);
  const view = views.find(v => v.unit === entry.unitType && v.mode === entry.mode);
  const title = `${info.name} History${views.length > 1 && view ? ' · ' + view.label : ''}`;
  entry.card.querySelector('h2').textContent = title;
  entry.card.querySelector('.history-close-btn').setAttribute('aria-label', `Close ${title}`);
  entry.card.querySelector('.history-add-view-btn')?.setAttribute('aria-label', `Add view of ${title}`);
  entry.card.querySelector('.history-refresh-btn')?.setAttribute('aria-label', `Refresh ${title}`);
  const infoButton = entry.card.querySelector('.card-info-btn');
  infoButton.title = `About ${title}`;
  infoButton.setAttribute('aria-label', infoButton.title);
}

let historyViewSequence = 0;
function addHistoryView(sourceId, view) {
  const source = historyCards.get(sourceId);
  if (!source || !view || !historyCardShowable(source.metric)) return;
  let id;
  do { id = `${source.metric}~${Date.now().toString(36)}-${++historyViewSequence}`; }
  while (historyCards.has(id) || Object.hasOwn(savedHistoryCards(), id));
  const settings = { ...historyViewSettings(source), unit: view.unit, mode: view.mode };
  const sourceWidth = cardWidthChoices[cardKey(source.card)];
  cardWidthChoices[`history:${id}`] = typeof sourceWidth === 'boolean' ? sourceWidth : source.card.classList.contains('card-full-width');
  lsSet('cardWidths', JSON.stringify(cardWidthChoices));
  const created = createHistoryCard(source.metric, settings.hours, settings, { id, after: source.card });
  const card = historyCards.get(id)?.card;
  card?.querySelector('h2').focus({ preventScroll: true });
  card?.scrollIntoView({ block: 'nearest' });
  return created.then(() => historyCards.get(id));
}

function updateHistoryButtons() {
  const openMetrics = new Set([...historyCards.values()].map(entry => entry.metric));
  document.querySelectorAll('button[data-history-metric]').forEach(button => {
    button.classList.toggle('active', openMetrics.has(button.dataset.historyMetric));
  });
}

function openCardHistory(button) {
  const metric = button.dataset.historyMetric;
  if (!historyMetricAvailable(metric)) return;
  const existing = [...historyCards.values()].find(entry => entry.metric === metric);
  if (existing) {
    existing.card.querySelector('h2').focus({ preventScroll: true });
    existing.card.scrollIntoView({ block: 'nearest' });
    return;
  }
  // Alarm browsing reads its existing log; it must not trigger metric recording.
  if (metric !== 'alarms') fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));

  createHistoryCard(metric);
}

// Set up history button handlers (event delegation)
document.querySelector('.grid').addEventListener('click', (e) => {
  const historyBtn = e.target.closest('button[data-history-metric]');
  if (historyBtn) openCardHistory(historyBtn);
});

// Set up global history controls
document.getElementById('show-all-history-btn')?.addEventListener('click', () => {
  // Fire-and-forget: record current data (server rate-limits to 1/min)
  fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));
  showAllHistory();
});
document.getElementById('hide-all-history-btn')?.addEventListener('click', hideAllHistory);
async function refreshHistoryCard(id) {
  const entry = historyCards.get(id);
  if (!entry) return;
  const button = entry.card.querySelector('.history-refresh-btn');
  // Like refreshAllHistory: clear an earlier failure mark, and show a new one.
  button.classList.remove('refresh-error');
  if (button.dataset.originalTitle) { button.title = button.dataset.originalTitle; delete button.dataset.originalTitle; }
  button.classList.add('refreshing');
  try {
    if (entry.metric !== 'alarms') fetch('/api/history/record', { method: 'POST' }).catch(e => console.warn('history record failed:', e));
    await loadHistoryData(id, historyViewSettings(entry).hours, undefined, true);
  } catch (err) {
    console.error('History refresh failed:', err);
    button.classList.add('refresh-error');
    // A hovered button's title has moved to data-tip (app.js): keep whichever holds it.
    button.dataset.originalTitle = button.title || button.dataset.tip || '';
    button.title = `Refresh failed: ${err.message || err}`;
  } finally {
    button.classList.remove('refreshing');
  }
}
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
    for (const [id, entry] of historyCards) {
      const metric = entry.metric;
      const hours = parseFloat(entry.card.querySelector('.history-range-input')?.value) || defaultHistoryHours;
      // A grid card fetches its own endpoint; it takes no part in the shared history fetch.
      if (HISTORY_METRICS[metric].grid) { gridLoads.push(loadHistoryData(id, hours)); continue; }
      const field = HISTORY_METRICS[metric].sideField || null;
      const key = `${field || ''}|${hours}`;
      if (!groups.has(key)) groups.set(key, { hours, field, cards: [] });
      groups.get(key).cards.push({ id, entry, loadSeq: ++entry.loadSeq });
    }
    await Promise.all([...groups.values()].map(async ({ hours, field, cards }) => {
      // Top the cached window up from the server (only records newer than it
      // holds), then redraw every card in the group from the one shared result.
      const data = await fetchHistoryData(hours, { force: true, field });
      // A reopened card or a newer load/Refresh owns its own result. Also skip
      // ranges edited while their debounced load is still pending.
      const current = cards.filter(({ id, entry, loadSeq }) =>
        historyCards.get(id) === entry && entry.loadSeq === loadSeq &&
        (parseFloat(entry.card.querySelector('.history-range-input')?.value) || defaultHistoryHours) === hours);
      await Promise.all(current.map(({ id }) => loadHistoryData(id, hours, data)));
    }));
    await Promise.all(gridLoads);
  } catch (err) {
    console.error('History refresh failed:', err);
    const msg = `Refresh failed: ${err.message || err}`;
    allBtns.forEach(b => { b.classList.add('refresh-error'); b.dataset.originalTitle = b.title || b.dataset.tip || ''; b.title = msg; });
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
      for (const [id, entry] of historyCards) {
        const input = entry.card.querySelector('.history-range-input');
        if (input) input.value = val;
        loadHistoryData(id, val);
      }
      saveHistoryCards();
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
