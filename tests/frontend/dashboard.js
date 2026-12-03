// Focused browser behavior checks using the actual application functions.
// Run with: node tests/frontend/dashboard.js (Node with built-in fetch; no dependencies).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '..', '..', 'static', name), 'utf8');
// app.js and the files split from it, joined in the page's load order.
const app = ['cards.js', 'processes.js', 'alarms.js', 'poll.js', 'history.js', 'app.js'].map(read).join('\n'), config = read('config.js'), charts = read('charts.js');
function between(source, start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert(a >= 0 && b > a, `source markers: ${start} -> ${end}`);
  return source.slice(a, b);
}
const plain = value => JSON.parse(JSON.stringify(value));
const evaluate = (context, source) => vm.runInContext(source, context);

// Preserve the DOM behavior relevant to GPU recovery: textContent destroys
// child elements, while the parent's dataset survives.
function makeDOM(ids) {
  const elements = new Map();
  class Element {
    constructor(id) {
      this.id = id;
      this.dataset = {};
      this.style = {};
      this.children = [];
      this.classList = { add() {}, remove() {}, toggle() {} };
    }
    clearChildren() {
      this.children.forEach(id => elements.delete(id));
      this.children = [];
    }
    set textContent(value) { this.clearChildren(); this.text = String(value); }
    get textContent() { return this.text || ''; }
    set innerHTML(value) {
      this.clearChildren();
      this.html = String(value);
      for (const match of value.matchAll(/id="([^"]+)"/g)) {
        this.children.push(match[1]);
        elements.set(match[1], new Element(match[1]));
      }
    }
    get innerHTML() { return this.html || ''; }
  }
  ids.forEach(id => elements.set(id, new Element(id)));
  return { elements, document: { getElementById: id => elements.get(id) || null, querySelector: () => null } };
}
const makeChart = () => ({ data: { datasets: [{ data: [] }, { data: [] }] }, options: { scales: { y: {}, y1: {} } }, update() {} });

function liveContext(ids) {
  const dom = makeDOM([...ids, 'voltage-card', 'voltage-value', 'voltage-readings']), statuses = {}, errors = [];
  dom.elements.get('voltage-card').style.display = 'none';
  const context = vm.createContext({
    ...dom, statuses, errors, historyLength: 3, pollInterval: 2000, dataCache: {},
    thresholds: { gpu_util_percent: 80, gpu_memory_percent: 80, temp_celsius: 60, ping_ms: 100 },
    GPU_COLORS: ['#123456'], getCssColor: () => '#123456', getCssNumber: (_, fallback) => fallback, withAlpha: (c, a) => c + a,
    getCoreColor: value => `cpu-${value}`, getMemoryColor: bytes => bytes ? `memory-${bytes}` : null,
    updateCardNoData: (id, ok) => { statuses[id] = ok; }, updateCardWarning() {}, panelOpen: () => false,
    console: { error: (...args) => errors.push(args.map(String).join(' ')) },
    performance: { now: () => 0 }, requestAnimationFrame: callback => callback(500),
    dashboardConfig: {}, escapeHtml: String,
    setHtml: (el, html) => { el.innerHTML = html; },
  });
  evaluate(context,
    between(charts, '// Data stores', '// Generate time labels') +
    between(charts, '// config.json temp_labels', 'function abbreviateGpuName') +
    between(config, 'function animateValue', '// GPU colors') +
    between(config, 'function getCache', '// The CPU core temperatures') +
    between(app, 'function fansHeader', '// Polling: the slow poll') +
    between(app, 'function renderDriveRates', '// Click-to-copy handler') +
    between(app, 'function guard', 'async function fetchDataOnce'));
  return context;
}

function testDeviceDiskActivity() {
  const context = liveContext(['disk-read-value', 'disk-write-value', 'disk-accounting-note', 'disk-status']);
  context.charts = { disk: makeChart(), diskDrives: makeChart() };
  context.updateDiskDrivesLegend = () => {};
  const drive = (id, device, name, read, write) => ({ id, device, name, read_mbps: read, write_mbps: write });
  const first = drive('wwid:A', 'sda', 'System', 1, 2);
  const second = drive('wwid:B', 'sdb', 'System', 3, 2);
  const snapshot = (drives, extra = {}) => ({ accounting_basis: 'whole_devices_v1', status: 'ok', issues: [],
    read_complete: true, write_complete: true, read_mbps: 4, write_mbps: 4, drives, ...extra });
  assert.equal(context.diskDisplayName({ device: 'sda' }), 'sda', 'legacy health rows need no normalized name');
  const tick = (drives, extra) => context.renderDiskActivity(snapshot(drives, extra));
  tick([first, second]);
  assert.equal(context.elements.get('disk-read-value').textContent, '4.00');
  assert.equal(context.elements.get('disk-write-value').textContent, '4.00', 'physical mirror writes count both members');
  assert.deepEqual(plain(evaluate(context, 'diskDriveNames')), ['System (sda)', 'System (sdb)']);
  const old = evaluate(context, 'history.diskDriveReads[0]');
  tick([{ ...first, name: 'Renamed' }, second]);
  assert.equal(evaluate(context, 'history.diskDriveReads[0]'), old, 'renaming preserves identity/history');
  tick([first, { ...second, read_mbps: null }], { status: 'partial', read_complete: false, read_mbps: null });
  assert.equal(context.elements.get('disk-read-value').textContent, '--');
  assert.equal(evaluate(context, 'history.diskRead.at(-1)'), null);
  assert.equal(evaluate(context, 'history.diskDriveReads[0].at(-1)'), 1);
  assert.equal(evaluate(context, 'history.diskDriveReads[1].at(-1)'), null);
  assert(context.elements.get('disk-accounting-note').textContent.startsWith('Partial'));
  assert(context.elements.get('disk-status').textContent.startsWith('Partial'), 'partial data remains visible outside Info');
  context.renderDiskActivity(null);
  assert.equal(context.statuses.disk, false);
  assert.equal(evaluate(context, 'history.diskWrite.at(-1)'), null);
  assert.equal(evaluate(context, 'history.diskDriveWrites[0].at(-1)'), null);
  tick([first], { read_mbps: 1, write_mbps: 2 });
  assert.equal(evaluate(context, 'history.diskDriveReads[0]'), old, 'another device disappearing preserves surviving history');
  assert.deepEqual(plain(evaluate(context, 'history.diskRead.slice(-2)')), [null, 1], 'total changes leave a gap');
  tick([{ ...first, id: 'wwid:replacement' }], { read_mbps: 1, write_mbps: 2 });
  assert.notEqual(evaluate(context, 'history.diskDriveReads[0]'), old, 'same device name does not join replacement hardware');
  tick([{ ...first, read_mbps: 0, write_mbps: 0 }], { read_mbps: 0, write_mbps: 0 });
  assert.equal(context.elements.get('disk-read-value').textContent, '0.00', 'measured idle is zero');
}

function testStorageCards() {
  const context = liveContext(['drive-health-content', 'drive-health-last-readings', 'drive-usage-card', 'drive-usage-content', 'drive-usage-details', 'zfs-content', 'zfs-card']);
  const critical = {}, warnings = {};
  Object.assign(context, {
    escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'),
    formatBytes: n => String(n) + ' bytes', getDriveUsageColor: () => 'green',
    setHtml: (el, html) => { el.innerHTML = html; }, hwSection: (title, rows) => rows.join(''),
    hwRow: (cls, text) => `<div class="${cls}">${context.escapeHtml(text)}</div>`,
    snapshotAgeText: () => 'observed recently', updateCacheDisplay() {},
    updateCardCritical: (id, value) => { critical[id] = value; },
    updateCardWarning: (id, value) => { warnings[id] = value; },
  });
  context.document.querySelector = selector => selector.includes('snapshot-time') ? { textContent: '' } : context.elements.get('zfs-card');
  evaluate(context, between(config, 'function formatAgeSeconds', 'function updateCacheDisplay'));
  evaluate(context, between(app, 'function renderDriveHealth', '// Click-to-copy handler') +
    between(app, 'function renderZfs', '// The process table: per-process'));
  const physical = { id: 'wwid:A', device: 'sda', name: 'Pool disk', size_bytes: 8000000000000,
    passed: true, health_status: 'ok', holds: ['ZFS pool tank'], self_tests: { last_long: { result: 'aborted' },
      age_powered_hours: 200, max_days: 7, overdue: true } };
  for (const [hours, tip] of [[0, '0.0 years · 0.0 ks'], [1, '0.0 years · 3.6 ks'],
    [9676, '1.1 years · 34.8 Ms'], [300000, '34.2 years · 1.1 Gs']]) {
    context.renderDriveHealth({ status: 'ok', physical_drives: [{ ...physical, power_on_hours: hours }] });
    assert(context.elements.get('drive-health-last-readings').innerHTML.includes(
      `class="drive-powered-on" title="Powered on: ${tip}">${hours} h</span>`), 'powered-on hours and scaled hover units, in Info');
  }
  for (const hours of [null, -1, NaN]) {
    context.renderDriveHealth({ status: 'ok', physical_drives: [{ ...physical, power_on_hours: hours }] });
    assert(!context.elements.get('drive-health-last-readings').innerHTML.includes('class="drive-powered-on"'), 'invalid powered-on counters stay absent');
  }
  evaluate(context, `liveDiskObservation = { drives: [{ id: 'wwid:A', read_mbps: 2, write_mbps: 3 }] };`);
  context.renderDriveHealth({ status: 'ok', physical_drives: [physical] });
  const physicalHtml = context.elements.get('drive-health-content').innerHTML;
  assert(context.elements.get('drive-health-last-readings').innerHTML.includes('ZFS pool tank') && !physicalHtml.includes('ZFS pool tank'), 'what a drive holds is in Info');
  context.renderDriveHealth({ status: 'ok', physical_drives: [{ ...physical, error: 'smartctl: read failed', grown_defect_list: 9, grown_defect_baseline: 2 }] });
  const faultTile = context.elements.get('drive-health-content').innerHTML;
  assert(faultTile.includes('<span class="text-bad">smartctl: read failed</span>') && faultTile.includes('+7 over baseline 2'),
    'a read error and defects past baseline stay on the tile, in red');
  assert(!context.elements.get('drive-health-last-readings').innerHTML.includes('over baseline'), 'and are not only in Info');
  const rateEl = context.elements.get('drive-rate-wwid%3AA');
  assert.equal(rateEl.innerHTML, context.ioRateHTML(2, 3));
  assert(rateEl.innerHTML.includes('class="color-read">↑2.00<') && rateEl.innerHTML.includes('class="color-write">↓3.00<'), 'Disk I/O colors');
  context.dataCache.storageHealth = { lastUpdate: Date.now() - 20000, data: { physical_drives: [physical] } };
  evaluate(context, `liveDiskObservation = { drives: [{ id: 'wwid:A', read_mbps: 4, write_mbps: 5 }] };`);
  context.renderDriveRates();
  assert.equal(rateEl.innerHTML, context.ioRateHTML(4, 5), 'rate updates do not depend on health cache freshness');
  assert.equal(context.elements.get('drive-health-content').innerHTML, faultTile, 'rate updates do not rebuild health details');
  evaluate(context, 'liveDiskObservation = null;');
  context.renderDriveRates();
  assert(rateEl.innerHTML.includes('↑--<') && rateEl.innerHTML.includes('↓--<'), 'failed observations do not leave old rates displayed');
  assert(physicalHtml.includes('overdue') && physicalHtml.includes('aborted'));
  assert(physicalHtml.includes('class="drive-test-panel" hidden'), 'test details start collapsed');
  context.elements.delete('drive-tests-wwid%3AA');
  context.panelOpen = key => key === 'drive-tests-wwid%3AA';
  context.renderDriveHealth({ status: 'ok', physical_drives: [physical] });
  assert(!context.elements.get('drive-health-content').innerHTML.includes('class="drive-test-panel" hidden'),
    'after a reload, the details this browser left open are open');
  context.panelOpen = () => false;
  context.dataCache.drives = { lastUpdate: Date.now(), data: [
    { id: 'fs:data', mnt_point: '/data', mounts: ['/data', '/alias'], fs_type: 'ext4', percent: 42, used: 42 * 1024**3, size: 100 * 1024**3 },
    { mnt_point: '/other', fs_type: 'ext4', percent: 91 },
  ] };
  const attached = { ...physical, holds: ['md0 -> /data', '/alias'], zfs_pools: ['tank'] };
  const capacity = { zfs: { status: 'ok', capacity_status: 'partial', pools: [{ id: 'zpool:tank', name: 'tank', percent: 70, used_bytes: 70 * 1024**3, size_bytes: 100 * 1024**3 }, { name: 'other', percent: 99 }] } };
  const bars = context.driveCapacityHTML(attached, capacity);
  assert(bars.includes('/data') && bars.includes('tank (pool)'));
  assert(bars.includes('42.0 / 100.0 GiB') && bars.includes('70.0 / 100.0 GiB'));
  assert.equal((bars.match(/class="drive-capacity"/g) || []).length, 2, 'mount aliases do not duplicate bars and unrelated storage is excluded');
  assert(!bars.includes('91.0%') && !bars.includes('99.0%'));
  for (const uncertainty of [{ collector_only: true }, { health_status: 'stale' }, { health_status: 'missing' }]) {
    const uncertainBars = context.driveCapacityHTML({ ...attached, ...uncertainty }, capacity);
    assert(uncertainBars.includes('42.0 / 100.0 GiB') && uncertainBars.includes('70.0 / 100.0 GiB'));
    assert(uncertainBars.includes('(unverified)') && uncertainBars.includes('Drive association unverified'));
  }
  assert.equal(context.driveCapacityHTML({ ...attached, passed: false }, capacity), bars, 'fresh membership remains valid when SMART fails');
  context.dataCache.drives.lastUpdate = 1;
  const staleCapacity = context.driveCapacityHTML(attached, { zfs: { ...capacity.zfs, status: 'stale' } });
  assert(staleCapacity.includes('42.0 / 100.0 GiB') && staleCapacity.includes('70.0 / 100.0 GiB'));
  assert(staleCapacity.includes('Capacity reading is stale.') && staleCapacity.includes('(stale)'));
  assert(!staleCapacity.includes('(unverified)'), 'a current association with an old reading is stale, not unverified');
  const big = { zfs: { status: 'ok', pools: [{ id: 'zpool:big', name: 'tank', percent: 50, used_bytes: 2 * 1024**4, size_bytes: 4 * 1024**4 }] } };
  assert(context.driveCapacityHTML({ ...attached, holds: [] }, big).includes('2.0 / 4.0 TiB'), 'pools of 1 TiB or more use TiB');
  assert.equal(context.driveCapacityHTML({ ...attached, holds: [], zfs_pools: [] }, capacity), '', 'no capacity is invented without an association');

  context.renderDriveHealth({ status: 'ok', physical_drives: [{ ...physical, self_tests: { last_long: null, last_successful_long: { result: 'passed' }, age_powered_hours: 200, max_days: 7, overdue: true } }] });
  assert(context.elements.get('drive-health-content').innerHTML.includes('Observed long test'));
  const smart = { id: 'smart:A', source: 'smart', metric: 'temps', label: 'sda', unit: 'C', value: 52, warning: 50, critical: 60 };
  const withTemperature = { ...physical, temperature_c: 52 };
  const renderTemperature = (measurements, drive = withTemperature) => {
    context.renderDriveHealth({ status: 'ok', physical_drives: [drive], measurements });
    return context.elements.get('drive-health-content').innerHTML;
  };
  assert(renderTemperature([smart]).includes('class="text-bad">52 °C'), 'physical card uses the SMART descriptor warning');
  assert(!renderTemperature([{ ...smart, warning: 60, critical: 65 }]).includes('class="text-bad">52 °C'), 'device-specific trip limits survive the physical projection');
  context.dashboardConfig.temp_thresholds = { 'smart:A': 55 };
  assert(!renderTemperature([smart]).includes('class="text-bad">52 °C'), 'physical card honors the same identity override as Temperatures');
  assert.equal(context.temperatureReading(smart).warning, 55);
  assert.equal(smart.warning, 50, 'display overrides never modify cached descriptors');
  context.dashboardConfig.temp_thresholds = {};
  assert(!renderTemperature([smart], { ...withTemperature, temperature_c: null }).includes('52 °C'), 'a replaced or stale drive cannot inherit the sensor temperature');
  assert(!renderTemperature([]).includes('52 °C'), 'an empty normalized source is authoritative');
  assert(renderTemperature(undefined).includes('class="text-bad">52 °C'), 'old-server fallback uses the same 50°C warning');
  const sleeping = { ...withTemperature, standby: true, smart_retained: true, passed: false,
    smart_observed_at: 1000, start_stop_count: 12, power_cycle_count: 0,
    self_tests: { ...physical.self_tests, in_progress: true, overdue: true } };
  const sleepHtml = renderTemperature([smart], sleeping);
  const sleepInfo = context.elements.get('drive-health-last-readings').innerHTML;
  assert(sleepHtml.includes('hw-pill-bad">FAILED</span>') && !sleepHtml.includes('>asleep</span>'), 'a failed drive stays red when it spins down');
  assert(!sleepHtml.includes('>test running</span>') && !sleepHtml.includes('>test overdue</span>'));
  const healthyAsleep = renderTemperature([smart], { ...sleeping, passed: true });
  assert(healthyAsleep.includes('>asleep</span>') && !healthyAsleep.includes('>test running</span>') && !healthyAsleep.includes('>test overdue</span>'));
  assert(renderTemperature([smart], { ...sleeping, passed: true, self_tests: { ...sleeping.self_tests, failed: true } })
    .includes('hw-pill-bad">test failed</span>'), 'a failed self-test stays red when the drive spins down');
  assert(!sleepHtml.includes('52 °C') && sleepHtml.includes('Was running'));
  assert(sleepHtml.includes('title="Asleep; Last SMART health check: FAILED; read '));
  assert(sleepInfo.includes('Last SMART health check: FAILED; read '));
  assert(sleepInfo.includes('Power-cycle count</dt><dd>0</dd>'));
  context.renderDriveHealth({ status: 'stale', physical_drives: [sleeping] });
  assert(context.elements.get('drive-health-content').innerHTML.includes('last observed: FAILED'));
  context.renderDriveHealth({ status: 'stale', physical_drives: [{ ...sleeping, passed: true }] });
  assert(context.elements.get('drive-health-content').innerHTML.includes('last observed asleep'));
  renderTemperature(undefined, { ...physical, standby: true, passed: null, observed_at: 1000 });
  assert(context.elements.get('drive-health-last-readings').innerHTML.includes('No previous health reading available'));
  context.renderDriveHealth({ status: 'missing', physical_drives: [{ ...physical, passed: null, health_status: 'missing', self_tests: null }] });
  assert(context.elements.get('drive-health-content').innerHTML.includes('health missing'), 'hardware remains visible without the root collector');
  context.renderDriveHealth({ status: 'missing', expected: true, physical_drives: [] });
  assert(warnings['drive-health'], 'an expected collector with no snapshot still warns');
  context.renderDriveHealth({ status: 'missing', expected: false, physical_drives: [{ ...physical, passed: null, health_status: 'missing', self_tests: null }] });
  assert.equal(warnings['drive-health'], 0, 'an unconfigured collector is neutral');
  context.renderDriveHealth({ status: 'stale', physical_drives: [{ ...physical, passed: false, health_status: 'stale' }] });
  assert(context.elements.get('drive-health-content').innerHTML.includes('last observed: FAILED'));
  assert(context.elements.get('drive-health-content').innerHTML.includes('Last observed test'));
  assert(!critical['drive-health'] && warnings['drive-health'], 'old evidence is visible without being a current verdict');
  context.renderDrives([{ id: 'zfs:1', name: '/library', mnt_point: '/library', fs_type: 'zfs', device_name: 'tank/library',
    used: 20, dataset_used_bytes: 30, usedbysnapshots_bytes: 10, free: 80, size: null, percent: null, read_mbps: 1, write_mbps: 2, io_status: 'ok' }]);
  const fsHtml = context.elements.get('drive-usage-content').innerHTML;
  const fsInfo = context.elements.get('drive-usage-details').innerHTML;
  assert(fsInfo.includes('20 bytes referenced') && fsInfo.includes('80 bytes available (shared with pool tank'), 'details are in Info');
  assert(!fsHtml.includes('referenced') && !fsHtml.includes('available'), 'not on the card');
  assert(!fsHtml.includes('--') && fsHtml.includes('↑1.00</span> <span class="color-write">↓2.00'), 'a ZFS dataset has no % of its own');
  assert(fsHtml.includes('30 bytes used · 10 bytes in snapshots'));
  context.renderDrives([{ name: '/', mnt_point: '/', percent: 20, read_mbps: null, write_mbps: null }]);
  assert(!context.elements.get('drive-usage-content').innerHTML.includes('color-read'), 'unknown filesystem I/O is omitted');
  context.renderDrives([{ name: '/', mnt_point: '/', percent: null, used: 1, size: 2 }]);
  assert(context.elements.get('drive-usage-content').innerHTML.includes('<span class="">--</span>'), 'an unknown % is --');
  context.renderDrives([{ name: '/', mnt_point: '/', percent: 20, read_mbps: 0, write_mbps: 0 }]);
  assert(context.elements.get('drive-usage-content').innerHTML.includes('↓0.00</span> MB/s'), 'known idle remains visible');

  context.renderZfs({ status: 'ok', capacity_status: 'ok', datasets_status: 'ok',
    pools: [{ name: '<tank>', state: 'ONLINE', size_bytes: 100, used_bytes: 90, free_bytes: 10, percent: 90, capacity_severity: 'critical' }],
    snapshots: [{ dataset: 'tank/library', status: 'unavailable', age_seconds: null, max_age_hours: 2, grace_minutes: 15 }] });
  assert(critical.zfs && warnings.zfs);
  assert(context.elements.get('zfs-content').innerHTML.includes('&lt;tank>'));
  assert(context.elements.get('zfs-content').innerHTML.includes('No qualifying snapshot · limit 2h + 15m grace'), 'no snapshot, no age; the grace is named');
  context.renderZfs({ status: 'ok', capacity_status: 'ok', datasets_status: 'ok',
    pools: [{ name: 'tank', state: 'ONLINE', errors: 3, data_errors: 1 }],
    alarms: [{ key: 'zfs/tank/errors', text: 'tank: known device errors' }] });
  assert(critical.zfs, 'the card uses existing findings even when the pool is ONLINE');
  assert(context.elements.get('zfs-content').innerHTML.includes('class="hw-pill hw-pill-bad">3 device errors<')
    && context.elements.get('zfs-content').innerHTML.includes('>1 data error<'), 'errors are red badges');
  context.renderZfs({ status: 'ok', capacity_status: 'ok', datasets_status: 'ok', pools: [],
    alarms: [{ key: 'zfs/missing/tank', text: 'tank: expected pool is missing' }] });
  assert(critical.zfs && context.elements.get('zfs-content').innerHTML.includes('expected pool is missing'));
  context.renderZfs({ status: 'ok', capacity_status: 'ok', datasets_status: 'ok',
    pools: [{ name: 'tank', state: 'ONLINE', size_bytes: 1000, used_bytes: 300, free_bytes: 700, percent: 30, errors: 0, data_errors: 0 }],
    datasets: [
      { name: 'tank', pool: 'tank', used_bytes: 300, available_bytes: 700 },
      { name: 'tank/media', pool: 'tank', used_bytes: 200, available_bytes: 700 },
      { name: 'tank/media/films', pool: 'tank', used_bytes: 150, available_bytes: 700 },
      { name: 'tank/apps', pool: 'tank', used_bytes: 60, available_bytes: 700 },
      { name: 'other/x', pool: 'other', used_bytes: 999, available_bytes: 1 },
    ] });
  const zfsBar = context.elements.get('zfs-content').innerHTML;
  assert(zfsBar.includes('width:20%') && zfsBar.includes('width:6%') && zfsBar.includes('width:4%') && zfsBar.includes('width:70%'),
    'the bar splits used + available by top-level dataset, the rest as other, then free');
  assert(!zfsBar.includes('films') && !zfsBar.includes('other/x'), 'nested datasets and other pools are not segments');
  assert(zfsBar.includes('free <b>700 bytes</b>'), 'the legend ends with free space');
  assert(zfsBar.includes('300 bytes / 1000 bytes') && zfsBar.includes('<span>30%</span>'), 'used / size, percent on the right');
  assert(zfsBar.includes('hw-pill-muted" title="zpool gave no scrub details') && !zfsBar.includes('device error'), 'no scan details is unknown, not never; zero errors are not shown');
  const scanned = (scan, alarms) => {
    context.renderZfs({ status: 'ok', capacity_status: 'ok', datasets_status: 'ok', alarms,
      pools: [{ name: 'tank', state: 'ONLINE', size_bytes: 10, used_bytes: 1, percent: 10, errors: 0, data_errors: 0, scan }] });
    return context.elements.get('zfs-content').innerHTML;
  };
  const finished = { function: 'SCRUB', state: 'FINISHED', end_time: Date.now() / 1000 - 40 * 86400 };
  assert(scanned(finished, []).includes('hw-pill-ok">scrub finished 40d ago<'));
  assert(scanned(finished, [{ key: 'zfs/tank/scrub-overdue', text: 'zfs tank: last scrub 40 days ago' }]).includes('hw-pill-bad">scrub overdue, last 40d ago<'),
    'never green while the overdue alarm is active');
  assert(scanned(undefined, [{ key: 'zfs/tank/never-scrubbed', text: 'zfs tank: never scrubbed' }]).includes('hw-pill-bad">never scrubbed<'));
  context.renderZfs({ status: 'absent', pools: [] });
  assert.equal(context.elements.get('zfs-card').style.display, 'none');

  evaluate(context, between(config, 'function updateCache', 'function getCache') +
    between(app, 'function applyDrives', 'function applyMail') +
    between(app, 'function applyStorageHealth', 'function applyServices'));
  context.renderHardware = () => {};
  context.renderHardwareError = () => {};
  const healthy = { status: 'ok', physical_drives: [attached], ...capacity };
  const original = JSON.stringify(healthy);
  const freshFilesystems = context.dataCache.drives.data;
  const successfulRenders = {};
  context.updateCardNoData = (id, ok) => {
    context.statuses[id] = ok;
    if (ok) successfulRenders[id] = (successfulRenders[id] || 0) + 1;
  };
  context.applyStorageHealth({ ok: true, data: healthy });
  const successesBeforeFailure = successfulRenders['drive-health'];
  context.dataCache.storageHealth.lastUpdate = 123000;
  for (let retry = 0; retry < 2; retry++) {
    context.applyStorageHealth({ ok: false, errorType: 'network' });
    const html = context.elements.get('drive-health-content').innerHTML;
    assert(html.includes('70.0 / 100.0 GiB') && html.includes('(unverified)'));
    assert(html.includes('Refresh failed; showing last known observations.'));
    assert(context.elements.get('zfs-content').innerHTML.includes(`${70 * 1024**3} bytes / ${100 * 1024**3} bytes`), 'the last known pool stays shown');
    assert.equal(context.dataCache.storageHealth.lastUpdate, 123000, 'a failed refresh never makes the observation newer');
    assert.equal(context.statuses['drive-health'], false, 'retained values do not hide the failed request');
    assert.equal(successfulRenders['drive-health'], successesBeforeFailure, 'stale rendering never resets successful-fetch time');
  }
  assert.equal(JSON.stringify(healthy), original, 'display fallback does not mutate the successful response');
  context.applyDrives({ ok: false });
  context.applyDrives({ ok: false });
  assert.equal(successfulRenders['drive-usage'], undefined, 'repeated failures do not reset filesystem outage age');
  assert(context.elements.get('drive-usage-content').innerHTML.includes('class="hw-pill hw-pill-warn" title="') && context.elements.get('drive-usage-content').innerHTML.includes('>stale</span>'), 'a stale capacity is a badge');
  assert(!context.elements.get('drive-usage-content').innerHTML.includes('(unverified)'));
  assert(context.elements.get('drive-usage-content').innerHTML.includes('42.0%'));
  assert.equal(context.dataCache.drives.lastUpdate, 1);
  assert(context.driveCapacityHTML(attached, capacity).includes('Capacity refresh failed'));
  // A copy kept after a failed (e.g. manual) refresh is never served as fresh,
  // however recent its observation: the next poll fetches again.
  evaluate(context, between(config, 'function isCacheValid', 'function updateCache'));
  Object.assign(context.dataCache.drives, { ttl: 60000, lastUpdate: Date.now() });
  Object.assign(context.dataCache.storageHealth, { ttl: 10000, lastUpdate: Date.now() });
  assert.equal(context.isCacheValid('drives'), false);
  assert.equal(context.isCacheValid('storageHealth'), false);
  context.applyDrives({ ok: true, data: freshFilesystems });
  context.applyStorageHealth({ ok: true, data: healthy });
  assert(context.isCacheValid('drives') && context.isCacheValid('storageHealth'), 'a successful fetch is cached again');
  assert.equal(successfulRenders['drive-health'], successesBeforeFailure + 1);
  assert.equal(successfulRenders['drive-usage'], 1, 'recovery resets successful-fetch time');
  assert(!context.elements.get('drive-health-content').innerHTML.includes('(unverified)'));
  assert(!context.elements.get('drive-usage-content').innerHTML.includes('(unverified)'));
  assert(!context.elements.get('drive-health-content').innerHTML.includes('(stale)'));
  assert(!context.elements.get('drive-usage-content').innerHTML.includes('>stale</span>'));
  assert(!context.elements.get('zfs-content').innerHTML.includes('Refresh failed'));
  assert.equal(context.statuses['drive-health'], true);
  context.applyStorageHealth({ ok: true, data: { ...healthy, zfs: { status: 'absent', pools: [] } } });
  context.applyStorageHealth({ ok: false, errorType: 'network' });
  assert.equal(context.elements.get('zfs-card').style.display, 'none', 'a failed refresh does not invent a ZFS card on a machine without pools');
  context.dataCache.storageHealth.data = null;
  context.applyStorageHealth({ ok: false, errorType: 'network' });
  assert(context.elements.get('drive-health-content').innerHTML.includes('Error loading drive health'), 'without prior readings, keep the error instead of inventing capacity');

  // Exercise the real status helpers together: an old no-data class must not
  // suppress the warning on the first successful recovery render.
  const statusCards = new Map();
  context.cardStatus = {};
  for (const id of ['drive-usage', 'drive-health']) {
    const classes = new Set(['no-data']);
    statusCards.set(id, { classes, classList: {
      contains: name => classes.has(name), add: name => classes.add(name), remove: name => classes.delete(name),
    }, querySelector: () => ({ remove() {} }) });
    context.cardStatus[id] = { ok: false, loaded: true, lastSuccess: 123 };
  }
  const previousQuery = context.document.querySelector;
  context.document.querySelector = selector => statusCards.get(selector.match(/data-card-id="([^"]+)"/)?.[1]) || previousQuery(selector);
  evaluate(context, between(config, 'function updateCardNoData', '// Load dashboard config') +
    between(config, 'function updateCardWarning', '// Animate numeric values'));
  context.thresholds.disk_percent = 80;
  const full = [{ mnt_point: '/', percent: 95 }];
  context.renderDrives(full, false);
  assert.equal(context.cardStatus['drive-usage'].lastSuccess, 123);
  assert.deepEqual([...statusCards.get('drive-usage').classes], ['no-data']);
  context.renderDrives(full, true);
  assert.deepEqual([...statusCards.get('drive-usage').classes], ['warning']);
  context.renderDriveHealth({ ...healthy, status: 'stale' }, false);
  assert.equal(context.cardStatus['drive-health'].lastSuccess, 123);
  assert.deepEqual([...statusCards.get('drive-health').classes], ['no-data']);
  context.renderDriveHealth({ ...healthy, status: 'stale' }, true);
  assert.deepEqual([...statusCards.get('drive-health').classes], ['warning']);
}

