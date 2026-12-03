// The Alarms card (id `hardware`), retire and review, the Services card and its
// outage grid, alarm history, and the fan, sensor and power rows.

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
  return source === 'services' ? ' (service check)' : source === 'plugin_cards' ? ' (plugin)' : source === 'containers' ? ' (container)' : '';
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
    // A failing plugin has no alarm row: its check is unknown, never clear.
    pluginsFailing: fresh ? current.sources.plugin_cards?.failing || [] : [],
    pluginStatus: fresh && current.sources.plugin_cards
      ? current.sources.plugin_cards.partial ? 'partial' : current.sources.plugin_cards.status : null,
    rows: fresh ? hardware(current.active).map(item => ({ text: item.text, source: item.source, item })) : [],
    unchecked: fresh ? [...hardware(current.held), ...hardware(current.latched)] : [], reviewed: fresh ? hardware(current.reviewed) : [],
    // Latched rows were reported cleared: never "last known" faults when the refresh fails.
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
  const pluginsFailing = view.pluginsFailing || [];  // the legacy view has none
  const pluginsUnknown = pluginsFailing.length > 0 || (view.pluginStatus != null && view.pluginStatus !== 'ok');
  const ageText = stateKnown ? snapshotAgeText(state) : '';
  const alarms = rows.map(row => row.text);
  // A row with warning severity (ZFS capacity, a plugin card at warning) is
  // orange; every other alarm is red.
  const isWarningRow = row => row.item?.severity === 'warning';
  const criticalCount = rows.filter(row => !isWarningRow(row)).length;
  const uncertain = lastKnown.length || persistence.length;

  // Header: the verdict, and the snapshot's OWN age (not when it was fetched).
  const valueEl = document.getElementById('hardware-value');
  const clearedCount = unchecked.filter(row => Number.isFinite(row.cleared_at)).length;
  const heldCount = unchecked.length - clearedCount;
  valueEl.textContent = alarms.length ? `${alarms.length} issue${alarms.length === 1 ? '' : 's'}` :
    unchecked.length ? [heldCount ? `${heldCount} unchecked` : '', clearedCount ? `${clearedCount} awaiting closure` : ''].filter(Boolean).join(' · ') : stateUnknown ? 'snapshot unavailable' :
    uncertain ? (lastKnown.length ? `${lastKnown.length} last known` : 'history degraded') :
    stale ? 'stale' : serverUnknown ? `checks ${view.serverStatus}` : sensorsUnknown ? `sensors ${sensor.status === 'stale' ? 'stale' : sensor.status ? 'unavailable' : 'pending'}` :
    pluginsFailing.length ? `${pluginsFailing.length} plugin${pluginsFailing.length === 1 ? '' : 's'} failing` :
    pluginsUnknown ? `plugin checks ${view.pluginStatus || 'unavailable'}` :
    reviewed.length ? `${reviewed.length} reviewed` :
    stateAbsent || sensorsAbsent ? 'no detected issues' : 'all clear';
  valueEl.className = 'value ' + (criticalCount ? 'text-error' : alarms.length ? 'text-warning' :
    stateUnknown || stale || serverUnknown || sensorsUnknown || pluginsUnknown || unchecked.length || uncertain ? 'text-warning' :
    stateAbsent || sensorsAbsent || reviewed.length ? '' : 'text-success');
  document.querySelector('#hardware-card .snapshot-time').textContent = ageText;

  // Issues: alarms in red, then the collector's info notes in grey. A stale
  // snapshot means the alarm list is unknown, not clear: never say "no alarms".
  // Drive-specific notes ("sdb: no self-test on record") are on Drive Health.
  const issues = [], diagnostics = [];
  // Folded sections stay as the page shows them; on the first draw, as this
  // browser left them (the toggle listener in app.js saves each change).
  const moreOpen = content.querySelector?.('[data-more-issues]')?.open ?? panelOpen('details:moreIssues');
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
    const why = `sensors snapshot ${sensor.status || 'unavailable'}${sensor.age_sec != null ? ` (${formatDuration(sensor.age_sec)} old)` : ''}`;
    issues.push(hwRow('text-warning', `${why}: fan / GPU alarms unknown; is horatio-sensors.timer running?`));
  }
  rows.forEach(({ text, item }, i) => {
    if (i === foldAt) issues.push('<details data-more-issues ' + (moreOpen ? 'open' : '') + '><summary>More journal issues (' + (rows.length - foldAt) + ')</summary>');
    issues.push(badgeRow(isWarningRow(rows[i]) ? ['warn', 'warning'] : ['bad', 'critical'], text + alarmOriginTag(rows[i].source)));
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
    issues.push(`<div class="hw-row hw-badged" title="${escapeHtml(h.cleared_at ? `Cleared ${sinceText(h.cleared_at)}` : title)}">${badge('warn', h.cleared_at ? 'cleared' : 'unchecked')} ${escapeHtml(h.text + alarmOriginTag(h.source))}<br>${h.cleared_at ? 'Cleared, not closed' : `Not re-checked${age ? ` for ${age}` : ''}`}</div>`);
    if (h.reviewed) {
      issues.push(hwRow('hw-note', 'Previously reviewed'));
      if (h.reviewed.note) issues.push(hwRow('hw-note', h.reviewed.note));
    }
    const action = alarmAction({ ...h, kind: 'held' }, current);
    if (action) issues.push(`<button class="history-settings-btn" data-retire-alarm="${index}" data-alarm-id="${escapeHtml(JSON.stringify([h.source, h.key, h.since]))}" ${action.enabled ? '' : 'disabled'} title="${escapeHtml(action.title)}">${action.label}</button>`);
  });
  lastKnown.forEach((row, index) => {
    issues.push(badgeRow(['warn', 'last known', 'last known; not re-checked since its source stopped reporting'], row.text + alarmOriginTag(row.source)));
    // An epoch, or an ISO time on service rows.
    const observed = typeof row.last_observed === 'string' ? Date.parse(row.last_observed) / 1000 : row.last_observed;
    if (Number.isFinite(observed)) issues.push(hwRow('hw-note', `Last observation: ${sinceText(observed)}`));
    const action = alarmAction({ ...row, kind: 'last_known' }, current);
    if (action) issues.push(`<button class="history-settings-btn" data-retire-collector="${index}" data-alarm-id="${escapeHtml(JSON.stringify([row.source, row.key, row.since]))}" ${action.enabled ? '' : 'disabled'}>${action.label}</button>`);
    if (row.reviewed) issues.push(hwRow('hw-note', 'Previously reviewed' + (row.reviewed.note ? ': ' + row.reviewed.note : '')));
  });
  persistence.forEach(error => issues.push(hwRow('text-warning', `Alarm history degraded: ${error}`)));
  if (pluginsFailing.length) issues.push(hwRow('text-warning', `Plugin check${pluginsFailing.length === 1 ? '' : 's'} failing: ${pluginsFailing.join(', ')}; see the plugin card for why`));
  else if (pluginsUnknown) issues.push(hwRow('text-warning', `Plugin checks ${view.pluginStatus || 'unavailable'}`));
  if (stateKnown && !stale && !serverUnknown && !sensorsUnknown && !sensorsAbsent && !pluginsUnknown && alarms.length === 0 && unchecked.length === 0 && !uncertain) {
    issues.push(reviewed.length ? hwRow('hw-note', 'No unreviewed issues') : hwRow('text-success', 'no alarms'));
  }
  info.filter(i => !/^(sd[a-z]+|nvme\d+n\d+):/.test(i)).forEach(i => issues.push(hwRow('hw-note', i)));

  // Collector details are usable only with a valid snapshot timestamp.
  const memory = [];
  if (stateKnown && data.edac) {
    const uptime = Number.isFinite(data.edac.uptime_seconds) ? formatDuration(data.edac.uptime_seconds) : null;
    memory.push(hwRow('', `ECC since boot${uptime != null ? ` (${uptime})` : ''}: ${data.edac.ce_total ?? '--'} corrected, ${data.edac.ue_total ?? '--'} uncorrectable`));
  }
  if (stateKnown && data.sel_memory) memory.push(hwRow('', `BMC log, memory events: ${data.sel_memory.count} lifetime, ${data.sel_memory.recent?.length ?? '--'} in the last 7 days`));
  if (stateKnown && data.sel_hardware) memory.push(hwRow('', `BMC log, hardware faults: ${data.sel_hardware.count} lifetime, ${data.sel_hardware.recent?.length ?? '--'} in the last 7 days`));
  // The hint names only the tools for what is present: no ipmitool line on a box without a BMC.
  const memCheck = [data.sel_memory || data.sel_hardware ? 'sudo ipmitool sel elist' : null,
                    data.edac ? 'sudo ras-mc-ctl --errors' : null].filter(Boolean);
  if (memory.length) memory.push(hwRow('hw-note', `check: ${memCheck.join('; ')}`));

  const backup = [];
  if (stateKnown && data.backup) {
    const b = data.backup;
    backup.push(hwRow('', b.age_hours != null ? `last run ${formatDuration(b.age_hours * 3600)} ago` : 'no run on record'));
    backup.push(hwRow('hw-note', `check: systemctl list-timers ${b.timer}; journalctl --unit ${backupService(b.timer)} --since -2days`));
  }

  const reviewOpen = content.querySelector?.('[data-reviewed]')?.open ?? panelOpen('details:reviewed');
  const reviewedHTML = reviewed.length ? `<details data-reviewed ${reviewOpen ? 'open' : ''}><summary>Reviewed evidence (${reviewed.length})</summary>${reviewed.map(row => hwRow('hw-note', row.text) +
    (row.reviewed?.note ? hwRow('hw-note', row.reviewed.note) : '')).join('')}</details>` : '';

  const detailsOpen = content.querySelector?.('[data-hardware-details]')?.open ?? panelOpen('details:hardwareDetails');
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
  updateCardWarning('hardware', (alarms.length && !criticalCount) || stateUnknown || stale || serverUnknown || sensorsUnknown || pluginsUnknown || unchecked.length || uncertain ? 1 : 0, 0);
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
  const drive = row.source === 'dashboard' && row.retirement === 'drive';
  const action = Number.isFinite(row.cleared_at) || row.kind === 'held' && Number.isFinite(row.unchecked_since) || pool || drive || removed ? 'retire' : row.kind === 'active' && alarmReviewable(row) ? 'review' : null;
  const capability = current?.[action === 'retire' ? 'retirement' : 'review'];
  if (!action || !capability?.supported || !Number.isFinite(row.since)) return null;
  const fresh = removed ? current.sources?.[row.source]?.status === 'missing' && current.sources[row.source].expected === false : action === 'retire' && !pool || current.sources?.[row.source]?.status === 'ok';
  return { action, enabled: !stale && fresh && capability.password_configured === true,
    label: row.cleared_at ? 'Close cleared alarm' : removed ? 'Retire removed collector alarm' : pool ? 'Retire removed pool' : drive ? 'Retire removed drive' : action === 'review' ? 'Mark reviewed' : 'Close unchecked alarm',
    title: !fresh ? 'Fresh evidence is required for this action' : !capability.password_configured ? 'Configure the settings password to make changes' : 'Requires the settings password' };
}
function openAlarmReview(alarm) { openAlarmRetirement(alarm, 'review'); }