function testDiskAccountingHistory() {
  const context = liveContext([]);
  Object.assign(context, {
    HISTORY_METRICS: { disk: { dual: true, unit: ' MB/s', colors: ['#123456', '#654321'] },
      'disk-drives': { perDevice: true, unit: ' MB/s' } },
    CHART_TICK: {}, CHART_GRID: {}, CHART_FONT_SIZE: 16, HISTORY_AXIS_WIDTH: 84, HISTORY_PLOT_INSET: 8,
    axisNumber: v => v,
    Chart: class { constructor(canvas, chart) { Object.assign(this, chart); } },
  });
  evaluate(context, between(app, 'function driveCapacityRows', 'function driveCapacityHTML') + between(app, 'function historySensorEntries', '// Create a history card for a metric'));
  const stats = avg => ({ avg, min: avg, max: avg });
  const record = (minute, io) => ({ timestamp: `2026-11-27T12:0${minute}:00Z`, disk_io: io });
  const device = (id, name) => ({ id, device: 'sda', name, read_mbps: stats(4), write_mbps: stats(5) });
  const old = { read_mbps: stats(1), write_mbps: stats(2), drives: [{ name: '/', read_mbps: stats(1), write_mbps: stats(2) }] };
  const current = { accounting_basis: 'whole_devices_v1', read_mbps: stats(4), write_mbps: stats(5),
    samples: 3, read_samples: 2, write_samples: 3, drives: [device('wwid:A', '/')] };
  const records = [record(0, old), record(1, current), record(2, { ...current, drives: [device('wwid:A', 'Renamed')] }),
    record(3, { ...current, drives: [device('wwid:B', 'Renamed')] })];
  const totals = context.createHistoryChart('canvas', 'disk', records);
  const segment = (a, b) => ({ p0DataIndex: a, p1DataIndex: b,
    p0: { parsed: { x: Date.parse(records[a].timestamp) } }, p1: { parsed: { x: Date.parse(records[b].timestamp) } } });
  const color = totals.data.datasets[0].segment.borderColor;
  assert.equal(color(segment(0, 1)), 'transparent', 'legacy/device totals never join');
  assert.equal(color(segment(1, 2)), undefined, 'label edits do not split totals');
  assert.equal(color(segment(2, 3)), 'transparent', 'replacement disks start a new total');
  assert(context.historyPointAlone([1, 2, 3], [0, 1, 2], 1, Infinity, ['a', 'b', 'c']),
    'isolated totals keep a marker even when nearby records use different accounting');
  const footer = totals.options.plugins.tooltip.callbacks.footer;
  assert.equal(footer([{ dataIndex: 0 }]), 'Legacy disk accounting (mount-selected or fallback)');
  assert(footer([{ dataIndex: 1 }]).includes('read 2/3, write 3/3'));
  const perDrive = context.createHistoryChart('canvas', 'disk-drives', records);
  const reads = perDrive.data.datasets.filter(d => d.label.endsWith(' Read'));
  assert.equal(reads.length, 3, 'legacy, original device, replacement are distinct');
  assert(reads[0].label.includes('legacy'));
  assert.deepEqual(plain(reads.map(d => d.data)), [[1, null, null, null], [null, 4, 4, null], [null, null, null, 4]]);
  const duplicate = [record(0, { ...current, drives: [
    { ...device('wwid:A', 'First'), read_mbps: stats(0), write_mbps: stats(null) },
    { ...device('wwid:A', 'Last'), read_mbps: stats(99) },
  ] })];
  const untouched = JSON.stringify(duplicate);
  const duplicateChart = context.createHistoryChart('canvas', 'disk-drives', duplicate);
  assert.deepEqual(plain(duplicateChart.data.datasets.map(d => d.data)), [[0], [null]], 'first matching device wins; zero and missing stay distinct');
  assert(duplicateChart.data.datasets[0].label.startsWith('Last'), 'legend keeps its established last-label rule');
  assert.equal(JSON.stringify(duplicate), untouched, 'chart construction never mutates shared records');
  const fs = { id: 'zfs:1', name: '/a', mnt_point: '/a', used: 1024**3, free: 2 * 1024**3, size: null, percent: null, read_mbps: 2 };
  const extracted = context.extractHistoryValue({ filesystems: [fs] }, 'drive-usage');
  assert.equal(extracted[0].gb, 1);
  assert.equal(extracted[0].total_gb, null);
  assert.equal(extracted[0].read_mbps, 2);
  const legacy = context.extractHistoryValue({ drives: [{ mount: '/a', used_gb: 4 }] }, 'drive-usage');
  assert.notEqual(legacy[0].id, extracted[0].id);
  assert.equal(context.extractHistoryValue({ filesystems: [] }, 'drive-usage').length, 0);
  const partial = context.extractHistoryValue({ zfs: { capacity_status: 'partial', pools: [{ name: 'full', percent: 90, used_bytes: 1024**3 }, { name: 'bad', percent: null }] } }, 'zfs');
  assert.equal(partial[0].percent, 90);
  assert.equal(partial[0].used_gb, 1);
  assert.equal(partial[1].percent, null);
  const staleAge = context.extractHistoryValue({ physical_drives: [{ health_status: 'stale', self_tests: { age_powered_hours: 240 } }] }, 'physical-drives');
  assert.equal(staleAge[0].test_age_days, null);
  const renamed = context.createHistoryChart('canvas', 'disk-drives', [record(0, { ...current, drives: [device('wwid:A', 'New label')] })]);
  assert.equal(renamed.data.datasets[0].sensorKey, reads[1].sensorKey, 'device selection keys survive renaming');
  assert.notEqual(renamed.data.datasets[0].sensorKey, renamed.data.datasets[1].sensorKey);
  const stalePool = context.extractHistoryValue({ zfs: { status: 'stale', pools: [{ percent: 90 }] } }, 'zfs')[0];
  assert.equal(stalePool.percent, 90);
  assert(stalePool.capacity_note.includes('stale'));
  const dsRecord = { zfs: { status: 'ok', datasets_status: 'ok', datasets: [{
    id: 'zfs:42', name: 'tank/library', used_bytes: 3 * 1024**3, referenced_bytes: 2 * 1024**3,
    usedbysnapshots_bytes: 1024**3,
  }] } };
  const fillRecord = { physical_drives: [{ id: 'wwid:sdc', name: 'sdc', health_status: 'ok', size_bytes: 8 * 1024**3, zfs_pools: ['tank'] }],
    zfs: { status: 'ok', capacity_status: 'partial', pools: [{ id: 'zpool:42', name: 'tank', percent: 25,
      used_bytes: 1024**3, size_bytes: 4 * 1024**3 }] } };
  const consolidated = context.extractHistoryValue(fillRecord, 'physical-drives');
  assert.equal(consolidated.length, 2);
  assert.equal(consolidated[0].size_gb, 8);
  const fill = consolidated[1];
  assert.equal(fill.name, 'sdc · tank (pool)');
  assert.equal(fill.resource_used_gb, 1); assert.equal(fill.resource_size_gb, 4); assert.equal(fill.resource_percent, 25);
  assert.equal(fill.size_gb, undefined, 'pool size is not a second hardware capacity');
  fillRecord.physical_drives[0].name = 'renamed';
  assert.equal(context.extractHistoryValue(fillRecord, 'physical-drives')[1].id, fill.id);
  const uncertainFill = { ...fillRecord, physical_drives: [{ ...fillRecord.physical_drives[0], health_status: 'stale' }] };
  for (const [metric, field] of [['physical-drives', 'resource_used_gb']]) {
    context.HISTORY_METRICS[metric] = { perDevice: true, fieldSelect: [{ key: field, unit: ' GiB' }] };
    const observations = [fillRecord, uncertainFill, { ...uncertainFill, zfs: { ...fillRecord.zfs, status: 'stale' } }, fillRecord, fillRecord,
      { ...fillRecord, zfs: { status: 'error', pools: [] } }];
    const historyRecords = observations.map((r, i) => ({ ...r, timestamp: `2026-11-27T12:0${i}:00Z` }));
    const before = JSON.stringify(historyRecords);
    const chart = context.createHistoryChart('canvas', metric, historyRecords, field);
    assert.equal(chart.data.datasets.length, 1);
    const series = chart.data.datasets[0];
    assert.deepEqual(plain(series.data), [1, 1, 1, 1, 1, null], 'uncertainty keeps capacity; an absent reading remains a gap');
    assert.equal(series.sensorKey, fill.id, 'freshness does not change the series identity');
    const notes = index => chart.options.plugins.tooltip.callbacks.afterLabel({ dataset: series, dataIndex: index });
    assert.equal(notes(0), '');
    assert(notes(1).includes('Drive association unverified'));
    assert(notes(2).includes('Capacity reading is stale.'));
    assert.equal(notes(3), '', 'fresh readings clear the uncertainty marker');
    assert.deepEqual(plain(series.segment.borderDash({ p0DataIndex: 0, p1DataIndex: 1 })), [5, 5]);
    assert.equal(series.segment.borderDash({ p0DataIndex: 3, p1DataIndex: 4 }), undefined);
    assert.equal(series.pointStyle({ dataIndex: 1 }), 'triangle');
    assert.equal(JSON.stringify(historyRecords), before, 'chart extraction does not rewrite historical records');
  }
  const mixed = { ...dsRecord, filesystems: [{ id:'zfs:42', fs_type:'zfs', device_name:'tank/library', name:'/library', used:2*1024**3 }] };
  mixed.zfs = {...dsRecord.zfs, datasets:[...dsRecord.zfs.datasets, {id:'zfs:parent',name:'tank',used_bytes:4*1024**3,referenced_bytes:1024**3}]};
  const combined = context.extractHistoryValue(mixed, 'drive-usage');
  assert.equal(combined.length, 2, 'mounted dataset joins by GUID; unmounted parent is included');
  assert.equal(combined[0].gb, 2, 'existing reported/reference field keeps its meaning');
  assert.equal(combined[0].used_gb, 3);
  assert.equal(combined[0].dataset_name, 'tank/library');
  assert.equal(combined[1].used_gb, 4);
  const staleDataset = context.extractHistoryValue({...mixed,zfs:{...mixed.zfs,status:'stale'}}, 'drive-usage')[0];
  assert.equal(staleDataset.used_gb, 3, 'retain the recorded dataset-used value, not the distinct referenced value');
  assert(staleDataset.capacity_note.includes('stale'));
  for (const [metric, fresh, field, value] of [['zfs', fillRecord, 'used_gb', 1], ['drive-usage', mixed, 'used_gb', 3]]) {
    context.HISTORY_METRICS[metric] = { perDevice: true, fieldSelect: [{ key: field, unit: ' GiB' }, { key: 'gb', unit: ' GiB' }] };
    const historyRecords = [fresh, { ...fresh, zfs: { ...fresh.zfs, status: 'stale' } }, {}, fresh]
      .map((r, i) => ({ ...r, timestamp: `2026-11-27T12:0${i}:00Z` }));
    const before = JSON.stringify(historyRecords);
    const chart = context.createHistoryChart('canvas', metric, historyRecords, field);
    const series = chart.data.datasets[0];
    assert.deepEqual(plain(series.data), [value, value, null, value]);
    const note = i => chart.options.plugins.tooltip.callbacks.afterLabel({ dataset: series, dataIndex: i });
    assert.equal(note(0), '');
    assert(note(1).includes('stale'));
    assert.equal(note(3), '');
    assert.deepEqual(plain(series.segment.borderDash({ p0DataIndex: 0, p1DataIndex: 1 })), [5, 5]);
    assert.equal(series.pointStyle({ dataIndex: 1 }), 'triangle');
    if (metric === 'drive-usage') {
      assert.deepEqual(plain(chart.data.datasets[1].data), [4, 4, null, 4], 'unmounted datasets retain available stale capacity too');
      const referenced = context.createHistoryChart('canvas', metric, historyRecords, 'gb');
      assert.equal(referenced.data.datasets[0].capacityNotes, undefined, 'fresh filesystem reference values do not inherit dataset staleness');
    }
    assert.equal(JSON.stringify(historyRecords), before);
  }
  assert.equal(legacy[0].used_gb, 4, 'legacy/router reported usage remains visible under its legacy label');

  evaluate(context, between(config, 'function formatBytes', 'function formatNetworkRate'));
  assert.equal(context.formatBytes(1024**3), '1.0 GiB');
  assert.equal(context.formatBytes(1024**2), '1.0 MiB');
  assert.equal(context.formatBytes(4e12), '3.6 TiB', 'a 4 TB drive reads in TiB, not 3725.3 GiB');

  const spinHistory = [{ health_status: 'ok', start_stop_count: 0, power_cycle_count: 2, load_cycle_count: 5 },
    { health_status: 'ok', standby: true, smart_retained: true, start_stop_count: 0 },
    { health_status: 'stale', start_stop_count: 1 }, { health_status: 'ok', start_stop_count: 2 }, {}];
  assert.deepEqual(plain(spinHistory.map(d => context.extractHistoryValue({ physical_drives: [{ id: 'disk', ...d }] }, 'physical-drives')[0].start_stop_count)),
    [0, null, null, 2, null], 'zero is a reading; sleep, stale and legacy missing counters are gaps');

  evaluate(context, between(charts, 'function axisNumber', '// Every history card'));
  for (const [unit, base, largeUnit] of [['GiB', 1024, 'TiB'], ['GB', 1000, 'TB'], ['MB/s', 1000, 'MB/s']]) {
    context.HISTORY_METRICS.zfs = { perDevice: true, fieldSelect: [{ key: 'used_gb', unit: ' ' + unit }] };
    const chart = context.createHistoryChart('canvas', 'zfs', [{
      timestamp: '2026-11-27T12:00:00Z',
      zfs: { pools: [{ id: 'tank', name: 'tank', used_bytes: 3 * base * 1024**3 }] },
    }], 'used_gb');
    const y = chart.options.scales.y;
    const data = JSON.stringify(chart.data);
    for (const [max, expectedUnit] of [[2 * base, unit], [3 * base, largeUnit], [base, unit]]) {
      y.afterDataLimits({ min: 0, max, options: y });
      assert.equal(y.title.text, expectedUnit, 'strict threshold; changing the range resets the unit');
      const divisor = expectedUnit === unit ? 1 : base;
      assert.equal(y.ticks.stepSize, divisor === 1 ? undefined : base / 2,
        'large capacities use round half-terabyte steps; smaller ranges restore automatic spacing');
      const ticks = [0, base / 2, base].map(value => ({ value }));
      assert.equal(y.ticks.callback(base / 2, 1, ticks), context.axisNumber(base / 2 / divisor, 1,
        ticks.map(t => ({ value: t.value / divisor }))), 'tick precision follows the displayed step');
    }
    if (unit !== 'MB/s') {
      for (const [min, max, step] of [[0, 8, 2], [0, 60, 10], [0, 600, 100], [-3, 3, 1], [3, 3, 0.5]]) {
        y.afterDataLimits({ min: min * base, max: max * base, options: y });
        assert.equal(y.ticks.stepSize, step * base, 'round spacing also covers larger and signed ranges');
      }
    }
    assert.equal(JSON.stringify(chart.data), data, 'axis labels never convert chart data');
    assert(chart.options.plugins.tooltip.callbacks.label({ dataset: chart.data.datasets[0], parsed: { y: 3 * base } }).endsWith(' ' + unit),
      'tooltips still label their original units explicitly');
  }

}

function testNetworkAccounting() {
  const context = liveContext(['net-in-value', 'net-out-value', 'net-accounting-note', 'net-status']);
  context.charts = { net: makeChart(), netInterfaces: makeChart() };
  const legends = [];
  context.updateDiskDrivesLegend = (id, names, suffixes) => legends.push({ id, names, suffixes });
  const row = (name, counted, rateIn, rateOut, label = name) => ({ interface: name, name: label, counted, in_mbps: rateIn, out_mbps: rateOut });
  // A Docker host during an upload: the bridge sends again what the NIC received.
  const nic = row('enp4s0', true, 69.7, 3.6), bridge = row('br-f834', false, 0.2, 63.1);
  const snapshot = (interfaces, extra = {}) => ({ accounting_basis: 'physical_interfaces_v1', issues: [], rate_capped: [],
    in_complete: true, out_complete: true, in_mbps: 69.7, out_mbps: 3.6, interfaces, ...extra });
  const tick = (interfaces, extra) => context.renderNetworkActivity(snapshot(interfaces, extra));
  const text = id => context.elements.get(id).textContent;
  tick([nic, bridge]);
  assert.equal(text('net-in-value'), '69.70');
  assert.equal(text('net-out-value'), '3.60', 'the server total is shown as is; the bridge is not added');
  assert.equal(text('net-status'), '', 'healthy totals need no extra status text');
  assert.deepEqual(plain(evaluate(context, 'netIfaceNames')), ['enp4s0', 'br-f834 (not in total)']);
  assert.deepEqual(plain(legends.at(-1)), { id: 'net-interfaces-legend', names: ['enp4s0', 'br-f834 (not in total)'], suffixes: ['↓', '↑'] });
  assert.equal(evaluate(context, 'history.netIfaceOuts[1].at(-1)'), 63.1, 'an uncounted interface keeps its own trace');
  assert.equal(text('net-accounting-note'), 'Total covers enp4s0; other interfaces are not added.');
  const old = evaluate(context, 'history.netIfaceIns[0]');
  tick([{ ...nic, name: 'LAN' }, bridge]);
  assert.equal(evaluate(context, 'history.netIfaceIns[0]'), old, 'a label change keeps the series');
  assert.equal(evaluate(context, 'netIfaceNames[0]'), 'LAN (enp4s0)');
  tick([nic, bridge, row('veth1', false, 0.7, 63.2)]);
  assert.deepEqual(plain(evaluate(context, 'history.netIn')), [69.7, 69.7, 69.7], 'a veth appearing does not break the total');
  assert.equal(evaluate(context, 'history.netIfaceIns[0]'), old, 'nor the other interfaces');
  tick([{ ...nic, in_mbps: null }, bridge], { in_complete: false, in_mbps: null });
  assert.equal(text('net-in-value'), '--', 'an incomplete total is unknown, not a partial sum');
  assert.equal(text('net-status'), 'Partial readings.');
  assert.equal(text('net-out-value'), '3.60');
  assert(context.statuses.network, 'one readable direction is still data for the totals card');
  assert.equal(evaluate(context, 'history.netIn.at(-1)'), null);
  assert.equal(evaluate(context, 'history.netIfaceOuts[1].at(-1)'), 63.1);
  tick([bridge], { in_complete: false, out_complete: false, in_mbps: null, out_mbps: null,
    issues: ['No hardware network interface; set network_io.include'] });
  assert.equal(text('net-accounting-note'), 'No interface is counted; the total is unavailable.');
  assert.equal(text('net-status'), 'No selected interfaces.');
  assert(context.elements.get('net-accounting-note').title.includes('network_io.include'));
  assert.equal(text('net-out-value'), '--');
  assert(!context.statuses.network && context.statuses['network-interfaces'], 'interface readings do not make unavailable totals readable');
  context.renderNetworkActivity(null);
  assert.equal(context.statuses.network, false);
  assert.equal(context.statuses['network-interfaces'], false);
  assert.equal(text('net-accounting-note'), 'Readings unavailable.');
  assert.equal(text('net-status'), 'Readings unavailable.');
  assert.equal(evaluate(context, 'history.netIfaceOuts[0].at(-1)'), null, 'a failed read is a gap in every series');
  tick([nic]);
  tick([nic, row('wlan0', true, 1, 1)], { in_mbps: 70.7, out_mbps: 4.6 });
  assert.deepEqual(plain(evaluate(context, 'history.netIn.slice(-2)')), [null, 70.7], 'a changed counted set starts a new total');
  tick([{ ...nic, in_mbps: 0, out_mbps: 0 }], { in_mbps: 0, out_mbps: 0 });
  assert.equal(text('net-in-value'), '0.00', 'measured idle is zero');
  assert(context.statuses.network, 'zero totals are available readings');
  // network_io.hide leaves interfaces off this card only; the total is the server's.
  context.dashboardConfig = { network_io: { hide: ['veth*', 'br-?834', 7] } };
  tick([nic, bridge, row('veth1', false, 0.7, 63.2), row('vethernet', false, 1, 1), row('br-x', false, 1, 1)]);
  assert.deepEqual(plain(evaluate(context, 'netIfaceNames')), ['enp4s0', 'br-x (not in total)']);
  assert.equal(text('net-in-value'), '69.70');
  context.dashboardConfig = { network_io: { hide: ['*'] } };
  tick([nic, bridge]);
  assert.deepEqual(plain(evaluate(context, 'netIfaceNames')), []);
  assert(context.statuses.network && !context.statuses['network-interfaces'], 'hiding every interface empties only its card');
}

function testNetworkAccountingHistory() {
  const context = liveContext([]);
  Object.assign(context, {
    HISTORY_METRICS: { network: { dual: true, unit: ' MB/s', colors: ['#123456', '#654321'] },
      'network-interfaces': { perDevice: true, unit: ' MB/s' } },
    CHART_TICK: {}, CHART_GRID: {}, CHART_FONT_SIZE: 16, HISTORY_AXIS_WIDTH: 84, HISTORY_PLOT_INSET: 8,
    axisNumber: v => v,
    Chart: class { constructor(canvas, chart) { Object.assign(this, chart); } },
  });
  evaluate(context, between(app, 'function driveCapacityRows', 'function driveCapacityHTML') + between(app, 'function historySensorEntries', '// Create a history card for a metric'));
  const stats = avg => ({ avg, min: avg, max: avg });
  const record = (minute, network) => ({ timestamp: `2026-11-27T12:0${minute}:00Z`, network });
  const row = (name, counted, rateIn, rateOut, label = name) => ({ interface: name, name: label, counted, in_mbps: stats(rateIn), out_mbps: stats(rateOut) });
  const current = (interfaces, extra = {}) => ({ accounting_basis: 'physical_interfaces_v1',
    in_mbps: stats(69.7), out_mbps: stats(3.6), interfaces, ...extra });
  const records = [
    record(0, { in_mbps: stats(70), out_mbps: stats(130) }),  // before: every interface summed
    record(1, current([row('enp4s0', true, 69.7, 3.6), row('br-f834', false, 0.2, 63.1)])),
    record(2, current([row('enp4s0', true, 69.7, 3.6, 'LAN'), row('veth1', false, 0.7, 63.2)])),
    record(3, current([row('enp4s0', true, 69.7, 3.6), row('wlan0', true, 1, 1)], { issues: ['Counted interfaces changed during the sample'] })),
  ];
  const untouched = JSON.stringify(records);
  const totals = context.createHistoryChart('canvas', 'network', records);
  assert.deepEqual(plain(totals.data.datasets.map(d => d.data)), [[70, 69.7, 69.7, 69.7], [130, 3.6, 3.6, 3.6]]);
  const segment = (a, b) => ({ p0DataIndex: a, p1DataIndex: b,
    p0: { parsed: { x: Date.parse(records[a].timestamp) } }, p1: { parsed: { x: Date.parse(records[b].timestamp) } } });
  const color = totals.data.datasets[0].segment.borderColor;
  assert.equal(color(segment(0, 1)), 'transparent', 'the old all-interface sum never joins the new total');
  assert.equal(color(segment(1, 2)), undefined, 'labels and uncounted interfaces do not split the total');
  assert.equal(color(segment(2, 3)), 'transparent', 'a changed counted set starts a new total');
  const footer = totals.options.plugins.tooltip.callbacks.footer;
  assert(footer([{ dataIndex: 0 }]).startsWith('All interfaces summed'));
  assert.equal(footer([{ dataIndex: 1 }]), 'Total covers enp4s0; other interfaces are not added');
  assert.equal(footer([{ dataIndex: 3 }]), 'Total covers enp4s0, wlan0; other interfaces are not added\nCounted interfaces changed during the sample');

  const perInterface = context.createHistoryChart('canvas', 'network-interfaces', records);
  const outs = perInterface.data.datasets.filter(d => d.label.endsWith(' Out'));
  assert.deepEqual(plain(outs.map(d => d.label)),
    ['enp4s0 Out', 'br-f834 (not in total) Out', 'veth1 (not in total) Out', 'wlan0 Out'], 'the old record has no interfaces to draw');
  assert.deepEqual(plain(outs.map(d => d.data)),
    [[null, 3.6, 3.6, 3.6], [null, 63.1, null, null], [null, null, 63.2, null], [null, null, null, 1]]);
  assert.equal(outs[0].sensorKey, JSON.stringify([JSON.stringify(['physical_interfaces_v1', 'enp4s0']), 'out']),
    'a trace is keyed by basis, interface and direction, never by its label');
  assert(outs.every(d => d.borderDash) && perInterface.data.datasets.filter(d => d.label.endsWith(' In')).every(d => !d.borderDash));
  assert(perInterface.options.plugins.tooltip.callbacks.footer([{ dataIndex: 1 }]).startsWith('Total covers enp4s0'));
  context.dashboardConfig = { network_io: { hide: ['veth*', 'br-*'] } };
  assert.deepEqual(plain(context.createHistoryChart('canvas', 'network-interfaces', records).data.datasets.map(d => d.label)),
    ['enp4s0 In', 'enp4s0 Out', 'wlan0 In', 'wlan0 Out'], 'hidden interfaces are left off the chart, not out of the records');
  assert.equal(JSON.stringify(records), untouched, 'chart construction never mutates shared records');
}

function testCardVisibility() {
  const store = new Map();
  const cards = ['cpu', 'swap', 'gpu-mem'].map(id => {
    const card = { dataset: { cardId: id }, userHidden: false };
    card.classList = { toggle(name, on) { assert.equal(name, 'card-user-hidden'); card.userHidden = on; } };
    return card;
  });
  let statusUpdates = 0;
  const context = vm.createContext({
    document: { querySelectorAll(selector) { assert.equal(selector, '.grid .card[data-card-id]'); return cards; } },
    lsGet: key => store.get(key) ?? null, lsSet: (key, value) => store.set(key, String(value)), lsRemove: key => store.delete(key),
    dashboardConfig: { hidden_cards: ['swap', 'no-such-card'] },
    updateConnectionStatus() { statusUpdates++; },
    userHiddenCards: new Set(), SOLO_CARD: null,
  });
  evaluate(context, between(config, '// Which cards are shown.', '// The Services card and its history'));
  const hidden = () => cards.filter(card => card.userHidden).map(card => card.dataset.cardId);
  context.applyCardVisibility();
  assert.deepEqual(hidden(), ['swap'], 'config.json hidden_cards is the default; unknown ids are ignored');
  context.setCardShown('swap', true);
  context.setCardShown('cpu', false);
  assert.deepEqual(hidden(), ['cpu']);
  assert.deepEqual(JSON.parse(store.get('cardVisibility')), { swap: true, cpu: false }, 'only the cards changed here are remembered');
  assert.deepEqual([...context.userHiddenCards], ['cpu'], 'hidden cards are named for the connection status to skip');
  assert.equal(statusUpdates, 2);
  context.dashboardConfig = { hidden_cards: ['gpu-mem'] };
  context.applyCardVisibility();
  assert.deepEqual(hidden(), ['cpu', 'gpu-mem'], 'an untouched card follows a changed config; a chosen one keeps its choice');
  context.resetCardVisibility();
  assert.deepEqual(hidden(), ['gpu-mem'], 'Reset Layout returns to the config defaults');
  assert(!store.has('cardVisibility'));
  // A reload reads the stored choices; anything unreadable means no choices.
  for (const [saved, expected] of [['{"gpu-mem":true,"swap":"yes"}', []], ['[1]', ['gpu-mem']], ['not json', ['gpu-mem']]]) {
    store.set('cardVisibility', saved);
    evaluate(context, 'cardChoices = null');
    context.applyCardVisibility();
    assert.deepEqual(hidden(), expected, saved);
  }
  context.dashboardConfig = {};
  store.delete('cardVisibility');
  evaluate(context, 'cardChoices = null');
  context.applyCardVisibility();
  assert.deepEqual(hidden(), [], 'every card is shown by default');
  context.dashboardConfig = { hidden_cards: ['swap'] };
  context.SOLO_CARD = 'swap';
  context.applyCardVisibility();
  assert.deepEqual(hidden(), ['cpu', 'gpu-mem'], 'a single-card tab shows only its card, even one hidden by default');
  assert.deepEqual([...context.userHiddenCards], ['cpu', 'gpu-mem'], 'so the status line skips the others');
  context.SOLO_CARD = null;
  context.dashboardConfig = {};
  context.applyCardVisibility();

  // A failing card that is hidden does not degrade the connection status.
  const dom = makeDOM(['status', 'status-text', 'spinner', 'status-tooltip']);
  dom.elements.get('status').querySelector = selector => dom.elements.get(selector.slice(1));
  const status = vm.createContext({ ...dom, isConnected: true, COLORS: { success: 'green', errorLight: 'red', partial: 'orange', muted: 'gray' },
    cardStatus: { cpu: { ok: true }, swap: { ok: false } } });
  evaluate(status, between(config, 'function updateConnectionStatus', '// Something is actually bad'));
  status.updateConnectionStatus();
  assert.equal(dom.elements.get('status-text').textContent, 'Partial (1/2)');
  evaluate(status, "userHiddenCards.add('swap')");
  status.updateConnectionStatus();
  assert.equal(dom.elements.get('status-text').textContent, 'Connected');
  assert.equal(dom.elements.get('status-tooltip').textContent, '');
  evaluate(status, 'userHiddenCards.clear()');
  status.updateConnectionStatus();
  assert.equal(dom.elements.get('status-text').textContent, 'Partial (1/2)', 'showing the card again restores its status');
  evaluate(status, "userHiddenCards.add('cpu'); userHiddenCards.add('swap')");
  status.updateConnectionStatus();
  assert.equal(dom.elements.get('status-text').textContent, 'No cards shown');
  status.cardStatus.cpu.ok = false;
  status.updateConnectionStatus();
  assert.equal(dom.elements.get('status-text').textContent, 'No cards shown', 'hidden failures do not imply connectivity');
  assert.equal(dom.elements.get('status-text').style.color, 'gray');
}

async function testFetchBodyTimeout() {
  let stalledResponses = 0;
  const server = http.createServer((request, response) => {
    if (request.url === '/stall') {
      stalledResponses++;
      response.writeHead(200, { 'Content-Type': 'application/json' });
      response.write('{"value":');  // Headers arrive; the body never finishes.
    } else if (request.url === '/error') {
      response.writeHead(503);
      response.end('unavailable');
    } else {
      response.setHeader('Content-Type', 'application/json');
      response.end('{"value":42}');
    }
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const timers = new Set();
  const context = vm.createContext({
    availableEndpoints: null, fetch, AbortController,
    setTimeout(callback, delay) {
      const timer = setTimeout(() => { timers.delete(timer); callback(); }, delay);
      timers.add(timer);
      return timer;
    },
    clearTimeout(timer) { timers.delete(timer); clearTimeout(timer); },
  });
  evaluate(context, between(config, 'async function safeFetch', '// Data cache for reducing API calls'));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    const success = await context.safeFetch(base + '/ok', {}, 1000);
    assert.equal(success.data.value, 42);
    assert.equal(timers.size, 0, 'successful reads clear the deadline');
    const failure = await context.safeFetch(base + '/error', {}, 1000);
    assert.equal(failure.status, 503);
    assert.equal(timers.size, 0, 'HTTP failures clear the deadline');
    for (const fallback of [{}, '']) {
      let watchdog;
      try {
        const result = await Promise.race([
          context.safeFetch(base + '/stall', fallback, 200),
          new Promise((resolve, reject) => {
            watchdog = setTimeout(() => reject(new Error('safeFetch hung after receiving headers')), 1500);
          }),
        ]);
        assert.equal(result.ok, false);
        assert.equal(result.errorType, 'timeout', 'the deadline covers JSON and text body reads');
        assert.equal(result.data, fallback);
        assert.equal(timers.size, 0, 'aborted reads clear the deadline');
      } finally { clearTimeout(watchdog); }
    }
    assert.equal(stalledResponses, 2, 'both stalled bodies reached the browser');
  } finally {
    timers.forEach(clearTimeout);
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

async function testStartupReadTimeouts() {
  const server = http.createServer((request, response) => {
    const phase = request.url.split('/')[1];
    const url = request.url.slice(phase.length + 1);
    response.writeHead(200, { 'Content-Type': 'application/json' });
    if ((phase === 'config' && url === '/config.json') ||
        (phase === 'discovery' && url === '/api/list-endpoints')) {
      response.write('{"unfinished":');
    } else response.end(JSON.stringify(url === '/config.json'
      ? { title: 'Configured', limits: { network_mbps: 100 } } : { endpoints: ['/4/cpu'] }));
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const timers = new Set();
  try {
    for (const phase of ['config', 'discovery', 'healthy']) {
      const calls = { fast: 0, slow: 0, intervals: 0 };
      const context = vm.createContext({
        availableEndpoints: null, dashboardConfig: {}, thresholds: {}, limits: { network_mbps: 1250 },
        isConnected: true, dashboardReady: true, pollingInterval: null, slowPollingInterval: null,
        pollInterval: 2000, SLOW_POLL_INTERVAL: 30000, AbortController, console: { warn() {} },
        fetch: (url, options) => fetch(`http://127.0.0.1:${server.address().port}/${phase}${url}`, options),
        setTimeout(callback, delay) {
          assert.equal(delay, 5000, 'startup reads use the existing safeFetch deadline');
          const timer = setTimeout(() => { timers.delete(timer); callback(); }, 150);
          timers.add(timer);
          return timer;
        },
        clearTimeout(timer) { timers.delete(timer); clearTimeout(timer); },
        setInterval() { return ++calls.intervals; },
        document: { hidden: false }, applyConfigToDom() {}, hideUnavailableCards() {}, restoreHistoryCards() {}, initProcessTableListeners() {},
        fetchData() { calls.fast++; }, fetchSlowData() { calls.slow++; },
      });
      evaluate(context,
        between(config, 'async function loadConfig', '// Update card warning') +
        between(config, 'async function fetchEndpointList', 'function hideUnavailableCards') +
        between(config, 'async function safeFetch', '// Data cache for reducing API calls') +
        between(app, 'function startPolling', '// Toggle connection'));
      let watchdog;
      try {
        await Promise.race([
          evaluate(context, between(app, 'loadConfig().then', '// Set up toggle button')),
          new Promise((resolve, reject) => {
            watchdog = setTimeout(() => reject(new Error(`${phase} read blocked dashboard startup`)), 1500);
          }),
        ]);
      } finally { clearTimeout(watchdog); }
      assert.deepEqual(calls, { fast: 1, slow: 1, intervals: 2 }, 'startup reaches both polling loops');
      assert.equal(context.dashboardConfig.title, phase === 'config' ? undefined : 'Configured');
      assert.equal(context.limits.network_mbps, phase === 'config' ? 1250 : 100);
      assert.deepEqual(context.availableEndpoints === null ? null : [...context.availableEndpoints],
        phase === 'discovery' ? null : ['/4/cpu']);
      assert.equal(timers.size, 0, 'startup reads clear every deadline');
    }
  } finally {
    timers.forEach(clearTimeout);
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

async function testIpInfoTimeout() {
  const info = { lan: [{ interface: 'eth0', ipv4: '192.168.1.20' }],
    public: { error: 'lookup failed' }, tailscale: {} };
  const responses = new Set(), timers = new Set();
  let ipRequests = 0, completedIPs = 0;
  const server = http.createServer((request, response) => {
    if (request.url === '/api/ip-info') {
      ipRequests++;
      // Two public-IP lookups can each spend 3 s timing out before LAN data returns.
      const timer = setTimeout(() => {
        responses.delete(timer);
        completedIPs++;
        response.setHeader('Content-Type', 'application/json');
        response.end(JSON.stringify(info));
      }, 6000);
      responses.add(timer);
    } else if (request.url !== '/stall') response.end('');
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const base = `http://127.0.0.1:${server.address().port}`;
  const makeContext = () => {
    const dom = makeDOM(['ip-info-content']), statuses = {};
    const context = vm.createContext({
      ...dom, statuses, availableEndpoints: null, API_BASE: '/api/4', AbortController,
      fetch: (url, options) => fetch(base + url, options),
      setTimeout(callback, delay) {
        const timer = setTimeout(() => { timers.delete(timer); callback(); }, delay);
        timers.add(timer);
        return timer;
      },
      clearTimeout(timer) { timers.delete(timer); clearTimeout(timer); },
      updateCardNoData: (id, ok) => { statuses[id] = ok; }, updateCacheDisplay() {}, escapeHtml: String,
      renderGpuInfo() {}, renderDrives() {}, renderMail() {}, renderHardware() {}, servicesConfigured() { return false; }, containersConfigured() { return false; },
      renderDriveHealth() {}, renderZfs() {}, renderSystemInfo() {},
      diskDuration: 1, nethogsDuration: 3, getDiskTimeout: () => 6500, getNethogsTimeout: () => 9500,
    diskCapture: { handleResponse() {} }, networkCapture: { handleResponse() {} },
    });
    evaluate(context,
      between(config, 'const IP_INFO_TIMEOUT_MS', 'const SLOW_POLL_INTERVAL') +
      between(config, 'async function safeFetch', '// The CPU core temperatures') +
      between(app, 'function renderIpInfo', '// System Mail card') +
      between(app, 'function pollCapture', 'const networkCapture') +
    between(app, 'async function fetchSlowData', '// One poll at a time') +
      between(app, 'function guard', 'async function fetchDataOnce') +
      between(app, '// Caller owns the slow-refresh queue.', 'async function submitAlarmRetirement') +
      between(app, 'async function refreshData', '// Set up refresh button handlers') +
      "Object.keys(dataCache).filter(key => key !== 'ipInfo').forEach(key => updateCache(key, []));");
    return context;
  };
  const scheduled = makeContext(), manual = makeContext();
  try {
    const [, , ordinary] = await Promise.all([
      scheduled.fetchSlowData(),
      manual.refreshData('ipInfo', { classList: { add() {}, remove() {} } }),
      scheduled.safeFetch('/stall', {}).then(result => {
        assert.equal(completedIPs, 0, 'ordinary requests time out before the slower IP response');
        return result;
      }),
    ]);
    assert.equal(ordinary.errorType, 'timeout', 'ordinary requests still use the shorter deadline');
    assert.equal(ipRequests, 2, 'both scheduled and manual refresh requested IP information');
    for (const context of [scheduled, manual]) {
      assert.deepEqual(plain(context.getCache('ipInfo')), info);
      const html = context.elements.get('ip-info-content').innerHTML;
      assert(html.includes('192.168.1.20') && html.includes('lookup failed'), 'LAN data survives public lookup timeouts');
      assert.equal(context.statuses['ip-info'], true);
    }
    assert.equal(timers.size, 0, 'completed and aborted requests clear their deadlines');
  } finally {
    timers.forEach(clearTimeout);
    responses.forEach(clearTimeout);
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

function testGpuRecovery() {
  const context = liveContext(['gpu-value', 'gpu-mem-value']);
  context.charts = { gpu: makeChart(), gpuMem: makeChart() };
  context.updateGpuLegend = () => {};
  context.dataCache.gpuInfo = { data: [{ index: 0, memory_total: 24576 }] };
  evaluate(context, 'function tickGpu() {' + between(app, "  guard('gpu',", "  guard('network',") + '}');
  const sample = () => { context.gpu = { ok: true, data: [{ gpu_id: 'nvidia0', proc: 50, mem: 25 }] }; context.tickGpu(); };
  sample();
  assert.equal(context.elements.get('gpu-mem-used-0').textContent, '6.0');
  context.gpu = { ok: true, data: [] };
  context.tickGpu();
  assert.equal(context.elements.get('gpu-value').textContent, '--');
  assert.equal(context.elements.has('gpu-usage-0'), false, 'empty response removed the spans');
  sample();
  sample();
  assert.deepEqual(context.errors, [], 'recovered GPU polls do not throw');
  assert.equal(context.elements.get('gpu-usage-0').textContent, '50');
  assert.equal(context.elements.get('gpu-mem-used-0').textContent, '6.0');
  assert.equal(context.statuses.gpu, true);
  assert.equal(context.statuses['gpu-mem'], true);
}

function testGpuUnavailableReadings() {
  const context = liveContext(['gpu-value', 'gpu-mem-value']);
  context.charts = { gpu: makeChart(), gpuMem: makeChart() };
  context.updateGpuLegend = () => {};
  let now = 1950, frames = [];
  context.performance.now = () => now;
  context.requestAnimationFrame = callback => frames.push(callback);
  const frame = at => {
    now = at;
    const pending = frames;
    frames = [];
    pending.forEach(callback => callback(now));
  };
  const warnings = {};
  context.updateCardWarning = (id, value, threshold) => { warnings[id] = context.statuses[id] && value > threshold; };
  context.dataCache.gpuInfo = { data: [{ index: 0, memory_total: 24576 }, { index: 1, memory_total: 81920 }] };
  evaluate(context, 'function tickGpu() {' + between(app, "  guard('gpu',", "  guard('network',") + '}');
  const tick = data => { context.gpu = { ok: true, data: data.map((g, i) => ({ gpu_id: `nvidia${i}`, ...g })) }; context.tickGpu(); };
  const label = id => context.elements.get(id).textContent;
  tick([{ proc: 95, mem: 90 }]);
  assert(warnings.gpu && warnings['gpu-mem']);
  frame(1966);
  now = 2020;  // A fast poll follows a slow one, before its old animation ends.
  // The installed Glances NVIDIA producer keeps the row, with null fields,
  // when the corresponding NVML calls raise NVMLError.
  tick([{ gpu_id: 'nvidia0', proc: null, mem: null, temperature: 55 }]);
  assert.equal(evaluate(context, 'history.gpus[0].at(-1)'), null);
  assert.equal(evaluate(context, 'history.gpuMems[0].at(-1)'), null);
  assert.equal(label('gpu-usage-0'), '--');
  assert.equal(label('gpu-mem-used-0'), '--');
  assert.equal(label('gpu-mem-total-0'), '24.0');
  assert.equal(context.statuses.gpu, false);
  assert.equal(context.statuses['gpu-mem'], false);
  assert(!warnings.gpu && !warnings['gpu-mem']);
  frame(2350);
  assert.equal(label('gpu-usage-0'), '--', 'old frames cannot restore unavailable utilization');
  assert.equal(label('gpu-mem-used-0'), '--', 'old frames cannot restore unavailable memory');
  tick([{ proc: 0, mem: 0 }]);
  assert.equal(label('gpu-usage-0'), '0', 'zero utilization is a valid reading');
  assert.equal(label('gpu-mem-used-0'), '0.0', 'zero used memory is a valid reading');
  assert(context.statuses.gpu && context.statuses['gpu-mem']);
  tick([{ proc: null, mem: 25 }]);
  assert.equal(context.statuses.gpu, false);
  assert.equal(context.statuses['gpu-mem'], true);
  assert.equal(label('gpu-mem-used-0'), '6.0');
  tick([{ proc: 50, mem: null }]);
  assert.equal(context.statuses.gpu, true);
  assert.equal(context.statuses['gpu-mem'], false);
  tick([{ proc: null, mem: 50 }, { proc: 90, mem: null }]);
  assert.deepEqual(plain(evaluate(context, 'history.gpus.map(a => a.at(-1))')), [null, 90]);
  assert.deepEqual(plain(evaluate(context, 'history.gpuMems.map(a => a.at(-1))')), [12, null]);
  assert(context.statuses.gpu && context.statuses['gpu-mem'], 'partial multi-GPU readings remain visible');
  assert(warnings.gpu && !warnings['gpu-mem']);
  for (const memory_total of [null, 0, NaN, Infinity]) {
    context.dataCache.gpuInfo.data = [{ index: 0, memory_total }];
    tick([{ proc: 50, mem: 90 }]);
    assert.equal(context.statuses['gpu-mem'], false, 'memory needs a readable total');
    assert.equal(label('gpu-mem-used-0'), '--');
    assert.equal(label('gpu-mem-total-0'), '--');
    assert.equal(evaluate(context, 'history.gpuMems[0].at(-1)'), null);
  }
  context.dataCache.gpuInfo.data = [{ index: 0, memory_total: 24576 }, { index: 1, memory_total: 81920 }];
  tick([{ gpu_id: 'nvidia1', proc: 71, mem: 50 }]);
  assert.equal(label('gpu-mem-total-0'), '80.0', 'GPU 1 alone does not borrow GPU 0 memory');
  assert.equal(context.charts.gpu.data.datasets[0].label, 'GPU 1');
  tick([{ gpu_id: 'nvidia0', proc: 10, mem: 50 }, { gpu_id: 'nvidia1', proc: 72, mem: 50 }]);
  tick([{ gpu_id: 'nvidia1', proc: 73, mem: 50 }, { gpu_id: 'nvidia0', proc: 11, mem: 50 }]);
  assert.deepEqual(plain(evaluate(context, 'history.gpus[0].slice(-3)')), [71, 72, 73]);
  assert.deepEqual(plain(evaluate(context, 'history.gpus[1].slice(-2)')), [10, 11]);
  assert.equal(label('gpu-mem-used-0'), '40.0');
  tick([{ gpu_id: null, proc: 50, mem: 50 }]);
  assert.equal(label('gpu-mem-total-0'), '--', 'an unidentified GPU cannot borrow another device memory total');
  assert.deepEqual(context.errors, []);
}

function testGpuInfoUnavailableReadings() {
  const context = liveContext(['gpu-info-card', 'gpu-info-content', 'gpu-value', 'gpu-mem-value']);
  context.charts = { gpu: makeChart(), gpuMem: makeChart() };
  context.updateGpuLegend = () => {};
  context.updateCacheDisplay = () => {};
  context.escapeHtml = String;
  context.abbreviateGpuName = String;
  evaluate(context,
    between(app, 'function renderGpuInfo', 'function renderCpuInfo') +
    'function tickGpu() {' + between(app, "  guard('gpu',", "  guard('network',") + '}');
  const info = { index: 0, name: 'NVIDIA A100', driver_version: 'test',
    utilization: null, temperature: 55, memory_used: 12288, memory_total: 24576 };
  context.dataCache.gpuInfo = { data: [info] };
  context.renderGpuInfo([info]);
  const html = () => context.elements.get('gpu-info-content').innerHTML;
  assert(html().includes('GPU 0: NVIDIA A100'));
  assert(html().includes('Util: --%'));
  assert(html().includes('Temp: 55°C'));
  assert(html().includes('Mem: 12.0 / 24.0 GiB'));
  context.gpu = { ok: true, data: [{ gpu_id: 'nvidia0', proc: null, mem: 50 }] };
  context.tickGpu();
  assert.equal(context.elements.get('gpu-mem-used-0').textContent, '12.0');
  assert.equal(evaluate(context, 'history.gpuMems[0].at(-1)'), 12);
  assert.equal(context.statuses['gpu-mem'], true, 'unavailable utilization does not hide valid memory');
  for (const unavailable of [null, undefined, NaN, Infinity]) {
    context.renderGpuInfo([{ ...info, utilization: unavailable, temperature: unavailable,
      memory_used: unavailable, memory_total: unavailable }]);
    assert(html().includes('Util: --%'));
    assert(html().includes('Temp: --°C'));
    assert(html().includes('Mem: -- / -- GiB'));
  }
  context.renderGpuInfo([{ ...info, utilization: 0, temperature: 0, memory_used: 0 }]);
  assert(html().includes('Util: 0%'));
  assert(html().includes('Temp: 0°C'));
  assert(html().includes('Mem: 0.0 / 24.0 GiB'), 'genuine zeros remain visible');
  assert.deepEqual(context.errors, []);
}

function testDriveTemperatureFreshness() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'power-card']);
  let now = 100000000;
  context.Date = { now: () => now };
  context.sensors = { ok: false };
  context.gpu = { ok: false };
  context.charts = { temps: makeChart(), fans: makeChart() };
  context.sensorsAgeText = () => '';
  context.abbreviateSensorLabel = label => label;
  context.getTempColor = () => '#123456';
  evaluate(context,
    between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    'function tickTemps() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  context.dataCache.storageHealth = {
    lastUpdate: now,
    data: { status: 'ok', age_sec: 59 * 60, drives: [{ device: 'sda', temperature_c: 35 }] },
  };
  context.tickTemps();
  assert.equal(context.statuses.temps, true);
  assert.deepEqual(plain(context.charts.temps.data.datasets[0].data), [35]);
  // Failed HTTP refreshes leave the last successful cache untouched.
  now += 2 * 60000;
  context.tickTemps();
  assert.equal(context.statuses.temps, false, 'the snapshot expires based on its age before and after retrieval');
  // Expired drive data must not hide fresh readings from another source.
  context.sensors = { ok: true, data: [{ type: 'temperature_core', label: 'Board', value: 42 }] };
  context.tickTemps();
  assert.equal(context.statuses.temps, true);
  assert.deepEqual(plain(context.charts.temps.data.labels), ['Board']);
  // A recovered HTTP fetch restores the drive reading.
  context.dataCache.storageHealth = {
    lastUpdate: now, data: { status: 'ok', age_sec: 10, drives: [{ device: 'sda', temperature_c: 36 }] },
  };
  context.tickTemps();
  assert.deepEqual(plain(context.charts.temps.data.labels), ['Board', 'sda']);
  for (const age_sec of [undefined, null, '10', Infinity, NaN]) {
    context.dataCache.storageHealth.data.age_sec = age_sec;
    assert.equal(context.getFreshSnapshot('storageHealth', 3600000), null, 'invalid snapshot ages are not fresh');
  }
  context.dataCache.storageHealth.data.age_sec = 0;
  context.dataCache.storageHealth.data.status = 'stale';
  assert.equal(context.getFreshSnapshot('storageHealth', 3600000), null, 'server stale status remains authoritative');
  context.dataCache.storageHealth.data.status = 'ok';
  now += 24 * 3600000;
  assert.equal(context.getFreshSnapshot('storageHealth', 3600000), null, 'long-failed refetches cannot retain fresh drive data');
  assert.deepEqual(context.errors, []);
}

// A box with no temperature source (an OpenWrt router without thermal zones)
// hides the card like fans/power; failed or stale sources keep it red.
// config.json temp_labels renames a sensor on the card; temp_thresholds gives
// it its own orange line, under either name.
function testTempLabelsAndLimits() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'power-card']);
  context.charts = { temps: makeChart(), fans: makeChart() };
  context.sensorsAgeText = () => '';
  context.getTempColor = (value, warning, critical) => `${value}/${warning}/${critical}`;
  evaluate(context,
    between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    'function tickTemps() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  context.gpu = { ok: false };
  context.sensors = { ok: true, data: [
    { type: 'temperature_core', label: 'loc1', value: 52, warning: 120, critical: 110 },
    { type: 'temperature_core', label: 'board', value: 70, warning: 65, critical: 80 },
    { type: 'temperature_core', label: 'hot', value: 99, warning: 65, critical: 80 },
  ] };
  evaluate(context, `dashboardConfig = { temp_labels: { loc1: 'I350 NIC' },
    temp_thresholds: { 'I350 NIC': 95, loc1: 'junk', hot: 100, board: 'junk' } };`);
  context.tickTemps();
  assert.deepEqual(context.errors, []);
  assert.deepEqual(plain(context.charts.temps.data.labels), ['I350 NIC', 'board', 'hot']);
  assert.deepEqual(plain(context.charts.temps.data.datasets[0].backgroundColor),
    ['52/95/110', '70/65/80', '99/100/110'],
    'own limit by display name or sensor name; critical stays above it; junk is ignored');
  const fan = '@pci0000:00/0000:01:00.0/amdgpu/fan1';
  assert.equal(context.tempDisplayLabel(fan), 'amdgpu fan1 (0000:01:00.0)');
  assert.equal(context.tempDisplayLabel(fan.replace('01:00.0', '02:00.0')), 'amdgpu fan1 (0000:02:00.0)');
  context.dashboardConfig.sensor_labels = { [fan]: 'Front GPU fan' };
  assert.equal(context.tempDisplayLabel(fan), 'Front GPU fan');
  context.dashboardConfig.sensor_labels['amdgpu fan1'] = 'Original fan alias';
  assert.equal(context.tempDisplayLabel(fan, 'amdgpu fan1'), 'Front GPU fan', 'an id alias takes precedence');
  delete context.dashboardConfig.sensor_labels[fan];
  assert.equal(context.tempDisplayLabel(fan, 'amdgpu fan1'), 'Original fan alias', 'display aliases do not require migration to ids');
  assert.equal(context.tempDisplayLabel(fan, 'Processor Fan'), 'Processor Fan', 'an available kernel label wins over an id-built name');
  const otherFan = fan.replace('01:00.0', '02:00.0');
  const fanLabels = { [fan]: 'Processor Fan', [otherFan]: 'Processor Fan' };
  assert.deepEqual(plain(context.historySensorLabels([fan, otherFan], fanLabels)), ['Processor Fan', 'Processor Fan'],
    'equal sensor names do not grow path suffixes');
  const removedFan = fan.replace('01:00.0', '03:00.0');
  context.dashboardConfig.sensor_labels[removedFan] = 'Old GPU fan';
  assert.deepEqual(plain(context.historySensorLabels([removedFan])), ['Old GPU fan'],
    'an explicit alias works before a live poll and for removed hardware');
  assert.equal(context.tempDisplayLabel('legacy fan'), 'legacy fan');
  const composite = 'Composite [pci0000:00/0000:01:00.0/temp1]';
  assert.equal(context.tempDisplayLabel(composite), 'Composite', 'an unambiguous history label hides its physical path');
  assert.equal(context.abbreviateSensorLabel(composite), 'NVMe');
  assert.equal(context.abbreviateSensorLabel('Package id 0 [platform/coretemp.0/temp1]'), 'Pkg');
  context.dashboardConfig.temp_thresholds.Composite = 65;
  assert.equal(context.measurementTempLimit({ label: composite }), 65, 'qualified history keys retain plain-name thresholds');
  context.dashboardConfig.temp_thresholds[composite] = 75;
  assert.equal(context.measurementTempLimit({ label: composite }), 75, 'an identity-specific threshold takes precedence');
  const otherComposite = composite.replace('01:00.0', '02:00.0');
  assert.deepEqual(plain(context.historySensorLabels([composite, otherComposite])),
    ['Composite', 'Composite'], 'physical keys stay out of display labels');
  assert.deepEqual(plain(context.historySensorLabels(['Composite', composite])), ['Composite', 'Composite'],
    'legacy and new series may share a display name');
  context.dashboardConfig.sensor_labels.Composite = 'Drive temperature';
  assert.equal(context.tempDisplayLabel(composite), 'Drive temperature', 'Lua physical keys preserve old display aliases');
  assert.deepEqual(plain(context.historySensorLabels(['Composite', composite])), ['Composite', 'Drive temperature'],
    'a replaced plain-label series stays raw while its identified counterpart uses the alias');
  assert.deepEqual(plain(context.historySensorLabels(['Composite'])), ['Drive temperature'],
    'a plain key alone does not prove that its identity changed');
  context.dashboardConfig.sensor_labels[composite] = 'Primary drive';
  assert.equal(context.tempDisplayLabel(composite), 'Primary drive');
  const aggregated = context.aggregateCoreTemps([
    { label: 'Core 0', value: 40 }, { label: 'Core 1 [platform/coretemp.0/temp3]', value: 60 },
    { label: composite, value: 30 },
  ]);
  assert.equal(aggregated.cores.median, 50, 'old and physical-key CPU samples retain their core band');
  assert.deepEqual(plain(aggregated.rest), [{ label: composite, value: 30 }]);
  context.dashboardConfig.temp_thresholds = { 'Core 1': 40 };
  context.sensors.data = [
    { type: 'temperature_core', label: 'Core 0', value: 70, warning: 80, critical: 90 },
    { type: 'temperature_core', label: 'Core 1', value: 50, warning: 80, critical: 90 },
    { type: 'temperature_core', label: 'Cores', value: 30, warning: 80, critical: 90 },
  ];
  context.tickTemps();
  assert.deepEqual(plain(context.charts.temps.data.datasets[0].data), [[50, 70], 30]);
  assert.equal(context.charts.temps.data.datasets[0].backgroundColor[0], '50/40/90', 'the cooler core exceeds its own limit');
  assert.deepEqual(plain(context.charts.temps.data.datasets[1].data), [60, null], 'a real Cores sensor is not the generated core band');
  assert.equal(context.charts.temps._coreBandIndex, 0, 'band tooltips use the generated row identity');
  context.dashboardConfig.temp_thresholds = { 'Core 1': 60 };
  context.tickTemps();
  assert.equal(context.charts.temps.data.datasets[0].backgroundColor[0], '70/80/90', 'the hottest core is not judged against a cooler core limit');
  assert.deepEqual(context.errors, []);

}

function testTempsWithoutSensors() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'power-card']);
  context.charts = { temps: makeChart(), fans: makeChart() };
  context.sensorsAgeText = () => '';
  context.abbreviateSensorLabel = label => label;
  context.getTempColor = () => '#123456';
  evaluate(context,
    between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    'function tickTemps() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  const card = context.elements.get('temps-card');
  const tick = (sensors, gpu = { ok: false, errorType: 'unavailable' }) => {
    Object.assign(context, { sensors, gpu });
    context.tickTemps();
    return [context.statuses.temps, card.style.display];
  };
  assert.deepEqual(tick({ ok: false }), [false, ''], 'a failed sensors fetch is shown red');
  assert.deepEqual(tick({ ok: true, data: [] }), [true, 'none'], 'no temperature source is hidden, not failed');
  assert.deepEqual(tick({ ok: true, data: [{ type: 'temperature_core', label: 'cpu', value: 50 }] }), [true, ''], 'readings bring it back');
  assert.deepEqual(tick({ ok: true, data: [] }, { ok: false, errorType: 'http' }), [false, ''], 'a failed GPU source stays red');
  context.dataCache.storageHealth = { lastUpdate: 1, data: { status: 'ok', age_sec: 0, drives: [{ device: 'sda', temperature_c: 30 }] } };
  assert.deepEqual(tick({ ok: true, data: [] }), [false, ''], 'stale drive temperatures stay red');
  assert.deepEqual(context.errors, []);
}

// Glances returning no mounts hides Drive Usage; a hidden card is not a failed one.
function testDriveUsageHidden() {
  const context = liveContext(['drive-usage-card', 'drive-usage-content']);
  context.updateCacheDisplay = () => {};
  evaluate(context, between(app, 'function renderDrives', '// The process table: per-process'));
  context.statuses['drive-usage'] = false;  // e.g. an earlier failed fetch
  context.renderDrives([]);
  assert.equal(context.elements.get('drive-usage-card').style.display, 'none');
  assert.equal(context.statuses['drive-usage'], true, 'the header must not stay Partial for a hidden card');
}

function testSensorFreshness() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'fans-value', 'power-card', 'power-value',
    'power-bar', 'power-readings', 'hardware-content', 'hardware-value', 'snapshot-age']);
  let now = 100000000;
  context.Date = { now: () => now };
  context.sensors = { ok: false };
  context.gpu = { ok: false };
  context.charts = { temps: makeChart(), fans: makeChart() };
  context.sensorsAgeText = () => '';
  context.abbreviateSensorLabel = value => value;
  context.getTempColor = () => '#123456';
  context.escapeHtml = String;
  context.hwHint = () => '';
  context.updateCardCritical = () => {};
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context,
    between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll') +
    'function tickTemps() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  const snapshot = { status: 'ok', age_sec: 299, alarms: [],
    temps: [{ label: 'BMC Board', value: 42 }], fans: [{ label: 'Fan1', value: 1200 }],
    power: [{ label: 'Pwr Consumption', value: 100, reading: '100 Watts' }] };
  context.dataCache.sensors = { lastUpdate: now, data: snapshot };
  const render = () => {
    context.tickTemps();
    // Storage health still succeeds while sensor refetches fail and leave the
    // previous sensor cache untouched. A total backend outage shows an error.
    context.renderHardware({ status: 'ok', age_sec: 30, alarms: [] });
  };
  render();
  assert.equal(context.elements.get('hardware-value').textContent, 'all clear');
  assert.equal(context.statuses.temps, true);
  assert.equal(context.elements.get('fans-card').style.display, '');
  assert.equal(context.elements.get('power-card').style.display, '');
  now += 2000;
  render();
  assert.equal(context.elements.get('hardware-value').textContent, 'sensors stale');
  assert(!context.elements.get('hardware-content').innerHTML.includes('no alarms'));
  assert.equal(context.statuses.temps, false, 'a 301-second-old snapshot is unavailable');
  assert.equal(context.elements.get('fans-card').style.display, 'none');
  assert.equal(context.elements.get('power-card').style.display, 'none');
  context.sensors = { ok: true, data: [{ type: 'temperature_core', label: 'CPU', value: 39 }] };
  render();
  assert.deepEqual(plain(context.charts.temps.data.labels), ['CPU'], 'live Glances temperatures stay visible');
  context.dataCache.sensors = { lastUpdate: now, data: { ...snapshot, age_sec: 0, alarms: ['Fan fault'] } };
  render();
  assert.equal(context.elements.get('hardware-value').textContent, '1 issue');
  assert(context.elements.get('hardware-content').innerHTML.includes('Fan fault'));
  assert.deepEqual(plain(context.charts.temps.data.labels), ['CPU', 'BMC Board']);
  assert.equal(context.elements.get('fans-card').style.display, '');
  assert.equal(context.elements.get('power-card').style.display, '');
  context.dataCache.sensors.data.status = 'stale';
  render();
  assert.equal(context.elements.get('hardware-value').textContent, 'sensors stale', 'server stale status remains authoritative');
  assert.deepEqual(context.errors, []);
}

// The Hardware card says since when each alarm has been there (the collector's
// alarm_items), keeps showing one that could not be re-checked, and lists the
// newest lines of the alarm log.
function testHardwareSince() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  const now = Date.UTC(2026, 10, 24, 8, 0, 0);
  context.Date = class extends Date { static now() { return now; } };
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  context.hwHint = text => text.startsWith('journal:') ? 'journalctl' : text.startsWith('sd') ? 'smartctl' : '';
  context.updateCardCritical = (id, bad) => { context.statuses.critical = bad; };
  context.updateCardWarning = (id, value) => { context.statuses.warning = value > 0; };
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll'));
  const html = () => context.elements.get('hardware-content').innerHTML;
  const header = () => context.elements.get('hardware-value').textContent;
  const t = Math.floor(now / 1000);
  const item = (key, text, since, extra = {}) => ({ key, text, since, ...extra });
  const journal = ['journal: chassis-fans: failsafe (1 in 24h, at 2026-11-23 15:28)', 'journal: kernel: NVRM (1 in 24h, at 2026-11-24 01:24)'];
  const state = { status: 'ok', age_sec: 30,
    alarms: ['sde: reallocated=8', ...journal],
    alarm_items: [item('smart/S/reallocated', 'sde: reallocated=8', t - 2 * 86400 - 3600, { value: 8, initial: true }),
      item('journal/aaaa', journal[0], t - 5 * 3600), item('journal/bbbb', journal[1], t - 120)],
    alarm_held: [item('smart/S2/health', 'sdb: SMART health FAILED', t - 86400 * 9, { unchecked_since: t - 1800 }),
      item('x', 'absent for one run: flap damping, not shown', t, { absent: 1 })] };
  context.dataCache.sensors = { lastUpdate: now, data: { status: 'ok', age_sec: 5,
    alarms: ['GPU 1: thermal slowdown active (sw)'], alarm_items: [item('gpu/1/slowdown', 'GPU 1: thermal slowdown active (sw)', t - 59)] } };

  // The server's own fan alarm arrives the same way, with since when.
  const fan = 'fan cpu: 0 RPM, below its 300 RPM minimum';
  context.renderHardware({ ...state, sensor_alarms: [fan], sensor_alarm_items: [item('fan/cpu', fan, t - 7 * 60)] });
  assert.equal(header(), '5 issues');
  assert(html().includes(fan) && html().includes('(7m)'));
  assert(html().includes(`hw-pill-bad">critical</span> ${fan}`), 'an alarm row starts with its severity badge');

  context.renderHardware(state);
  assert.equal(header(), '4 issues');
  // The date as the card must print it, worked out here and not by the code under test.
  const stamp = seconds => { const d = new Date(seconds * 1000), p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; };
  assert.equal(context.sinceText(t - 2 * 86400 - 3600), `${stamp(t - 2 * 86400 - 3600)} (2d 1h)`);
  assert.match(context.sinceText(t), /^2026-11-2[345] \d\d:\d\d \(\d+s\)$/);
  assert.equal(context.sinceText(t + 3600), `${stamp(t + 3600)} (0s)`, 'a time in the future is not a negative age');
  for (const bad of [null, undefined, NaN, Infinity, 1e18, '5']) assert.equal(context.sinceText(bad), '', `no date from ${bad}`);
  assert(html().includes(`seen since ${context.sinceText(t - 2 * 86400 - 3600)}`) && html().includes('(2d 1h)'), 'an alarm older than the history says so');
  assert(html().includes(`>since ${context.sinceText(t - 5 * 3600)}<`) && html().includes('(5h)') && html().includes('(2m)') && html().includes('(59s)'));
  assert.equal(html().split('check: journalctl').length - 1, 1, 'two journal lines in a row share one hint');
  assert(html().indexOf('check: journalctl') > html().indexOf('NVRM'), 'after the last of them');
  assert(html().includes('check: smartctl'));
  assert(html().includes('sdb: SMART health FAILED<br>Not re-checked for 30m'));
  assert(html().includes(`title="Alarm since ${context.sinceText(t - 86400 * 9)}; Not re-checked since ${context.sinceText(t - 1800)}"`),
    'held timestamps remain available without repeating them in the compact row');
  assert(!html().includes('flap damping') && !html().includes('Alarm history'));

  // Nothing wrong that could be checked, but one alarm that could not: not "all clear".
  context.dataCache.sensors.data = { status: 'ok', age_sec: 5, alarms: [] };
  context.renderHardware({ ...state, alarms: [], alarm_items: [] });
  assert.deepEqual([header(), context.elements.get('hardware-value').className, context.statuses.warning, context.statuses.critical],
    ['1 unchecked', 'value text-warning', true, false]);
  assert(!html().includes('no alarms') && html().includes('Not re-checked'));

  // A collector from before alarm_items, or an entry that is not for this line: the text alone.
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: ['md0: DEGRADED (1 missing)'] });
  assert.equal(header(), '1 issue');
  assert(!html().includes('since '));
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: ['a'], alarm_items: [item('k', 'another text', t)] });
  assert(!html().includes('since '));

  // The latest three alarm transitions are visible without opening the full history card.
  const at = seconds => new Date((t - seconds) * 1000).toISOString();
  // Text from the box is escaped wherever it is shown.
  const markup = 'journal: app: <b>&"x"';
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: [markup], alarm_items: [item('journal/m', markup, t - 60)],
    alarm_held: [item('h', '<i>held', t - 60, { unchecked_since: t })] });
  assert(html().includes('journal: app: &lt;b>&amp;&quot;x&quot;') && html().includes('&lt;i>held') && !html().includes('<b>') && !html().includes('<i>'));

  context.dataCache.alarms = { lastUpdate: now, data: { recent: [
    { timestamp: at(9000), event: 'raised', text: 'too old to show' },
    { timestamp: at(8000), event: 'raised', text: 'sde: reallocated=8', initial: true },
    { timestamp: at(7000), event: 'gap', from: 'x', to: 'y' },
    { timestamp: at(6000), event: 'changed', text: 'sde: reallocated=9', was: 8, value: 9 },
    { timestamp: at(5000), event: 'boot', kernel: '6.8.0-149-generic', previous: { clean: false, ended: '2026-11-24T01:21:26+00:00' } },
    { timestamp: 'not a time', event: 'raised', text: 'unreadable line' }, null,
    { timestamp: at(4000), event: 'raised', text: 'GPU 1: thermal slowdown active (sw)' },
    { timestamp: at(2800), event: 'cleared', text: 'GPU 1: thermal slowdown active (sw)', active_for_s: 1200 },
  ] } };
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: [] });
  const recent = context.hardwareAlarmHistoryHTML();
  assert(recent.includes('46m ago cleared') && recent.includes(`title="${context.alarmTime(t - 2800)}"`),
    'the preview uses relative ages while keeping the exact event time available');
  assert(recent.includes('cleared after 20m: GPU 1'));
  assert(recent.includes('raised: GPU 1') && recent.includes('sde: reallocated=8'));
  assert(recent.indexOf('cleared after') < recent.indexOf('raised: GPU 1'));
  assert(!recent.includes('too old') && !recent.includes('unreadable') && !recent.includes('gap') && !recent.includes('reallocated=9'));
  // Lines that lack what they should have are shown without the missing part, or not at all.
  context.dataCache.alarms.data.recent = [
    { timestamp: at(500), event: 'changed', text: '<s>sde', value: 9 },
    { timestamp: at(400), event: 'raised' },
    { timestamp: at(300), event: 'boot', previous: { clean: false } },
    { timestamp: at(200), event: 'cleared', text: 'x', active_for_s: -6000 },
    { timestamp: 4e22, event: 'raised', text: 'no such date' },
  ];
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: [] });
  const odd = context.hardwareAlarmHistoryHTML();
  assert(odd.includes(' cleared: x') && !odd.includes('booted') && !odd.includes('sde'));
  assert(!odd.includes('undefined') && !odd.includes('NaN') && !odd.includes('after -') && !odd.includes('no such date'), odd);
  assert.equal((odd.match(/class="hw-row"/g) || []).length, 1, 'only readable lifecycle events are previewed');
  // Historical facts remain visible when a refresh has not succeeded recently.
  context.dataCache.alarms.lastUpdate = now - 6 * 60 * 1000;
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: [] });
  assert(html().includes('Alarm history') && html().includes('previously fetched'));
  context.historyMetricAvailable = metric => metric === 'alarms';
  context.renderHardwareError();
  assert(html().includes('Error loading alarms') && html().includes(' cleared: x'));
  assert(html().includes('class="history-settings-btn" data-history-metric="alarms"'));
  assert.equal(header(), '--', 'cached history does not imply current health');
  assert.equal(context.statuses.hardware, false, 'failed current health retains the error state');
  assert.equal(context.elements.get('hardware-content').onclick, null);
  assert.deepEqual(context.errors, []);
}

// Absent hardware is absent: a box with no BMC and no EDAC gets no Memory rows
// (the collector writes null for both), and the check hint names only the tools
// for what is present.
function testHardwareMemoryRows() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  context.Date = { now: () => 100000000 };
  context.escapeHtml = String;
  context.hwHint = () => '';
  context.updateCardCritical = () => {};
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll'));
  const html = data => {
    context.renderHardware({ status: 'ok', age_sec: 30, alarms: [], info: [], ...data });
    return context.elements.get('hardware-content').innerHTML;
  };
  const none = html({ edac: null, sel_memory: null, sel_hardware: null });
  assert(!none.includes('Memory'), 'no Memory section without a BMC or EDAC');
  assert(!none.includes('ECC since boot') && !none.includes('BMC log'));
  const ecc = html({ edac: { uptime_seconds: 7200, ce_total: 0, ue_total: 0 }, sel_memory: null, sel_hardware: null });
  assert(ecc.includes('ECC since boot (2h): 0 corrected, 0 uncorrectable'));
  assert(ecc.includes('check: sudo ras-mc-ctl --errors') && !ecc.includes('ipmitool'));
  assert(ecc.includes('<details data-hardware-details >'), 'secondary diagnostics start collapsed');
  context.elements.get('hardware-content').querySelector = selector => selector === '[data-hardware-details]' ? { open: true } : null;
  const server = html({ edac: { uptime_seconds: 7200, ce_total: 0, ue_total: 0 },
    sel_memory: { count: 0, recent: [] }, sel_hardware: { count: 0, recent: [] } });
  assert(server.includes('BMC log, memory events: 0 lifetime'));
  assert(server.includes('check: sudo ipmitool sel elist; sudo ras-mc-ctl --errors'));
  assert(server.includes('<details data-hardware-details open>'), 'refresh keeps diagnostics expanded');
  const edac = { edac: { uptime_seconds: 7200, ce_total: 0, ue_total: 0 }, sel_memory: null, sel_hardware: null };
  context.elements.get('hardware-content').querySelector = () => null;
  context.panelOpen = key => key === 'details:hardwareDetails';
  assert(html(edac).includes('<details data-hardware-details open>'), 'after a reload, as this browser left it');
  context.elements.get('hardware-content').querySelector = selector => selector === '[data-hardware-details]' ? { open: false } : null;
  assert(html(edac).includes('<details data-hardware-details >'), 'the page as shown wins over the saved state');
  context.panelOpen = () => false;
}

function testGpuDescriptorPrecedence() {
  const context = liveContext([]);
  const collector = { gpus: [{ index: 0, mem_c: 70, limits: { max_op: 60, slowdown: 65 } }] };
  const descriptor = { id: 'gpu:one', source: 'nvidia', metric: 'temps', kind: 'gpu_core',
    gpu_index: 0, label: 'GPU 0', unit: 'C', value: 50, warning: 80, critical: 90 };
  for (const source of ['nvidia', 'glances']) {
    const gpu = { index: 0, gpu_id: 'nvidia0', temperature: 99, measurements: [descriptor] };
    const read = () => context.liveSensorReadings([], source === 'glances' ? [gpu] : [], collector, null, source === 'nvidia' ? [gpu] : []);
    const rows = read();
    assert.equal(rows.length, 1, 'normalized readings are not supplemented from an older collector snapshot');
    assert.equal(rows[0].value, 50);
    assert.equal(rows[0].warning, 80, 'the browser does not reinterpret normalized limits');
    context.dashboardConfig.temp_thresholds = { 'gpu:one': 75 };
    assert.equal(context.temperatureReading(rows[0]).warning, 75, 'user display overrides still apply');
    gpu.measurements = [];
    assert.equal(read().length, 0, 'an explicitly empty normalized response is authoritative');
  }
  const legacy = context.liveSensorReadings([], [], collector, null, [{ index: 0, temperature: 50 }]);
  assert.equal(legacy.find(row => row.kind === 'gpu_core').warning, 60, 'older servers retain the collector fallback');
  assert.equal(legacy.find(row => row.kind === 'gpu_memory').value, 70);
  assert.equal(descriptor.warning, 80, 'cached descriptors remain unchanged');
}

// hwmon power (/api/4/sensors rows of type 'power') joins the bar as a part; a
// whole-machine reading is the total, and the BMC's wins over an hwmon meter. No
// PSU in config means no dashed line and no PSU warning.
function testVoltageReadings() {
  const context = liveContext([]);
  context.setHtml = (el, html) => { el.innerHTML = html; };
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  const rows = context.liveSensorReadings([
    { type: 'voltage', id: 'a', label: '<input>', value: 1.234, unit: 'V', observed_at: 100, retained: true },
    { type: 'voltage', id: 'b', label: 'Negative', value: -12, unit: 'V' },
    { type: 'voltage', id: 'c', label: 'Zero', value: 0, unit: 'V' },
  ], [], {status: 'ok', voltage: [{id: 'd', label: 'BMC', value: null, unit: 'V'}]}, null, []);
  assert.equal(rows.length, 4);
  assert(rows.every(row => row.metric === 'voltage' && row.unit === 'V'));
  context.renderVoltageReadings(rows);
  const html = context.elements.get('voltage-readings').innerHTML;
  assert(html.includes('&lt;input>') && !html.includes('<input>'));
  assert(html.includes('Read ') && html.includes('(cached)'), 'cached voltage exposes its own read time on hover');
  for (const value of ['1.234 V', '-12.000 V', '0.000 V', '-- V']) assert(html.includes(value));
  assert.equal(context.elements.get('voltage-card').style.display, '');
  context.renderVoltageReadings([], {hwmon: false, bmc: false});
  assert.equal(context.elements.get('voltage-card').style.display, '', 'source failure keeps a visible no-data card');
  assert.equal(context.statuses.voltage, false);
  const missing = context.elements.get('voltage-readings').innerHTML;
  assert(!missing.includes('1.234 V') && !missing.includes('-12.000 V'), 'failed source does not leave stale voltages visible');
  assert.equal((missing.match(/-- V/g) || []).length, 4, 'known channels remain listed as unavailable');
  context.renderVoltageReadings([], {hwmon: true, bmc: true});
  assert.equal(context.elements.get('voltage-card').style.display, 'none', 'unsupported hardware has no empty card');
  assert.equal(context.statuses.voltage, true);
  context.renderVoltageReadings([], {hwmon: false, bmc: false});
  assert.equal(context.statuses.voltage, true, 'an unobserved unavailable source does not fail a hidden card');
  const configured = [
    {id: 'rail', selector: 'ipmi:7.1:60h', metric: 'voltage', source: 'bmc', label: 'Rail', value: null},
    {id: 'flag', metric: 'voltage', source: 'bmc', label: 'VCORE PG', kind: 'discrete', value: null},
    {id: 'hidden', metric: 'voltage', source: 'bmc', label: 'Aux', value: 3.3},
  ];
  context.dashboardConfig.voltage = {exclude: ['Aux'], labels: {'ipmi:*': 'PSU input'}};
  context.renderVoltageReadings(configured, {hwmon: true, bmc: true});
  let configuredHtml = context.elements.get('voltage-readings').innerHTML;
  assert(configuredHtml.includes('PSU input') && configuredHtml.includes('-- V'), 'unreadable numeric rail remains individually visible');
  assert(configuredHtml.includes('Status flags') && !configuredHtml.includes('3.300 V'), 'flags are grouped and excludes are display-only');
  assert.equal(configured[0].label, 'Rail', 'display configuration never rewrites input evidence');
  context.dashboardConfig.voltage.include = [];
  context.renderVoltageReadings(configured, {hwmon: true, bmc: true});
  assert.equal(context.elements.get('voltage-card').style.display, 'none');
  delete context.dashboardConfig.voltage;
  assert(context.voltagePatternMatches('[channel]*', {id: '[channel]123'}), 'literal bracket identities are not regex syntax');
  assert(!context.voltagePatternMatches('[channel]*', {id: 'c123'}));
  for (const identity of [{id: 'duplicate'}, {key: false}, {id: 'observation', identity_scope: 'observation'}]) {
    const duplicate = [1, 5].map(value => ({...identity, source: 'hwmon', label: 'Input', value, unit: 'V'}));
    context.renderVoltageReadings(duplicate, {hwmon: true});
    for (let i = 0; i < 3; i++) {
      context.renderVoltageReadings([{...duplicate[0], label: `Changed label ${i}`}], {hwmon: false});
      const unavailable = context.elements.get('voltage-readings').innerHTML;
      assert.equal((unavailable.match(/-- V/g) || []).length, 2, 'ambiguous channels neither collapse nor multiply during an outage');
      assert.equal(context.elements.get('voltage-value').textContent, '0 / 2 sensors');
    }
  }
  context.renderVoltageReadings([{id: 'known', source: 'hwmon', label: 'Known', value: 1}], {hwmon: true});
  for (let i = 0; i < 3; i++) {
    context.renderVoltageReadings([
      {id: 'known', source: 'hwmon', label: 'Known renamed', value: 2},
      {id: 'new', source: 'hwmon', label: 'Newly identified', value: 3},
      {source: 'hwmon', label: `Unidentified ${i}`, value: 4},
    ], {hwmon: false});
    const unavailable = context.elements.get('voltage-readings').innerHTML;
    assert.equal((unavailable.match(/-- V/g) || []).length, 3, 'new stable IDs join the failed inventory without accumulating unknown labels');
    assert(unavailable.includes('Known renamed') && unavailable.includes('Newly identified'));
  }
}

function testVoltageSourceFreshness() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'fans-value', 'power-card', 'power-value',
    'power-bar', 'power-readings', 'snapshot-age']);
  let now = 100000000;
  context.Date = {now: () => now};
  const hw = {type: 'voltage', id: 'hw', label: 'Local input', value: 1.234, unit: 'V'};
  context.sensors = {ok: true, data: [hw]};
  context.gpu = {ok: false};
  context.charts = {temps: makeChart(), fans: makeChart()};
  context.sensorsAgeText = () => '';
  context.abbreviateSensorLabel = value => value;
  context.getTempColor = () => '#123456';
  const bmc = {id: 'bmc', label: 'BMC input', value: 12, unit: 'V'};
  context.dataCache.sensors = {lastUpdate: now, data: {status: 'ok', age_sec: 299, voltage: [bmc]}};
  evaluate(context, between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    'function tickVoltage() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  const html = () => context.elements.get('voltage-readings').innerHTML;
  context.tickVoltage();
  assert(html().includes('1.234 V') && html().includes('12.000 V'));
  now += 2000;
  context.tickVoltage();
  assert(html().includes('1.234 V') && html().includes('BMC input') && !html().includes('12.000 V'), 'stale BMC readings become unavailable while hwmon remains live');
  assert.equal(context.statuses.voltage, false);
  context.dataCache.sensors = {lastUpdate: now, data: {status: 'ok', age_sec: 0, voltage_status: 'error', voltage: [{...bmc, value: 99}]}};
  context.tickVoltage();
  assert(!html().includes('99.000 V') && html().includes('1.234 V'), 'partial output of a failed BMC query is never live');
  context.dataCache.sensors.data.voltage_status = 'ok';
  context.sensors = {ok: false};
  context.tickVoltage();
  assert(html().includes('99.000 V') && html().includes('Local input') && !html().includes('1.234 V'), 'hwmon failure retains its unavailable channels alongside healthy BMC values');
  assert.equal(context.statuses.voltage, false);
  context.sensors = {ok: true, data: []};
  context.tickVoltage();
  assert(!html().includes('Local input') && html().includes('99.000 V'), 'successful inventory removes disappeared channels');
  assert.equal(context.statuses.voltage, true);
  context.dataCache.sensors.data = {status: 'ok', age_sec: 0, voltage_status: 'unavailable', voltage: []};
  context.tickVoltage();
  assert.equal(context.elements.get('voltage-card').style.display, 'none');
  assert.equal(context.statuses.voltage, true);
  context.dataCache.sensors.data = {status: 'ok', age_sec: 0, voltage_status: 'disabled', voltage: []};
  context.sensors = {ok: true, data: [hw]};
  context.tickVoltage();
  assert(html().includes('1.234 V') && !html().includes('BMC input'), 'disabling BMC voltage keeps independent hwmon readings');
  context.sensors = {ok: true, data: []};
  context.tickVoltage();
  assert.equal(context.elements.get('voltage-card').style.display, 'none', 'disabled BMC with no hwmon hides voltage card');
  assert.deepEqual(context.errors, []);
}