function openAlarmRetirement(alarm, action = 'retire') {
  closeAlarmRetirement();
  const review = action === 'review';
  const pool = alarm.retirement === 'pool';
  const drive = alarm.retirement === 'drive';
  const removed = alarm.retirement === 'collector';
  const title = review ? 'Mark evidence reviewed' : alarm.cleared_at ? 'Close cleared alarm' : removed ? 'Retire removed collector alarm' : pool ? 'Retire removed pool' : drive ? 'Retire removed drive' : 'Close unchecked alarm';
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
      : alarm.cleared_at ? 'Close this resolved occurrence. Its history stays; future faults are still monitored.' : removed ? 'Close this occurrence after uninstalling the collector. Its history stays; future faults are still monitored.' : pool ? 'Stop expecting this removed pool. Configuration and discovered disks take precedence. Its history stays.' : drive ? 'Confirm that this drive was intentionally removed. Its history stays; if it returns, monitoring resumes.' : 'Remove this unchecked alarm from current concerns. Its history stays.'}</div>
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
    ...(alarm.cleared_at ? { cleared_at: alarm.cleared_at } : {}),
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
  if (typeof historyCards !== 'undefined') {
    await Promise.all([...historyCards].filter(([, entry]) => entry.metric === 'alarms')
      .map(([id, entry]) => loadHistoryData(id, Number(entry.card.querySelector('.history-range-input').value) || defaultHistoryHours)));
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
  const span = s => !Number.isFinite(s) || s < 0 ? '' : ` after ${formatDuration(s)}`;
  // A line about an alarm says which one; one that does not is not shown.
  if (e.event !== 'boot' && typeof e.text !== 'string') return null;
  switch (e.event) {
    case 'raised': return `${when} ${e.initial ? 'first seen' : 'raised'}: ${e.text}`;
    case 'changed': return e.reason === 'new_evidence' ? `${when} new evidence: ${e.text}` : `${when} ${e.was ?? '--'} -> ${e.value ?? '--'}: ${e.text}`;
    case 'cleared': return `${when} cleared${span(e.active_for_s)}${e.after_boot ? ' (reboot)' : ''}: ${e.text}`;
    case 'retired': return `${when} ${['expectation_removed', 'monitoring_disabled'].includes(e.reason) ? alarmEventLabel(e).toLowerCase() : 'retired by operator'}: ${e.text}`;
    case 'reviewed': return `${when} reviewed by operator: ${e.text}`;
    case 'reopened': return `${when} ${alarmEventLabel(e).toLowerCase()}: ${e.text}`;
    case 'expired': return `${when} expired without re-check: ${e.text}`;
    case 'boot': return `${when} booted${e.kernel ? ` ${e.kernel}` : ''}` +
      (e.previous?.clean === false ? `; the boot before ended without a shutdown${e.previous.ended ? ` at ${e.previous.ended}` : ''}` : '');
    default: return null;
  }
}