function testPowerFromHwmonAndTotals() {
  const context = liveContext(['temps-value', 'temps-card', 'fans-card', 'fans-value', 'power-card', 'power-value',
    'power-bar', 'power-readings', 'snapshot-age']);
  const now = 100000000;
  context.Date = { now: () => now };
  context.gpu = { ok: false };
  context.charts = { temps: makeChart(), fans: makeChart() };
  context.sensorsAgeText = () => '';
  context.abbreviateSensorLabel = value => value;
  context.getTempColor = () => '#123456';
  context.escapeHtml = String;
  context.setHtml = (el, html) => { el.innerHTML = html; };
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context,
    between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    'function tickTemps() {' + between(app, "  guard('temps',", "  guard('load',") + '}');
  const retainedTotal = {source: 'bmc', label: 'Total', role: 'total', value: 300, retained: true};
  const freshCpu = {source: 'rapl', label: 'CPU 0', role: 'reading', value: 100};
  context.renderPowerReadings([retainedTotal, freshCpu]);
  assert(!context.elements.get('power-bar').innerHTML.includes('Other / unattributed'), 'cached total cannot form a current breakdown with fresh CPU readings');
  retainedTotal.retained = false;
  context.renderPowerReadings([retainedTotal, freshCpu]);
  assert(context.elements.get('power-bar').innerHTML.includes('Other / unattributed'), 'fresh total and components still form a breakdown');
  context.sensors = { ok: true, data: [
    { type: 'power', label: 'CPU (est.)', value: 64, total: false },
    { type: 'fan_speed', label: 'f71889ed fan1', value: 1600 },
  ] };
  context.tickTemps();
  const bar = () => context.elements.get('power-bar').innerHTML;
  const meters = () => context.elements.get('power-readings').innerHTML;
  assert(bar().includes('CPU (est.)') && meters().includes('independent reading'), 'distinct components share a bar; meter details remain available');
  assert.equal(context.elements.get('power-value').textContent, '≥ 64 W');
  assert.equal((bar().match(/class="segment-bar"/g) || []).length, 1, 'one segmented power bar');
  assert(!bar().includes('class="power-psu"'), 'no PSU marker without a configured capacity');
  // The approved fallback warns on known CPU/GPU parts without inventing a total.
  context.thresholds.power_psu_watts = 430;
  context.thresholds.power_warn_fraction = 300 / 430;
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '≥ 64 W');
  assert.equal(context.elements.get('power-value').className, 'value');
  context.sensors.data[0].value = 310;
  context.tickTemps();
  assert.equal(context.elements.get('power-value').className, 'value text-warning', 'known parts alone can exceed the configured PSU warning');
  assert.equal(context.elements.get('power-value').textContent, '≥ 310 W');
  assert.equal(context.elements.get('power-value').title, 'PSU warning uses selected components: at least 310 W');
  // A PSU rating equal to the bar's fixed scale sits at the right edge, inside
  // the clipped bar rather than just past it.
  context.thresholds.power_max_watts = 430;
  context.tickTemps();
  assert(bar().includes('class="power-psu" style="left:min(100%, calc(100% - 2px))"'), bar());
  delete context.thresholds.power_max_watts;
  const components = [
    { source: 'hwmon', role: 'reading', label: 'CPU (est.)', value: 100 },
    { source: 'rapl', role: 'reading', label: 'CPU 0', value: 90 },
    { source: 'rapl', role: 'reading', label: 'CPU 1', value: 70 },
    { source: 'rapl', role: 'reading', label: 'DRAM 0', value: 30 },
    { source: 'nvidia', role: 'reading', label: 'GPU 0', gpu_index: 0, value: 150 },
    { source: 'bmc', role: 'psu_input', label: 'PSU input', value: 400 },
    { source: 'hwmon', role: 'reading', label: 'Unknown meter', value: 500 },
  ];
  assert.equal(context.powerWarningWatts(components), 350, 'duplicate CPU meters and overlapping/unknown channels are not summed');
  assert.equal(context.powerWarningWatts(components, { value: 200 }), 200, 'whole-machine meter wins');
  context.dashboardConfig.power_components = { include: ['hwmon:Unknown meter'], exclude: ['rapl:DRAM 0'] };
  assert.equal(context.powerWarningWatts(components), 820, 'overrides include independent meters and exclude RAM');
  context.dashboardConfig.power_components.exclude.push('hwmon:Unknown meter');
  assert.equal(context.powerWarningWatts(components), 320, 'exclude takes precedence over include');
  const dram = {source: 'rapl', label: 'DRAM 0', role: 'reading', value: 3,
    id: JSON.stringify(['sensor-v1','rapl','power','/sys/class/powercap/intel-rapl:0:0:dram','','W','boot-a'])};
  const selector = context.powerComponentSelector(dram);
  assert(!selector.includes('boot-a'));
  context.dashboardConfig.power_components = {exclude: [selector]};
  assert.equal(context.powerWarningWatts([{...dram, id: dram.id.replace('boot-a','boot-b')}]), 0, 'selectors survive reboot');
  delete context.dashboardConfig.power_components;
  context.renderPowerReadings([
    {source:'bmc', role:'total', label:'System', value:140},
    {source:'rapl', role:'reading', label:'CPU 0', value:68},
    dram, {...dram, label:'DRAM 1', id:undefined},
  ]);
  assert(bar().includes('Other / unattributed <b>66 W</b>') && bar().includes('DRAM 0'));
  assert(bar().includes('color-mix(in srgb, #123456 65%, white)'), 'a second RAM domain is a lighter shade of the first');
  assert.equal(context.elements.get('power-value').textContent, '140 W (33%)', 'DRAM changes breakdown, never measured total');

  context.sensors.data[0].value = 64;
  delete context.thresholds.power_psu_watts;
  delete context.thresholds.power_warn_fraction;
  // An hwmon whole-machine meter, then the BMC's reading as well: the BMC wins.
  context.sensors.data.push({ type: 'power', label: 'System (ACPI)', value: 150, total: true });
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '150 W');
  context.dataCache.sensors = { lastUpdate: now, data: { status: 'ok', age_sec: 0, alarms: [], power: [
    { label: 'Pwr Consumption', value: 200, unit: 'W', total: true },
    { label: 'PSU1 Current', value: 0.9, unit: 'A', total: false },
  ] } };
  context.thresholds.power_psu_watts = 500;
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '200 W (40%)');
  assert(bar().includes('PSU capacity: 500 W'), 'configured PSU capacity remains marked on the bar');
  assert(meters().includes('System (ACPI)') && meters().includes('Pwr Consumption') && !meters().includes('PSU1 Current'), 'all independent Watt meters remain visible');
  assert(bar().includes('Other / unattributed'), 'measured total includes the remaining unattributed power');
  context.sensors.data[0].value = 600;
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '200 W (40%)', 'components cannot inflate the measured total');
  assert(!bar().includes('CPU (est.)') && bar().includes('Pwr Consumption'), 'inconsistent component readings cannot inflate the bar either');
  context.sensors.data[0].value = 64;
  assert.deepEqual(context.errors, []);
  // History: each record names its whole-machine reading; old records had only the BMC's.
  evaluate(context, between(app, 'const LEGACY_POWER_TOTAL_KEY', '// History charts with more records'));
  assert.equal(context.powerTotalKey({ power: { 'System (ACPI)': 150 }, power_total: 'System (ACPI)' }), 'System (ACPI)');
  assert.equal(context.powerTotalKey({ power: { 'Pwr Consumption': 238, 'CPU 0': 80 } }), 'Pwr Consumption');
  assert.equal(context.powerTotalKey({ power: { 'CPU (est.)': 64 } }), null);

  // The normalized API is authoritative, including an empty list. Legacy PSU
  // readings cannot become a partial total or a component beside CPU power.
  const snapshot = context.dataCache.sensors.data;
  snapshot.power = [
    { label: 'PS1 Input Power', unit: 'W', value: 100, psu_input: true },
    { label: 'PS2 Input Power', unit: null, value: null, psu_input: true },
  ];
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '150 W (30%)', 'the ACPI total wins over incomplete PSU inputs');
  assert(meters().includes('PS1 Input Power'), 'a PSU channel stays visible as its own reading');
  snapshot.power_rows = [{ label: 'PSU input', value: 230, total: true }];
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '150 W (30%)', 'legacy synthetic PSU sums do not replace a measured total');
  snapshot.power_rows = [];
  context.sensors.data = context.sensors.data.filter(s => s.type !== 'power' || !s.total);
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '≥ 64 W', 'known components are a lower bound, not a measured total');
  delete snapshot.power_rows;
  snapshot.power = [{ label: 'PS1 Input Power', value: 100, reading: '100 Watts' }];
  context.tickTemps();
  assert.equal(context.elements.get('power-value').textContent, '≥ 64 W', 'unclassified PSU inputs do not inflate the known subtotal');
  // Only PSU input left: keep the compact bar, but do not imply a known total.
  context.sensors.data = context.sensors.data.filter(s => s.type !== 'power');
  context.tickTemps();
  assert(bar().includes('class="segment-bar"') && !bar().includes('class="segment"'), 'no parts, an empty bar: ' + bar());
  assert.equal(context.elements.get('power-value').textContent, 'Total unavailable');
  assert.equal(context.elements.get('power-value').title, '', 'no "at least 0 W" component note without components');
  assert(meters().includes('PS1 Input Power'), 'the individual reading remains on the card');
  context.sensors.data.find(s => s.type === 'fan_speed').id = '@platform/controller0/acme/fan1';
  context.tickTemps();
  assert.deepEqual(plain(context.charts.fans.data.labels), ['f71889ed fan1']);
  context.dashboardConfig.sensor_labels = { 'f71889ed fan1': 'CPU fan' };
  context.tickTemps();
  assert.deepEqual(plain(context.charts.fans.data.labels), ['CPU fan']);
  const recordedLabels = { '@platform/controller0/acme/fan1': 'f71889ed fan1' };
  assert.equal(context.tempDisplayLabel('@platform/controller0/acme/fan1'), 'acme fan1 (controller0)', 'live inventory does not mutate history label resolution');
  assert.deepEqual(plain(context.historySensorLabels(['f71889ed fan1', '@platform/controller0/acme/fan1'], recordedLabels)),
    ['f71889ed fan1', 'CPU fan'], 'record metadata identifies the counterpart within this history window');
  assert.deepEqual(plain(context.historySensorLabels(['f71889ed fan1'])), ['CPU fan'],
    'live inventory cannot falsely mark a legacy-only range as replaced');
  context.sensors.data.push({ type: 'fan_speed', id: '@platform/controller1/acme/fan1', label: 'f71889ed fan1', value: 900 });
  context.tickTemps();
  assert.deepEqual(plain(context.charts.fans.data.labels), ['CPU fan', 'CPU fan'], 'live fan bars also omit path suffixes');
  assert.notEqual(context.charts.fans._sensorDetails[0], context.charts.fans._sensorDetails[1], 'tooltips distinguish identically named devices');
  assert.deepEqual(context.errors, []);
}

// The server's own findings (hwmon fan rules, hints) reach the Hardware card through
// /api/storage-health, also on a box with no collector snapshot at all.
function testHardwareShowsServerSensorAlarms() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  context.Date = { now: () => 100000000 };
  context.escapeHtml = String;
  context.hwHint = () => '';
  const critical = [];
  context.updateCardCritical = (id, on) => critical.push(on);
  context.document.querySelector = () => context.elements.get('snapshot-age');
  context.dataCache.sensors = { lastUpdate: 100000000, data: { status: 'ok', age_sec: 0, alarms: [] } };
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll'));
  const fanAlarm = 'fan f71889ed fan1: 0 RPM, below its 300 RPM minimum';
  context.renderHardware({ status: 'missing', path: '/var/lib/horatio/state.json',
    sensor_alarms: [fanAlarm], sensor_notes: ['a hint'] });
  let html = context.elements.get('hardware-content').innerHTML;
  assert(html.includes(fanAlarm) && html.includes('a hint') && html.includes('No health snapshot yet'));
  assert.equal(context.elements.get('hardware-value').textContent, '1 issue');
  assert.equal(critical.at(-1), true);
  context.renderHardware({ status: 'ok', age_sec: 30, alarms: [], info: [],
    sensor_alarms: [fanAlarm], sensor_notes: ['a hint'] });
  html = context.elements.get('hardware-content').innerHTML;
  assert.equal(context.elements.get('hardware-value').textContent, '1 issue');
  assert(html.includes(fanAlarm) && html.includes('a hint'));
}

// The live ↻ button: while a poll runs it waits for that poll (one fetch, not
// two, and not an instant no-op); it skips the slow-refresh queue; paused, it
// takes no sample.
async function testLiveRefreshButton() {
  let polls = 0, finish;
  const queued = [];
  const context = vm.createContext({ isConnected: true, manualRefreshPending: new Map(),
    queueSlowRefresh: fn => { queued.push(fn); return new Promise(() => {}); },
    fetchDataOnce: () => { polls += 1; return new Promise(resolve => { finish = resolve; }); } });
  evaluate(context, between(app, 'let fetchInFlight', '// One card') +
    between(app, 'async function refreshData', 'async function refreshDataOnce'));
  const spins = [];
  const button = { classList: { add: c => spins.push('+' + c), remove: c => spins.push('-' + c) } };
  const poll = context.fetchData();
  let done = false;
  const click = context.refreshData('live', button).then(() => { done = true; });
  await new Promise(setImmediate);
  assert.equal(polls, 1, 'the click shares the poll already running');
  assert.equal(queued.length, 0, 'live refreshes skip the slow-refresh queue');
  assert.equal(done, false, 'the spinner stays until that poll finishes');
  finish();
  await Promise.all([poll, click]);
  assert.deepEqual(spins, ['+refreshing', '-refreshing']);
  context.isConnected = false;
  await context.refreshData('live', button);
  assert.equal(polls, 1, 'paused: no live sample');
  assert.equal(spins.length, 2);
}

// A live card's toolbar shows no age until its first successful fetch:
// cardStatus.lastSuccess starts at page load, which is not a fetch.
function testNoAgeBeforeFirstFetch() {
  let tick;
  const time = { textContent: 'x' };
  const card = { dataset: { cardId: 'cpu' } };
  const toolbar = { parentElement: card, dataset: {},
    querySelector: s => (s === '.refresh-btn' ? { dataset: { refresh: 'live' } } : time) };
  const context = vm.createContext({ Date, dataCache: {}, cardStatus: { cpu: { ok: true, lastSuccess: Date.now() - 30000 } },
    setInterval: fn => { tick = fn; return 1; }, document: { querySelectorAll: () => [toolbar] } });
  evaluate(context, between(config, 'function formatDuration', '// The one badge style') + between(config, 'function formatTimeAgo', '// Keep relative ages readable') +
    between(config, 'function formatAgeSeconds', '\n}\n') + '\n}\n' +
    between(app, 'const cacheDisplayInterval', '// Clean up intervals'));
  tick();
  assert.equal(time.textContent, '', 'never fetched: no age');
  context.cardStatus.cpu.loaded = true;
  tick();
  assert.equal(time.textContent, '30s ago');
}

async function testPausedStatus() {
  for (const ok of [true, false]) {
    const dom = makeDOM(['status', 'status-text', 'spinner', 'status-tooltip', 'toggle-btn']);
    dom.elements.get('status').querySelector = selector => dom.elements.get(selector.slice(1));
    let finish;
    const completed = new Promise(resolve => { finish = resolve; });
    const context = vm.createContext({ ...dom, isConnected: true, dashboardReady: true, pollingInterval: 1, slowPollingInterval: 2,
      disconnectTime: null, clearInterval() {}, cardStatus: { cpu: { ok } },
      COLORS: { success: 'green', errorLight: 'red', partial: 'orange', muted: 'gray' },
      async fetchDataOnce() { await completed; context.updateConnectionStatus(); },
    });
    evaluate(context,
      between(config, 'function updateConnectionStatus', '// Something is actually bad') +
      between(app, 'let fetchInFlight', '// One card') +
      between(app, 'function toggleConnection', '// Apply config to DOM'));
    const pending = context.fetchData();
    context.toggleConnection();
    assert.equal(dom.elements.get('status-text').textContent, 'Paused');
    finish();
    await pending;
    assert.equal(dom.elements.get('status-text').textContent, 'Paused', 'completed polls cannot overwrite the paused state');
    assert.equal(dom.elements.get('spinner').style.animationPlayState, 'paused');
    context.isConnected = true;
    context.updateConnectionStatus();
    assert.equal(dom.elements.get('status-text').textContent, ok ? 'Connected' : 'Disconnected');
  }
}

async function testStartupPolling() {
  for (const action of ['normal', 'pause', 'pause-resume']) {
    const dom = makeDOM(['status', 'status-text', 'spinner', 'status-tooltip', 'toggle-btn']);
    dom.elements.get('status').querySelector = selector => dom.elements.get(selector.slice(1));
    let finishDiscovery;
    const discovery = new Promise(resolve => { finishDiscovery = resolve; });
    const timers = new Map(), calls = { fast: 0, slow: 0, setup: 0 };
    let nextTimer = 1;
    const context = vm.createContext({
      ...dom, isConnected: true, dashboardReady: false, pollingInterval: null, slowPollingInterval: null, disconnectTime: null,
      pollInterval: 2000, SLOW_POLL_INTERVAL: 30000, historyLength: 3,
      COLORS: { success: 'green', errorLight: 'red', partial: 'orange', muted: 'gray' }, cardStatus: { cpu: { ok: true } },
      dataCache: Object.fromEntries(['drives', 'processes', 'networkProcesses', 'diskProcesses', 'cpuInfo', 'systemInfo', 'gpuInfo']
        .map(key => [key, { data: [], lastUpdate: 1 }])),
      charts: Object.fromEntries(['cpu', 'cpuCoresSpread', 'mem', 'swap', 'net', 'disk', 'gpu', 'gpuMem', 'ping', 'diskDrives', 'netInterfaces']
        .map(key => [key, makeChart()])),
      loadConfig: async () => {}, applyConfigToDom() {}, fetchEndpointList: () => discovery,
      hideUnavailableCards() { context.updateConnectionStatus(); }, restoreHistoryCards() {},
      initProcessTableListeners() { calls.setup++; }, fillHistoryGaps() {},
      fetchSlowData() { calls.slow++; },
      async fetchDataOnce() { calls.fast++; context.updateConnectionStatus(); },
      setInterval(callback, delay) { const id = nextTimer++; timers.set(id, { callback, delay }); return id; },
      clearInterval(id) { timers.delete(id); },
    });
    evaluate(context,
      between(config, 'function updateConnectionStatus', '// Something is actually bad') +
      between(app, 'let fetchInFlight', '// One card') +
      between(app, 'function startPolling', '// Apply config to DOM'));
    evaluate(context, 'globalThis.startup = ' + between(app, 'loadConfig().then', '// Set up toggle button'));
    await Promise.resolve();  // Config loaded; endpoint discovery is still pending.
    if (action !== 'normal') context.toggleConnection();
    if (action === 'pause-resume') {
      context.toggleConnection();
      assert.equal(timers.size, 0, 'reconnect waits for configuration and discovery');
      assert.deepEqual([calls.fast, calls.slow], [0, 0]);
    }
    finishDiscovery();
    await context.startup;
    assert.equal(calls.setup, 1, 'discovery/listener setup completes even while paused');
    if (action === 'pause') {
      assert.equal(timers.size, 0, 'startup cannot restart paused timers');
      assert.deepEqual([calls.fast, calls.slow], [0, 0], 'startup does not fetch while paused');
      assert.equal(dom.elements.get('status-text').textContent, 'Paused');
      context.toggleConnection();
    }
    assert.equal(timers.size, 2, 'startup and reconnect share one pair of timers');
    assert.deepEqual([...timers.values()].map(timer => timer.delay).sort((a, b) => a - b), [2000, 30000]);
    await new Promise(setImmediate);  // Finish the immediate reconnect poll before a timer tick.
    const before = { ...calls };
    await Promise.all([...timers.values()].map(timer => timer.callback()));
    assert.equal(calls.fast, before.fast + 1);
    assert.equal(calls.slow, before.slow + 1);
    context.toggleConnection();
    assert.equal(timers.size, 0, 'Pause clears every timer, including after an early reconnect');
    assert.equal(dom.elements.get('status-text').textContent, 'Paused');
    context.toggleConnection();
    assert.equal(timers.size, 2, 'normal reconnect restores one pair');
    for (const key of ['cpuInfo', 'systemInfo', 'gpuInfo']) {
      assert.equal(context.dataCache[key].lastUpdate, null, 'reconnect refreshes metadata');
      assert.deepEqual(context.dataCache[key].data, [], 'reconnect retains the last metadata until replacement');
    }
    context.toggleConnection();
    assert.equal(timers.size, 0);
  }
}

function testPingDisplay() {
  const context = liveContext(['ping-value', 'ping-legend']);
  const tooltip = { style: {}, dataset: {} };
  context.dashboardConfig = { ping_targets: [{ address: 'example.test' }] };
  context.DEFAULT_PING_TARGETS = [];
  context.charts = { ping: makeChart() };
  context.charts.ping.options.plugins = {};
  context.charts.ping.canvas = { getBoundingClientRect: () => ({ left: 0, top: 0 }) };
  context.pingBandPattern = () => 'hatch';
  context.escapeHtml = String;
  context.window = { scrollX: 0, scrollY: 0 };
  context._ensurePingTooltip = () => tooltip;
  context.placeHtmlTip = () => {};
  evaluate(context,
    between(config, 'function pingWinUp', '// Canvas hatch') +
    between(config, 'function pingRowsHTML', 'function _ensurePingTooltip') +
    between(config, 'function pingTooltipCfg', '// History feature constants') +
    between(app, 'function fillHistoryGaps', '// Render functions for cached cards') +
    between(app, 'function applyConfigToDom', '// Load config, discover endpoints') +
    'function tickPing() {' + between(app, "  guard('ping',", "  guard('processes',") + '}');
  context.applyConfigToDom();
  const hover = i => {
    context.charts.ping.options.plugins.tooltip.external({
      chart: context.charts.ping,
      tooltip: { opacity: 1, dataPoints: [{ dataIndex: i }], caretX: 0, caretY: 0 },
    });
    return tooltip.innerHTML;
  };
  const expectTooltip = (i, value, uptime) => {
    const html = hover(i);
    assert(html.includes(`>${value}</span>`), `slot ${i} should show ${value}: ${html}`);
    assert(html.includes(`example.test ${uptime} up</div>`), `uptime should be ${uptime}: ${html}`);
  };
  const tick = ms => {
    context.ping = { ok: true, data: { targets: {
      'example.test': ms == null ? { error: 'timeout' } : { latency_ms: ms },
    } } };
    context.tickPing();
  };
  let now = 1950, frames = [];
  context.performance.now = () => now;
  context.requestAnimationFrame = callback => frames.push(callback);
  const frame = at => {
    now = at;
    const pending = frames;
    frames = [];
    pending.forEach(callback => callback(now));
  };
  const label = () => context.elements.get('ping-value-0').textContent;

  expectTooltip(0, '--', '--');  // No measurement yet, so uptime is unknown.
  tick(20);
  expectTooltip(1, '--', '100%');  // Initial padding is not a failed ping.
  expectTooltip(2, '20ms', '100%');
  frame(1966);
  now = 2020;  // A quick failure follows a slow poll before its animation ends.
  tick(null);
  assert.equal(label(), 'down', 'a target that did not answer is down, not unknown');
  expectTooltip(2, 'down', '50%');
  frame(2350);
  assert.equal(label(), 'down', 'old frames cannot restore latency after a measured failure');
  assert.equal(evaluate(context, 'history.pings[0].at(-1)'), null);
  tick(0);
  assert.equal(label(), '0.0', 'zero latency is a successful reading');
  expectTooltip(2, '0ms', '67%');

  evaluate(context, 'resizeHistory(5)');
  expectTooltip(0, '--', '67%');  // New padding does not change the denominator.
  expectTooltip(3, 'down', '67%');
  evaluate(context, 'fillHistoryGaps(2)');
  expectTooltip(3, '--', '67%');  // Pause/reconnect gaps are also unmeasured.
  expectTooltip(1, 'down', '67%');
  evaluate(context, 'resizeHistory(3)');
  expectTooltip(0, '0ms', '100%');
  expectTooltip(1, '--', '100%');
  evaluate(context, 'fillHistoryGaps(3)');
  expectTooltip(2, '--', '--');  // Every measured sample has now aged out.
  tick(null);
  expectTooltip(2, 'down', '0%');
  tick(0);
  expectTooltip(2, '0ms', '50%');
  assert.deepEqual(context.errors, []);
}

function testPingLoss() {
  const context = liveContext(['ping-value-0']);
  context.dashboardConfig = { ping_targets: [{ address: 'example.test' }] };
  context.DEFAULT_PING_TARGETS = [];
  context.charts = { ping: makeChart() };
  context.charts.ping.data.datasets[0].label = 'loss';
  context.pingBandPattern = () => 'hatch';
  evaluate(context,
    'history.pings = [Array(historyLength).fill(null)];\n' +
    between(app, 'function fillHistoryGaps', '// Render functions for cached cards') +
    'function tickPing() {' + between(app, "  guard('ping',", "  guard('processes',") + '}');
  const tick = up => {
    context.ping = { ok: true, data: { targets: { 'example.test': up ? { latency_ms: 20 } : { error: 'timeout' } } } };
    context.tickPing();
    return plain(context.charts.ping.data.datasets[0].data);
  };
  assert.deepEqual(tick(false), [null, null, 1], 'a target down from startup is an outage; initial padding is not');
  tick(true);
  tick(false);
  tick(false);
  assert.deepEqual(tick(false), [1, 1, 1], 'the outage remains after the last success ages out');
  const band = () => plain(context.charts.ping.data.datasets[0].data);
  const colors = () => plain(context.charts.ping.data.datasets[0].backgroundColor);
  const clear = 'rgba(0,0,0,0)';
  evaluate(context, 'resizeHistory(5)');
  assert.deepEqual(band(), [null, null, 1, 1, 1], 'resizing updates the band before another poll');
  assert.deepEqual(colors(), [clear, clear, 'hatch', 'hatch', 'hatch']);
  assert.deepEqual(tick(false), [null, 1, 1, 1, 1], 'new padding is unmeasured, not an outage');
  evaluate(context, 'fillHistoryGaps(2)');
  assert.deepEqual(band(), [1, 1, 1, null, null], 'reconnect gaps update the band before a successful ping');
  assert.deepEqual(colors(), ['hatch', 'hatch', 'hatch', clear, clear]);
  context.ping = { ok: false };
  context.tickPing();
  assert.deepEqual(band(), [1, 1, 1, null, null], 'failed HTTP refreshes cannot restore the old band positions');
  assert.deepEqual(tick(false), [1, 1, null, null, 1], 'pause slots remain gaps while measured failures stay outages');
  evaluate(context, 'resizeHistory(3)');
  assert.deepEqual(band(), [null, null, 1], 'shrinking aligns shading immediately while paused');
  assert.deepEqual(colors(), [clear, clear, 'hatch']);
  assert.deepEqual(tick(true), [null, 1, null], 'shrinking retains alignment and recovery clears the newest outage');
  assert.deepEqual(context.errors, []);
}

async function testStaticInfoRecovery() {
  const dom = makeDOM(['cpu-info-content', 'system-info-content']);
  const calls = {}, statuses = {}, rendered = { cpu: [], system: [] };
  let now = 1000;
  let pendingIp = null;
  let failCpu = false;
  const context = vm.createContext({
    ...dom, Date: { now: () => now }, API_BASE: '/api/4', IP_INFO_TIMEOUT_MS: 20000,
    async safeFetch(url) {
      calls[url] = (calls[url] || 0) + 1;
      if (url === '/api/ip-info' && pendingIp) return pendingIp;
      if (url === '/api/cpu-info') return { ok: calls[url] > 1 && !failCpu, data: { model: 'CPU' } };
      if (url === '/api/4/system') return { ok: calls[url] > 2, data: { hostname: 'server' } };
      return { ok: true, data: `${now}s` };
    },
    renderCpuInfo(data) { rendered.cpu.push(data); dom.elements.get('cpu-info-content').innerHTML = data.model; statuses['cpu-info'] = true; },
    renderSystemInfo(data, uptime) { rendered.system.push({ data, uptime }); statuses['system-info'] = true; },
    updateCardNoData(id, ok) { statuses[id] = ok; },
    renderGpuInfo() {}, renderDrives() {}, renderIpInfo() {}, renderMail() {}, renderHardware() {}, servicesConfigured() { return false; }, containersConfigured() { return false; }, renderDriveHealth() {}, renderZfs() {},
    diskDuration: 1, nethogsDuration: 3, getDiskTimeout: () => 6500, getNethogsTimeout: () => 9500,
    diskCapture: { handleResponse() {} }, networkCapture: { handleResponse() {} },
  });
  evaluate(context,
    between(config, 'const dataCache =', '// The CPU core temperatures') +
    between(app, 'function pollCapture', 'const networkCapture') +
    between(app, 'async function fetchSlowData', '// One poll at a time') +
    between(app, 'function guard', 'async function fetchDataOnce') +
    between(app, '// Caller owns the slow-refresh queue.', 'async function submitAlarmRetirement') +
      between(app, 'async function refreshData', '// Set up refresh button handlers') +
    "Object.keys(dataCache).filter(key => !['cpuInfo', 'systemInfo'].includes(key)).forEach(key => { dataCache[key].ttl = Infinity; updateCache(key, []); });");
  await context.fetchSlowData();
  assert.deepEqual(statuses, { 'cpu-info': false, 'system-info': false });
  assert.equal(context.getCache('cpuInfo'), null);
  assert.equal(context.getCache('systemInfo'), null);

  now += 30000;
  let finishIp, finished = false;
  pendingIp = new Promise(resolve => { finishIp = resolve; });
  evaluate(context, 'dataCache.ipInfo.lastUpdate = null;');
  const pendingPoll = context.fetchSlowData().then(() => { finished = true; });
  await new Promise(setImmediate);
  assert.equal(finished, false, 'the slow refresh retains ownership while IP is pending');
  assert.equal(rendered.cpu.length, 1, 'metadata renders before the pending IP lookup finishes');
  assert.equal(calls['/api/4/uptime'], 2, 'one uptime request per slow poll');
  const joinedPoll = context.fetchSlowData();
  const refreshButton = { classList: { add() {}, remove() {} } };
  const manual = context.refreshData('cpuInfo', refreshButton);
  const duplicateManual = context.refreshData('cpuInfo', refreshButton);
  await new Promise(setImmediate);
  assert.equal(calls['/api/4/uptime'], 2, 'another scheduled tick joins the pending poll');
  assert.equal(calls['/api/cpu-info'], 2, 'manual refresh waits until the older poll settles');
  finishIp({ ok: true, data: [] });
  await Promise.all([pendingPoll, joinedPoll, manual, duplicateManual]);
  pendingIp = null;
  assert.deepEqual(statuses, { 'cpu-info': true, 'system-info': false }, 'each static endpoint recovers independently');
  now += 30000;
  await context.fetchSlowData();
  assert.deepEqual(statuses, { 'cpu-info': true, 'system-info': true });
  assert.equal(calls['/api/cpu-info'], 3);
  assert.equal(calls['/api/4/system'], 3);
  assert.equal(rendered.cpu.length, 2);
  assert.equal(rendered.system.length, 1);

  now += 86400000;
  await context.fetchSlowData();
  assert.equal(calls['/api/cpu-info'], 3, 'successful CPU metadata stays cached');
  assert.equal(calls['/api/4/system'], 3, 'successful system metadata stays cached');
  assert.equal(rendered.system.at(-1).uptime, `${now}s`, 'uptime still refreshes beside cached metadata');

  const button = { classList: { add() {}, remove() {} } };
  await context.refreshData('cpuInfo', button);
  await context.refreshData('systemInfo', button);
  assert.equal(calls['/api/cpu-info'], 4, 'manual CPU refresh bypasses the permanent cache');
  assert.equal(calls['/api/4/system'], 4, 'manual system refresh bypasses the permanent cache');
  failCpu = true;
  await context.refreshData('cpuInfo', button);
  assert.equal(dom.elements.get('cpu-info-content').innerHTML, 'CPU', 'failed refresh retains readable metadata');
  assert.equal(context.isCacheValid('cpuInfo'), false, 'failed refresh allows the next poll to retry');
  assert.equal(statuses['cpu-info'], false);
  failCpu = false;
  await context.fetchSlowData();
  assert.equal(calls['/api/cpu-info'], 6);
  assert.equal(statuses['cpu-info'], true);
  assert(context.isCacheValid('cpuInfo'));
}

async function testSlowPollRenderIsolation() {
  const statuses = {}, rendered = [], errors = [];
  const record = name => () => { rendered.push(name); };
  const context = vm.createContext({
    Date, API_BASE: '/api/4', IP_INFO_TIMEOUT_MS: 20000,
    console: { error: (...args) => errors.push(args.map(String).join(' ')) },
    // storage-health answers 200 with a null body.
    async safeFetch(url) {
      return { ok: true, data: url.endsWith('/fs') ? [] : url.endsWith('/uptime') ? '1h' : url.endsWith('health') ? null : {} };
    },
    updateCardNoData(id, ok) { statuses[id] = ok; },
    renderGpuInfo() { throw new TypeError('bad GPU info'); },
    renderHardware(data) { return data.status; }, servicesConfigured() { return false; }, containersConfigured() { return false; },
    renderCpuInfo: record('cpu'), renderSystemInfo: record('system'), renderDrives: record('drives'),
    renderIpInfo: record('ip'), renderMail: record('mail'), renderDriveHealth: record('drive-health'), renderZfs() {},
    diskDuration: 1, nethogsDuration: 3, getDiskTimeout: () => 6500, getNethogsTimeout: () => 9500,
    diskCapture: { handleResponse: record('disk') }, networkCapture: { handleResponse: record('network') },
  });
  evaluate(context,
    between(config, 'const dataCache =', '// The CPU core temperatures') +
    between(app, 'function pollCapture', 'const networkCapture') +
    between(app, 'async function fetchSlowData', '// One poll at a time') +
    between(app, 'function guard', 'async function fetchDataOnce') +
    "['diskProcesses', 'networkProcesses'].forEach(key => { dataCache[key].ttl = Infinity; updateCache(key, []); });");
  await context.fetchSlowData();
  assert.deepEqual(statuses, { 'gpu-info': false, hardware: false }, 'only the throwing cards are marked failed');
  assert.deepEqual(rendered.sort(),
    ['cpu', 'disk', 'drive-health', 'drives', 'ip', 'mail', 'network', 'system'], 'every other card still renders');
  assert.equal(errors.length, 2);
}

// A capture still running when the next poll (or a refresh click) comes is
// waited for, not requested again; a hidden tab starts no timers.
async function testCapturePendingAndHiddenTab() {
  const calls = {}, release = {};
  const context = vm.createContext({
    Date, console: { error() {}, warn() {} },
    document: { getElementById: () => null, querySelector: () => null },
    setInterval: () => 1, clearInterval() {},
    nethogsDuration: 3, diskDuration: 1, API_BASE: '/api/4', cardStatus: { processes: { ok: true } },
    getDiskTimeout: () => 6500, getNethogsTimeout: () => 9500,
    renderUnifiedProcesses() {}, renderGpuInfo() {}, renderCpuInfo() {}, renderDrives() {}, renderIpInfo() {},
    renderMail() {}, renderHardware() {}, servicesConfigured() { return false; }, containersConfigured() { return false; }, renderDriveHealth() {}, renderZfs() {}, renderSystemInfo() {},
    safeFetch(url) {
      calls[url] = (calls[url] || 0) + 1;
      if (url.includes('-processes')) return new Promise(resolve => { release[url] = resolve; });
      return Promise.resolve({ ok: true, data: url.endsWith('/fs') ? [] : url.endsWith('/uptime') ? '1h' : {} });
    },
  });
  evaluate(context,
    between(config, 'const IP_INFO_TIMEOUT_MS', 'const SLOW_POLL_INTERVAL') +
    between(config, 'const dataCache =', '// The CPU core temperatures') +
    between(config, 'function formatDuration', '// The one badge style') + between(config, 'function formatTimeAgo', 'function updateCacheDisplay') +
    between(app, 'function createCaptureState', '// Unified processes table state') +
    between(app, 'function pollCapture', 'const networkCapture') +
    between(app, 'async function fetchSlowData', '// One poll at a time') +
    between(app, 'function guard', 'async function fetchDataOnce'));
  const net = '/api/network-processes?duration=3', disk = '/api/disk-processes?duration=1';
  await context.fetchSlowData();
  await context.fetchSlowData();
  assert.deepEqual([calls[net], calls[disk]], [1, 1], 'a capture still out is not requested again');
  assert.equal(evaluate(context, 'networkCapture.capturing'), true);
  release[net]({ ok: true, data: [{ pid: 1, name: 'a' }] });
  release[disk]({ ok: false, data: [], errorType: 'timeout' });
  await new Promise(setImmediate);
  assert.equal(evaluate(context, 'networkCapture.requestPending || diskCapture.requestPending'), false);
  assert.equal(evaluate(context, 'diskCapture.error'), true);
  await context.fetchSlowData();
  assert.deepEqual([calls[net], calls[disk]], [1, 2], 'a failed capture is retried; a fresh result is reused');

  release[disk]({ ok: true, data: { status: 'in_progress' } });
  await new Promise(setImmediate);
  assert.equal(evaluate(context, 'diskCapture.requestPending'), false);
  assert.equal(evaluate(context, 'diskCapture.capturing'), true, 'a peer capture keeps the indicator running');
  await context.fetchSlowData();
  context.renderUnifiedProcesses = () => { throw new Error('fixture render failure'); };
  release[disk]({ ok: true, data: [] });
  await new Promise(setImmediate);
  assert.equal(evaluate(context, 'diskCapture.requestPending || diskCapture.capturing'), false);
  assert.equal(evaluate(context, 'diskCapture.error'), true, 'response rendering failures also release capture state');

  const timers = [];
  const polling = vm.createContext({
    isConnected: true, dashboardReady: true, pollingInterval: null, slowPollingInterval: null, pollInterval: 2000,
    SLOW_POLL_INTERVAL: 30000, document: { hidden: true }, fetchData() {}, fetchSlowData() {},
    setInterval: (callback, delay) => timers.push(delay),
  });
  evaluate(polling, between(app, 'function startPolling', '// Toggle connection'));
  polling.startPolling();
  assert.deepEqual(timers, [], 'a hidden tab starts no polling');
  polling.document.hidden = false;
  polling.startPolling();
  assert.deepEqual(timers, [2000, 30000], 'a visible one does');
}

async function testCaptureCacheAge() {
  let now = 103000, captureError = false, captureDelay = 0;
  const calls = {};
  const context = vm.createContext({
    Date: { now: () => now }, console: { error() {}, warn() {} },
    document: { getElementById: () => null, querySelector: () => null },
    setInterval: () => 1, clearInterval() {},
    nethogsDuration: 3, diskDuration: 1, API_BASE: '/api/4', cardStatus: { processes: { ok: true } },
    getDiskTimeout: () => 6500, getNethogsTimeout: () => 9500,
    renderUnifiedProcesses() {}, renderGpuInfo() {}, renderCpuInfo() {}, renderDrives() {}, renderIpInfo() {},
    renderMail() {}, renderHardware() {}, servicesConfigured() { return false; }, containersConfigured() { return false; }, renderDriveHealth() {}, renderZfs() {}, renderSystemInfo() {},
    async safeFetch(url) {
      calls[url] = (calls[url] || 0) + 1;
      if (url.includes('network-processes')) now += captureDelay;  // the tick's captures take time
      const data = url.includes('processes')
        ? captureError ? { error: 'capture failed' } : [{ pid: 100, name: 'worker' }]
        : url.endsWith('/fs') ? [] : url.endsWith('/uptime') ? '1h' : {};
      return { ok: true, data };
    },
  });
  evaluate(context,
    between(config, 'const IP_INFO_TIMEOUT_MS', 'const SLOW_POLL_INTERVAL') +
    between(config, 'const dataCache =', '// The CPU core temperatures') +
    between(config, 'function formatDuration', '// The one badge style') + between(config, 'function formatTimeAgo', 'function updateCacheDisplay') +
    between(app, 'function createCaptureState', '// Unified processes table state') +
    between(app, 'function pollCapture', 'const networkCapture') +
    between(app, 'async function fetchSlowData', '// One poll at a time') +
    between(app, 'function guard', 'async function fetchDataOnce'));
  await context.fetchSlowData();  // Initial captures complete three seconds after startup.
  const timestamp = name => evaluate(context, `${name}Capture.getTimestamp()`);
  const capturedAt = name => evaluate(context, `${name}Capture.lastCaptureTime`);
  const url = name => `/api/${name}-processes?duration=${name === 'network' ? 3 : 1}`;
  now = 120000;  // A manual refresh of another card reuses a still-valid 17-second-old result.
  assert.equal(timestamp('network'), '10s ago');
  await context.fetchSlowData();
  for (const name of ['network', 'disk']) {
    assert.equal(timestamp(name), '10s ago', 'cache reuse preserves the capture age');
    assert.equal(capturedAt(name), 103000);
    assert.equal(calls[url(name)], 1, 'the cached poll did not perform another capture');
  }
  now = 133000;  // The next regular slow poll (30 s after the capture started) captures again.
  await context.fetchSlowData();
  for (const name of ['network', 'disk']) {
    assert.equal(calls[url(name)], 2, 'every slow poll gets a fresh capture');
  }
  // A capture's age counts from its start: a long capture must not leave a
  // result the following poll still treats as fresh (that would halve the cadence).
  captureDelay = 10000;
  now = 163000;
  await context.fetchSlowData();
  captureDelay = 0;
  assert.equal(now, 173000, 'the capture advanced the clock');
  assert.equal(timestamp('network'), '10s ago', 'the timestamp counts from the capture start');
  assert.equal(capturedAt('disk'), 163000);
  now = 193000;  // 30 s after that capture started, 20 s after it ended.
  await context.fetchSlowData();
  for (const name of ['network', 'disk']) {
    assert.equal(calls[url(name)], 4, 'the poll after a long capture still re-captures');
  }
  assert.equal(timestamp('network'), '<10s ago', 'a fresh capture advances the timestamp');
  assert.equal(capturedAt('disk'), now);
  captureError = true;
  now = 240000;
  await context.fetchSlowData();
  for (const name of ['network', 'disk']) {
    assert.equal(capturedAt(name), 193000, 'errors do not replace the last successful capture');
    assert.equal(evaluate(context, `${name}Capture.error`), true);
    assert.equal(evaluate(context, `${name}Capture.capturing`), false);
  }
  // A backend with no process card (Lua) starts no capture and logs no error.
  evaluate(context, 'delete cardStatus.processes; networkCapture.clearError(); diskCapture.clearError();');
  now = 300000;
  await context.fetchSlowData();
  for (const name of ['network', 'disk']) {
    assert.equal(calls[url(name)], 5, 'no capture request without a process card');
    assert.equal(evaluate(context, `${name}Capture.capturing`), false);
    assert.equal(evaluate(context, `${name}Capture.error`), false);
  }
}

// Popup-local elements matter here: a closed popup's pending request must not
// resolve global IDs against a newly opened form. Inputs derive from the real HTML.
function historySettingsContext() {
  const popups = [], reads = [], writes = [], timers = [];
  class Element {
    constructor(tag) { this.tag = tag; this.style = {}; this.events = {}; this.value = ''; this.checked = false; this.disabled = false; }
    set value(value) { this._value = String(value); }
    get value() { return this._value; }
    set innerHTML(html) {
      this.children = new Map();
      for (const match of html.matchAll(/<(input|button|div|textarea)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
        const el = new Element(match[1]);
        el.checked = /\bchecked\b/.test(match[2]);
        el.disabled = /\bdisabled\b/.test(match[2]);
        this.children.set(match[3], el);
      }
    }
    querySelector(selector) { return this.children.get(selector.slice(1)); }
    querySelectorAll() { return [...this.children.values()].filter(el => ['input', 'button'].includes(el.tag)); }
    addEventListener(type, callback) { this.events[type] = callback; }
    setAttribute(name, value) { this[name] = value; }
    focus() {}
    click() { if (!this.disabled) return this.events.click?.(); }
    remove() { this.removed = true; }
    getBoundingClientRect() { return { left: 0, bottom: 10 }; }
  }
  const defer = () => { let resolve; const promise = new Promise(done => { resolve = done; }); return { promise, resolve }; };
  const context = vm.createContext({
    document: {
      createElement: tag => new Element(tag), body: { appendChild: popup => popups.push(popup) },
      querySelector: () => new Element('label'),
      getElementById: id => popups.findLast(popup => !popup.removed)?.children.get(id),
      addEventListener() {}, removeEventListener() {},
    },
    safeFetch(url) { const pending = defer(); reads.push({ ...pending, url }); return pending.promise; },
    fetch(url, options) { const pending = defer(); writes.push({ ...pending, url, body: JSON.parse(options.body) }); return pending.promise; },
    setTimeout(callback, delay) { timers.push({ callback, delay }); return timers.length; },
  });
  evaluate(context, between(app, 'let historySettingsPopup =', '// Middle-click on History label'));
  const current = () => evaluate(context, 'historySettingsPopup');
  const open = () => { context.createHistorySettingsPopup(); return current(); };
  const finishRead = async (index, data, ok = true) => {
    reads[index].resolve({ ok, data });
    await new Promise(setImmediate);
  };
  const finishWrite = (index, data, ok = true, status = ok ? 200 : 400) => writes[index].resolve({ ok, status, json: async () => data });
  return { context, reads, writes, timers, current, open, finishRead, finishWrite };
}

const historySettings = {
  record_interval: 600, sample_duration: 10, min_record_interval: 60,
  ping_enabled: false, processes_enabled: true, process_count: 10, password_configured: true,
  defaults: { record_interval: 300, sample_duration: 5, min_record_interval: 30,
    ping_enabled: true, processes_enabled: false, process_count: 8 },
};

async function testHistorySettingsLoading() {
  const h = historySettingsContext();
  let popup = h.open();
  const field = id => popup.querySelector('#hs-' + id);
  assert(field('confirm').disabled && field('interval').disabled);
  field('password').value = 'test';
  await h.context.submitHistorySettings();  // Also guard direct invocation before GET completes.
  assert.equal(h.writes.length, 0, 'unloaded checkbox defaults cannot be submitted');
  await h.finishRead(0, {}, false);
  assert(field('status').textContent.includes('Could not load settings'));
  assert(field('confirm').disabled);
  await h.context.submitHistorySettings();
  assert.equal(h.writes.length, 0, 'a failed read cannot silently enable Confirm');
  h.context.closeHistorySettingsPopup();
  popup = h.open();
  await h.finishRead(1, historySettings);
  assert(!field('confirm').disabled && !field('interval').disabled);
  field('interval').value = '60';
  field('password').value = 'test';
  const pending = field('confirm').click();
  assert.deepEqual(h.writes[0].body, { password: 'test', record_interval: 60, sample_duration: 10,
    min_record_interval: 60, ping_enabled: false, processes_enabled: true, process_count: 10 });
  assert(field('confirm').disabled, 'a pending save cannot be submitted twice');
  await h.context.submitHistorySettings();
  assert.equal(h.writes.length, 1);
  h.finishWrite(0, { error: 'Incorrect password' }, false);
  await pending;
  assert(!field('confirm').disabled, 'a failed save permits correction and retry');
  assert.equal(field('interval').value, '60');
  assert.equal(field('status').textContent, 'Incorrect password');
  field('reset').click();
  assert.equal(h.reads.length, 2, 'Reset uses the defaults included in the initial read');
  assert.equal(field('interval').value, '300');
  assert.equal(field('processes-enabled').checked, false);
  h.context.closeHistorySettingsPopup();
  popup = h.open();
  await h.finishRead(2, { ...historySettings, editable: false, password_configured: false,
    detail: 'Edit www/config.json and restart the service.' });
  assert(field('confirm').disabled && field('interval').disabled && field('password').disabled);
  assert.equal(field('status').textContent, 'Edit www/config.json and restart the service.');
  const writes = h.writes.length;
  await h.context.submitHistorySettings();
  assert.equal(h.writes.length, writes, 'a read-only backend never gets a settings POST');
}

async function testHistorySettingsPopupOwnership() {
  const h = historySettingsContext();
  const first = h.open();
  h.context.closeHistorySettingsPopup();
  const second = h.open();
  await h.finishRead(1, historySettings);
  second.querySelector('#hs-interval').value = '120';
  await h.finishRead(0, { ...historySettings, record_interval: 86400 });
  assert.equal(second.querySelector('#hs-interval').value, '120', 'old GET cannot overwrite a reopened form');
  second.querySelector('#hs-password').value = 'test';
  const oldSave = second.querySelector('#hs-confirm').click();
  h.context.closeHistorySettingsPopup();
  const third = h.open();
  await h.finishRead(2, historySettings);
  third.querySelector('#hs-password').value = 'keep this';
  h.finishWrite(0, { ...historySettings, record_interval: 120 });
  await oldSave;
  assert.equal(h.current(), third);
  assert.equal(third.querySelector('#hs-password').value, 'keep this', 'old POST cannot clear a new password');
  assert.equal(third.querySelector('#hs-interval').value, '600');
  assert.equal(h.timers.filter(t => t.delay === 1200).length, 0, 'old POST does not schedule a close');
  const saved = third.querySelector('#hs-confirm').click();
  h.finishWrite(1, historySettings);
  await saved;
  assert.equal(third.querySelector('#hs-password').value, '');
  assert(third.querySelector('#hs-confirm').disabled, 'successful form stays disabled until it closes');
  h.context.closeHistorySettingsPopup();
  const fourth = h.open();
  h.timers.filter(t => t.delay === 1200).forEach(t => t.callback());
  assert.equal(h.current(), fourth, 'an old success timer cannot close the new popup');
  await h.finishRead(3, historySettings);
  assert(!fourth.querySelector('#hs-confirm').disabled);
  assert(first.removed && second.removed && third.removed);
}

function testLiveSampleTimes() {
  const dom = makeDOM(['poll-select']);
  let click, picker, now = 100000;
  dom.elements.get('poll-select').addEventListener = (_, callback) => { click = callback; };
  const context = vm.createContext({
    ...dom, historyLength: 3, pollInterval: 2000, MIN_POLL_INTERVAL: 1000,
    isConnected: false, pollingInterval: null, Date: { now: () => now },
    getCssColor: () => '#123456', getCssNumber: (_, fallback) => fallback, lsSet() {},
    createDropdownPicker: (_, options) => { picker = options; },
    _ensurePingTooltip: () => ({ style: {}, dataset: {} }),
  });
  evaluate(context, between(charts, '// Data stores', '// Initialize charts'));
  evaluate(context, `
    function makeLiveChart(data) {
      const config = buildChart({ data: { labels: [], datasets: [{ data }] } });
      return { ...config, update() { config.plugins.forEach(plugin => plugin.beforeUpdate(this)); } };
    }
    const charts = {
      cpu: makeLiveChart(history.cpu), mem: makeLiveChart(history.mem),
      cpuCoresSpread: makeLiveChart(history.cpuCoresMin), swap: makeLiveChart(history.swap),
      net: makeLiveChart(history.netIn), disk: makeLiveChart(history.diskRead),
      gpu: makeLiveChart([]), gpuMem: makeLiveChart([]), diskDrives: makeLiveChart([]), netInterfaces: makeLiveChart([]),
      ping: makeLiveChart([]),
    };
  `);
  evaluate(context,
    between(app, 'function fillHistoryGaps', '// Render functions for cached cards') +
    between(app, 'const pollSelectBtn =', '// Set up process count selector'));
  const labels = name => plain(evaluate(context, `charts.${name}.data.labels`));
  const values = name => plain(evaluate(context, `history.${name}`));
  for (let i = 0; i < 3; i++) {
    now = 100000 + i * 2000;
    evaluate(context, `pushHistory(history.cpu, ${10 + i}); pushHistory(history.mem, ${20 + i});`);
  }
  click();
  picker.onSelect(30);
  assert.deepEqual(labels('cpu'), [4, 2, 0], 'changing cadence preserves old sample ages');
  assert.deepEqual(values('cpu'), [10, 11, 12], 'changing cadence preserves every value');
  now = 134000;
  evaluate(context, 'pushHistory(history.cpu, 40); charts.cpu.update(); charts.mem.update();');
  assert.deepEqual(labels('cpu'), [32, 30, 0], 'new and old cadences coexist');
  assert.deepEqual(labels('mem'), [34, 32, 30], 'an endpoint that missed a poll keeps its own sample times');
  assert.deepEqual(values('cpu'), [11, 12, 40]);

  evaluate(context, 'resizeHistory(5); charts.cpu.update();');
  assert.deepEqual(labels('cpu'), ['', '', 32, 30, 0], 'resizing pads times without redating samples');
  picker.onSelect(1);
  now = 135000;
  evaluate(context, 'pushHistory(history.cpu, 50); charts.cpu.update();');
  assert.deepEqual(labels('cpu'), ['', 33, 31, 1, 0]);
  evaluate(context, 'resizeHistory(3); charts.cpu.update();');
  assert.deepEqual(labels('cpu'), [31, 1, 0]);
  assert.deepEqual(values('cpu'), [12, 40, 50]);

  // A request started before Pause can still complete during it. Reconnect
  // gaps are unmeasured and must not place synthetic dates before that result.
  now = 138000;
  evaluate(context, 'pushHistory(history.cpu, 60);');
  now = 140000;
  evaluate(context, 'fillHistoryGaps(2); charts.cpu.update();');
  assert.deepEqual(labels('cpu'), [2, '', '']);
  assert.deepEqual(values('cpu'), [60, null, null]);
  evaluate(context, 'pushHistory(history.cpu, 70); charts.cpu.update();');
  assert.deepEqual(labels('cpu'), ['', '', 0]);

  // Dynamically created series use the same clock; the ping shading is a
  // derived dataset and must not hide the actual measured (even failed) ping.
  evaluate(context, `
    history.pings = [Array(historyLength).fill(null)];
    charts.ping.data.datasets = [{ label: 'loss', data: [1, 1, 1] }, { data: history.pings[0] }];
    pushHistory(history.pings[0], null); charts.ping.update();
  `);
  assert.deepEqual(labels('ping'), ['', '', 0], 'a measured ping failure still has a sample time');
  evaluate(context, `
    const bars = buildChart({ type: 'bar', data: { labels: ['Core 0'], datasets: [] } });
    bars.plugins.forEach(plugin => plugin.beforeUpdate(bars));
  `);
  assert.deepEqual(plain(evaluate(context, 'bars.data.labels')), ['Core 0'], 'categorical charts retain their labels');
}

async function testVersionFooter() {
  const footer = async answer => {
    const dom = makeDOM(['version-label']);
    await evaluate(vm.createContext({ ...dom, safeFetch: async () => answer }),
      app.slice(app.indexOf('// The running version (/api/version)')));
    return dom.elements.get('version-label');
  };
  let label = await footer({ ok: true, data: { version: '1.2.0', build: 'v1.2.0-3-gaaaaaaa' } });
  assert.equal(label.textContent, 'horatio v1.2.0');
  assert.equal(label.title, 'build v1.2.0-3-gaaaaaaa');
  label = await footer({ ok: true, data: { version: 'demo', build: null } });
  assert.equal(label.textContent, 'horatio demo');
  label = await footer({ ok: false, data: null, errorType: 'network' });
  assert.equal(label.textContent, '', 'no version label on failure');
}

async function testThemes() {
  // The <head> loader: a stored valid name becomes a stylesheet link ahead of
  // the scripts; traversal, odd names and storage that throws write nothing.
  const html = fs.readFileSync(path.join(__dirname, '..', '..', 'index.html'), 'utf8');
  const loader = /<script>(\(function \(\) \{[\s\S]*?horatioTheme[\s\S]*?\}\)\(\);)<\/script>/.exec(html);
  assert(loader, 'theme loader in index.html');
  assert(html.indexOf(loader[0]) < html.indexOf('<script src='), 'the theme loads before the scripts');
  const written = stored => {
    const out = [];
    vm.runInNewContext(loader[1], {
      localStorage: { getItem() { if (stored instanceof Error) throw stored; return stored; } },
      document: { write: s => out.push(s) },
    });
    return out;
  };
  assert.deepEqual(written('classic'), ['<link rel="stylesheet" href="themes/classic.css">']);
  for (const bad of ['../x', 'a.b', 'x y', '', null, new Error('blocked')]) {
    assert.deepEqual(written(bad), [], String(bad));
  }

  // withAlpha takes any color the canvas understands, not just #rrggbb.
  const canvasForm = { '#000': '#000000', '#fff': '#ffffff', '#abc': '#aabbcc', red: '#ff0000', '#123456': '#123456',
    'rgb(1 2 3 / 50%)': 'rgba(1, 2, 3, 0.5)' };
  const canvas = { value: '#000000', set fillStyle(c) { if (c in canvasForm) this.value = canvasForm[c]; },
    get fillStyle() { return this.value; } };
  const colors = vm.createContext({ document: { createElement: () => ({ getContext: () => canvas }) } });
  evaluate(colors, between(config, '// `color` at the opacity', '// A unitless number'));
  assert.equal(colors.withAlpha('#123456', '20'), 'rgba(18, 52, 86, 0.125)');
  assert.equal(colors.withAlpha('#abc', 'ff'), 'rgba(170, 187, 204, 1)');
  assert.equal(colors.withAlpha('red', '80'), 'rgba(255, 0, 0, 0.502)');
  assert.equal(colors.withAlpha('rgb(1 2 3 / 50%)', '80'), 'rgba(1, 2, 3, 0.251)', 'alpha multiplies');
  assert.equal(colors.cssRgb('not-a-color'), null, 'the canvas ignored it');
  assert.equal(colors.cssRgb(''), null);
  assert.equal(colors.withAlpha('not-a-color', '20'), 'not-a-color');

  // Value scales: the default colors without a theme, a theme's when it sets them.
  const scaleSource = between(charts, '// Value scales', 'function gpuChartConfig');
  const scales = vars => {
    const context = vm.createContext({ getCssColor: name => vars[name] || '', cssRgb: colors.cssRgb });
    evaluate(context, scaleSource);
    return context;
  };
  let s = scales({});
  assert.equal(s.getCoreColor(0), 'rgb(34, 197, 94)');
  assert.equal(s.getCoreColor(50), 'rgb(245, 158, 11)');
  assert.equal(s.getCoreColor(100), 'rgb(239, 68, 68)');
  assert.equal(s.getNetworkRateColor(0.5), '#6b9979');
  assert.equal(s.getInfoColor(5, 10), 'rgb(104, 147, 215)');
  assert.equal(s.getMemoryColor(50 * 2 ** 20), '#628e70');
  assert.equal(s.getMemoryColor(3000 * 2 ** 20), '#ffb020');
  assert.equal(s.getMemoryColor(20000 * 2 ** 20), '#ff3030');
  s = scales({ '--scale-low': '#123456', '--scale-high': 'red', '--scale-mem-7': '#000000' });
  assert.equal(s.getCoreColor(0), 'rgb(18, 52, 86)');
  assert.equal(s.getCoreColor(100), 'rgb(255, 0, 0)');
  assert.equal(s.getMemoryColor(20000 * 2 ** 20), '#000000');

  // A frame stamped before the animation started must not swing the number backwards.
  const shown = makeDOM(['n']).elements.get('n');
  shown.dataset.value = '10';
  let nextFrame = null;
  const animation = vm.createContext({
    getCssNumber: (_, fallback) => fallback,
    performance: { now: () => 0 }, requestAnimationFrame: callback => { nextFrame = callback; },
  });
  evaluate(animation, between(config, 'function animateValue', '// GPU colors'));
  animation.animateValue(shown, 20, '%', 1);
  const shownAt = t => { const frame = nextFrame; nextFrame = null; frame(t); return shown.textContent; };
  assert.equal(shownAt(-500), '10.0%', 'a frame stamped before the start shows the old value');
  assert.equal(shownAt(400), '20.0%');
  assert.equal(nextFrame, null, 'and the animation ends');

  // A new value takes over an animation still running, from where it had got to.
  const cancelled = [];
  animation.requestAnimationFrame = callback => { nextFrame = callback; return 7; };
  animation.cancelAnimationFrame = id => { cancelled.push(id); nextFrame = null; };
  animation.animateValue(shown, 40, '%', 1);
  const halfway = parseFloat(shownAt(100));
  assert(halfway > 20 && halfway < 40, 'part of the way: ' + halfway);
  animation.animateValue(shown, 0, '%', 1);
  assert.deepEqual(cancelled, [7], 'the running animation is cancelled');
  assert.equal(parseFloat(shownAt(0)), halfway, 'the new one starts from the value on screen');
  assert.equal(shownAt(400), '0.0%');
  assert.equal(nextFrame, null);

  // Theme and system motion preferences both bypass frames and cancel old work.
  for (const reduced of ['theme', 'system']) {
    animation.getCssNumber = (_, fallback) => fallback;
    animation.matchMedia = () => ({ matches: false });
    animation.animateValue(shown, 30);
    assert.notEqual(nextFrame, null);
    if (reduced === 'theme') animation.getCssNumber = () => 0;
    else animation.matchMedia = query => ({ matches: query === '(prefers-reduced-motion: reduce)' });
    animation.animateValue(shown, 12.34, ' GiB', 2);
    assert.equal(shown.textContent, '12.34 GiB');
    assert.equal(Number(shown.dataset.value), 12.34);
    assert.equal(shown.valueAnimation, null);
    assert.equal(nextFrame, null, reduced + ' preference cancels the pending frame');
  }

  // Ping percentages share the status palette, including monochrome themes.
  const ping = vm.createContext({ escapeHtml: String });
  evaluate(ping, between(config, 'function pingRowsHTML', 'function _ensurePingTooltip'));
  for (const [pct, cls] of [[0, 'text-error'], [50, 'text-warning'], [100, 'text-success']]) {
    const html = ping.pingRowsHTML([{ name: 'test', color: 'black', pct }]);
    assert(html.includes(`class="r ${cls}"`), html);
    assert(!html.includes('hsl('), html);
  }

  // The picker: options from themes/index.json; a change stores it and reloads.
  const pickerContext = (stored, fetchImpl) => {
    const dom = makeDOM(['theme-select']), store = new Map(stored ? [['horatioTheme', stored]] : []);
    const state = { store, reloads: 0, picked: null, click: null, button: dom.elements.get('theme-select') };
    state.button.addEventListener = (type, handler) => { state.click = handler; };
    state.button.contains = target => target === state.button;
    const events = new EventTarget();
    dom.document.addEventListener = events.addEventListener.bind(events);
    dom.document.removeEventListener = events.removeEventListener.bind(events);
    state.dispatch = event => events.dispatchEvent(event);
    const context = vm.createContext({
      ...dom, fetch: fetchImpl, AbortController,
      setTimeout: callback => { state.deadline = callback; return callback; },
      clearTimeout: callback => { if (state.deadline === callback) state.deadline = null; },
      lsGet: key => store.get(key) ?? null, lsSet: (key, value) => store.set(key, String(value)),
      lsRemove: key => store.delete(key), location: { reload: () => state.reloads++ },
      createDropdownPicker: (el, options) => { state.picked = options; },
    });
    evaluate(context, between(app, '// Set up theme selector', '// Set up poll interval selector'));
    return state;
  };
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const listing = async () => ({ ok: true, json: async () => ['classic', 'light', 'default', '../x', 3] });
  s = pickerContext('gone', listing);
  await tick();
  assert.equal(s.store.has('horatioTheme'), false, 'a deleted theme is forgotten');
  assert.equal(s.button.textContent, 'Default');
  await s.click();
  assert.deepEqual(plain(s.picked.options.map(o => o.value)), ['default', 'light', 'classic']);
  assert.equal(s.picked.currentValue, 'default');
  s.picked.onSelect('default');
  assert.equal(s.reloads, 0, 'choosing the current theme does nothing');
  s.picked.onSelect('classic');
  assert.equal(s.store.get('horatioTheme'), 'classic');
  assert.equal(s.reloads, 1);
  s.picked.onSelect('default');
  assert.equal(s.store.has('horatioTheme'), false);
  assert.equal(s.reloads, 2);
  assert.deepEqual(plain(s.picked.options.map(o => [o.label, o.group])),
    [['Default', 'Everyday'], ['Light', 'Everyday'], ['Classic', 'Retro']]);
  assert(s.picked.options.every(o => o.swatches.length === 4));
  // Unknown files stay selectable and do not accidentally inherit object properties.
  const customListing = async () => ({ ok: true, json: async () => ['my_theme', 'pixel-desk', '__proto__', 'my_theme'] });
  s = pickerContext('pixel-desk', customListing);
  await tick();
  assert.equal(s.button.textContent, 'Pixel Desk');
  await s.click();
  const customOptions = s.picked.options.filter(o => o.group === 'Custom');
  assert.deepEqual(plain(customOptions.map(o => o.value).sort()), ['__proto__', 'my_theme']);
  assert.equal(customOptions.find(o => o.value === 'my_theme').label, 'My Theme');
  assert(customOptions.every(o => o.swatches === undefined), 'unknown themes have no invented palette');
  s.picked.onSelect('my_theme');
  assert.equal(s.store.get('horatioTheme'), 'my_theme', 'display names never change stored IDs');

  // Built-in previews match the real CSS; keep palette samples from going stale.
  const metadata = vm.createContext({});
  evaluate(metadata, between(app, 'const THEME_CATALOG', 'const themeSelectBtn'));
  const ids = vm.runInContext('Object.keys(THEME_CATALOG)', metadata);
  for (const id of ids) {
    const css = fs.readFileSync(path.join(__dirname, '..', '..', id === 'default' ? 'static/style.css' : `themes/${id}.css`), 'utf8');
    const expected = ['bg-card', 'text-primary', 'color-download', 'color-upload']
      .map(key => css.match(new RegExp('--' + key + ':\\s*([^;]+);'))[1].trim());
    assert.deepEqual(plain(metadata.themeOption(id).swatches), expected, id + ' swatches match CSS');
  }
  // An unreadable list (offline, demo without it) keeps the choice and offers the bundled themes.
  s = pickerContext('classic', async () => { throw new Error('offline'); });
  await tick();
  assert.equal(s.store.get('horatioTheme'), 'classic');
  assert.equal(s.button.textContent, 'Classic');
  await s.click();
  assert.deepEqual(plain(s.picked.options.map(o => o.value).sort()), [...ids].sort());
  s = pickerContext('my_theme', async () => { throw new Error('offline'); });
  await tick();
  await s.click();
  assert(s.picked.options.some(o => o.value === 'my_theme'), 'an offline picker keeps the current custom theme');

  for (const type of ['pointerdown', 'focusin', 'keydown']) {
    let resolve;
    s = pickerContext(null, () => new Promise(done => { resolve = done; }));
    const pending = s.click();
    const event = new Event(type);
    if (type === 'keydown') event.key = 'Escape';
    s.dispatch(event);
    resolve({ ok: true, json: async () => ['classic'] });
    await pending;
    assert.equal(s.picked, null, type + ' cancels a delayed theme picker');
  }
  const resolveRequests = [];
  s = pickerContext(null, () => new Promise(resolve => resolveRequests.push(resolve)));
  const first = s.click(), second = s.click();
  resolveRequests[1]({ ok: true, json: async () => ['light'] });
  await second;
  resolveRequests[0]({ ok: true, json: async () => ['classic'] });
  await first;
  assert.deepEqual(plain(s.picked.options.map(o => o.value)), ['default', 'light'], 'late response cannot replace the newer picker');
  s = pickerContext(null, async (_, { signal }) => ({ ok: true,
    json: () => new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('aborted')))),
  }));
  const hungBody = s.click();
  await tick();
  s.deadline();
  await hungBody;
  assert.deepEqual(plain(s.picked.options.map(o => o.value).sort()), [...ids].sort(), 'body timeout still offers bundled themes');
  assert.equal(s.deadline, null, 'theme request always clears its deadline');

  const startupResponses = [];
  s = pickerContext('classic', () => new Promise(resolve => startupResponses.push(resolve)));
  const currentPicker = s.click();
  startupResponses[1]({ ok: true, json: async () => ['classic', 'new_theme'] });
  await currentPicker;
  s.picked.onSelect('new_theme');
  startupResponses[0]({ ok: true, json: async () => ['classic'] });
  await tick();
  assert.equal(s.store.get('horatioTheme'), 'new_theme', 'delayed startup validation cannot erase a newer theme choice');
}

function testHistoryGapSkip() {
  const context = vm.createContext({});
  evaluate(context, between(app, 'function historyGapMs', 'async function createHistoryCard'));
  assert.equal(context.historyGapMs(undefined), 3600e3, 'the default is an hour');
  assert.equal(context.historyGapMs(120), 120e3, 'the limit comes from config');
  assert.equal(context.historyGapMs('7200'), 7200e3);
  assert.equal(context.historyGapMs(0), Infinity, '0 turns it off');
  assert.equal(context.historyGapMs(-5), Infinity);
  assert.equal(context.historyGapMs('junk'), Infinity);
  // Markers past HISTORY_MARKER_MAX: only a point with no line to either side.
  const at = min => new Date(min * 60e3);
  const times = [0, 10, 20, 200, 400, 410, 420].map(at), values = [1, 1, 1, 1, 1, null, 1];
  const alone = gap => plain(times.map((_, i) => context.historyPointAlone(values, times, i, gap)));
  assert.deepEqual(alone(3600e3), [false, false, false, true, true, false, true],
    'a record between two outages, one between an outage and a null, and the last after a null');
  assert.deepEqual(alone(Infinity), [false, false, false, false, false, false, true], 'gap rule off: only nulls count');
}

// What every history card's axes are built from (charts.js).
const HISTORY_AXES = between(charts, '// A y-axis number', 'const CHART_X_AXIS');

function testHistoryAxes() {
  const context = vm.createContext({ CHART_FONT_SIZE: 16 });
  evaluate(context, HISTORY_AXES + '; globalThis.HISTORY_AXIS_WIDTH = HISTORY_AXIS_WIDTH;');
  const labels = (from, to, width) => plain(context.historyTicks(from.getTime(), to.getTime(), width)).map(t => t.label);
  // Local times throughout, as the axis shows them.
  assert.deepEqual(labels(new Date(2026, 10, 18, 19, 55), new Date(2026, 10, 18, 20, 55), 1180),
    ['20:00', '20:05', '20:10', '20:15', '20:20', '20:25', '20:30', '20:35', '20:40', '20:45', '20:50'],
    'round five-minute steps; a tick at either end of the axis is left out');
  assert.deepEqual(labels(new Date(2026, 10, 17, 20, 55), new Date(2026, 10, 18, 20, 55), 1000),
    ['Nov 18', '03:00', '06:00', '09:00', '12:00', '15:00', '18:00'], 'midnight carries the date; 21:00 is too near the end');
  assert.deepEqual(labels(new Date(2026, 10, 17, 20, 55), new Date(2026, 10, 18, 20, 55), 400),
    ['Nov 18', '06:00', '12:00', '18:00'], 'a narrow axis takes longer steps');
  const month = labels(new Date(2026, 9, 19, 20, 55), new Date(2026, 10, 18, 20, 55), 1180);
  assert.deepEqual(month, ['Oct 22', 'Oct 25', 'Oct 28', 'Oct 31', 'Nov 3', 'Nov 6', 'Nov 9', 'Nov 12', 'Nov 15', 'Nov 18']);
  assert.deepEqual(labels(new Date(0), new Date(0), 1000), []);
  assert.deepEqual(labels(new Date(0), new Date(3600e3), 0), []);
  assert.deepEqual(labels(new Date(2026, 10, 17, 23, 55), new Date(2026, 10, 18, 23, 55), 170),
    ['11:55'], 'a phone keeps a centered time label when the only round tick is clipped');

  // As Chart.js calls it: the value, its index, and all the ticks.
  const axis = values => values.map((v, i) =>
    context.axisNumber(v, i, values.map(value => ({ value }))).replace(/[^0-9kM]/g, '.'));
  assert.deepEqual(axis([0, 0.002, 0.004, 0.006]), ['0', '0.002', '0.004', '0.006'], 'decimals follow the step');
  assert.deepEqual(axis([0, 2.5, 5, 7.5]), ['0', '2.5', '5', '7.5']);
  assert.deepEqual(axis([0, 20, 40]), ['0', '20', '40']);
  assert.deepEqual(axis([0, 500, 1000, 1500]), ['0', '500', '1.000', '1.500']);
  assert.deepEqual(axis([0, 12500, 2000000]), ['0', '12.5k', '2M']);
  assert.equal(context.HISTORY_AXIS_WIDTH, 84);
}