function hardwareAgeText(epoch) {
  if (!Number.isFinite(epoch) || !Number.isFinite(new Date(epoch * 1000).getTime())) return '';
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - epoch));
  return formatDuration(seconds);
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
  document.querySelector('#hardware-card .snapshot-time').textContent = '';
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
    // A badge for the state; why it is down, and since when, beside it.
    const [kind, word] = stale && t.ok != null ? ['warn', 'stale'] : t.ok == null ? ['muted', 'pending'] : t.ok ? ['ok', 'up'] : ['bad', 'down'];
    const why = t.ok === false ? [t.error || 'error', since ? `since ${since}` : ''].filter(Boolean).join(' · ') : '';
    const uptime = [1, 24, 168].map(h => {
      const u = uptimeText(t.uptime?.[h]);
      return `<span class="svc-num${u.cls ? ' ' + u.cls : ''}" title="${escapeHtml(u.title)}">${u.text}</span>`;
    }).join('');
    return `<span class="svc-name">` +
      `<a href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(t.url)}">${escapeHtml(t.name)}</a></span>` +
      `<span class="svc-state">${badge(kind, word, state)}${why ? ` <span class="svc-why" title="${escapeHtml(why)}">${escapeHtml(why)}</span>` : ''}</span>` +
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
  valueEl.textContent = 'unavailable';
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
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())} (${formatDuration(secs)})`;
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
  // The history has names only; the addresses are in the config.
  const targets = Array.isArray(dashboardConfig.http_targets) ? dashboardConfig.http_targets : [];
  const urls = new Map(targets.map(t => [t.name, t.url]));
  // A link, as on the Services card: the browser's own menu copies the address.
  const label = name => urls.get(name)
    ? `<a class="svc-label" href="${escapeHtml(urls.get(name))}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(urls.get(name))}">${escapeHtml(name)}</a>`
    : `<span class="svc-label">${escapeHtml(name)}</span>`;
  return stateHistoryGridHTML(d, hours, width, name => {
    const when = t => historyObservationTime(t, d.bucket_sec);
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
    return { cells, summary: u, label: label(name) };
  }, 'No services configured');
}

function historyObservationTime(t, bucket) {
  return new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    ...(bucket < 60 ? { second: '2-digit' } : {}) });
}

// Shared Services / drive-state timeline layout, clipping and chart-aligned axis.
function stateHistoryGridHTML(d, hours, width, renderRow, empty) {
  const names = Object.keys(d?.targets || {});
  if (!names.length) return `<div class="no-history-data"><p>${escapeHtml(empty)}</p></div>`;
  const end = d.start + d.count * d.bucket_sec;
  const windowed = hours > 0 && typeof d.now === 'number';
  const to = windowed ? d.now : end, from = Number.isFinite(d.cutoff) ? d.cutoff : windowed ? to - hours * 3600 : d.start;
  const percent = seconds => (seconds / (to - from) * 100).toFixed(3) + '%';
  const track = `margin-left:${percent(d.start - from)};width:${percent(end - d.start)}`;
  const rows = names.map(name => {
    const row = renderRow(name), { cells, summary: u } = row;
    // The name sits ON the bar, on purpose. The left column is exactly
    // HISTORY_AXIS_WIDTH wide so that the cells line up with the time axes of
    // the other history cards, and that is too narrow for a name. Do not move
    // the name into that column or widen it: the bar would stop lining up.
    return `<span class="svc-num${u.cls ? ' ' + u.cls : ''}" title="${escapeHtml(u.title)}">${u.text}</span>` +
      `<span class="svc-cells"><span class="svc-track" style="${track}">${cells}</span>` +
      row.label + '</span>';
  }).join('');
  const ticks = historyTicks(from * 1000, to * 1000, width).map(tick =>
    `<span style="left:${((tick.value / 1000 - from) / (to - from) * 100).toFixed(3)}%">${tick.label}</span>`).join('');
  const note = d.truncated ? '<div class="hw-note">the log could not be read back this far: the oldest cells are empty</div>' : '';
  return `<div class="svc-hist" style="grid-template-columns:${HISTORY_AXIS_WIDTH}px minmax(0,1fr);padding-right:${HISTORY_PLOT_INSET}px">${rows}<span></span><span class="svc-axis">${ticks}</span></div>${note}`;
}

// Alarm history shows recorded observations, never inferred continuous health.
// Sources listed in /api/alarms without an event log here: service checks
// keep their own history (the Services card). Plugin alarms use this event log.
const NO_EVENT_SOURCES = new Set(['services']);
const ALARM_EVENT_LABELS = {
  raised: ['▲', 'Raised'], cleared: ['●', 'Cleared'],
  retired: ['■', 'Closed by operator'], expired: ['◇', 'Expired without re-check'],
  reviewed: ['✓', 'Reviewed by operator'], reopened: ['◆', 'New evidence'], changed: ['·', 'Value changed'],
};
const alarmIdentity = row => JSON.stringify([row.source, row.key]);
function alarmEventLabel(event) {
  if (event.reason === 'expectation_removed') return 'Expectation removed';
  if (event.reason === 'monitoring_disabled') return 'Monitoring disabled';
  if (event.reason === 'fault_returned') return 'Fault returned';
  if (event.reason === 'severity') return 'Severity changed';
  if (event.event === 'reopened' && event.reason === 'evidence_unavailable') return 'Evidence unavailable; review no longer applies';
  if (event.reason === 'new_evidence') return 'New evidence';
  if (event.event === 'raised' && event.initial) return 'First observed';
  if (event.event === 'cleared' && event.after_boot) return 'Cleared after reboot';
  return ALARM_EVENT_LABELS[event.event]?.[1] || event.event;
}
function alarmTime(epoch) {
  return Number.isFinite(epoch) && Number.isFinite(new Date(epoch * 1000).getTime())
    ? new Date(epoch * 1000).toLocaleString() : '--';
}
function alarmInterval(seconds) {
  let remaining = Math.round(seconds);
  const parts = [];
  // Every unit, not formatDuration's two: an interval in an event's details.
  for (const [unit, size] of [['d', 86400], ['h', 3600], ['m', 60], ['s', 1]]) {
    const amount = Math.floor(remaining / size);
    if (amount) parts.push(`${amount}${unit}`);
    remaining %= size;
  }
  return parts.join(' ') || '0s';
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
  for (const [field, status] of [['active', 'Active'], ['held', 'Not re-checked'], ['latched', 'Cleared, not closed'], ['reviewed', 'Reviewed'], ['last_known', 'Last known; not re-checked']]) {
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
  const untracked = [['active', 'Active'], ['last_known', 'Last known; not re-checked']].map(([field, label]) =>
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
  let details = '';
  if (selected) {
    const row = selected.current;
    const action = alarmAction(row, current, entry.alarmCurrentStale);
    const button = action ? `<button class="history-settings-btn" data-alarm-action="${action.action}" ${action.enabled ? '' : 'disabled'} data-alarm-id="${escapeHtml(JSON.stringify([row.source, row.key, row.since]))}" title="${escapeHtml(action.title)}">${action.label}</button>` : '';
    const events = [...selected.events].reverse().map(event => {
      const observed = Number.isFinite(event.since) ? `<span>First observed: ${escapeHtml(alarmTime(event.since))}${event.since < from ? ' (before this range)' : ''}</span>` : '';
      const interval = Number.isFinite(event.active_for_s) && event.active_for_s >= 0 ? `<span>Observed interval: ${alarmInterval(event.active_for_s)}</span>` : '';
      const severity = event.reason === 'severity'
        ? `${event.was || '--'} → ${event.severity || '--'}`
        : event.severity || '';
      const level = severity ? `<span>Severity: ${escapeHtml(severity)}</span>` : '';
      const initial = event.initial_severity ? `<span>Initial severity: ${escapeHtml(event.initial_severity)}</span>` : '';
      const id = escapeHtml(JSON.stringify([selected.id, event.timestamp, event.event, event.since]));
      return `<li><details class="alarm-event" data-alarm-event="${id}">
        <summary><strong>${escapeHtml(alarmEventLabel(event))}</strong> <time>${escapeHtml(alarmTime(Date.parse(event.timestamp) / 1000))}</time></summary>
        <div class="alarm-event-meta"><div>${escapeHtml(event.text)}</div>${level}${initial}${observed}${interval}</div></details>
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
      <p class="hw-note">${Number.isFinite(current?.now) ? `As of ${escapeHtml(alarmTime(current.now))}` : 'Snapshot time unavailable'}</p>
      ${currentRows || `<p class="hw-note">${entry.alarmCurrentStale ? 'Current concerns unavailable.' : 'No concerns reported in this snapshot.'}</p>`}</div>
    ${reviewed ? `<details class="alarm-reviewed" data-alarm-reviewed ${entry.alarmReviewedOpen ? 'open' : ''}><summary>Reviewed (${groups.filter(group => group.current?.kind === 'reviewed').length})</summary>${reviewed}</details>` : ''}
    <div class="alarm-timeline-heading"><h3>Timeline</h3><details data-alarm-legend><summary>Symbols</summary>
      <div class="alarm-legend">${[['raised', 'Raised'], ['cleared', 'Cleared'], ['retired', 'Closed'], ['expired', 'Expired'], ['reviewed', 'Reviewed'], ['reopened', 'Reopened'], ['changed', 'Updated']].map(([event, label]) =>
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
  // As the page shows them; on the first draw, as this browser left them.
  if (reviewed) entry.alarmReviewedOpen = reviewed.open;
  else entry.alarmReviewedOpen ??= panelOpen('details:alarmReviewed');
  const identityOpen = box.querySelector('[data-alarm-identity]')?.open ?? panelOpen('details:alarmIdentity');
  const legendOpen = box.querySelector('[data-alarm-legend]')?.open ?? panelOpen('details:alarmLegend');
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
// An alarm row: a state badge ([kind, word, tip]), then the finding.
const badgeRow = ([kind, word, tip], text) => `<div class="hw-row hw-badged">${badge(kind, word, tip)} ${escapeHtml(text)}</div>`;
const hwSection = (title, rows) => rows.length ? `<div class="info-item"><div class="hw-heading">${title}</div>${rows.join('')}</div>` : '';
function snapshotAgeText(data) {
  if (data?.age_sec == null) return 'snapshot age --';
  return `snapshot ${formatDuration(data.age_sec)} ago`;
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
    const metric = { temperature_core: 'temps', fan_speed: 'fans', power: 'power', voltage: 'voltage' }[raw.type];
    if (!metric) continue;
    add(raw.measurement || { ...raw, role: raw.total === true ? 'total' : 'reading' }, metric, 'hwmon', metric === 'voltage' ? 'V' : metric === 'power' ? 'W' : metric === 'fans' ? 'RPM' : 'C');
  }
  if (snapshot) {
    if (Array.isArray(snapshot.measurements)) snapshot.measurements.forEach(row => add(row, row.metric, row.source, row.unit));
    else {
      for (const metric of ['temps', 'fans', 'power', 'voltage']) {
        for (const raw of snapshot[metric] || (metric === 'power' ? snapshot.power_rows : []) || []) {
          if (metric === 'power' && raw.unit !== 'W' && !(raw.unit === undefined && (String(raw.reading).endsWith('Watts') || !snapshot.power))) continue;
          const psu = raw.psu_input || /^(ps|psu|pws)[ _]?\d+.*\binput\b/i.test(raw.label || raw.name || '') || raw.label === 'PSU input';
          add({ ...raw, role: !psu && raw.total === true ? 'total' : psu ? 'psu_input' : 'reading' },
            metric, raw.entity === 'rapl' ? 'rapl' : 'bmc', metric === 'voltage' ? 'V' : metric === 'power' ? 'W' : metric === 'fans' ? 'RPM' : 'C');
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

// Stable source/locator selectors omit the boot suffix of normalized IDs.
function powerComponentSelector(row) {
  let locator = row.selector || row.label;
  try {
    const id = JSON.parse(row.id);
    if (!row.selector && Array.isArray(id) && id[0] === 'sensor-v1') locator = typeof id[3] === 'string' ? id[3] : JSON.stringify(id[3]);
  } catch (_) { /* Older collectors have only a source and original label. */ }
  return `${row.source}:${locator}`;
}

// CPU packages, separate RAPL DRAM domains and discrete GPU boards are known
// components. Overrides select other independent meters without changing history.
// Duplicate meters for one component use the larger reading, never their sum.
function powerComponents(rows) {
  const parts = new Map();
  const rules = dashboardConfig.power_components || {};
  const matches = (list, row) => Array.isArray(list) && list.some(s => s === powerComponentSelector(row) || s === `${row.source}:${row.label}`);
  for (const row of rows) {
    if (!Number.isFinite(row.value) || row.value < 0 || row.role !== 'reading') continue;
    if (matches(rules.exclude, row)) continue;
    const cpu = ['rapl', 'hwmon'].includes(row.source) && /^CPU(?:\s+(\d+))?(?:\s*\([^)]*\))?$/.exec(row.label);
    const dram = row.source === 'rapl' && /^DRAM\s+(\d+)$/.exec(row.label);
    const gpu = row.source === 'nvidia' && /^GPU\s+(\d+)$/.exec(row.label);
    const key = cpu ? `cpu:${cpu[1] || '0'}` : dram ? `dram:${dram[1]}` : gpu ? `gpu:${row.gpu_index ?? gpu[1]}`
      : matches(rules.include, row) ? powerComponentSelector(row) : null;
    if (key && (!parts.has(key) || parts.get(key).value < row.value)) parts.set(key, row);
  }
  return [...parts.values()];
}

function powerWarningWatts(rows, total) {
  return total ? total.value : powerComponents(rows).reduce((sum, row) => sum + row.value, 0);
}

// Keep channel identity through a source outage, but never reuse its old value.
// A successful empty inventory removes channels (for example an unplugged dock).
function renderVoltageReadings(currentRows, sourceStatus = {}) {
  const card = document.getElementById('voltage-card');
  const lastVoltageRows = card._voltageRows || (card._voltageRows = new Map());
  const grouped = new Map();
  for (const row of currentRows) {
    const source = row.source || 'hwmon';
    if (!grouped.has(source)) grouped.set(source, []);
    grouped.get(source).push(row);
  }
  let rows = [];
  for (const source of new Set([...Object.keys(sourceStatus), ...lastVoltageRows.keys(), ...grouped.keys()])) {
    if (sourceStatus[source] === false) {
      const previous = lastVoltageRows.get(source) || [], current = grouped.get(source) || [];
      const key = row => row.identity_scope === 'observation' || row.key === false ? null : row.id || row.selector || null;
      const duplicate = new Set();
      for (const inventory of [previous, current]) {
        const seen = new Set();
        for (const row of inventory) {
          const id = key(row);
          if (id && seen.has(id)) duplicate.add(id);
          if (id) seen.add(id);
        }
      }
      const identified = new Map(), unknown = [[], []];
      [previous, current].forEach((inventory, i) => {
        for (const row of inventory) {
          const id = key(row);
          if (id && !duplicate.has(id)) identified.set(id, row);
          else unknown[i].push(row);
        }
      });
      // An unknown label/duplicate ID cannot join two observations. Preserve
      // multiplicity without appending another copy on every failed poll.
      const unidentified = unknown[1].length > unknown[0].length ? unknown[1] : unknown[0];
      const unavailable = [...identified.values(), ...unidentified].map(row => ({ ...row, value: null }));
      lastVoltageRows.set(source, unavailable);
      rows.push(...unavailable);
    } else {
      const fresh = grouped.get(source) || [];
      lastVoltageRows.set(source, fresh);
      rows.push(...fresh);
    }
  }
  const content = document.getElementById('voltage-readings');
  rows = rows.filter(voltageVisible);
  const incomplete = rows.some(row => sourceStatus[row.source || 'hwmon'] === false);
  const isFlag = row => row.kind === 'discrete' && !Number.isFinite(row.value);
  const flags = rows.filter(isFlag);
  rows = rows.filter(row => !isFlag(row));
  card.style.display = rows.length || flags.length ? '' : 'none';
  const valid = rows.filter(row => Number.isFinite(row.value));
  document.getElementById('voltage-value').textContent = rows.length
    ? `${valid.length === rows.length ? rows.length : `${valid.length} / ${rows.length}`} sensor${rows.length === 1 ? '' : 's'}` : flags.length ? `${flags.length} status flag${flags.length === 1 ? '' : 's'}` : '--';
  setHtml(content, rows.map(row => {
    const detail = [row.source, row.selector || row.id,
      measurementReadNote(row),
      row.identity_scope === 'observation' || row.key === false ? 'Live only: sensor identity unavailable for history' : null,
    ].filter(Boolean).join(' · ');
    return `<div><dt title="${escapeHtml(detail)}">${escapeHtml(measurementDisplayLabel(row))}</dt>`
      + `<dd title="${escapeHtml(detail)}">${Number.isFinite(row.value) ? row.value.toFixed(3) : '--'} V</dd></div>`;
  }).join('') + (flags.length ? `<div class="voltage-flags"><dt>Status flags</dt><dd class="badge-row">${flags.map(f => badge('muted', measurementDisplayLabel(f), 'BMC status flag')).join('')}</dd></div>` : ''));
  // Flags count as data only on a card without numeric channels.
  updateCardNoData('voltage', rows.length || flags.length ? !incomplete && (!rows.length || valid.length > 0) : true);
}

// A bar split into parts (power, ZFS pools) with a legend below. part:
// {label, value, text (legend value), tip (tooltip lines, title first), color
// (none: an empty stretch such as free space)}. Hovering a part or its legend
// entry shows the tooltip and highlights both; a click copies it (app.js).
function segmentBarHTML(parts, { max, extra = '' } = {}) {
  const scale = max || parts.reduce((sum, p) => sum + p.value, 0) || 1;
  const attrs = (p, i) => `data-seg="${i}" data-tip-lines="${escapeHtml(p.tip.join('\n'))}"`;
  return '<div class="segment-chart"><div class="segment-bar">' + parts.map((p, i) =>
    `<div class="segment${p.color ? '' : ' segment-empty'}" ${attrs(p, i)} style="${p.color ? `background:${p.color};` : ''}width:${+(p.value / scale * 100).toFixed(3)}%"></div>`
  ).join('') + extra + '</div><div class="segment-legend">' + parts.map((p, i) =>
    `<span ${attrs(p, i)}><i${p.color ? ` style="background:${p.color}"` : ''}></i>${escapeHtml(p.label)} <b>${escapeHtml(p.text)}</b></span>`
  ).join('') + '</div></div>';
}

function renderPowerReadings(rows) {
  const card = document.getElementById('power-card');
  card.style.display = rows.length ? '' : 'none';
  if (!rows.length) return;
  const totals = rows.filter(row => row.role === 'total' && Number.isFinite(row.value));
  totals.sort((a, b) => Number(a.source !== 'bmc') - Number(b.source !== 'bmc') || (String(a.id || a.label) < String(b.id || b.label) ? -1 : String(a.id || a.label) > String(b.id || b.label) ? 1 : 0));
  const total = totals[0];
  const psu = thresholds.power_psu_watts || null, warning = thresholds.power_warn_fraction ?? 0.8;
  let parts = powerComponents(rows);
  const componentWatts = parts.reduce((sum, row) => sum + row.value, 0);
  // Inconsistent/overlapping samples cannot be shown as a measured breakdown.
  if (total) parts = total.retained || parts.some(row => row.retained) || componentWatts > total.value ? [total]
    : [...parts, { label: 'Other / unattributed', value: total.value - componentWatts }];
  const shownWatts = total ? total.value : componentWatts;
  const max = Math.max(thresholds.power_max_watts || Math.max(psu || 0, shownWatts, 50) * 1.1, shownWatts);
  // Each kind in its card's colors: CPUs in shades of the CPU card's blue, RAM in
  // the Memory card's green, each GPU in its own color from the GPU cards; any
  // other part (an included meter, the unattributed rest) grey.
  const label = row => row.id ? measurementDisplayLabel(row) : row.label;
  const visible = parts.filter(row => row.value > 0);
  const seen = {};
  const shade = (base, kind) => {
    const n = seen[kind] = (seen[kind] ?? -1) + 1;
    // Lighter, then darker shades; six differ before one repeats.
    const [amount, toward] = [[100, 'white'], [65, 'white'], [45, 'white'], [75, 'black'], [55, 'black'], [85, 'white']][n % 6];
    return n % 6 ? `color-mix(in srgb, ${base} ${amount}%, ${toward})` : base;
  };
  const colorFor = row => {
    if (row.source === 'nvidia') return GPU_COLORS[(row.gpu_index ?? Number(/\d+/.exec(row.label)?.[0] ?? 0)) % GPU_COLORS.length];
    if (['rapl', 'hwmon'].includes(row.source) && /^CPU\b/.test(row.label)) return shade(getCssColor('--color-accent'), 'cpu');
    if (row.source === 'rapl' && /^DRAM\b/.test(row.label)) return shade(getCssColor('--color-success'), 'dram');
    return shade(getCssColor('--text-dim'), 'other');
  };
  const colors = visible.map(colorFor);
  setHtml(document.getElementById('power-bar'), segmentBarHTML(visible.map((row, i) => ({
    label: label(row), value: row.value, text: `${row.value.toFixed(0)} W`, color: colors[i],
    tip: [label(row), `${row.value.toFixed(0)} W · ${(row.value / shownWatts * 100).toFixed(0)}% of ${total ? 'the total' : 'the known parts'}`,
      ...(psu ? [`${(row.value / psu * 100).toFixed(0)}% of the ${psu} W PSU`] : []), row.id ? measurementReadNote(row) : ''].filter(Boolean),
  })), { max, extra: psu && psu <= max ? `<div class="power-psu" style="left:min(${psu / max * 100}%, calc(100% - 2px))" title="PSU capacity: ${psu} W"></div>` : '' }));
  setHtml(document.getElementById('power-readings'), rows.map(row => {
    const detail = [powerComponentSelector(row), row === total ? 'selected whole-machine meter' : row.role === 'total' ? 'whole-machine meter' : row.role === 'psu_input' ? 'PSU input' : 'independent reading', measurementReadNote(row)].filter(Boolean).join(' · ');
    return `<div class="drive-usage-item"><div class="drive-usage-header"><span>${escapeHtml(measurementDisplayLabel(row))}</span><span>${Number.isFinite(row.value) ? row.value.toFixed(0) : '--'} W</span></div><div class="mail-muted">${escapeHtml(detail)}</div></div>`;
  }).join('') + (total && componentWatts > total.value ? '<p>Component readings exceed the whole-machine meter; showing that meter alone.</p>' : ''));
  const value = document.getElementById('power-value');
  value.textContent = total ? `${Math.round(total.value)} W${psu ? ` (${(total.value / psu * 100).toFixed(0)}%)` : ''}`
    : parts.length ? `≥ ${Math.floor(componentWatts)} W` : 'Total unavailable';
  const warningWatts = powerWarningWatts(rows, total);
  const over = psu && warningWatts >= psu * warning;
  value.title = total ? measurementReadNote(total) : psu && parts.length ? `PSU warning uses selected components: at least ${Math.floor(warningWatts)} W` : '';
  value.className = 'value' + (over ? ' text-warning' : '');
  updateCardWarning('power', over ? 1 : 0, 0);
  updateCardNoData('power', rows.some(row => Number.isFinite(row.value)));
}