// The Services card and the outage grid, from the real render functions.
function testDrivePowerHistory() {
  const context = vm.createContext({ escapeHtml: s => String(s).replace(/</g, '&lt;').replace(/"/g, '&quot;') });
  evaluate(context, 'const CHART_FONT_SIZE = 16;' + HISTORY_AXES);
  evaluate(context, between(app, 'function historyObservationTime', '// Alarm history shows'));
  evaluate(context, between(app, 'function drivePowerState', '// Load/refresh history data'));
  const drive = { id: 'serial:a', name: '<disk>', health_status: 'ok', observed_at: 100, standby: false };
  assert.equal(context.drivePowerState(drive), 'Unknown', 'schema default is not an awake reading');
  assert.equal(context.drivePowerState({ ...drive, smart_observed_at: 100 }), 'Awake');
  assert.equal(context.drivePowerState({ ...drive, power_mode: 'ACTIVE or IDLE' }), 'Awake');
  for (const mode of ['IDLE_B', 'IDLE_C BY TIMER', 'ACTIVE_NV_ON']) assert.equal(context.drivePowerState({ ...drive, power_mode: mode }), 'Awake', mode);
  assert.equal(context.drivePowerState({ ...drive, power_mode: 'STANDBY_Y' }), 'Asleep');
  const asleep = { ...drive, standby: true, smart_retained: true, smart_observed_at: 1 };
  assert.equal(context.drivePowerState(asleep), 'Asleep', 'retained SMART does not invalidate a new standby observation');
  for (const extra of [{ health_status: 'stale' }, { collector_only: true }, { error: 'timeout' }]) {
    assert.equal(context.drivePowerState({ ...asleep, ...extra }), 'Unknown');
  }
  const record = (at, rows) => ({ timestamp: new Date(at * 1000).toISOString(), physical_drives: rows });
  // 2 h in 30-min cells.
  const data = { now: 7200, cutoff: 0, records: [
    record(100, [{ ...drive, power_mode: 'ACTIVE' }]),
    record(200, [{ ...drive, power_mode: 'ACTIVE' }]),
    record(400, [{ ...asleep, observed_at: 400 }]),
    record(3700, [{ ...drive, observed_at: 3800, power_mode: 'ACTIVE' }]),
    record(5500, [{ ...asleep, health_status: 'stale' }]),
    record(7000, [{ ...drive, id: 'serial:b', name: '<disk>', power_mode: 'ACTIVE', observed_at: 7000 }]),
  ] };
  const grid = context.drivePowerGridData(data, 2);
  assert.equal(grid.count, 4, '30-minute cells');
  // Observations ~16 min apart (collector timer plus drift) leave no empty cell.
  const steady = Array.from({ length: 8 }, (_, i) => record(60 + i * 960, [{ ...drive, power_mode: 'ACTIVE', observed_at: 60 + i * 960 }]));
  assert(context.drivePowerGridData({ now: 7200, cutoff: 0, records: steady }, 2).targets['serial:a'].buckets.every(b => b.length), 'no gaps at the collector cadence');
  assert.equal(Object.keys(grid.targets).length, 2, 'duplicate names retain hardware identities');
  assert.equal(grid.targets['serial:a'].buckets[0].length, 2, 'repeated collector observations count once');
  assert.equal(grid.targets['serial:a'].buckets[1].length, 0, 'no carrying state across gaps');
  assert.equal(grid.targets['serial:a'].buckets[2][0].state, 'Unknown', 'future collector timestamps are unverified');
  const html = context.drivePowerGridHTML(grid, 2, 300);
  assert(html.includes('svc-cell-mixed') && html.includes('linear-gradient'));
  assert(html.includes('Awake observed') && html.includes('Asleep observed') && html.includes('Unknown: no observation'));
  assert(html.includes('&lt;disk>') && !html.includes('<disk>'));
  assert(html.includes('grid-template-columns:84px') && html.includes('svc-axis'));
  assert.equal(context.drivePowerGridData({ ...data, cutoff: 1000 }, 2).targets['serial:a'].buckets.flat().filter(s => s.state !== 'Unknown').length, 0, 'old observations outside the window are not moved into it');
}

function testServicesCard() {
  const elements = new Map(['services-value', 'services-content'].map(id =>
    [id, { id, textContent: '', className: '', innerHTML: '' }]));
  const flags = {};
  const context = vm.createContext({
    document: { getElementById: id => elements.get(id) },
    setHtml(el, html) { el.innerHTML = html; },
    escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'),
    updateCardNoData(id, ok) { flags.data = ok; },
    updateCardCritical(id, bad) { flags.critical = bad; },
    updateCardWarning(id, value, threshold) { flags.warning = value > threshold; },
    dashboardConfig: {},
  });
  evaluate(context, 'const CHART_FONT_SIZE = 16;' + HISTORY_AXES);
  evaluate(context, between(config, 'function formatDuration', '// GPU colors') + between(app, 'function renderServices', '// Shared by the Hardware health'));
  const target = (name, ok, extra = {}) => ({ name, url: `http://${name}/`, ok, status: ok ? 200 : null,
    ms: ok ? 12 : null, error: ok === false ? 'timeout' : null,
    uptime: { 1: { up: 60, checks: 60 }, 24: { up: 1439, checks: 1440 }, 168: { up: 0, checks: 0 } }, ...extra });

  context.renderServices({ targets: [target('pages', true), target('<immich>', true)] });
  assert.equal(elements.get('services-value').textContent, 'all up');
  assert.deepEqual(flags, { data: true, critical: false, warning: false });
  const html = elements.get('services-content').innerHTML;
  assert(html.includes('12 ms') && html.includes('>100%<') && html.includes('>99.93%<') && html.includes('>--<'));
  assert(html.includes('&lt;immich>') && !html.includes('<immich>'), 'names are escaped');

  context.renderServices({ targets: [target('pages', true), target('immich', false)] });
  assert.equal(elements.get('services-value').textContent, '1 down');
  assert.equal(flags.critical, true);
  assert(elements.get('services-content').innerHTML.includes('down (timeout)'));
  assert(!elements.get('services-content').innerHTML.includes(' since '), 'a backend that does not say since when');
  // When the outage began, from the server; never on a target that is up.
  const began = Date.now() / 1000 - 3 * 3600 - 60;
  context.renderServices({ targets: [target('pages', true, { down_since: began }), target('immich', false, { down_since: began })] });
  assert.equal(elements.get('services-content').innerHTML.split(`down (timeout) since ${context.sinceText(began)}`).length - 1, 1, 'the whole state in the badge tooltip');
  assert(elements.get('services-content').innerHTML.includes(`timeout · since ${context.sinceText(began)}`), 'why and since when, beside the badge');
  assert(elements.get('services-content').innerHTML.includes('(3h 1m)'));

  // The checker stopped: the last results are not shown as the present.
  context.renderServices({ stale: true, targets: [target('pages', true), target('immich', false)] });
  assert.equal(elements.get('services-value').textContent, 'stale');
  assert.deepEqual(flags, { data: true, critical: false, warning: true });
  assert(elements.get('services-content').innerHTML.includes('stale, was up'));
  assert(!elements.get('services-content').innerHTML.includes('hw-pill-ok'), 'a stale check is never shown as up');

  context.renderServices({ targets: [target('pages', null)] });
  assert.equal(elements.get('services-value').textContent, '--', 'nothing checked yet is not "all up"');

  // A failed fetch after a round with a target down: nothing of that round stays.
  context.renderServices({ targets: [target('pages', true), target('immich', false)] });
  assert.deepEqual([elements.get('services-value').textContent, flags.critical], ['1 down', true]);
  context.resetServicesHeader();
  assert.equal(elements.get('services-value').textContent, 'unavailable', 'a failed fetch, not pending checks');
  assert.equal(elements.get('services-value').className, 'value');
  assert.equal(flags.critical, false);

  // 1439 of 1440 must never round up to 100%.
  assert.equal(context.uptimeText({ up: 99999, checks: 100000 }).text, '99.99%');
  assert.equal(context.uptimeText({ up: 9, checks: 10 }).text, '90.0%');

  const grid = context.servicesGridHTML({ start: 0, bucket_sec: 300, count: 3, truncated: false,
    targets: { pages: [[5, 0], [1, 4], [0, 0]] } });
  assert.equal((grid.match(/svc-cell-up/g) || []).length, 1);
  assert.equal((grid.match(/svc-cell-none/g) || []).length, 1);
  assert(grid.includes('opacity:0.89') && grid.includes('pages, ') && grid.includes('4 of its 5 checks failed') && grid.includes('no checks'));
  assert(grid.includes('>60.0%<'), 'the row total counts only buckets with checks');
  assert(grid.includes('margin-left:0.000%;width:100.000%'), 'no window given: the buckets fill the row');
  // The last hour up to the server's clock, as the history charts draw it; the
  // buckets end on the next round minute, so they begin a minute into it.
  context.dashboardConfig.http_targets = [{ name: '<pages>', url: 'http://pages.test/<x>' }];
  const hour = context.servicesGridHTML({ start: 660, bucket_sec: 60, count: 60, now: 4200, truncated: false,
    targets: { '<pages>': Array(60).fill([1, 0]) } }, 1, 1000);
  assert(hour.includes('margin-left:1.667%;width:100.000%'));
  assert(hour.includes('its one check passed') && !hour.includes('1 checks'));
  assert(hour.includes('<a class="svc-label" href="http://pages.test/&lt;x>"') &&
    hour.includes('title="http://pages.test/&lt;x>">&lt;pages></a>'), 'the name links to its address');
  assert(grid.includes('<span class="svc-label">pages</span>'), 'no address known: plain text');
  assert(hour.includes('grid-template-columns:84px '));
  // The name is on the bar, not in the 84 px column: an owner's decision (see servicesGridHTML).
  assert(/<span class="svc-num[^>]*>[\d.]+%<\/span><span class="svc-cells">.*?<\/span><a class="svc-label"/.test(hour), 'name on the bar');
  const ticks = hour.match(/<span style="left:[0-9.]+%">\d\d:\d\d<\/span>/g) || [];
  assert(ticks.length >= 5, 'the charts\' time ticks under the cells');
  const clamped = context.servicesGridHTML({start: 660, bucket_sec: 60, count: 60, now: 4200, cutoff: 600,
    targets: {pages: Array(60).fill([1, 0])}}, 24, 1000);
  assert(clamped.includes('margin-left:1.667%;width:100.000%'), 'server window wins over requested hours');
  assert(context.servicesGridHTML({ targets: {} }).includes('No services configured'));
}

// The error branch (state.json unreadable) still shows the server's own findings.
function testHardwareErrorKeepsServerFindings() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  context.Date = { now: () => 100000000 };
  context.escapeHtml = String;
  context.hwHint = () => '';
  const critical = [];
  context.updateCardCritical = (id, on) => critical.push(on);
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll'));
  const fanAlarm = 'fan f71889ed fan1: 0 RPM, below its 300 RPM minimum';
  context.renderHardware({ status: 'error', detail: 'ts missing', sensor_alarms: [fanAlarm], sensor_notes: ['a hint'] });
  const html = context.elements.get('hardware-content').innerHTML;
  assert(html.includes(fanAlarm), 'a stopped fan disappears when state.json is unreadable');
  assert(html.includes('a hint'));
  assert.equal(context.elements.get('hardware-value').textContent, '1 issue');
  assert.equal(critical.at(-1), true);
}

function testHardwareIndependentSources() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  const now = Date.UTC(2026, 10, 24, 8), ts = now / 1000;
  context.Date = class extends Date { static now() { return now; } };
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  context.hwHint = () => '';
  context.updateCardCritical = (id, on) => { context.statuses.critical = on; };
  context.updateCardWarning = (id, count) => { context.statuses.warning = count > 0; };
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll') +
    between(app, 'function backupService', '// The sensors snapshot'));
  const item = (key, text) => ({ key, text, since: ts - 3600 });
  const held = (key, text) => ({ ...item(key, text), unchecked_since: ts - 120 });
  const snapshot = {
    status: 'ok', age_sec: 5,
    alarms: ['GPU ECC errors', 'collector driver mismatch'],
    alarm_items: [item('gpu/0/ecc', 'GPU ECC errors'), item('gpu/driver-mismatch', 'collector driver mismatch')],
    alarm_held: [held('bmc/fan/chassis', 'Chassis fan fault')], info: ['Collector diagnostic note'],
  };
  context.dataCache.sensors = { lastUpdate: now, data: snapshot };
  context.dataCache.alarms = { lastUpdate: now, data: { recent: [
    { event: 'cleared', timestamp: new Date(now - 60000).toISOString(), text: 'Previous fault', active_for_s: 60 },
  ] } };
  const server = {
    sensor_alarms: ['Host driver mismatch: reboot fixes it', 'CPU fan stopped'],
    sensor_alarm_items: [item('gpu/driver-mismatch', 'Host driver mismatch: reboot fixes it'), item('fan/cpu', 'CPU fan stopped')],
    sensor_alarm_held: [held('fan/case', 'Case fan fault')], sensor_notes: ['Host diagnostic note'],
  };
  const html = () => context.elements.get('hardware-content').innerHTML;
  const header = () => context.elements.get('hardware-value').textContent;
  for (const status of ['ok', 'missing', 'error', 'stale']) {
    context.renderHardware({ ...server, status, age_sec: 30, detail: 'invalid timestamp',
      edac: { uptime_seconds: 3600, ce_total: 0, ue_total: 0 },
      sel_memory: { count: 0, recent: [] }, sel_hardware: { count: 0, recent: [] },
      backup: { age_hours: 2, timer: 'backup.timer' } });
    assert.equal(header(), '3 issues', `${status}: independent alarms stay counted`);
    for (const text of ['GPU ECC errors', 'Host driver mismatch', 'CPU fan stopped', 'Case fan fault',
      'Chassis fan fault', 'Collector diagnostic note', 'Host diagnostic note', 'Alarm history', 'Previous fault', '(1h)']) {
      assert(html().includes(text), `${status}: ${text}`);
    }
    assert(!html().includes('collector driver mismatch'), 'only the duplicate mismatch diagnosis is suppressed');
    assert(!html().includes('no alarms'));
    assert(context.statuses.critical);
    if (status === 'missing') assert(html().includes('No health snapshot yet'));
    if (status === 'error') assert(html().includes('Cannot read') && html().includes('invalid timestamp'));
    const stateKnown = status === 'ok' || status === 'stale';
    for (const text of ['ECC since boot', 'BMC log', 'last run 2h ago', 'ras-mc-ctl', 'ipmitool', 'backup.service']) {
      assert.equal(html().includes(text), stateKnown, `${status}: collector detail ${text}`);
    }
  }
  context.renderHardware({ status: 'missing' });
  assert.equal(header(), '2 issues');
  assert(html().includes('collector driver mismatch'), 'the collector diagnosis survives when the host has none');
  context.renderHardware({ status: 'ok', age_sec: 0, sensor_alarms: ['GPU ECC errors'],
    sensor_alarm_items: [item('unrelated/key', 'GPU ECC errors')] });
  assert.equal(header(), '3 issues', 'matching text is not a reason to merge distinct diagnoses');

  snapshot.alarms = []; snapshot.alarm_items = []; snapshot.alarm_held = [];
  context.renderHardware({ status: 'error', sensor_alarm_held: server.sensor_alarm_held });
  assert.equal(header(), '1 unchecked');
  assert(html().includes('Case fan fault') && html().includes('Not re-checked'));
  for (const sensor_status of ['pending', 'stale']) {
    context.renderHardware({ status: 'ok', age_sec: 0, sensor_status });
    assert.equal(header(), `checks ${sensor_status}`);
    assert(context.statuses.warning && !html().includes('no alarms'));
  }
  context.renderHardware({ status: 'error' });
  assert.equal(header(), 'snapshot unavailable');
  assert(context.statuses.warning && !context.statuses.critical);
  context.renderHardware({ status: 'ok', age_sec: 0, sensor_status: 'ok' });
  assert.equal(header(), 'all clear');
  assert(!context.statuses.warning && !context.statuses.critical);
  snapshot.status = 'stale';
  context.renderHardware({ status: 'ok', age_sec: 0 });
  assert(!html().includes('Collector diagnostic note'), 'old sensor notes are not presented as current');
  snapshot.status = 'missing'; snapshot.expected = false;
  context.renderHardware({ status: 'missing', expected: false, sensor_status: 'ok' });
  assert.equal(header(), 'no detected issues');
  assert(!context.statuses.warning && !context.statuses.critical);
  assert(html().includes('Hardware collector not configured') && html().includes('Sensors collector not configured'));
  assert(!html().includes('no alarms') && !html().includes('text-warning'));
  context.renderHardware({ status: 'missing', expected: true, sensor_status: 'ok' });
  assert.equal(header(), 'snapshot unavailable');
  assert(context.statuses.warning, 'expected-but-missing remains a warning');
  context.renderHardware({ status: 'error', expected: false });
  assert(context.statuses.warning, 'configuration cannot make corrupt data healthy');
  snapshot.status = 'stale';
  context.renderHardware({ status: 'missing', expected: false });
  assert(context.statuses.warning, 'stale sensors still warn even with expected:false');
  snapshot.status = 'missing';
  context.renderHardware({ status: 'missing', expected: false, sensor_alarm_held: server.sensor_alarm_held });
  assert.equal(header(), '1 unchecked');
  assert(context.statuses.warning, 'optional coverage cannot hide a retained alarm');

  snapshot.status = 'ok';
  snapshot.alarm_held = [held('bmc/fan/removed', 'Removed chassis fan')];
  context.dataCache.alarms.data.retirement = { supported: true, password_configured: true };
  const selected = [];
  context.openAlarmRetirement = alarm => selected.push(alarm);
  const retiredSources = { status: 'ok', age_sec: 0,
    alarm_held: [held('smart/removed/health', 'Removed drive')], sensor_alarm_held: server.sensor_alarm_held };
  context.renderHardware(retiredSources);
  assert.equal((html().match(/data-retire-alarm=/g) || []).length, 3, 'only retained faults get retirement controls');
  for (let i = 0; i < 3; i++) context.elements.get('hardware-content').onclick({
    target: { closest: selector => selector === '[data-retire-alarm]' ? ({ dataset: { retireAlarm: String(i) }, disabled: false }) : null },
  });
  assert.deepEqual(selected.map(h => h.source), ['state', 'sensors', 'dashboard']);
  assert(selected.every(h => h.since === ts - 3600 && h.unchecked_since === ts - 120));
  context.dataCache.alarms.data.retirement.password_configured = false;
  context.renderHardware(retiredSources);
  assert(html().includes('disabled') && html().includes('Configure the settings password'));
  context.dataCache.alarms.data.retirement.supported = false;
  context.renderHardware(retiredSources);
  assert(!html().includes('data-retire-alarm='), 'older backends do not offer an unsupported operation');
  assert(context.hwEventText({ event: 'retired', text: 'Removed drive', timestamp: new Date(now).toISOString() })
    .includes('retired by operator: Removed drive'));
  snapshot.alarms = []; snapshot.alarm_items = []; snapshot.alarm_held = [];
  const reviewed = { source: 'state', key: 'sel/memory', text: 'Investigated memory event', since: ts,
    reviewed: { timestamp: ts, note: 'Replaced DIMM' } };
  context.renderHardware({ status: 'ok', age_sec: 0, alarms: [], alarm_reviewed: [reviewed] });
  assert.equal(header(), '1 reviewed');
  assert(!context.elements.get('hardware-value').className.includes('text-success'));
  assert(!html().includes('no alarms') && html().includes('No unreviewed issues'));
  assert(!context.statuses.critical && !context.statuses.warning, 'reviewed evidence is neutral, not recovered or critical');
  context.dataCache.alarms.data.retirement = { supported: true, password_configured: true };
  for (const note of ['', '<script>checked</script>']) {
    context.renderHardware({ status: 'ok', age_sec: 0, alarms: [], alarm_held: [
      { ...reviewed, unchecked_since: ts, reviewed: { timestamp: ts, note } },
    ] });
    assert(html().includes('Not re-checked') && html().includes('Previously reviewed'));
    assert(context.statuses.warning, 'a previous review does not suppress held uncertainty');
    assert(html().includes('data-retire-alarm=') && !html().includes('data-review-alarm='));
    assert(!html().includes('<script>'));
    if (note) assert(html().includes('&lt;script>checked&lt;/script>'));
  }
  const reviewable = { key: 'journal/test', text: 'Journal fault', since: ts, evidence: ['a'] };
  context.dataCache.alarms.data.review = { supported: true, password_configured: true };
  for (const status of ['ok', 'stale']) {
    context.renderHardware({ status, age_sec: 0, alarms: [reviewable.text], alarm_items: [reviewable] });
    const button = html().match(/<button[^>]*data-review-alarm="0"[^>]*>/)?.[0];
    assert(button, 'reviewable evidence keeps its action visible');
    assert.equal(button.includes('disabled'), status !== 'ok', 'review requires a fresh source');
  }
}

// A reply without a reading is no data (the last value stays, the card says
// so), never a 0 that looks healthy.
function testMissingReadingsAreNoData() {
  const context = liveContext(['load-1m', 'load-5m', 'load-15m', 'load-value']);
  context.getLoadClass = () => 'load-high';
  evaluate(context, 'function tickLoad() {' + between(app, "  guard('load',", "  guard('ping',") + '}');
  const el = id => context.elements.get(id);
  context.load = { ok: true, data: { min1: 1, min5: 2, min15: 3, cpucore: 4 } };
  context.tickLoad();
  assert.deepEqual([el('load-1m').textContent, el('load-value').textContent, context.statuses.load], ['1.00', '4 cores', true]);
  context.load = { ok: true, data: { min1: 5, min5: null, min15: 3, cpucore: 4 } };
  context.tickLoad();
  assert.equal(context.statuses.load, false, 'a missing reading is no data, not 0');
  assert.equal(el('load-1m').textContent, '1.00', 'the last value stays');
  context.load = { ok: true, data: { min1: 1, min5: 2, min15: 3 } };
  context.tickLoad();
  assert.deepEqual([el('load-value').textContent, el('load-1m').className], ['-- cores', 'load-num '], 'no core count: no per-core colour');
  assert.deepEqual(context.errors, []);
}

function testContainerCard() {
  const context = liveContext(['containers-value', 'containers-content']);
  evaluate(context, between(config, 'function formatAgeSeconds', 'function updateCacheDisplay'));
  context.updateCardCritical = () => {};
  evaluate(context, between(config, 'function escapeHtml', '// Connection state'));
  const now = Date.now();
  context.dashboardConfig = {containers: {enabled: true, check_interval: 15, expected: [{id: 'app', name: 'app'}]}};
  context.dataCache.containers = {data: null, lastUpdate: null};
  evaluate(context, between(app, 'function renderContainers()', 'let cpuCoreRows'));
  context.renderContainers();
  const html = () => context.elements.get('containers-content').innerHTML;
  assert(html().includes('app') && html().includes('unknown'), 'expected row survives a pending first observation');
  const row = {id: 'docker:' + 'a'.repeat(64), container_id: 'a'.repeat(64), engine: 'docker', name: 'app',
    state: 'running', health: 'none', cpu_percent: 250, memory_bytes: 0};
  const data = {status: 'ok', metrics_status: 'ok', age_sec: 0, rows: [row], expected: [
    {id: 'app', engine: 'docker', name: 'app', outcome: 'satisfied'},
    {id: 'missing', engine: 'docker', name: '<missing>', outcome: 'violated'},
  ]};
  Object.assign(context.dataCache.containers, {data, lastUpdate: now});
  context.renderContainers();
  assert(html().includes('250.0%') && html().includes('0 MiB'));
  assert(html().includes('style="color:cpu-100">250.0%'), 'per-core CPU color saturates at 100%, preserving the actual value');
  assert(html().includes('<td>0 MiB</td>'), 'zero RAM is neutral just like Processes');
  assert(html().includes('class="hw-pill hw-pill-ok">running</span>'));
  assert(html().includes('&lt;missing&gt;') && html().includes('missing'));
  assert(!html().includes('<missing>') && !html().includes('healthy'), 'names escaped; no HEALTHCHECK does not imply healthy');
  assert.equal(context.elements.get('containers-value').textContent, '1 failing');
  context.dataCache.containers.lastUpdate = now - 46000;
  context.renderContainers();
  assert(!html().includes('250.0%') && html().includes('unknown'), 'cached state ages out without an API read');
  assert(!html().includes('style="color:'), 'stale observations never retain metric colors');
  assert.equal(context.elements.get('containers-value').textContent, 'stale');
  Object.assign(context.dataCache.containers, {lastUpdate: now, failed: true});
  context.renderContainers();
  assert(!html().includes('250.0%'), 'failed HTTP refresh does not keep resource values live');
  assert.equal(row.cpu_percent, 250, 'rendering does not rewrite cached observations');
  Object.assign(context.dataCache.containers, {data: {...data, status: 'error', error: 'PermissionError: denied'}, failed: false});
  context.renderContainers();
  assert.equal(context.elements.get('containers-value').title, 'Docker: PermissionError: denied', 'the failure reason is on hover');
  Object.assign(context.dataCache.containers, {data: null, lastUpdate: null, failed: true});
  context.renderContainers();
  assert.equal(context.elements.get('containers-value').textContent, 'unavailable', 'nothing observed yet is not stale');

  // Discovered states have colors even without configured expectations; they
  // do not acquire expectation alarms merely because a container is stopped.
  for (const [state, health, cls, healthCls] of [
    ['running', 'healthy', 'ok', 'ok'], ['running', 'none', 'ok', null],
    ['running', 'unhealthy', 'ok', 'bad'], ['dead', 'none', 'bad', null],
    ['running', 'starting', 'ok', 'warn'], ['running', 'unknown', 'ok', 'warn'],
    ['paused', 'healthy', 'warn', null], ['restarting', 'healthy', 'warn', null],
    ['created', 'none', 'warn', null], ['removing', 'none', 'warn', null],
    ['exited', 'none', 'muted', null],
  ]) {
    Object.assign(context.dataCache.containers, {data: {...data, rows: [{...row, state, health, memory_bytes: 536870912}], expected: []}, lastUpdate: now, failed: false});
    context.renderContainers();
    assert(html().includes(`class="hw-pill hw-pill-${cls}">${state}<`), `${state}/${health} has its state color`);
    if (healthCls) assert(html().includes(`class="hw-pill hw-pill-${healthCls}" title="Docker HEALTHCHECK">${health}<`), `${state}/${health} has a health badge`);
    else assert(!html().includes('Docker HEALTHCHECK'), `${state}/${health}: no health badge`);
    assert.equal(context.elements.get('containers-value').textContent, `${state === 'running' ? 1 : 0} / 1 running`);
    if (state === 'running') assert(html().includes('style="color:memory-536870912">512 MiB'), 'RAM uses Processes absolute-byte scale');
    else assert(!html().includes('style="color:'), 'stopped or paused resources stay unavailable');
  }
  Object.assign(context.dataCache.containers, {data: {...data, rows: [{...row, health: 'starting'}], expected: []}});
  context.renderContainers();
  assert(html().includes('class="hw-pill hw-pill-ok">running<') && html().includes('class="hw-pill hw-pill-warn" title="Docker HEALTHCHECK">starting<'), 'running, then starting as its own badge');
  Object.assign(context.dataCache.containers, {data: {...data, rows: [{...row, state: 'exited', health: 'unhealthy'}], expected: []}});
  context.renderContainers();
  assert(html().includes('class="hw-pill hw-pill-muted">exited<'), 'a stopped container shows no leftover health');
  Object.assign(context.dataCache.containers, {data: {...data, rows: [{...row, started_at: new Date(Date.now() - 90061000).toISOString(),
    restart_count: 3, crash_loop: true}], expected: []}});
  context.renderContainers();
  assert(html().includes('up 1d 1h') && html().includes('crash loop') && html().includes('3 restarts'), 'uptime and restarts under the name');
  assert(html().match(/class="container-io">--</g)?.length === 2, 'unreported I/O rates are unknown, not zero');
  context.dataCache.containers.data = {...data, rows: [{...row, state: 'paused', health: 'healthy'}], expected: [{id: 'app', engine: 'docker', name: 'app', outcome: 'violated'}]};
  context.renderContainers();
  assert(html().includes('class="hw-pill hw-pill-bad">paused'), 'an expectation failure overrides the normal paused color');
  context.dataCache.containers.data = {...data, every_s: 300, age_sec: 100, metrics_status: 'partial', rows: [{...row, cpu_percent: null}], expected: []};
  context.renderContainers();
  assert.equal(context.elements.get('containers-value').textContent, '1 / 1 running', 'source cadence overrides direct polling cadence');
  assert(html().includes('MiB'), 'partial resource status keeps valid RAM');
}

async function testContainerFastPolling() {
  const context = liveContext(['containers-value', 'containers-content']);
  evaluate(context, between(config, 'function formatAgeSeconds', 'function updateCacheDisplay'));
  let clock = 100000, requests = 0;
  Object.assign(context, {
    Date: {now: () => clock, parse: Date.parse}, availableEndpoints: null, API_BASE: '/api/4',
    dashboardConfig: {containers: {enabled: true, check_interval: 10}},
    containersConfigured: () => true, updateCardCritical() {},
    safeFetch: async url => {
      if (url !== '/api/containers') return {ok: true, data: {}};
      requests++;
      return {ok: true, data: {status: 'ok', metrics_status: 'ok', age_sec: 8, expected: [], rows: [
        {id: 'docker:a', container_id: 'a', engine: 'docker', name: 'app', state: 'running', health: 'none', cpu_percent: 0, memory_bytes: 0}
      ]}};
    },
  });
  context.dataCache.containers = plain(evaluate(vm.createContext({}),
    between(config, 'const dataCache =', 'function isCacheValid') + 'dataCache.containers;'));
  evaluate(context, between(config, 'function isCacheValid', '// The CPU core temperatures') +
    between(app, 'function renderContainers()', 'let cpuCoreRows') +
    between(app, 'function applyContainers', 'async function fetchSlowDataOnce') +
    between(app, 'async function fetchDataOnce()', "  guard('cpu',") + '}');
  // A healthy 10s collector can return an 8s-old observation. It must not
  // repeatedly go stale between the dashboard's 30s slow polls.
  for (let elapsed = 0; elapsed <= 60; elapsed += 2) {
    clock = 100000 + elapsed * 1000;
    await context.fetchDataOnce();
    context.renderContainers();
    assert.equal(context.elements.get('containers-value').textContent, '1 / 1 running');
    assert(context.elements.get('containers-content').innerHTML.includes('0.0%'));
  }
  assert.equal(requests, 7, 'fast polling respects the container cache TTL');
  const lastUpdate = context.dataCache.containers.lastUpdate;
  clock += 2000;
  await context.fetchContainers();
  assert.equal(context.dataCache.containers.lastUpdate, lastUpdate, 'cache hits never refresh observation age');

  let release;
  context.safeFetch = () => new Promise(resolve => { release = resolve; });
  const manual = context.fetchContainers(true);
  const scheduled = context.fetchContainers();
  assert.equal(manual, scheduled, 'manual and scheduled reads share one in-flight snapshot');
  release({ok: false, errorType: 'network'});
  await manual;
  assert.equal(context.elements.get('containers-value').textContent, 'stale');
}

async function testPowerHistoryPerRecord() {
  const context = liveContext([]);
  Object.assign(context, {
    HISTORY_METRICS: { gpu: { perDevice: true, unit: '%' }, 'gpu-mem': { perDevice: true, unit: '%' }, network: { dual: true, unit: ' MB/s', colors: ['--color-download', '--color-upload'] }, power: { perDevice: true, unit: ' W' }, voltage: { perDevice: true, unit: ' V', decimals: 3 }, fans: { perDevice: true, unit: ' RPM' }, temps: { perDevice: true, unit: '°C' } },
    CHART_TICK: {}, CHART_GRID: {}, CHART_FONT_SIZE: 16, HISTORY_AXIS_WIDTH: 84, HISTORY_PLOT_INSET: 8,
    axisNumber: v => v,
    Chart: class {
      constructor(canvas, chart) { Object.assign(this, chart); }
      isDatasetVisible(i) { return !this.data.datasets[i].hidden; }
      setDatasetVisibility(i, visible) { this.data.datasets[i].hidden = !visible; }
      destroy() {}
      update() {}
    },
  });
  evaluate(context, between(config, 'const CORE_TEMP_LABEL', 'function formatTimeAgo') +
    between(app, 'function historySensorEntries', '// Create a history card for a metric'));

  const voltageRecord = (minute, value, retained) => ({
    timestamp: `2026-12-01T12:0${minute}:00Z`, sensor_schema: 1, voltage: {rail: value},
    sensor_meta: {voltage: {rail: {source: 'bmc', label: 'Rail', unit: 'V',
      observed_at: Date.parse('2026-12-01T12:00:00Z') / 1000, retained}}},
  });
  const vc = context.createHistoryChart('canvas', 'voltage', [
    voltageRecord(1, 12, true), voltageRecord(2, 12, true), voltageRecord(3, null, false),
  ]);
  const vd = vc.data.datasets[0];
  assert.deepEqual(plain(vd.data), [12, 12, null], 'recorder can preserve a read first seen in a cached snapshot; failures still leave gaps');
  assert.deepEqual(plain(vd.segment.borderDash({p0DataIndex: 0, p1DataIndex: 1})), [5, 5], 'retained voltage uses dashed segments');
  assert.equal(vd.pointStyle({dataIndex: 0}), 'triangle');
  const voltageTip = vc.options.plugins.tooltip.callbacks.afterLabel({dataset: vd, dataIndex: 1});
  assert(voltageTip.includes('Last known reading: ' + new Date('2026-12-01T12:00:00Z').toLocaleString()), 'tooltip uses the observation time, not the history record time');
  context.dashboardConfig.voltage = {include: ['rail'], labels: {rail: 'PSU input'}};
  const filteredVoltage = context.createHistoryChart('canvas', 'voltage', [voltageRecord(1, 12, true)]);
  assert.equal(filteredVoltage.data.datasets[0].label, 'PSU input');
  context.dashboardConfig.voltage.exclude = ['rail'];
  assert.deepEqual(plain(context.extractHistoryValue(voltageRecord(1, 12, true), 'voltage')), {});
  delete context.dashboardConfig.voltage;

  context.HISTORY_METRICS.containers = {perDevice: true, fieldSelect: [{key: 'cpu_percent', unit: '%'}, {key: 'memory_gib', unit: ' GiB'}]};
  evaluate(context, between(app, 'function containerHistoryTooLarge', 'async function loadHistoryData'));
  const container = (id, cpu) => ({id: 'docker:' + id.repeat(64), container_id: id.repeat(64), name: 'app', state: 'running', cpu_percent: cpu, memory_bytes: 1073741824});
  const cr = (rows, status = 'ok') => ({timestamp: '2026-11-24T12:00:00Z', containers: {status, metrics_status: 'ok', rows}});
  const containerRecords = [cr([container('a', 0)]), cr([container('a', 99)], 'stale'), cr([container('b', 250)])];
  const cc = context.createHistoryChart('canvas', 'containers', containerRecords, 'cpu_percent');
  assert.deepEqual(plain(cc.data.datasets.map(ds => ds.data)), [[0, null, null], [null, null, 250]], 'recreations and stale observations leave gaps');
  assert(cc.data.datasets[0].label.includes('aaaaaaaaaaaa') && cc.data.datasets[1].label.includes('bbbbbbbbbbbb'));
  assert.equal(context.extractHistoryValue(containerRecords[0], 'containers')[0].memory_gib, 1);
  const partial = cr([{...container('a', null), metrics_observed_at: 1000}, container('b', 12)]);
  partial.containers.metrics_status = 'partial';
  partial.containers.sample_id = 'one-source-observation';
  assert.equal(context.extractHistoryValue(partial, 'containers', 'memory_gib').length, 2,
    'partial resource failures keep valid memory and other containers');
  const retainedContainers = context.createHistoryChart('canvas', 'containers', [partial, partial], 'memory_gib');
  const retainedSeries = retainedContainers.data.datasets[0];
  assert.deepEqual(plain(retainedSeries.retainedPoints), [false, true]);
  assert.deepEqual(plain(retainedSeries.segment.borderDash({p0DataIndex: 0, p1DataIndex: 1})), [5, 5]);
  assert(retainedContainers.options.plugins.tooltip.callbacks.afterLabel({dataset: retainedSeries, dataIndex: 1}).includes('Last known reading'));
  const many = [cr(Array.from({length: 101}, (_, i) => ({...container('a', 0), id: 'id' + i})))];
  assert(context.containerHistoryTooLarge(many, 'cpu_percent'), 'trace limit checked before allocating datasets');
  const dense = Array(10001).fill(cr(many[0].containers.rows.slice(0, 100)));
  assert(context.containerHistoryTooLarge(dense, 'cpu_percent'), 'record-by-trace allocation bounded');
  assert(!context.containerHistoryTooLarge(dense, 'rx_mbps'), 'missing measurements allocate no traces');
  const missing = {...container('c', null), get name() { throw new Error('empty trace metadata should not be copied'); }};
  const sparse = [cr([missing, container('a', 0)]), cr([missing, {...container('a', null), name: 'renamed'}])];
  assert.equal(context.extractHistoryValue(sparse[0], 'containers', 'cpu_percent').length, 1, 'filter unavailable selected readings before copying rows');
  const sparseChart = context.createHistoryChart('canvas', 'containers', sparse, 'cpu_percent');
  assert.deepEqual(plain(sparseChart.data.datasets.map(ds => ds.data)), [[0, null]]);
  assert(sparseChart.data.datasets[0].label.startsWith('renamed '), 'missing readings do not lose later metadata changes');


  const gpuRecords = [
    {timestamp: '2026-11-24T12:00:00Z', gpus: [{id: 'GPU-a', index: 0, util_percent: 10, mem_percent: 20}]},
    {timestamp: '2026-11-24T12:10:00Z', gpus: [{id: 'GPU-a', index: 1, util_percent: 30, mem_percent: 40}, {id: 'GPU-b', index: 0, util_percent: 50, mem_percent: 60}]},
  ];
  for (const metric of ['gpu', 'gpu-mem']) {
    const chart = context.createHistoryChart('canvas', metric, gpuRecords);
    assert.deepEqual(plain(chart.data.datasets.find(d => d.sensorKey === 'GPU-a').data), metric === 'gpu' ? [10, 30] : [20, 40]);
    assert.equal(chart.data.datasets.find(d => d.sensorKey === 'GPU-b').data[0], null, 'replacement does not inherit the old index history');
  }
  const vendorRecords = [
    { timestamp: '2026-11-24T12:00:00Z', gpus: [
      { id: '["boot","amd0"]', index: 'amd0', util_percent: 10 },
      { id: '["boot","amd1"]', index: 'amd1', util_percent: 90 },
      { id: '["boot","intel0"]', index: 'intel0', util_percent: 20 },
    ] },
    { timestamp: '2026-11-24T12:10:00Z', gpus: [
      { id: '["boot","amd1"]', index: 'amd1', util_percent: 80 },
      { id: '["boot","amd0"]', index: 'amd0', util_percent: 30 },
    ] },
  ];
  const vendorChart = context.createHistoryChart('canvas', 'gpu', vendorRecords);
  assert.deepEqual(plain(vendorChart.data.datasets.map(d => [d.label, d.data])), [
    ['GPU amd0', [10, 30]], ['GPU amd1', [90, 80]], ['GPU intel0', [20, null]],
  ]);
  const duplicates = [{ timestamp: '2026-11-24T12:00:00Z', gpus: [
    { id: 'GPU-a', index: 0, util_percent: 0, mem_percent: null },
    { id: 'GPU-a', index: 1, util_percent: 90, mem_percent: 80 },
  ] }];
  assert.deepEqual(plain(context.createHistoryChart('canvas', 'gpu', duplicates).data.datasets[0].data), [90]);
  assert.deepEqual(plain(context.createHistoryChart('canvas', 'gpu-mem', duplicates).data.datasets[0].data), [null], 'GPU memory keeps first matching row while utilization keeps last assignment');
  const legacyGpu = {timestamp: '2026-11-24T11:00:00Z', gpus: [{index: 0, util_percent: 5, mem_percent: 6}]};
  for (const metric of ['gpu', 'gpu-mem']) {
    for (const records of [[legacyGpu, ...gpuRecords], [gpuRecords[1], legacyGpu, gpuRecords[0]]]) {
      const chart = context.createHistoryChart('canvas', metric, records);
      assert.equal(chart.data.datasets.find(d => d.sensorKey === 'GPU-a').label, 'GPU 1', 'latest timestamp determines the label');
      assert.equal(chart.data.datasets.find(d => d.sensorKey === 'GPU-b').label, 'GPU 0');
      assert(chart.data.datasets.some(d => d.label === 'GPU 0 (legacy)' && d.sensorKey === 'GPU 0'));
    }
  }
  const voltageRecords = [
    { timestamp: '2026-11-24T12:00:00Z', sensor_schema: 1, voltage: {a: 1.234, b: -12},
      sensor_meta: {voltage: {a: {label: 'Input', source: 'hwmon', unit: 'V'}, b: {label: 'Input', source: 'bmc', unit: 'V'}}}},
    { timestamp: '2026-11-24T12:10:00Z', sensor_schema: 1, voltage: {a: null, b: 0},
      sensor_meta: {voltage: {a: {label: 'Renamed input', source: 'hwmon', unit: 'V'}, b: {label: 'Input', source: 'bmc', unit: 'V'}}}},
  ];
  const voltageChart = context.createHistoryChart('canvas', 'voltage', voltageRecords);
  assert.equal(voltageChart.data.datasets.length, 2, 'same-label voltage channels stay distinct');
  assert.deepEqual(plain(voltageChart.data.datasets[0].data), [1.234, null], 'missing voltage is a gap, not zero');
  assert.deepEqual(plain(voltageChart.data.datasets[1].data), [-12, 0], 'signed voltages and measured zero survive history');
  assert.equal(voltageChart.options.scales.y.min, undefined, 'negative voltage is not clipped by a zero axis floor');
  assert.equal(voltageChart.data.datasets[0].label, 'Renamed input', 'rename preserves the physical series');
  assert(voltageChart.options.plugins.tooltip.callbacks.label({dataset: voltageChart.data.datasets[0], parsed:{y:1.234}}).endsWith('1.234 V'));
  // Records from before rows carried kind/selector: a flag recorded as an
  // ordinary null sensor is dropped, and rules match the selector inside the ID.
  const oldId = locator => JSON.stringify(['sensor-v1', 'bmc', 'voltage', locator, '', 'V']);
  const oldRecords = [0, 1].map(minute => ({timestamp: `2026-11-24T12:0${minute}:00Z`, sensor_schema: 1,
    voltage: {[oldId('ipmi:10.1:60h')]: 120, [oldId('ipmi:3.1:61h')]: null},
    sensor_meta: {voltage: {[oldId('ipmi:10.1:60h')]: {label: 'Voltage 1', source: 'bmc', unit: 'V', kind: 'sensor'},
      [oldId('ipmi:3.1:61h')]: {label: 'VCORE PG', source: 'bmc', unit: 'V', kind: 'sensor'}}}}));
  assert.deepEqual(plain(context.createHistoryChart('canvas', 'voltage', oldRecords).data.datasets.map(d => d.label)),
    ['Voltage 1'], 'a series with no number in the range is not listed');
  context.dashboardConfig.voltage = {exclude: ['ipmi:10.1:*']};
  assert.equal(context.createHistoryChart('canvas', 'voltage', oldRecords).data.datasets.length, 0,
    'an exclude by selector also hides older records');
  delete context.dashboardConfig.voltage;
  const luaVoltageRecord = {timestamp: '2026-11-24T12:00:00Z',
    voltage: {'hwmon:chip:device/in0': 3.3}, voltage_labels: {'hwmon:chip:device/in0': 'Supply [chip/in0]'}};
  const luaVoltage = context.createHistoryChart('canvas', 'voltage', [luaVoltageRecord]);
  assert.equal(luaVoltage.data.datasets[0].label, 'Supply [chip/in0]', 'OpenWrt history has a readable channel label');
  const voltageId = 'hwmon:chip:device/in0';
  const liveVoltage = {id: voltageId, label: 'Supply [chip/in0]', metric: 'voltage', value: 3.3};
  const pythonVoltageRecord = {timestamp: luaVoltageRecord.timestamp, sensor_schema: 1,
    voltage: luaVoltageRecord.voltage, sensor_meta: {voltage: {[voltageId]: liveVoltage}}};
  for (const pattern of [liveVoltage.label, voltageId]) {
    for (const rule of ['include', 'exclude']) {
      context.dashboardConfig.voltage = {[rule]: [pattern], labels: {[pattern]: 'Display override'}};
      const visible = rule === 'include';
      assert.equal(context.voltageVisible(liveVoltage), visible, 'live voltage uses label and ID rules');
      for (const record of [luaVoltageRecord, pythonVoltageRecord]) {
        const filtered = context.createHistoryChart('canvas', 'voltage', [record]);
        assert.equal(filtered.data.datasets.length, visible ? 1 : 0, 'Lua and Python history match live voltage filtering');
        if (visible && record === luaVoltageRecord) {
          assert.equal(filtered.data.datasets[0].sensorKey, voltageId, 'recorded labels never change legacy series identity');
          assert.equal(filtered.data.datasets[0].label, liveVoltage.label, 'legacy history keeps its existing rename policy');
        }
      }
    }
  }
  delete context.dashboardConfig.voltage;
  assert.equal(context.sensorRecordEntries({...luaVoltageRecord, voltage_labels: {}}, 'voltage')[0].label,
    voltageId, 'older records without labels retain the ID fallback');

  const limited = warning => ({timestamp: '2026-11-24T12:00:00Z', sensor_schema: 1, temps: {probe: 50},
    sensor_meta: {temps: {probe: {label: 'Probe', source: 'hwmon', unit: 'C', warning, critical: 90}}}});
  const limits = context.createHistoryChart('canvas', 'temps', [limited(60), limited(70)]);
  const probe = limits.data.datasets.find(d => d.label === 'Probe');
  const tooltip = i => limits.options.plugins.tooltip.callbacks.afterLabel({dataset: probe, dataIndex: i});
  assert(tooltip(0).includes('60°C') && tooltip(1).includes('70°C'), 'limits belong to the hovered observation');
  const capped = context.createHistoryChart('canvas', 'network', [{timestamp: '2026-11-24T12:00:00Z',
    network: {in_mbps: {avg: 100}, out_mbps: {avg: 0}},
    rate_capped: [{metric: 'network.in_mbps', interface: 'eth0', cap: 100, samples: 1, of: 3}]}]);
  assert(capped.options.plugins.tooltip.callbacks.afterBody([{dataIndex: 0}]).some(note => note.includes('eth0, 1/3 samples; cap 100 MB/s')));
  const fields = ['read_mbps', 'write_mbps', 'size_gb', 'temperature_c', 'test_age_days'];
  context.HISTORY_METRICS['physical-drives'] = {perDevice: true, fieldSelect: fields.map(key => ({key, unit: ''}))};
  const driveRecord = {timestamp: '2026-11-24T12:00:00Z', physical_drives: [{id: 'disk-a', name: 'sda',
    size_bytes: 1024**3, temperature_c: 30, self_tests: {age_powered_hours: 24},
    read_mbps: {avg: 10}, write_mbps: {avg: 20}}], rate_capped: [
      {metric: 'disk_io.read_mbps', device: 'sda', samples: 1, of: 3, cap: 10},
      {metric: 'disk_io.write_mbps', device: 'sda', samples: 2, of: 3, cap: 20},
    ]};
  for (const field of fields) {
    const chart = context.createHistoryChart('canvas', 'physical-drives', [driveRecord], field);
    const notes = chart.options.plugins.tooltip.callbacks.afterBody([{dataIndex: 0}]);
    assert.equal(notes.length, field.endsWith('_mbps') ? 1 : 0);
    if (notes.length) assert(notes[0].includes(field === 'read_mbps' ? 'cap 10 MB/s' : 'cap 20 MB/s'));
  }
  const record = power => ({ timestamp: '2026-11-24T12:00:00Z', power });
  const plot = records => context.createHistoryChart('canvas', 'power', records, 'percent', 24, 'stack');
  const column = (chart, index) => plain(Object.fromEntries(chart.data.datasets
    .filter(d => d.data[index] != null).map(d => [d.label, d.data[index]])));
  const old = { ...record({ 'Pwr Consumption': 200, 'System (ACPI)': 200, 'CPU 0': 50 }), power_total: 'Pwr Consumption' };
  assert.equal(plot([old]).options.scales.y.stacked, false, 'obsolete stack mode never adds independent meters');
  assert.deepEqual(column(plot([old]), 0), old.power, 'old records retain both meters as independent lines');
  const legacyPsu = { ...old, power: { ...old.power, 'PS1 Input Power': 100, 'PS2 Input Power': 100 } };
  assert.deepEqual(column(plot([legacyPsu]), 0), legacyPsu.power, 'legacy PSU inputs remain individual readings');
  const partialPsu = record({ 'PS1 Input Power': 100, 'PS2 Input Power': null, 'CPU 0': 50 });
  assert.deepEqual(column(plot([partialPsu]), 0), { 'PS1 Input Power': 100, 'CPU 0': 50 }, 'an unknown PSU never becomes zero or a guessed whole-machine total');
  const acpi = record({ 'System (ACPI)': 200, 'CPU 0': 50 });
  assert.deepEqual(column(plot([acpi, old]), 1), column(plot([old]), 0), 'a wider range cannot change a record');
  assert.deepEqual(column(plot([acpi]), 0), acpi.power);
  const custom = { ...record({ meter: 200, 'CPU 0': 50, auxiliary: 5 }), power_total: 'meter', power_totals: ['meter'] };
  const parts = record({ meter: 20, 'CPU 0': 50, auxiliary: 5 });
  const mixed = plot([custom, parts]);
  assert.deepEqual(column(mixed, 0), custom.power);
  assert.deepEqual(column(mixed, 1), { 'CPU 0': 50, meter: 20, auxiliary: 5 }, 'a total in another record cannot erase a component');
  assert.deepEqual(column(mixed, 1), column(plot([parts]), 0));
  const items = i => mixed.data.datasets.filter(d => d.data[i] != null)
    .map(d => ({ dataIndex: i, parsed: { y: d.data[i] } }));
  assert.equal(mixed.options.plugins.tooltip.callbacks.footer(items(0)), 'Legacy total 200 W (accounting unverified); readings are not summed');
  assert.equal(mixed.options.plugins.tooltip.callbacks.footer(items(1)), 'No measured total; readings may overlap');
  const named = record({ 'System Power': 200, 'Power Meter': 200, 'CPU 0': 50 });
  assert.deepEqual(column(plot([named]), 0), named.power);
  const noTotal = { ...named, power_totals: [] };
  assert.deepEqual(column(plot([noTotal]), 0), { 'CPU 0': 50, 'System Power': 200, 'Power Meter': 200 }, 'explicit metadata takes precedence over legacy guesses');
  assert.deepEqual(column(plot([{ timestamp: old.timestamp }, old]), 0), {}, 'missing records remain gaps');

  const typed = { timestamp: old.timestamp, sensor_schema: 1,
    temps: { a: 40, b: 70 }, fans: { rpm: 1200, pct: 25 }, power: { package: 500, board: 600, total: 200 },
    power_total: 'total', power_totals: ['total'], sensor_meta: {
      temps: { a: { label: 'Board', source: 'hwmon', unit: 'C', kind: 'sensor' }, b: { label: 'Board', source: 'bmc', unit: 'C', kind: 'sensor' } },
      fans: { rpm: { label: 'Fan', source: 'bmc', unit: 'RPM' }, pct: { label: 'Fan', source: 'nvidia', unit: '%' } },
      power: { package: { label: 'CPU', source: 'rapl', unit: 'W', role: 'reading' }, board: { label: 'CPU', source: 'hwmon', unit: 'W', role: 'reading' }, total: { label: 'System', source: 'bmc', unit: 'W', role: 'total' } },
    } };
  const typedPower = plot([typed]);
  assert.deepEqual(plain(typedPower.data.datasets.map(d => d.data[0])), [500, 600, 200]);
  assert(typedPower.data.datasets.every(d => d.fill === false), 'overlap never becomes an additive area');
  assert.equal(typedPower.options.plugins.tooltip.callbacks.footer([{ dataIndex: 0 }]), 'Measured total 200 W; other readings may overlap');
  const typedFans = context.createHistoryChart('canvas', 'fans', [typed], 'percent', 24, 'range');
  assert.equal(typedFans.data.datasets.find(d => d.label === 'Fans median').data[0], 1200);
  assert.equal(typedFans.data.datasets.find(d => d.yAxisID === 'y1').data[0], 25);
  const observedAt = Date.parse(old.timestamp) / 1000 - 900;
  const cached = JSON.parse(JSON.stringify(typed));
  cached.fans.second = 800;
  cached.sensor_meta.fans.second = {label: 'Second fan', unit: 'RPM', observed_at: observedAt, retained: true};
  cached.sensor_meta.temps.b = {...cached.sensor_meta.temps.b, observed_at: observedAt, retained: true};
  for (const [metric, seriesName, mode] of [['fans', 'Fans median', 'range'], ['temps', 'Max', '']]) {
    const chart = context.createHistoryChart('canvas', metric, [typed, cached], 'percent', 24, mode);
    const series = chart.data.datasets.find(d => d.label === seriesName);
    assert.deepEqual(plain(series.retainedPoints), [false, true], 'aggregates identify cached contributors');
    assert.deepEqual(plain(series.segment.borderDash({p0DataIndex: 0, p1DataIndex: 1})), [5, 5]);
    const tip = chart.options.plugins.tooltip.callbacks.afterLabel({dataset: series, dataIndex: 1});
    assert(tip.includes('Includes cached readings') && tip.includes(new Date(observedAt * 1000).toLocaleString()));
  }
  cached.fans.second = null;
  cached.sensor_meta.fans.pct = {...cached.sensor_meta.fans.pct, retained: true, observed_at: observedAt};
  const freshRange = context.createHistoryChart('canvas', 'fans', [cached], 'percent', 24, 'range');
  assert.equal(freshRange.data.datasets.find(d => d.label === 'Fans median').retainedPoints[0], false,
    'missing readings and percentage fans do not mark an RPM aggregate cached');
  const typedTemps = context.createHistoryChart('canvas', 'temps', [{ timestamp: old.timestamp, temps: { Board: 30 } }, typed]);
  assert.equal(typedTemps.data.datasets.filter(d => d.label === 'Board').length, 2);
  assert(typedTemps.data.datasets.some(d => d.label === 'Board (legacy)'));
  assert.deepEqual(plain(typedTemps.data.datasets.find(d => d.label === 'Board (legacy)').data), [30, null]);
  const live = context.liveSensorReadings([{ type: 'power', measurement: { id: 'package', label: 'CPU', metric: 'power', source: 'rapl', unit: 'W', role: 'reading', value: 500 } }], [],
    { measurements: [{ id: 'total', label: 'System', metric: 'power', source: 'bmc', unit: 'W', role: 'total', value: 200 }] }, null, []);
  assert.deepEqual(plain(live.map(r => [r.id, r.value, r.role])), [['package', 500, 'reading'], ['total', 200, 'total']]);
  const fanId = '@pci0000:00/0000:01:00.0/amdgpu/fan1';
  const fans = context.createHistoryChart('canvas', 'fans', [
    { timestamp: old.timestamp, fans: { [fanId]: 1200 }, gpu_fans: { 'GPU 1 fan': 25 } },
  ], 'percent', 24, 'range');
  assert.equal(fans.data.datasets.find(d => d.label === 'Fans median').data[0], 1200, 'GPU percent never enters the RPM range');
  assert.equal(fans.data.datasets.find(d => d.label === 'GPU 1 fan').yAxisID, 'y1');
  const individual = context.createHistoryChart('canvas', 'fans', [
    { timestamp: old.timestamp, fans: { [fanId]: 1200, 'legacy fan': 800 }, fan_labels: { [fanId]: 'CPU fan' } },
  ]);
  assert.deepEqual(plain(individual.data.datasets.map(d => d.label)), ['CPU fan', 'legacy fan']);
  const collision = { timestamp: old.timestamp, temps: { Max: 30, 'Cores min': 35, 'Core 0': 40, 'Core 1': 60 },
    fans: { 'GPU 0 fan': 1200 }, gpu_fans: { 'GPU 0 fan': 25 } };
  const tc = context.createHistoryChart('canvas', 'temps', [collision]);
  assert.equal(tc.data.datasets.find(d => d.label === 'Max').data[0], 60);
  assert.equal(tc.data.datasets.find(d => d.label === 'Max (sensor)').data[0], 30);
  assert.equal(tc.data.datasets.find(d => d.label === 'Cores min').data[0], 40);
  assert.equal(tc.data.datasets.find(d => d.label === 'Cores min (sensor)').data[0], 35);
  const fc = context.createHistoryChart('canvas', 'fans', [collision]);
  assert.deepEqual(plain(fc.data.datasets.map(d => d.data[0])), [1200, 25]);
  assert.notEqual(fc.data.datasets[0].sensorKey, fc.data.datasets[1].sensorKey);
  assert.equal(fc.data.datasets[1].yAxisID, 'y1');
  assert.equal(fc.options.plugins.tooltip.callbacks.afterLabel({ dataset: fc.data.datasets[1] }), 'legacy · GPU 0 fan · %');
  const pc = plot([record({ 'System Power': 100, other: 15, 'CPU 0': 50 })]);
  assert.equal(pc.data.datasets.find(d => d.label === 'other (sensor)').data[0], 15);
  assert(!pc.data.datasets.some(d => d.label === 'other'), 'no synthetic remainder is invented');
  context.dashboardConfig.sensor_labels = { Max: 'Probe max' };
  assert.equal(context.createHistoryChart('canvas', 'temps', [collision]).data.datasets.find(d => d.sensorKey === 'Max').label, 'Max', 'derived labels do not borrow sensor aliases');
  context.dashboardConfig.sensor_labels = {};
  const physical = 'Composite [pci0000:00/0000:01:00.0/temp1]';
  const temperatures = records => context.createHistoryChart('canvas', 'temps', records);
  const current = { timestamp: old.timestamp, temps: { [physical]: 43 } };
  assert.equal(temperatures([current]).data.datasets[0].label, 'Composite', 'a lone physical series has a short legend');
  const mixedTemps = temperatures([{ timestamp: old.timestamp, temps: { Composite: 40 } }, current]);
  assert.deepEqual(plain(mixedTemps.data.datasets.map(d => d.label)), ['Composite', 'Max', 'Composite']);
  assert.deepEqual(plain(mixedTemps.data.datasets.map(d => d.data)), [[40, null], [40, 43], [null, 43]], 'display polish never joins old and new identities');

  // Equal names and subsequent alias/range changes must not transfer the
  // user's hidden selection to the other sensor key.
  mixedTemps.setDatasetVisibility(2, false);
  const box = { innerHTML: '' };
  const entry = { metric: 'temps', chart: mixedTemps, loadSeq: 0,
    card: { dataset: { historyId: 'temps' }, querySelector: () => box } };
  context.historyCards = new Map([['temps', entry]]);
  evaluate(context, between(app, 'function applyHistoryRangeVisibility', '// Remove a history card'));
  await context.loadHistoryData('temps', 1, { ok: true, records: [current] });
  let index = entry.chart.data.datasets.findIndex(d => d.sensorKey === physical);
  assert.equal(entry.chart.data.datasets[index].label, 'Composite');
  assert(!entry.chart.isDatasetVisible(index), 'hidden state survives a changed display name');
  context.dashboardConfig.sensor_labels = { Composite: 'Drive temperature' };
  await context.loadHistoryData('temps', 24, { ok: true, records: [current,
    { timestamp: old.timestamp, temps: { Composite: 40 } }] });
  index = entry.chart.data.datasets.findIndex(d => d.sensorKey === physical);
  assert.equal(entry.chart.data.datasets[index].label, 'Drive temperature');
  assert(!entry.chart.isDatasetVisible(index), 'an alias does not reset hidden state');
  assert.equal(entry.chart.data.datasets.find(d => d.sensorKey === 'Composite').label, 'Composite',
    'the old label stays raw despite sharing the configured alias');
  assert(entry.chart.isDatasetVisible(entry.chart.data.datasets.findIndex(d => d.sensorKey === 'Composite')),
    'the separate legacy series stays visible');
}

async function testHistoryCapabilities() {
  const calls = [];
  const context = vm.createContext({ getCssColor: () => '#123456', dashboardConfig: {},
    dataCache: { storageHealth: { data: null } },
    historyCards: new Map(), createHistoryCard: metric => calls.push(metric) });
  evaluate(context, between(config, 'function getCache', '// Same, but null') +
    between(config, 'const HISTORY_METRICS =', '// Track active history cards') +
    between(config, '// Endpoint discovery:', '// Helper to fetch with error tracking') +
    between(app, 'function showAllHistory', '// Hide all history cards') +
    between(app, 'function historyErrorHTML', '// Extract metric value'));
  for (const metric of ['drive-usage', 'zfs']) {
    assert.equal(evaluate(context, `HISTORY_METRICS['${metric}'].fieldSelect[0].unit`), ' GiB', 'space charts default to absolute sizes');
  }
  const metrics = ['cpu', 'cpu_cores', 'memory', 'network', 'temps', 'load', 'swap', 'drive-usage', 'ping'];
  const endpoints = ['/history', '/history/field/temps', '/4/cpu', '/4/percpu', '/4/mem', '/4/network',
    '/4/sensors', '/4/load', '/4/memswap', '/4/fs', '/ping'];
  context.safeFetch = async () => ({ ok: true, data: { endpoints, history_metrics: metrics } });
  await context.fetchEndpointList();
  context.showAllHistory();
  assert.deepEqual(calls, metrics, 'Show All follows the backend inventory, including derived metrics');
  calls.length = 0;
  context.historyCards.set('cpu~comparison', { metric: 'cpu' });
  context.showAllHistory();
  assert.deepEqual(calls, metrics.filter(metric => metric !== 'cpu'), 'Show All keeps an extra view without creating a primary duplicate');
  context.historyCards.clear();
  assert(!context.historyMetricAvailable('cpu_freq') && !context.historyMetricAvailable('processes'));
  const unavailable = context.historyErrorHTML('unavailable');
  assert(unavailable.includes('does not provide') && !unavailable.includes('Could not reach') && !unavailable.includes('retry'));
  // Older endpoint discovery responses have no history inventory. Supported
  // live and side-field endpoints still prevent unsupported requests.
  context.safeFetch = async () => ({ ok: true, data: { endpoints } });
  await context.fetchEndpointList();
  assert(context.historyMetricAvailable('temps'));
  assert(!context.historyMetricAvailable('gpu') && !context.historyMetricAvailable('processes'));
  context.safeFetch = async () => ({ ok: true, data: { endpoints: [...endpoints, '/alarms/history', '/alarms'] } });
  await context.fetchEndpointList();
  assert(context.historyMetricAvailable('alarms'), 'alarm history does not require configured services');
  assert(!context.historyMetricAvailable('services'));
  evaluate(context, 'availableEndpoints = null; availableHistoryMetrics = null;');
  calls.length = 0;
  context.showAllHistory();
  assert(calls.includes('physical-drives') && calls.includes('drive-usage') && calls.includes('zfs'));
  assert(calls.includes('disk-drives') && calls.includes('zfs-snapshots'));
  // Never-released split views are gone; a stale saved key for one is not showable.
  assert(!context.historyMetricAvailable('physical-drive-fill') && !context.historyMetricAvailable('zfs-datasets'));
  // Live absence affects automatic selection, not access to historical data.
  evaluate(context, "dataCache.storageHealth.data = { zfs: { status: 'absent' } };");
  assert(context.historyMetricAvailable('zfs') && context.historyMetricAvailable('zfs-snapshots'));
  calls.length = 0;
  context.showAllHistory();
  assert(!calls.includes('zfs') && !calls.includes('zfs-snapshots'));
  assert(context.historyMetricAvailable('drive-usage') && context.historyMetricAvailable('physical-drives'));
  evaluate(context, "dataCache.storageHealth.data = { zfs: { status: 'ok' } };");
  assert(context.historyMetricAvailable('zfs'));
  evaluate(context, 'dataCache.storageHealth.data = null;');

}

async function testAlarmHistory() {
  const context = liveContext([]);
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll'));
  Object.assign(context, { HISTORY_AXIS_WIDTH: 84, HISTORY_PLOT_INSET: 8,
    historyTicks: () => [{ value: 1000000, label: 'start' }, { value: 2000000, label: 'end' }] });
  const stamp = epoch => new Date(epoch * 1000).toISOString();
  const event = (type, at, extra = {}) => ({ source: 'dashboard', key: 'fan/cpu', text: 'CPU fan <stopped>', since: 900,
    event: type, timestamp: stamp(at), ...extra });
  const entry = { alarmHistory: { cutoff: 1000, now: 2000, truncated: true, skipped: 2, events: [
    event('cleared', 1300, { active_for_s: 400 }),
    event('raised', 1400, { since: 1400 }),
    event('cleared', 1600, { since: 1400, active_for_s: 200 }),
    event('retired', 1700, { key: 'fan/old', note: '<script>replaced fan</script>' }),
    event('expired', 1800, { key: 'fan/expired' }),
    event('cleared', 1900, { source: 'sensors', after_boot: true }),
    event('raised', 1950, { key: 'fan/initial', initial: true }),
    event('reviewed', 1550, { source: 'state', key: 'journal/error', evidence: ['old'], note: 'Investigated' }),
    event('reopened', 1650, { source: 'state', key: 'journal/error', evidence: ['old', 'new'] }),
    { source: 'dashboard', event: 'gap', timestamp: stamp(1200), from: stamp(1000), to: stamp(1200) },
  ] }, alarmCurrent: {
    now: 1990,
    sources: { state: { status: 'ok' }, sensors: { status: 'error' } },
    active: [{ source: 'state', key: 'journal/error', text: 'Journal issue', since: 900, evidence: ['old', 'new'] },
      { source: 'dashboard', key: 'fan/longstanding', text: 'Longstanding fan fault', since: 500 }],
    held: [{ source: 'dashboard', key: 'fan/removed', text: 'Removed fan', since: 600, unchecked_since: 800 }],
    reviewed: [{ source: 'state', key: 'sel/memory', text: 'Reviewed SEL', since: 700, reviewed: { note: 'Replaced DIMM' } }],
    last_known: [{ source: 'sensors', key: null, text: 'Legacy <fan> stopped', last_observed: 800 }],
    review: { supported: true, password_configured: true }, retirement: { supported: true, password_configured: true },
  } };
  const partialEntry = {alarmHistory: {cutoff: 1000, now: 2000, events: []}, alarmCurrent: {
    now: 1990, sources: {dashboard: {status: 'ok', partial: true}, state: {status: 'missing', expected: false}},
    active: [], held: [], reviewed: [], last_known: [], retirement: {supported: true, password_configured: true},
  }};
  const severityEntry = {alarmHistory:{cutoff:1000, now:2000, events:[
    event('changed',1500,{source:'plugin_cards',key:'card/nas.jobs',text:'Same summary',reason:'severity',was:'warning',severity:'critical',initial_severity:'warning'})
  ]}, alarmCurrent:{now:2000, sources:{}, active:[], held:[], reviewed:[], last_known:[]},
  alarmSelection: JSON.stringify(['plugin_cards','card/nas.jobs'])};
  context.alarmHistoryHTML(severityEntry,800);
  severityEntry.alarmSelection = severityEntry.alarmGroups[0].id;
  const escalation = context.alarmHistoryHTML(severityEntry,800);
  assert(escalation.includes('warning → critical') && escalation.includes('Initial severity: warning'));
  Object.assign(severityEntry.alarmHistory.events[0],{was:'critical',severity:'warning'});
  assert(context.alarmHistoryHTML(severityEntry,800).includes('critical → warning'));
  assert(context.alarmHistoryHTML(partialEntry, 800).includes('Checks incomplete: dashboard'));
  assert(!context.alarmHistoryHTML(partialEntry, 800).includes('Checks unavailable or stale: state'));
  partialEntry.alarmCurrent.active = [{source: 'dashboard', key: 'zfs/tank/missing', text: 'Pool missing', since: 900, retirement: 'pool'}];
  const partialAlarm = context.alarmHistoryHTML(partialEntry, 800);
  assert(partialAlarm.includes('Pool missing') && partialAlarm.includes('Checks incomplete: dashboard'));
  assert(context.alarmAction({...partialEntry.alarmCurrent.active[0], kind: 'active'}, partialEntry.alarmCurrent).enabled, 'partial coverage does not invalidate known evidence');
  for (const partial of [false, undefined]) {
    partialEntry.alarmCurrent.sources.dashboard.partial = partial;
    assert(!context.alarmHistoryHTML(partialEntry, 800).includes('Checks incomplete:'));
  }
  let html = context.alarmHistoryHTML(entry, 800);
  const snapshotNote = `As of ${context.alarmTime(1990)}`;
  assert(html.includes(snapshotNote), 'concerns show their own fetch time, not the history range end');
  assert(html.includes('First observed') && html.includes('before this range'));
  assert(html.includes('Longstanding fan fault') && html.includes('Removed fan'));
  assert(html.includes('History is incomplete') && html.includes('2 unreadable'));
  assert(html.includes('Checks unavailable or stale: sensors'));
  assert(html.includes('Last known; not re-checked') && html.includes('Legacy &lt;fan> stopped'), 'unkeyed last-known evidence remains visible without inventing an identity');
  assert(html.includes('Monitoring events (1)'));
  assert.equal(context.alarmEventLabel({ event: 'changed', reason: 'new_evidence' }), 'New evidence');
  assert.equal(context.alarmEventLabel({ event: 'reopened', reason: 'evidence_unavailable' }), 'Evidence unavailable; review no longer applies');
  assert(context.hwEventText(event('reopened', 1600, { reason: 'evidence_unavailable' })).includes('evidence unavailable; review no longer applies'));
  assert(!context.hwEventText(event('changed', 1600, { reason: 'new_evidence' })).includes(' -> '));
  // A latched alarm whose fault comes back is not "new evidence".
  const returned = context.hwEventText(event('reopened', 1600, { reason: 'fault_returned' }));
  assert(returned.includes('fault returned: CPU fan') && !returned.includes('new evidence'), returned);
  // Current settings cannot change what an old expiry event means.
  const expired = context.hwEventText(event('expired', 1600));
  assert(expired.includes('expired without re-check'));
  for (const days of [7, 30, null]) {
    context.dashboardConfig.alarm_held_expire_days = days;
    assert.equal(context.hwEventText(event('expired', 1600)), expired);
  }
  delete context.dashboardConfig.alarm_held_expire_days;
  assert(html.includes('</span> Reopened</span>') && !html.includes('Review reopened'), 'the reopened symbol covers reopened latches too');
  assert(!html.includes('<stopped>') && !html.includes('<script>'));
  const group = (source, key) => entry.alarmGroups.find(g => g.source === source && g.key === key);
  assert.equal(group('dashboard', 'fan/cpu').events.length, 3, 'repeated occurrences stay accessible in one lane');
  assert.equal(group('sensors', 'fan/cpu').events.length, 1, 'identical keys from separate sources do not merge');
  entry.alarmSelection = group('dashboard', 'fan/cpu').id;
  html = context.alarmHistoryHTML(entry, 800);
  assert.equal((html.match(/<strong>Cleared<\/strong>/g) || []).length, 2);
  assert(html.includes('Observed interval: 6m 40s'));
  assert(!html.includes('History only; current state unconfirmed.'));
  assert(!html.includes('Markers are recorded observations') && !html.includes('<small>dashboard</small>'));
  assert(html.includes('<details class="alarm-event"') && html.includes('<div class="alarm-event-meta">'),
    'event readings and occurrence metadata remain available behind each event summary');
  assert.equal(context.alarmInterval(0), '0s');
  assert.equal(context.alarmInterval(3600), '1h');
  assert.equal(context.alarmInterval(90061), '1d 1h 1m 1s');
  const selected = entry.alarmSelection;
  context.alarmHistoryHTML(entry, 800);
  assert.equal(entry.alarmSelection, selected, 'refresh preserves selected identity');
  entry.alarmSelection = group('dashboard', 'fan/old').id;
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('<strong>Closed by operator</strong>') && html.includes('&lt;script>replaced fan&lt;/script>'));
  assert(!html.includes('data-alarm-action='), 'historical closure has no active action');
  entry.alarmSelection = group('dashboard', 'fan/expired').id;
  assert(context.alarmHistoryHTML(entry, 800).includes('<strong>Expired without re-check</strong>'));
  entry.alarmSelection = group('sensors', 'fan/cpu').id;
  assert(context.alarmHistoryHTML(entry, 800).includes('<strong>Cleared after reboot</strong>'));
  entry.alarmSelection = group('state', 'journal/error').id;
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('data-alarm-action="review"') && html.includes('New evidence'));
  entry.alarmCurrentStale = true;
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('data-alarm-action="review" disabled'));
  assert(html.includes(snapshotNote), 'a failed refresh keeps the original snapshot time');
  entry.alarmCurrentStale = false;
  for (const status of ['stale', 'missing', undefined]) {
    entry.alarmCurrent.sources.state.status = status;
    html = context.alarmHistoryHTML(entry, 800);
    assert(html.includes('data-alarm-action="review" disabled'), 'a successful GET does not make source evidence fresh');
    assert(html.includes('Fresh evidence is required'));
  }
  entry.alarmCurrent.sources.state.status = 'ok';
  assert(!context.alarmHistoryHTML(entry, 800).includes('data-alarm-action="review" disabled'));
  entry.alarmSelection = group('dashboard', 'fan/removed').id;
  assert(context.alarmHistoryHTML(entry, 800).includes('data-alarm-action="retire"'));
  entry.alarmHistory.events = [];
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('No alarm events recorded in this range') && html.includes('Longstanding fan fault'));
  entry.alarmCurrent.held = [{ source: 'state', key: 'sel/hardware', text: 'Held event', since: 600,
    unchecked_since: 800, reviewed: { timestamp: 700, note: '<script>inspected</script>' } }];
  context.alarmHistoryHTML(entry, 800);
  entry.alarmSelection = group('state', 'sel/hardware').id;
  html = context.alarmHistoryHTML(entry, 800);
  assert.equal(group('state', 'sel/hardware').current.kind, 'held');
  assert(html.includes('Not re-checked · Previously reviewed'));
  assert(html.includes('&lt;script>inspected&lt;/script>') && !html.includes('<script>'));
  assert(html.includes('data-alarm-action="retire"') && !html.includes('data-alarm-action="review"'));
  entry.alarmCurrent.held[0].reviewed.note = '';
  assert(context.alarmHistoryHTML(entry, 800).includes('Not re-checked · Previously reviewed'),
    'a held review is visible even without a note or review event in range');
  entry.alarmCurrent = {};
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('Snapshot time unavailable'), 'missing timestamps are not replaced by the current clock');
  assert(html.includes('No concerns reported in this snapshot.'));
  assert.equal(entry.alarmSelection, null, 'selection clears when no longer present');

  entry.alarmCurrent = { active: [{ source: 'dashboard', key: 'fan/new', text: 'New fan fault', since: null }] };
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('New fan fault') && !html.includes('First observed before this range'), 'unknown onset is not an old onset');
  entry.alarmCurrent.active = [
    { source: 'dashboard', key: null, text: 'Unidentified <fan>', since: null },
    { source: 'dashboard', key: null, text: 'Another unidentified fan', since: null },
    { source: 'services', key: null, text: 'Service belongs elsewhere', since: null },
  ];
  html = context.alarmHistoryHTML(entry, 800);
  assert(html.includes('Unidentified &lt;fan>') && html.includes('Another unidentified fan'));
  assert(!html.includes('No concerns reported') && !html.includes('Service belongs elsewhere'));
  assert(!html.includes('First observed before this range'));
  assert(!html.includes('data-alarm-lane=') && !html.includes('data-alarm-action='), 'unkeyed concerns have no invented timeline or actions');
  assert(!html.includes('class="no-history-data"'), 'the empty timeline must not use the chart-centered overlay over current concerns');
  assert.equal(entry.alarmGroups.length, 0);
  entry.alarmCurrent.active = [];
  assert(context.alarmHistoryHTML(entry, 800).includes('No concerns reported'), 'unkeyed findings do not persist beyond their snapshot');

  let handler, recordings = 0;
  const opened = [], closed = [], focused = [], cards = new Map();
  const clickContext = vm.createContext({ document: { querySelector: () => ({ addEventListener: (_, cb) => { handler = cb; } }) },
    historyCards: cards, fetch: () => { recordings++; return Promise.resolve(); },
    createHistoryCard: metric => { opened.push(metric); cards.set(metric, {metric, card: {querySelector: () => ({focus: () => focused.push(metric)}), scrollIntoView() {}}}); },
    removeHistoryCard: metric => { closed.push(metric); cards.delete(metric); }, saveHistoryCards() {} });
  clickContext.historyMetricAvailable = () => true;
  evaluate(clickContext, between(app, 'function updateHistoryButtons', '// Set up global history controls'));
  // Match the actual rendered attributes: an unconditional closest() stub hid
  // the text button's mismatch with the old class-based delegation selector.
  const clickButton = markup => {
    const attrs = Object.fromEntries([...markup.matchAll(/([\w-]+)="([^"]*)"/g)].map(m => [m[1], m[2]]));
    const button = { dataset: { historyMetric: attrs['data-history-metric'], historyOptions: attrs['data-history-options'] } };
    handler({ target: { closest: selector => {
      const match = selector.match(/^(\w+)?(?:\.([\w-]+))?(?:\[([\w-]+)\])?$/);
      assert(match, `unsupported button selector: ${selector}`);
      const [, tag, cls, attr] = match;
      return (!tag || tag === 'button') && (!cls || (attrs.class || '').split(/\s+/).includes(cls)) &&
        (!attr || Object.hasOwn(attrs, attr)) ? button : null;
    } } });
  };
  context.historyMetricAvailable = () => true;
  const textButton = context.hardwareAlarmHistoryHTML().match(/<button[^>]*>Alarm history<\/button>/)[0];
  clickButton(textButton);
  assert.deepEqual(opened, ['alarms'], 'the rendered Hardware history button opens its card');
  clickButton(textButton);
  assert.deepEqual(closed, [], 'H never closes comparison views');
  assert.deepEqual(focused, ['alarms'], 'clicking again focuses its card');
  const index = fs.readFileSync(path.join(__dirname, '..', '..', 'index.html'), 'utf8');
  clickButton(index.match(/<button[^>]*data-history-metric="alarms"[^>]*>/)[0]);
  assert.deepEqual(opened, ['alarms'], 'the header H focuses the same alarm history');
  assert.equal(recordings, 0, 'neither alarm history button records a metric sample');
  clickButton(index.match(/<button[^>]*data-history-metric="cpu"[^>]*>/)[0]);
  assert.equal(opened.at(-1), 'cpu');
  assert.equal(recordings, 1, 'numeric history keeps its record-on-open behavior');
  const filesystemButton = index.match(/<button[^>]*data-history-metric="drive-usage"[^>]*>/)[0];
  clickButton(filesystemButton);
  assert.equal(opened.at(-1), 'drive-usage', 'filesystem/dataset history opens directly');
  clickButton(filesystemButton);
  assert.equal(focused.at(-1), 'drive-usage');
  clickButton(index.match(/<button[^>]*data-history-metric="physical-drives"[^>]*>/)[0]);
  assert.equal(opened.at(-1), 'physical-drives', 'one primary drive history');
  assert(!index.includes('data-history-metric="physical-drive-fill"') && !index.includes('data-history-options='));

}

async function testAlarmHistoryRefresh() {
  const loads = [], rendered = [];
  const box = { innerHTML: '', clientWidth: 800 };
  const entry = { metric: 'alarms', loadSeq: 0, card: { dataset: {}, querySelector: () => box } };
  const context = vm.createContext({ historyCards: new Map([['alarms', entry]]),
    HISTORY_METRICS: { alarms: { grid: '/api/alarms/history' } },
    safeFetch: url => new Promise(resolve => loads.push({ url, resolve })),
    renderAlarmHistory: entry => rendered.push(entry.alarmHistory.now), historyErrorHTML: error => error });
  evaluate(context, between(app, 'function applyHistoryRangeVisibility', '// Remove a history card'));
  const old = context.loadHistoryData('alarms', 24), newer = context.loadHistoryData('alarms', 1);
  loads[2].resolve({ ok: true, data: { cutoff: 100, now: 200, events: [] } });
  loads[3].resolve({ ok: true, data: { now: 190, active: [] } });
  await newer;
  loads[0].resolve({ ok: true, data: { cutoff: 0, now: 100, events: [] } });
  loads[1].resolve({ ok: true, data: { now: 90, active: [{ text: 'old' }] } });
  await old;
  assert.deepEqual(rendered, [200], 'older responses never replace newer history');
  assert.equal(entry.alarmCurrent.now, 190, 'older responses never replace the concern snapshot time');
  const failure = context.loadHistoryData('alarms', 1);
  loads[4].resolve({ ok: false, errorType: 'network' }); loads[5].resolve({ ok: false });
  await failure;
  assert.equal(entry.alarmHistory.now, 200);
  assert.equal(entry.alarmCurrent.now, 190, 'failed fetches do not advance the concern snapshot time');
  assert(entry.alarmHistoryError && entry.alarmCurrentStale, 'last good history remains with stale current actions disabled');
  const closed = context.loadHistoryData('alarms', 1);
  context.historyCards.delete('alarms');
  loads[6].resolve({ ok: true, data: { now: 300 } }); loads[7].resolve({ ok: true, data: {} });
  await closed;
  assert.deepEqual(rendered, [200, 200], 'closed card is not resurrected by its response');
}

function testAlarmHistoryFocus() {
  const context = liveContext([]);
  evaluate(context, between(app, 'function renderAlarmHistory', '// Shared by the Hardware health'));
  let focusedIndex, currentRow = false, disclosureFocus = false, restoredDisclosure = false;
  let identity = { open: true }, legend = { open: true };
  let event = { open: true, dataset: { alarmEvent: 'same-occurrence' } };
  const groups = [{ id: 'first' }, { id: 'second' }];
  const box = {
    clientWidth: 600,
    set innerHTML(value) { identity = { open: false }; legend = { open: false }; event = { open: false, dataset: { alarmEvent: 'same-occurrence' } }; },
    querySelectorAll(selector) { return selector === '[data-alarm-event]' || selector === '[data-alarm-event][open]' && event.open ? [event] : []; },
    querySelector(selector) {
      if (selector === '[data-alarm-identity]') return identity;
      if (selector === '[data-alarm-legend]') return Object.assign(legend, {querySelector: () => ({focus: () => { restoredDisclosure = true; }})});
      if (selector === 'summary:focus' && disclosureFocus) return {parentElement: {dataset: {}, matches: s => s === '[data-alarm-legend]'}};
      if (selector === '[data-alarm-lane]:focus') return {
        dataset: { alarmLane: '0' }, classList: { contains: () => !currentRow },
      };
      const match = selector.match(/^\.(alarm-lane|alarm-current-row)\[data-alarm-lane="(\d+)"\]$/);
      return match ? { focus: () => { focusedIndex = [match[1], Number(match[2])]; } } : null;
    },
  };
  Object.assign(context, { HISTORY_AXIS_WIDTH: 84, HISTORY_PLOT_INSET: 8,
    alarmHistoryHTML: entry => { entry.alarmGroups = [...groups].reverse(); return ''; } });
  const entry = { card: { dataset: {}, querySelector: () => box }, alarmGroups: groups };
  context.renderAlarmHistory(entry);
  assert.deepEqual(focusedIndex, ['alarm-lane', 1], 'refresh follows focused identity when groups reorder');
  assert.equal(identity.open, true, 'refresh keeps source and identity expanded');
  assert.equal(legend.open, true, 'refresh keeps the symbol key expanded');
  assert.equal(event.open, true, 'refresh keeps the selected event details expanded');
  identity.open = false;
  legend.open = false;
  event.open = false;
  currentRow = true;
  entry.alarmGroups = groups;
  context.renderAlarmHistory(entry);
  assert.deepEqual(focusedIndex, ['alarm-current-row', 1], 'current concern buttons retain keyboard focus too');
  assert.equal(identity.open, false, 'refresh also preserves a collapsed disclosure');
  assert.equal(legend.open, false);
  assert.equal(event.open, false);
  disclosureFocus = true;
  context.renderAlarmHistory(entry);
  assert(restoredDisclosure, 'refresh restores the focused disclosure summary');
}

function testModernAlarmPresentation() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  context.hwHint = () => '';
  context.updateCardCritical = (_id, value) => { context.critical = value; };
  context.updateCardWarning = (_id, value) => { context.warning = value; };
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll') +
    between(app, 'function backupService', '// The sensors snapshot'));
  const now = Date.now(), since = now / 1000 - 60;
  const current = { schema: 1, now: now / 1000, sources: {
    state: { status: 'missing', expected: false }, sensors: { status: 'error', expected: true }, dashboard: { status: 'ok' } },
    active: [], held: [], reviewed: [], last_known: [{ source: 'sensors', key: 'fan/a', text: 'Fan stopped', since, last_observed: since }],
    notes: [], persistence: { memory_read: 'Lost <evidence>' }, retirement: { supported: true, password_configured: true } };
  context.dataCache.alarms = { lastUpdate: now, data: current };
  context.renderHardware({ status: 'ok', alarms: ['obsolete reconstruction must not appear'] });
  const html = () => context.elements.get('hardware-content').innerHTML;
  assert(html().includes('Fan stopped') && html().includes('last known; not re-checked'));
  assert(html().includes('Lost &lt;evidence>') && !html().includes('obsolete reconstruction'));
  assert(!html().includes('data-retire-alarm=') && !html().includes('data-review-alarm='), 'stale evidence does not grant action eligibility');
  assert.equal(context.critical, false);
  assert(context.warning);
  current.active = [{ source: 'dashboard', key: 'zfs/tank/missing', text: 'Pool missing', since, retirement: 'pool' }];
  context.renderHardware({});
  assert(html().includes('Retire removed pool'));
  assert.equal(context.critical, true);
  const heldPool = { ...current.active[0], kind: 'held', unchecked_since: since + 1 };
  assert.equal(context.alarmAction(heldPool, current).label, 'Retire removed pool');
  assert(context.alarmAction(heldPool, current).enabled);
  current.sources.dashboard.status = 'stale';
  assert(!context.alarmAction(heldPool, current).enabled);
  assert.equal(context.alarmAction({ source: 'state', key: 'fan/x', kind: 'held', since, unchecked_since: since + 1 }, current).label, 'Close unchecked alarm');
  current.sources.dashboard.status = 'ok';
  const activeBeforeLatch = current.active;
  current.active = [];
  current.latched = [{ source: 'plugin_cards', key: 'card/nas.jobs', text: 'Queue was full', since, cleared_at: since + 10 }];
  context.renderHardware({});
  assert(html().includes('Cleared, not closed') && html().includes('Close cleared alarm'));
  assert(html().includes('Queue was full (plugin)'), 'latched plugin alarms name their origin like active ones');
  const closure = context.alarmAction({ ...current.latched[0], kind: 'latched' }, current);
  assert(closure.enabled && closure.action === 'retire');
  assert.equal(context.elements.get('hardware-value').textContent, '1 awaiting closure');
  current.held = [{source:'state',key:'smart/gone',text:'Drive missing',since,unchecked_since:since+5}];
  context.renderHardware(null);
  assert.equal(context.elements.get('hardware-value').textContent, '1 unchecked · 1 awaiting closure');
  current.held = [];
  current.latched = [];
  current.active = activeBeforeLatch;
  const removed = {source: 'state', key: 'journal/old', since, kind: 'last_known', retirement: 'collector'};
  assert(context.alarmAction(removed, current).enabled, 'confirmed collector removal uses retirement');
  current.sources.state.expected = true;
  assert(!context.alarmAction(removed, current).enabled, 'missing alone does not permit retirement');
  current.sources.state.expected = false;
  current.reviewed = [{ source: 'state', key: 'journal/x', text: 'Reviewed', since, evidence: ['a'] }];
  assert.equal(context.alarmAction({ ...current.reviewed[0], kind: 'reviewed' }, current), null);
  current.sources.state = { status: 'ok', ts: since };
  current.sources.sensors = { status: 'ok', ts: since };
  current.active.push(...Array.from({length: 12}, (_, i) => ({ source: 'state', key: `journal/${i}`, text: `Journal ${i}`, since, evidence: ['a'] })));
  current.active.push({ source: 'state', key: 'ecc/error', text: 'ECC fault', since });
  context.renderHardware({});
  assert(html().indexOf('ECC fault') < html().indexOf('<details data-more-issues'), 'non-journal faults remain outside overflow');
  assert(html().includes('More journal issues (4)'));
  context.dataCache.alarms.lastUpdate = 0;
  context.renderHardware({});
  assert(html().includes('Alarm refresh unavailable'));
  assert(!html().includes('is horatio-collect.timer running?') && !html().includes('is horatio-sensors.timer running?'));
  assert.equal(context.hardwareAlarms({}).state.status, 'ok', 'failed retrieval does not rewrite source observations');
  assert(!html().includes('Retire removed pool') && html().includes('Pool missing'), 'failed refresh keeps evidence but disables actions');
  // A latched row was reported cleared: a failed refresh does not turn it into a possibly-present fault.
  current.latched = [{ source: 'plugin_cards', key: 'card/nas.jobs', text: 'Queue was full', since, cleared_at: since + 10 }];
  context.renderHardware({});
  assert(!context.hardwareAlarms({}).lastKnown.some(row => row.key === 'card/nas.jobs'));
  assert(!html().includes('Queue was full'));
  const lastKnownCount = current.last_known.length + current.active.length + current.held.length + current.reviewed.length;
  assert.equal(context.elements.get('hardware-value').textContent, `${lastKnownCount} last known`, 'the header counts what the list shows');
  current.latched = [];
}

// A plugin whose script keeps failing has no alarm row, so the card must say so
// instead of "all clear".
function testFailingPluginNotClear() {
  const context = liveContext(['hardware-content', 'hardware-value', 'snapshot-age']);
  context.escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
  context.hwHint = () => '';
  context.updateCardCritical = () => {};
  let warning = false;
  context.updateCardWarning = (id, value) => { if (id === 'hardware') warning = !!value; };
  context.document.querySelector = () => context.elements.get('snapshot-age');
  evaluate(context, between(app, 'function legacyHardwareAlarms', '// Polling: the slow poll') +
    between(app, 'function backupService', '// The sensors snapshot'));
  const now = Date.now(), ts = now / 1000;
  const current = { schema: 1, now: ts, sources: {
    state: { status: 'ok', ts }, sensors: { status: 'ok', ts }, dashboard: { status: 'ok' },
    plugin_cards: { status: 'error', ts: null, cards: 0, failing: ['ups'] } },
    active: [], held: [], reviewed: [], last_known: [], notes: [], persistence: {} };
  context.dataCache.alarms = { lastUpdate: now, data: current };
  const value = () => context.elements.get('hardware-value');
  const html = () => context.elements.get('hardware-content').innerHTML;
  context.renderHardware({});
  assert.equal(value().textContent, '1 plugin failing');
  assert(warning, 'a plugin-only failure sets the card warning');
  assert(value().className.includes('text-warning'));
  assert(html().includes('Plugin check failing: ups') && !html().includes('no alarms'));
  delete current.sources.plugin_cards.failing;
  current.sources.plugin_cards.status = 'ok';
  context.renderHardware({});
  assert.equal(value().textContent, 'all clear');
  assert(!warning, 'a recovered plugin removes the warning');
  for (const source of [{ status: 'pending' }, { status: 'ok', partial: true }, { status: 'error' }]) {
    current.sources.plugin_cards = source;
    context.renderHardware({});
    assert.equal(value().textContent, `plugin checks ${source.partial ? 'partial' : source.status}`);
    assert(warning && !html().includes('no alarms'), 'unknown plugin checks cannot appear clear');
  }
  delete current.sources.plugin_cards;
  context.renderHardware({});
  assert.equal(value().textContent, 'all clear', 'no configured plugin source needs no warning');
  assert(!warning);
}

async function testPostActionRefreshQueue() {
  const h = historySettingsContext(), applied = [], rendered = [], errors = [], historyLoads = [];
  Object.assign(h.context, { dataCache: {},
    historyCards: new Map([
      ['alarms', { metric: 'alarms', card: { querySelector: () => ({ value: '24' }) } }],
      ['alarms~comparison', { metric: 'alarms', card: { querySelector: () => ({ value: '6' }) } }],
      ['cpu', { metric: 'cpu' }],
    ]),
    loadHistoryData: (id, hours) => { historyLoads.push([id, hours]); },
    updateCache: (key, data) => applied.push([key, data]),
    guard: (id, callback) => { try { callback(); } catch (error) { errors.push(id); } },
    renderHardware: () => { throw new Error('one renderer failed'); },
    renderDriveHealth: () => rendered.push('drives'), renderZfs: () => rendered.push('zfs'),
  });
  evaluate(h.context, between(app, 'let slowRefreshTail =', 'async function fetchSlowDataOnce') +
    between(app, '// Caller owns the slow-refresh queue.', 'async function submitAlarmRetirement'));
  let release;
  const oldResponse = new Promise(resolve => { release = resolve; });
  const old = h.context.queueSlowRefresh(async () => { await oldResponse; h.context.updateCache('alarms', 'old'); });
  const fresh = h.context.refreshAlarmViews();
  await new Promise(setImmediate);
  assert.equal(h.reads.length, 0, 'post-action reads wait for the older observation to finish');
  release(); await old; await new Promise(setImmediate);
  assert.deepEqual(h.reads.map(r => r.url), ['/api/alarms', '/api/sensors', '/api/storage-health']);
  await h.finishRead(0, { active: ['new'] });
  await h.finishRead(1, { status: 'ok' });
  await h.finishRead(2, { status: 'ok', zfs: { status: 'ok' } });
  assert.equal(await fresh, true);
  assert.deepEqual(plain(applied.filter(([key]) => key === 'alarms').map(([, data]) => data)), ['old', { active: ['new'] }]);
  assert.deepEqual(rendered, ['drives', 'zfs'], 'post-action observation refreshes sibling storage cards even if Hardware throws');
  assert.deepEqual(errors, ['hardware']);
  assert.deepEqual(historyLoads, [['alarms', 24], ['alarms~comparison', 6]], 'an alarm action refreshes every alarm view at its own range');
}

async function testAlarmRetirement() {
  const h = historySettingsContext();
  const refreshed = [], rendered = [], cancelledTimers = [];
  Object.assign(h.context, { AbortController,
    clearTimeout: timer => cancelledTimers.push(timer),
    updateCache: (key, data) => refreshed.push([key, data]),
    renderHardware: data => rendered.push(data),
    guard: (_id, callback) => callback(), renderDriveHealth() {}, renderZfs() {},
  });
  evaluate(h.context, between(app, 'let slowRefreshTail =', 'async function fetchSlowDataOnce') +
    between(app, 'let alarmRetirementPopup =', '// One line of the event log'));
  const current = () => evaluate(h.context, 'alarmRetirementPopup');
  const alarm = { source: 'dashboard', key: 'fan/@platform/removed/chip/fan1', since: 1000,
    unchecked_since: 2000, text: 'Removed fan <name>' };
  let restoredFocus = 0;
  h.context.document.activeElement = { isConnected: true, focus: () => { restoredFocus++; } };
  h.context.openAlarmRetirement(alarm);
  let popup = current();
  const field = id => popup.querySelector('#ar-' + id);
  assert.equal(field('alarm').textContent, alarm.text, 'alarm text is inserted as text, not markup');
  await h.context.submitAlarmRetirement(popup);
  assert.equal(h.writes.length, 0, 'a password is required before any request');
  field('password').value = 'wrong';
  let pending = h.context.submitAlarmRetirement(popup);
  await h.context.submitAlarmRetirement(popup);
  assert.equal(h.writes.length, 1, 'an in-flight submission cannot be duplicated');
  assert.equal(h.writes[0].url, '/api/alarms/retire');
  assert.equal(h.timers.at(-1).delay, 30000, 'retirement allows an in-flight server health check to finish');
  assert.deepEqual(h.writes[0].body, { source: alarm.source, key: alarm.key, since: 1000, unchecked_since: 2000, password: 'wrong' });
  h.finishWrite(0, { error: 'Incorrect password' }, false, 401);
  await pending;
  assert.equal(field('status').textContent, 'Incorrect password');
  assert(!field('confirm').disabled);
  assert.equal(h.reads.length, 0, 'failed authentication does not claim a mutation or erase the row');

  // A stale dialog cannot retire a different occurrence of the same key.
  field('password').value = 'test';
  pending = h.context.submitAlarmRetirement(popup);
  h.finishWrite(1, { error: 'Alarm changed' }, false, 409);
  await new Promise(setImmediate);
  assert.deepEqual(h.reads.map(r => r.url), ['/api/alarms', '/api/sensors', '/api/storage-health']);
  await h.finishRead(0, { held: [] });
  await h.finishRead(1, { status: 'ok', alarm_held: [] });
  await h.finishRead(2, { status: 'ok', sensor_alarm_held: [], sensor_alarms: ['Fan failed again'] });
  await pending;
  assert(field('status').textContent.includes('Alarm changed'));
  assert(field('confirm').disabled && field('password').value === '', 'a conflict needs a fresh selection');
  assert.equal(rendered.at(-1).sensor_alarms[0], 'Fan failed again');
  field('cancel').click();
  assert.equal(current(), null);
  assert.equal(restoredFocus, 1, 'cancel restores focus to the action that opened the dialog');

  h.context.openAlarmRetirement(alarm);
  popup = current(); field('password').value = 'test'; field('note').value = 'Replaced the fan';
  pending = h.context.submitAlarmRetirement(popup);
  assert.equal(h.writes[2].body.note, 'Replaced the fan');
  h.finishWrite(2, { status: 'retired', source: alarm.source, key: alarm.key });
  await new Promise(setImmediate);
  await h.finishRead(3, { held: [], recent: [{ event: 'retired', text: alarm.text }] });
  await h.finishRead(4, { status: 'ok', alarm_held: [] });
  await h.finishRead(5, { status: 'ok', sensor_alarm_held: [] });
  await pending;
  assert.equal(current(), null);
  assert.equal(field('password').value, '', 'the password is cleared on success');
  assert.deepEqual(refreshed.slice(-3).map(([key]) => key), ['alarms', 'sensors', 'storageHealth']);
  assert.deepEqual(rendered.at(-1).sensor_alarm_held, []);
  assert.equal(cancelledTimers.length, 3, 'every completed attempt clears its deadline');

  const evidence = { source: 'state', key: 'journal/error', since: 100, text: 'Journal error', evidence: ['one', 'two'] };
  h.context.openAlarmReview(evidence);
  popup = current();
  await h.context.submitAlarmRetirement(popup);
  assert.equal(h.writes.length, 3, 'review also requires a password');
  field('password').value = 'test'; field('note').value = 'Investigated <error>';
  pending = h.context.submitAlarmRetirement(popup);
  assert.equal(h.writes[3].url, '/api/alarms/review');
  assert.deepEqual(h.writes[3].body, { source: 'state', key: 'journal/error', since: 100, evidence: ['one', 'two'], password: 'test', note: 'Investigated <error>' });
  h.finishWrite(3, { status: 'reviewed' });
  await new Promise(setImmediate);
  await h.finishRead(6, { active: [], reviewed: [evidence] });
  await h.finishRead(7, { status: 'ok' }); await h.finishRead(8, { status: 'ok' });
  await pending;
  assert.equal(current(), null);

  // A source can become stale after the dialog opens. Keep the server's reason.
  h.context.openAlarmReview(evidence);
  popup = current(); field('password').value = 'test';
  pending = h.context.submitAlarmRetirement(popup);
  h.finishWrite(4, { error: 'Current evidence is unavailable or stale' }, false, 409);
  await new Promise(setImmediate);
  await h.finishRead(9, { active: [evidence], sources: { state: { status: 'stale' } } });
  await h.finishRead(10, { status: 'ok' }); await h.finishRead(11, { status: 'stale' });
  await pending;
  assert(field('status').textContent.startsWith('Current evidence is unavailable or stale'));
  assert(!field('status').textContent.includes('This alarm changed'));
  assert(field('confirm').disabled && field('password').value === '');
}

// The Fans header never compares RPM with a GPU fan's percent.
function testFansHeader() {
  const context = liveContext([]);
  evaluate(context, between(app, '// The Fans card\'s header', '// Polling: the slow poll'));
  assert.equal(context.fansHeader([{ value: 1657 }, { value: 883 }]), '1657 RPM max');
  assert.equal(context.fansHeader([{ value: 1657 }, { value: 28, unit: '%' }]), '1657 RPM max · GPU 28% max');
  assert.equal(context.fansHeader([{ value: 40, unit: '%' }]), 'GPU 40% max');
}


function testOpenPanels() {
  const store = { openPanels: JSON.stringify(['info:cpu']) }, writes = [];
  const context = vm.createContext({ lsGet: key => store[key] ?? null, lsSet: (key, value) => { writes.push(key); store[key] = value; } });
  evaluate(context, between(config, '// Panels this browser', 'const DEFAULT_HISTORY_LENGTH'));
  assert(context.panelOpen('info:cpu') && !context.panelOpen('info:mem'));
  context.setPanelOpen('info:cpu', true);
  assert.equal(writes.length, 0, 'no change, no write');
  context.setPanelOpen('drive-tests-a', true);
  context.setPanelOpen('info:cpu', false);
  assert.deepEqual(JSON.parse(store.openPanels), ['drive-tests-a']);
  for (const bad of ['5', '{', null]) {
    const fresh = vm.createContext({ lsGet: () => bad, lsSet() {} });
    evaluate(fresh, between(config, '// Panels this browser', 'const DEFAULT_HISTORY_LENGTH'));
    assert(!fresh.panelOpen('info:cpu'), `nothing open from ${bad}`);
  }
}

// A saved sort is kept only for a sortable column that still exists.
function testSavedProcessSort() {
  const load = saved => {
    const context = vm.createContext({ lsGet: () => saved });
    evaluate(context, between(app, '// Unified processes table state', '// Helper to enrich'));
    return plain(context.savedProcessSort());
  };
  assert.deepEqual(load(JSON.stringify({ key: 'memory_rss', dir: 'asc' })), { key: 'memory_rss', dir: 'asc' });
  // 'path' exists but is not sortable.
  for (const bad of [{ key: 'gone', dir: 'asc' }, { key: '__proto__', dir: 'asc' }, { key: 'path', dir: 'asc' }, { key: 'memory_rss', dir: 'up' }]) {
    assert.deepEqual(load(JSON.stringify(bad)), { key: 'cpu_percent', dir: 'desc' }, JSON.stringify(bad));
  }
  assert.deepEqual(load('{'), { key: 'cpu_percent', dir: 'desc' });
}

function testSavedCardOrder() {
  const store = { cardOrder: JSON.stringify(['cpu', 'plugin-nas.q', 'history:cpu', 'mem', 'history:mem']) };
  const grid = [];
  // DOM semantics: a.before(b) puts b just before a.
  const card = dataset => ({ dataset, before(node) { grid.splice(grid.indexOf(node), 1); grid.splice(grid.indexOf(this), 0, node); } });
  const context = vm.createContext({
    lsGet: key => store[key] ?? null, lsSet: (key, value) => { store[key] = value; },
    dashboardConfig: {}, defaultCardOrder: ['cpu', 'mem'], pluginDefaultOrder: [], historyDefaultOrder: ['history:cpu'],
    document: { querySelectorAll: () => grid, querySelector: () => ({ querySelectorAll: () => grid,
      appendChild(node) { grid.splice(grid.indexOf(node), 1); grid.push(node); } }) },
  });
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, '  function savedCardOrder()', '  // Reset card order to default'));
  const keys = () => grid.map(context.cardKey);
  const cpu = card({ cardId: 'cpu' }), mem = card({ cardId: 'mem' }), cpuHistory = card({ historyMetric: 'cpu' });
  grid.push(cpu, mem, cpuHistory);   // reopened at the end; the plugin card has not arrived yet
  context.placeCardBySavedOrder(cpuHistory);
  assert.deepEqual(keys(), ['cpu', 'history:cpu', 'mem'], 'a reopened history card goes back to its place');
  context.placeCardBySavedOrder(mem);
  assert.deepEqual(keys(), ['cpu', 'history:cpu', 'mem'], 'nothing saved after it: it stays');
  context.saveCardOrder();
  assert.deepEqual(JSON.parse(store.cardOrder), ['cpu', 'plugin-nas.q', 'history:cpu', 'mem', 'history:mem'],
    'cards not on the page keep their places');
  grid.splice(0, grid.length, mem, cpu, cpuHistory);   // Memory dragged first
  context.saveCardOrder();
  assert.deepEqual(JSON.parse(store.cardOrder), ['mem', 'history:mem', 'cpu', 'plugin-nas.q', 'history:cpu'],
    'an absent card follows the card it followed');
  store.cardOrder = '{"not": "a list"}';
  context.saveCardOrder();
  assert.deepEqual(JSON.parse(store.cardOrder), ['mem', 'cpu', 'history:cpu'], 'a corrupt saved order is replaced');
}

function testConfiguredCardOrder() {
  const store = {}, cards = [];
  const grid = { querySelectorAll: () => cards, appendChild(card) {
    const at = cards.indexOf(card); if (at >= 0) cards.splice(at, 1); cards.push(card);
  } };
  const card = (id, after) => id.startsWith('history:')
    ? {dataset: {historyInstance: id.slice(8), historyAfter: after}}
    : {dataset: {cardId: id}};
  const context = vm.createContext({
    lsGet: key => store[key] ?? null, lsSet: (key, value) => { store[key] = value; },
    dashboardConfig: {}, savedHistoryCards: () => ({}),
    document: {querySelector: () => grid,
      querySelectorAll: selector => selector.includes('[data-card-id]') ? cards.filter(c => c.dataset.cardId) : cards},
  });
  cards.push(card('cpu'), card('mem'), card('processes'));
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, '  // Capture immutable built-in defaults', '  // Reset card order to default'));
  const keys = () => cards.map(context.cardKey);
  context.applyCardOrder();
  assert.deepEqual(keys(), ['cpu', 'mem', 'processes']);
  context.dashboardConfig.card_order = ['plugin-nas.q', 'mem', 'mem', null, 1, '<bad>', 'history:cpu'];
  context.applyCardOrder();
  assert.deepEqual(keys(), ['mem', 'cpu', 'processes'], 'configuration arriving after startup applies');
  assert.equal(store.cardOrder, undefined, 'applying the host order never creates a browser override');
  cards.push(card('plugin-nas.r'), card('plugin-nas.q'), card('history:cpu'));
  context.setPluginCardOrder(['plugin-nas.q', 'plugin-nas.r']);
  assert.deepEqual(keys(), ['plugin-nas.q', 'mem', 'history:cpu', 'cpu', 'processes', 'plugin-nas.r'], 'late plugins and history use the same configured order');
  context.dashboardConfig.card_order = [];
  context.applyCardOrder();
  assert.deepEqual(keys(), ['cpu', 'mem', 'processes', 'plugin-nas.q', 'plugin-nas.r', 'history:cpu'], 'defaults are independent of previous DOM placement and plugin arrival');
  store.cardOrder = JSON.stringify(['mem', 'plugin-later.card']);
  context.dashboardConfig.card_order = ['plugin-nas.q', 'cpu'];
  context.applyCardOrder();
  assert.deepEqual(keys(), ['mem', 'plugin-nas.q', 'cpu', 'processes', 'plugin-nas.r', 'history:cpu'], 'browser keys precede config; remaining cards keep defaults');
  cards.push(card('plugin-later.card'));
  context.setPluginCardOrder(['plugin-nas.q', 'plugin-nas.r', 'plugin-later.card']);
  assert.deepEqual(keys().slice(0, 3), ['mem', 'plugin-later.card', 'plugin-nas.q'], 'unknown saved keys retain their position on arrival');
  delete store.cardOrder; // Reset clears the override, not the configured default.
  context.applyCardOrder();
  assert.deepEqual(keys().slice(0, 3), ['plugin-nas.q', 'cpu', 'mem']);
  const resolve = (order, anchors, explicit = []) => plain(context.orderedCardKeys([], explicit, order, order, new Map(anchors)));
  const views = ['history:cpu', 'history:mem', 'history:cpu~a', 'history:cpu~b'];
  assert.deepEqual(resolve(views, [['history:cpu~a', 'history:cpu'], ['history:cpu~b', 'history:cpu~a']]),
    ['history:cpu', 'history:cpu~a', 'history:cpu~b', 'history:mem'], 'extra views keep nested adjacency');
  assert.deepEqual(resolve(views, [['history:cpu~a', 'history:missing']]), views, 'missing anchor falls back to default');
  assert.deepEqual(resolve(views, [['history:cpu~a', 'history:cpu~b'], ['history:cpu~b', 'history:cpu~a']]), views, 'cycles cannot hide or reorder views');
  assert.deepEqual(resolve(views, [['history:cpu~a', 'history:cpu']], ['history:mem', 'history:cpu~a']),
    ['history:mem', 'history:cpu~a', 'history:cpu', 'history:cpu~b'], 'explicit placement wins over adjacency');
}

function testSavedHistoryCards() {
  const store = {}, opened = [];
  const metrics = { cpu: {}, memory: {}, temps: { hasMinMax: true } };
  const entry = (hours, boxes = {}, extra = {}) => ({
    card: { dataset: {historyAfter: extra.after}, querySelector: selector => {
      if (selector === '.history-range-input') return { value: String(hours) };
      const range = selector.match(/data-range="(\w+)"/)?.[1];
      return range in boxes ? { checked: boxes[range] } : null;
    } },
    unitType: 'percent', mode: '', ...extra,
  });
  const context = vm.createContext({
    lsGet: key => store[key] ?? null, lsSet: (key, value) => { store[key] = value; }, SOLO_CARD: null,
    historyCards: new Map(), defaultHistoryHours: 24, HISTORY_METRICS: metrics,
    historyMetricAvailable: metric => Object.hasOwn(metrics, metric),
    createHistoryCard: (metric, hours, saved, {id}) => { opened.push([metric, hours, plain(saved), id]); context.historyCards.set(id, entry(hours, {}, {metric, after: saved.after})); },
  });
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, '// The open history cards and their settings', '// Set up history button handlers'));
  const saved = () => JSON.parse(store.historyCards);

  store.historyCards = JSON.stringify({ cpu: { hours: 6, unit: 'percent', mode: '' }, 'plugin-nas.q': { hours: 48 },
    memory: { hours: 'x' }, temps: { hours: 99999 } });
  context.restoreHistoryCards();
  assert.deepEqual(opened.map(([metric, hours]) => [metric, hours]), [['cpu', 6], ['memory', 24], ['temps', 8760]],
    'saved cards reopen with their range (a bad one clamped or the default); a plugin card waits');
  assert.deepEqual(opened[0][2], { metric: 'cpu', hours: 6, unit: 'percent', mode: '' }, 'with their settings');
  context.historyCards.set('temps', entry(12, { min: true, max: false }, { metric: 'temps', mode: 'avg' }));
  context.saveHistoryCards();
  assert.deepEqual(Object.keys(saved()).sort(), ['cpu', 'memory', 'plugin-nas.q', 'temps'], 'the waiting card stays saved');
  assert.deepEqual(saved().temps, { metric: 'temps', hours: 12, unit: 'percent', mode: 'avg', min: true, max: false });

  metrics['plugin-nas.q'] = {};
  opened.length = 0;
  context.restoreHistoryCards();
  assert.deepEqual(opened.map(([metric, hours]) => [metric, hours]), [['plugin-nas.q', 48]], 'it opens when its card arrives; open cards are not reopened');

  context.historyCards.delete('cpu');
  context.saveHistoryCards();
  assert(!('cpu' in saved()), 'a closed card is forgotten');
  context.historyCards.delete('plugin-nas.q');
  delete metrics['plugin-nas.q'];
  context.saveHistoryCards();
  assert.deepEqual(saved()['plugin-nas.q'], { metric: 'plugin-nas.q', hours: 48, unit: 'percent', mode: '' }, 'a plugin card that went away still has its card saved');

  context.historyCards.clear();
  opened.length = 0;
  store.historyCards = JSON.stringify({
    cpu: { hours: 6, after: 'history:cpu' }, 'cpu~comparison': { metric: 'cpu', hours: 48, after: 'history:cpu' },
    'plugin-nas.q~comparison': { metric: 'plugin-nas.q', hours: 72 },
    'memory~wrong': { metric: 'cpu', hours: 1 }, 'cpu~<invalid>': { metric: 'cpu', hours: 1 },
  });
  context.restoreHistoryCards();
  assert.deepEqual(opened.map(([metric, hours, , id]) => [metric, hours, id]),
    [['cpu', 6, 'cpu'], ['cpu', 48, 'cpu~comparison']], 'legacy and extra views restore separately; malformed identities are ignored');
  context.saveHistoryCards();
  assert.equal(saved()['cpu~comparison'].after, 'history:cpu', 'view adjacency survives restoration and saving');
  assert(!Object.hasOwn(saved().cpu, 'after'), 'self anchor is discarded');
  assert.deepEqual(Object.keys(saved()).sort(), ['cpu', 'cpu~comparison', 'plugin-nas.q~comparison'], 'an unavailable extra view stays saved');
  metrics['plugin-nas.q'] = {};
  opened.length = 0;
  context.restoreHistoryCards();
  assert.deepEqual(opened.map(([metric, hours, , id]) => [metric, hours, id]),
    [['plugin-nas.q', 72, 'plugin-nas.q~comparison']], 'extra plugin view restores with its original identity when available');

  for (const bad of ['[1, 2]', '{', 'null']) {
    store.historyCards = bad;
    context.historyCards.clear();
    opened.length = 0;
    context.restoreHistoryCards();
    assert.equal(opened.length, 0, `nothing reopens from ${bad}`);
  }

  // A single-card tab opens only its view, with defaults if this browser never saved it.
  store.historyCards = JSON.stringify({ cpu: { hours: 6 }, 'cpu~extra': { metric: 'cpu', hours: 48 } });
  for (const [solo, expected] of [['history:cpu~extra', [['cpu', 48, 'cpu~extra']]], ['history:memory', [['memory', 24, 'memory']]],
    ['history:nope', []], ['cpu', []]]) {
    context.SOLO_CARD = solo;
    context.historyCards.clear();
    opened.length = 0;
    context.restoreHistoryCards();
    assert.deepEqual(opened.map(([metric, hours, , id]) => [metric, hours, id]), expected, solo);
  }
  context.SOLO_CARD = null;
}

function testHistoryViewRemoval() {
  const store = { historyCards: JSON.stringify({cpu: {metric: 'cpu'},
    'cpu~extra': {metric: 'cpu', after: 'history:cpu'},
    'cpu~child': {metric: 'cpu', after: 'history:cpu~extra'},
    'plugin-nas.q~extra': {metric: 'plugin-nas.q', after: 'history:cpu~extra'}}),
    cardOrder: JSON.stringify(['cpu', 'history:cpu~extra', 'plugin-nas.q']) };
  const forgotten = [], panels = [], cards = new Map();
  const extra = id => ({metric: 'cpu', card: {dataset: {historyAfter: 'history:cpu~extra'}, remove() {}}});
  cards.set('cpu~extra', extra('cpu~extra')); cards.set('cpu~child', extra('cpu~child'));
  const context = vm.createContext({
    lsGet: key => store[key] ?? null, lsSet: (key, value) => { store[key] = value; },
    historyCards: cards, historyCache: new Map(), historyFetchInflight: new Map(),
    cardWidthChoices: {'history:cpu~extra': true, 'history:cpu~child': false},
    setPanelOpen: (key, open) => panels.push([key, open]), updateHistoryButtons() {},
    forgetCardOrder: key => { forgotten.push(key); store.cardOrder = JSON.stringify(JSON.parse(store.cardOrder).filter(id => id !== key)); },
    clearTimeout() {},
  });
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, 'function savedHistoryCards()', 'function historyCardShowable') +
    between(app, '// Remove a history card', '// Show history for all metrics'));
  context.removeHistoryCard('cpu~extra', false);
  assert.equal(forgotten.length, 0, 'temporary disappearance retains layout state');
  assert(Object.hasOwn(JSON.parse(store.historyCards), 'cpu~extra'));
  cards.set('cpu~extra', extra('cpu~extra'));
  context.removeHistoryCard('cpu~extra');
  assert.deepEqual(forgotten, ['history:cpu~extra']);
  assert.deepEqual(panels, [['info:history:cpu~extra', false]]);
  assert(!Object.hasOwn(context.cardWidthChoices, 'history:cpu~extra'));
  assert.deepEqual(JSON.parse(store.cardOrder), ['cpu', 'plugin-nas.q'], 'unknown plugin position survives explicit view deletion');
  const saved = JSON.parse(store.historyCards);
  assert(!Object.hasOwn(saved, 'cpu~extra'));
  assert(!Object.hasOwn(saved['cpu~child'], 'after') && !Object.hasOwn(saved['plugin-nas.q~extra'], 'after'), 'saved dependent anchors are removed');
  assert(!Object.hasOwn(cards.get('cpu~child').card.dataset, 'historyAfter'), 'live dependent anchors are removed');
}

function testGlobalHistoryRangeSaved() {
  const store = {}, inputs = [{ value: '24' }, { value: '6' }];
  let click, select;
  const context = vm.createContext({
    lsGet: key => store[key] ?? null, lsSet: (key, value) => { store[key] = value; },
    defaultHistoryHours: 24, HISTORY_TIME_RANGES: [], HISTORY_METRICS: { cpu: {}, mem: {} }, SOLO_CARD: null,
    historyMetricAvailable: () => true, loadHistoryData() {},
    historyCards: new Map(['cpu', 'mem'].map((metric, i) => [metric, {
      metric, card: { querySelector: selector => selector === '.history-range-input' ? inputs[i] : null },
      unitType: 'percent', mode: '',
    }])),
    document: { getElementById: () => ({ addEventListener: (_, callback) => { click = callback; } }) },
    createDropdownPicker: (_, options) => { select = options.onSelect; },
  });
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, '// The open history cards and their settings', '// Set up history button handlers') +
    between(app, '// History Default Time Range Picker', '// ============================================================================'));
  context.saveHistoryCards();
  click({ currentTarget: {} });
  select(1);
  assert.deepEqual(inputs.map(input => input.value), [1, 1]);
  const reopened = [];
  context.createHistoryCard = (metric, hours) => reopened.push([metric, hours]);
  context.historyCards.clear();
  context.restoreHistoryCards();
  assert.deepEqual(reopened, [['cpu', 1], ['mem', 1]], 'global range changes survive a reload');
}

function testCardWidthChoices() {
  const context = vm.createContext({ lsGet: () => JSON.stringify({ cpu: true, 'history:cpu': false, 'plugin-demo.queue': false }) });
  evaluate(context, between(config, 'function cardKey', '// Panels this browser') +
    between(app, 'let cardWidthChoices', '// The same two-row layout'));
  const card = (dataset, defaultWide = false) => {
    const classes = new Set(defaultWide ? ['card-full-width'] : []), attrs = {};
    return { dataset, attrs, classList: {
      contains: c => classes.has(c), toggle: (c, on) => on ? classes.add(c) : classes.delete(c),
    }, querySelector: () => ({ setAttribute: (k, v) => { attrs[k] = v; } }) };
  };
  const cpu = card({ cardId: 'cpu' }), history = card({ historyMetric: 'cpu' }, true);
  const alarms = card({ cardId: 'hardware' }, true), plugin = card({ cardId: 'plugin-demo.queue' }, true);
  [cpu, history, alarms, plugin].forEach(context.applyCardWidth);
  assert.equal(cpu.attrs['aria-pressed'], 'true');
  assert.equal(history.attrs['aria-pressed'], 'false', 'live and history widths are independent');
  assert.equal(alarms.attrs['aria-pressed'], 'true', 'untouched cards use their default');
  assert(plugin.classList.contains('card-width-normal'), 'saved width overrides a plugin default');
  evaluate(context, 'cardWidthChoices = {};');
  context.applyCardWidth(history);
  assert.equal(history.attrs['aria-pressed'], 'true', 'reset returns to the default');
}

function testCpuCoreOrder() {
  const context = liveContext(['cpu-cores-sort']);
  const chart = { data: { labels: [], datasets: [{}] }, options: { scales: { x: { ticks: {} } } }, update() {} };
  Object.assign(context, { lsGet: () => null, charts: { cpuCores: chart }, getCoreColor: value => value });
  context.elements.get('cpu-cores-sort').setAttribute = () => {};
  evaluate(context, between(app, 'let cpuCoreRows', '// Load threshold constant'));
  const rows = Array.from({ length: 40 }, (_, i) => ({ total: i === 39 ? null : i % 3 }));
  context.renderCpuCores(rows);
  assert.deepEqual(plain(chart.data.labels.slice(0, 3)), ['2', '5', '8'], 'highest usage is the default; ties keep core order');
  evaluate(context, 'cpuCoresSorted = false; renderCpuCores();');
  assert.deepEqual(plain(chart.data.labels), rows.map((_, i) => String(i)), 'core order when chosen, even above 32 cores');
  evaluate(context, 'cpuCoresSorted = true; renderCpuCores();');
  assert.deepEqual(plain(chart.data.labels.slice(0, 3)), ['2', '5', '8'], 'sort preserves actual core numbers and breaks ties by core number');
  assert.equal(chart.data.datasets[0].data.at(-1), null, 'missing utilization is not invented as zero');
  assert.equal(chart.data.labels.at(-1), '39');
  evaluate(context, 'cpuCoresSorted = false; renderCpuCores();');
  assert.deepEqual(plain(chart.data.labels), rows.map((_, i) => String(i)), 'switching back restores core order without another poll');
  assert.equal(rows[0].total, 0, 'sorting never mutates the readings');
}

(async () => {
  for (const test of [testOpenPanels, testSavedProcessSort, testSavedCardOrder, testConfiguredCardOrder, testSavedHistoryCards, testHistoryViewRemoval, testGlobalHistoryRangeSaved, testCardWidthChoices, testCpuCoreOrder, testModernAlarmPresentation, testFailingPluginNotClear, testPostActionRefreshQueue, testStorageCards, testDeviceDiskActivity, testDiskAccountingHistory, testNetworkAccounting, testNetworkAccountingHistory, testCardVisibility, testHardwareMemoryRows, testHardwareErrorKeepsServerFindings, testHardwareIndependentSources, testPowerHistoryPerRecord, testHistoryCapabilities, testAlarmHistory, testAlarmHistoryRefresh, testAlarmHistoryFocus, testAlarmRetirement, testFansHeader, testVoltageReadings, testVoltageSourceFreshness, testPowerFromHwmonAndTotals, testHardwareShowsServerSensorAlarms, testHistoryGapSkip, testHistoryAxes, testTempLabelsAndLimits, testServicesCard, testThemes,testFetchBodyTimeout, testStartupReadTimeouts, testIpInfoTimeout, testGpuRecovery, testGpuUnavailableReadings, testGpuInfoUnavailableReadings,
    testGpuDescriptorPrecedence, testDriveTemperatureFreshness, testTempsWithoutSensors, testDriveUsageHidden, testSensorFreshness, testHardwareSince, testPausedStatus, testLiveRefreshButton, testNoAgeBeforeFirstFetch, testStartupPolling, testPingDisplay, testPingLoss,
    testStaticInfoRecovery, testSlowPollRenderIsolation, testCaptureCacheAge, testCapturePendingAndHiddenTab, testHistorySettingsLoading, testHistorySettingsPopupOwnership, testLiveSampleTimes,
    testVersionFooter, testDrivePowerHistory, testContainerCard, testContainerFastPolling, testMissingReadingsAreNoData]) {
    await test();
    console.log(`PASS ${test.name}`);
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
