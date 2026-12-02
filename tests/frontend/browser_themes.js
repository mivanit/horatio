// Chromium's DevTools pipe keeps this fixture dependency-free (Node 18+).
// Run through test_browser_themes.py, which builds an isolated synthetic demo.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { spawn } = require('node:child_process');

const [root, executable, artifacts] = process.argv.slice(2);
assert(root && executable && artifacts, 'usage: browser_themes.js SITE CHROMIUM ARTIFACTS');
fs.mkdirSync(artifacts, { recursive: true });
const themes = ['default', ...JSON.parse(fs.readFileSync(path.join(root, 'themes/index.json')))];
const results = [], errors = [], pending = new Map();
let browser, capture, activeTheme = 'startup', browserLog = '', messageId = 0, pageLoads = 0;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const server = http.createServer((request, response) => {
  const url = new URL(request.url, 'http://localhost');
  const file = path.resolve(root, '.' + (url.pathname === '/' ? '/index.html' : url.pathname));
  if (!file.startsWith(path.resolve(root) + path.sep)) { response.writeHead(403).end(); return; }
  try {
    const types = { '.css': 'text/css', '.js': 'text/javascript', '.json': 'application/json', '.svg': 'image/svg+xml' };
    response.setHeader('Content-Type', types[path.extname(file)] || 'text/html');
    response.end(fs.readFileSync(file));
  } catch { response.writeHead(404).end(); }
});

async function main() {
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const flags = ['--headless', '--disable-dev-shm-usage', '--disable-gpu', '--remote-debugging-pipe',
    '--no-first-run', '--disable-background-networking', '--user-data-dir=' + path.join(artifacts, 'profile')];
  if (process.env.HORATIO_BROWSER_NO_SANDBOX === '1') flags.push('--no-sandbox');
  browser = spawn(executable, flags, { stdio: ['ignore', 'ignore', 'pipe', 'pipe', 'pipe'] });
  const rejectPending = error => {
    for (const { reject, timer } of pending.values()) { clearTimeout(timer); reject(error); }
    pending.clear();
  };
  browser.on('error', rejectPending);
  browser.on('exit', code => rejectPending(new Error(`Chromium exited (${code}): ${browserLog}`)));
  browser.stderr.on('data', data => { browserLog = (browserLog + data).slice(-8000); });
  browser.stdio[3].on('error', rejectPending);
  let buffer = '';
  browser.stdio[4].on('data', data => {
    buffer += data.toString();
    let end;
    while ((end = buffer.indexOf('\0')) >= 0) {
      const raw = buffer.slice(0, end); buffer = buffer.slice(end + 1);
      if (!raw) continue;
      const message = JSON.parse(raw);
      if (message.id) {
        const request = pending.get(message.id);
        pending.delete(message.id);
        if (request) {
          clearTimeout(request.timer);
          if (message.error) request.reject(message.error);
          else request.resolve(message.result);
        }
      } else if (message.method === 'Page.loadEventFired') pageLoads++;
      else if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails);
      else if (message.method === 'Runtime.consoleAPICalled' && message.params.type === 'error') errors.push(message.params.args);
    }
  });
  const call = (method, params = {}, sessionId, timeout = 10000) => new Promise((resolve, reject) => {
    const id = ++messageId;
    const timer = setTimeout(() => {
      pending.delete(id); reject(new Error(`${activeTheme}: DevTools timeout after ${timeout / 1000}s: ${method}\n${browserLog}`));
    }, timeout);
    pending.set(id, { resolve, reject, timer });
    browser.stdio[3].write(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }) + '\0');
  });
  // A cold browser on a shared CI runner can take well over 10 s to answer
  // its first DevTools message. Wait for that once; later calls keep the short
  // timeout so a real hang still fails promptly.
  await call('Browser.getVersion', {}, undefined, 60000);
  const { targetId } = await call('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await call('Target.attachToTarget', { targetId, flatten: true });
  const command = (method, params) => call(method, params, sessionId);
  const evaluate = async expression => {
    const result = await command('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  };
  const waitFor = async (expression, description) => {
    for (let i = 0; i < 80; i++) {
      if (await (typeof expression === 'function' ? expression() : evaluate(expression))) return;
      await delay(100);
    }
    throw new Error(`${activeTheme}: timed out waiting for ${description}`);
  };
  const settle = () => evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))');
  const viewport = async (width, height) => {
    await command('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
    await settle();
  };
  const media = features => command('Emulation.setEmulatedMedia', { features });
  const checkProcesses = async label => {
    await waitFor("document.querySelector('#processes-table tbody tr')", 'process rows');
    const result = await evaluate(`(() => {
      const box = document.getElementById('processes-table'), row = box.querySelector('tbody tr');
      row.cells[3].textContent = '1023.9 MiB'; row.cells[4].textContent = '1023.9 GiB';
      row.cells[2].textContent = '6400.0%';
      const bad = [...row.querySelectorAll('.num-cell')].filter(cell => {
        const style = getComputedStyle(cell), range = document.createRange();
        range.selectNodeContents(cell);
        return style.whiteSpace !== 'nowrap' || range.getBoundingClientRect().width > cell.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) + 1;
      }).map(cell => cell.textContent);
      box.scrollLeft = box.scrollWidth;
      const reachable = row.lastElementChild.getBoundingClientRect().right <= box.getBoundingClientRect().right + 1;
      box.scrollLeft = 0;
      return {bad, reachable, pathWidth: row.cells[1].clientWidth, page: document.documentElement.scrollWidth, viewport: innerWidth};
    })()`);
    assert.deepEqual(result.bad, [], label + ': process numbers fit without wrapping');
    assert(result.reachable && result.pathWidth >= 120 && result.page <= result.viewport, label + ': process columns stay usable inside card scrolling');
  };
  const closePicker = () => evaluate("document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))");
  const press = async key => {
    // Native button activation needs Chromium's Enter key code, not only the
    // DOM key string (which suffices for our custom dropdown key handlers).
    const code = key === 'Enter' ? { code: 'Enter', windowsVirtualKeyCode: 13 } : {};
    await command('Input.dispatchKeyEvent', { type: 'keyDown', key, ...code, ...(key === 'Enter' ? { text: '\r' } : {}) });
    await command('Input.dispatchKeyEvent', { type: 'keyUp', key, ...code });
    await settle();
  };
  const checkPickerBounds = async label => {
    const bounds = await evaluate(`(() => {
      const r = document.querySelector('.dropdown-picker').getBoundingClientRect();
      return {left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: innerWidth, height: innerHeight};
    })()`);
    assert(bounds.left >= 7 && bounds.top >= 7 && bounds.right <= bounds.width - 7 && bounds.bottom <= bounds.height - 7,
      label + ': picker fits screen ' + JSON.stringify(bounds));
  };
  capture = async name => {
    const { data } = await command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
    fs.writeFileSync(path.join(artifacts, name + '.png'), Buffer.from(data, 'base64'));
  };
  const layout = () => evaluate(`({
    page: document.documentElement.scrollWidth, viewport: innerWidth,
    overflow: [...document.querySelectorAll('.grid > .card')]
      .filter(el => el.clientWidth && el.scrollWidth > el.clientWidth + 2)
      .map(el => el.dataset.cardId || el.dataset.historyId)
  })`);
  const checkLayout = (value, label) => {
    assert(value.page <= value.viewport, `${label}: page overflow ${JSON.stringify(value)}`);
    assert.deepEqual(value.overflow, [], label + ': overflowing cards');
  };
  await command('Runtime.enable');
  await command('Page.enable');
  await command('Page.navigate', { url: `http://127.0.0.1:${server.address().port}/` });
  await waitFor(() => pageLoads > 0, 'initial document load');
  await waitFor("typeof charts === 'object'", 'initial scripts');
  await waitFor("pluginCardViews.size > 0", 'plugin cards');
  assert(await evaluate(`(() => {
    const plugin = cardKey([...pluginCardViews.values()][0].el);
    dashboardConfig.card_order = [plugin, 'cpu'];
    applyCardOrder();
    const first = () => [...document.querySelectorAll('.grid .card')].slice(0, 2).map(cardKey);
    const configured = JSON.stringify(first()) === JSON.stringify([plugin, 'cpu']);
    const grid = document.querySelector('.grid');
    grid.prepend(document.querySelector('[data-card-id=processes]')); saveCardOrder();
    document.getElementById('reset-layout-btn').click();
    const reset = JSON.stringify(first()) === JSON.stringify([plugin, 'cpu']) && lsGet('cardOrder') === null;
    delete dashboardConfig.card_order; applyCardOrder();
    return configured && reset;
  })()`), 'configured plugin-first ordering and Reset use the shared real DOM placement');
  assert(await evaluate(`(async () => {
    const snapshot = await (await fetch('/api/plugin-cards')).json(), card = snapshot.cards[0];
    const el = pluginCardViews.get(card.id).el, panel = el.querySelector('.card-info-panel');
    const button = el.querySelector('.card-info-btn'), draw = info => renderPluginCard({...card, info});
    draw(null);
    const empty = button.hidden && panel.hidden && !panel.childElementCount;
    const text = '<img src=x onerror=alert(1)> & **plain text**';
    draw(text); button.click();
    const opened = !button.hidden && !panel.hidden && button.getAttribute('aria-expanded') === 'true'
      && panel.textContent === text && !panel.querySelector('img');
    draw('Updated help');
    const refreshed = !panel.hidden && panel.textContent === 'Updated help' && panel.childElementCount === 1;
    draw('');
    const removed = button.hidden && panel.hidden && !panel.childElementCount
      && button.getAttribute('aria-expanded') === 'false' && !panelOpen('info:' + cardKey(el));
    draw('Help returns'); button.click();
    const returned = !button.hidden && !panel.hidden && panel.textContent === 'Help returns';
    renderPluginCard(card);
    return empty && opened && refreshed && removed && returned;
  })()`), 'real plugin Info controls follow absent, added, updated and removed plain text without generic help');
  // A delayed theme response must not replace a control opened afterward.
  await evaluate(`(() => {
    window.themeFetchBeforeTest = window.fetch;
    window.fetch = (url, ...args) => url === 'themes/index.json'
      ? new Promise(resolve => { window.releaseThemeFetch = () => resolve({ ok: true, json: async () => ['classic'] }); })
      : window.themeFetchBeforeTest(url, ...args);
    document.getElementById('theme-select').click();
    document.getElementById('poll-select').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    document.getElementById('poll-select').click();
    window.releaseThemeFetch();
  })()`);
  await settle();
  assert(await evaluate("document.querySelector('.dropdown-picker') && !document.querySelector('.dropdown-picker-themed')"), 'late theme request leaves the newer refresh picker open');
  await evaluate("window.fetch = window.themeFetchBeforeTest; delete window.themeFetchBeforeTest; delete window.releaseThemeFetch");
  await closePicker();
  await waitFor("document.querySelectorAll('#voltage-readings dd').length === 4", 'live voltage channels');
  assert(await evaluate("[...document.querySelectorAll('#voltage-readings dd')].every(el => /^-?\\d+\\.\\d{3} V$/.test(el.textContent))"), 'voltage values use volts with millivolt precision');
  await evaluate("document.querySelector('[data-history-metric=voltage]').click()");
  await waitFor("historyCards.get('voltage')?.chart?.data.datasets.length === 4 && historyCards.get('voltage').chart.data.datasets.every(ds => ds.data.some(Number.isFinite))", 'per-channel voltage history');
  assert(await evaluate("new Set(historyCards.get('voltage').chart.data.datasets.map(ds => ds.sensorKey)).size === 4"), 'voltage history retains channel identities');
  await viewport(360, 740);
  await evaluate("document.getElementById('voltage-card').scrollIntoView({block: 'start'})");
  await settle();
  checkLayout(await layout(), 'mobile voltage card');
  await capture('voltage-live-mobile');
  await evaluate("historyCards.get('voltage').card.scrollIntoView({block: 'start'})");
  await settle();
  checkLayout(await layout(), 'mobile voltage history');
  await capture('voltage-history-mobile');
  await waitFor("document.querySelectorAll('#containers-content tbody tr').length === 3", 'live Docker containers');
  await evaluate("document.getElementById('containers-card').scrollIntoView({block: 'start'})");
  await settle();
  checkLayout(await layout(), 'mobile container card');
  assert(await evaluate(`(() => {
    const card = document.getElementById('containers-card'), table = card.querySelector('table');
    return table.getBoundingClientRect().width <= card.clientWidth && card.querySelector('.card-info-panel').hidden;
  })()`), 'container table fits a narrow card with guidance hidden in Info');
  await capture('containers-live-mobile');
  await evaluate("createHistoryCard('containers', 120)");
  await waitFor("historyCards.get('containers')?.chart?.data.datasets.length >= 12", 'recreated container resource history');
  assert(await evaluate("historyCards.get('containers').chart.data.datasets.every(ds => ds.sensorKey.startsWith('docker:') && ds.data.some(Number.isFinite))"), 'container history keys use Docker IDs');
  await evaluate("historyCards.get('containers').card.scrollIntoView({block: 'start'})");
  await settle();
  checkLayout(await layout(), 'mobile container history');
  assert(await evaluate(`(() => {
    const entry = historyCards.get('containers'), legend = entry.card.querySelector('.container-history-legend');
    return legend.children.length === entry.chart.data.datasets.length && !legend.hidden
      && legend.clientHeight <= 140 && legend.scrollHeight > legend.clientHeight
      && entry.chart.height >= 200 && !entry.chart.options.plugins.legend.display;
  })()`), 'every container has a control in the bounded legend, without shrinking the plot');
  await evaluate(`(() => {
    const entry = historyCards.get('containers');
    entry.card.querySelector('[data-traces="none"]').click();
    entry.card.querySelector('.container-history-legend button:last-child').focus();
  })()`);
  assert(await evaluate("[...historyCards.get('containers').card.querySelectorAll('.container-history-legend button')].every(b => b.getAttribute('aria-pressed') === 'false')"), 'none updates legend selection');
  await press('Enter');
  assert.deepEqual(await evaluate(`(() => {
    const entry = historyCards.get('containers'), legend = entry.card.querySelector('.container-history-legend');
    const last = legend.lastElementChild, box = last.getBoundingClientRect(), bounds = legend.getBoundingClientRect();
    return {
      visible: entry.chart.data.datasets.filter((_, i) => entry.chart.isDatasetVisible(i)).length,
      lastVisible: entry.chart.isDatasetVisible(entry.chart.data.datasets.length - 1),
      pressed: last.getAttribute('aria-pressed'), focused: document.activeElement === last,
      scrolled: legend.scrollTop > 0, inside: box.top >= bounds.top - 1 && box.bottom <= bounds.bottom + 1,
    };
  })()`), {visible: 1, lastVisible: true, pressed: 'true', focused: true, scrolled: true, inside: true},
  'keyboard can reveal the last trace and retains focus on its scrolled control');
  await evaluate("loadHistoryData('containers', 120)");
  assert(await evaluate(`(() => {
    const entry = historyCards.get('containers'), buttons = [...entry.card.querySelectorAll('.container-history-legend button')];
    return buttons.every((b, i) => (b.getAttribute('aria-pressed') === 'true') === entry.chart.isDatasetVisible(i))
      && buttons.filter(b => b.getAttribute('aria-pressed') === 'true').length === 1;
  })()`), 'refresh preserves trace identity and synchronizes legend controls');
  await evaluate("historyCards.get('containers').card.querySelector('[data-traces=all]').click()");
  assert(await evaluate("[...historyCards.get('containers').card.querySelectorAll('.container-history-legend button')].every(b => b.getAttribute('aria-pressed') === 'true')"), 'all updates legend selection');
  await capture('containers-history-mobile');
  await evaluate("loadHistoryData('containers', 120, {ok: true, records: []})");
  assert(await evaluate(`(() => {
    const entry = historyCards.get('containers'), legend = entry.card.querySelector('.container-history-legend');
    return !entry.chart && legend.hidden && !legend.children.length;
  })()`), 'empty history removes stale trace controls');
  await evaluate("loadHistoryData('containers', 120)");
  // Multiple views use independent IDs/settings but share the container fetch.
  await evaluate(`(() => {
    const entry = historyCards.get('containers');
    if (entry.card.querySelector('.card-width-btn').getAttribute('aria-pressed') === 'true') entry.card.querySelector('.card-width-btn').click();
    entry.card.querySelector('.history-add-view-btn').click();
  })()`);
  await waitFor("!!document.querySelector('.dropdown-picker')", 'add-view picker');
  await evaluate("[...document.querySelectorAll('.dropdown-picker-item')].find(b => b.textContent.includes('RAM (GiB)')).click()");
  await waitFor("[...historyCards.values()].filter(e => e.metric === 'containers' && e.chart).length === 2", 'CPU and RAM views');
  const ramViewId = await evaluate("[...historyCards.values()].find(e => e.metric === 'containers' && e.id !== 'containers').id");
  const ramView = `historyCards.get(${JSON.stringify(ramViewId)})`;
  assert(await evaluate(`(() => {
    const cpu = historyCards.get('containers'), ram = ${ramView};
    return cpu.unitType === 'cpu_percent' && ram.unitType === 'memory_gib'
      && cpu.card.nextElementSibling === ram.card && ram.card.querySelector('.history-range-input').value === '120'
      && cardWidthChoices[cardKey(ram.card)] === false && cpu.chart !== ram.chart
      && cpu.card.querySelector('canvas').id !== ram.card.querySelector('canvas').id
      && ram.card.querySelector('h2').textContent.includes('RAM (GiB)');
  })()`), 'new view copies range/width and has its own chart, title and identity');
  assert.equal(await evaluate("lsGet('cardOrder')"), null, 'opening history and extra views never freezes the host order');
  const beforeAnchoredReload = pageLoads;
  await command('Page.reload');
  await waitFor(() => pageLoads > beforeAnchoredReload, 'anchored view reload');
  await waitFor(`!!historyCards.get('containers')?.chart && !!${ramView}?.chart`, 'restored anchored views');
  assert(await evaluate(`historyCards.get('containers').card.nextElementSibling === ${ramView}.card && lsGet('cardOrder') === null`),
    'extra view adjacency survives reload without a full browser order');
  assert.equal(await evaluate(`(async () => {
    const previous = window.fetch, calls = [];
    window.fetch = (url, ...args) => { if (String(url).includes('/api/history/field/containers?')) calls.push(url); return previous(url, ...args); };
    try { await refreshAllHistory(); return calls.length; }
    finally { window.fetch = previous; }
  })()`), 1, 'Refresh All fetches matching container views once');
  assert(await evaluate(`(async () => {
    const cpu = historyCards.get('containers'), ram = ${ramView}, chart = cpu.chart;
    ram.card.querySelector('[data-traces=none]').click();
    const independent = cpu.chart.data.datasets.some((_, i) => cpu.chart.isDatasetVisible(i));
    await refreshHistoryCard(ram.id);
    return independent && cpu.chart === chart && ram.chart.data.datasets.every((_, i) => !ram.chart.isDatasetVisible(i));
  })()`), 'trace choices and per-card refresh do not affect the other view');
  await evaluate(`(() => {
    const ram = ${ramView}, range = ram.card.querySelector('.history-range-input');
    range.value = '6'; range.dispatchEvent(new Event('change'));
  })()`);
  await waitFor(`${ramView}.chart.options.scales.x.max - ${ramView}.chart.options.scales.x.min === 6 * 3600000`, 'independent six-hour range');
  assert.equal(await evaluate("historyCards.get('containers').card.querySelector('.history-range-input').value"), '120');
  checkLayout(await layout(), 'multiple mobile history views');
  await evaluate(`(() => {
    const ram = ${ramView}, cpu = historyCards.get('containers');
    cpu.card.before(ram.card); saveCardOrder();
    ram.card.querySelector('.card-info-btn').click();
    // Read a genuine old-format primary view alongside a new extra view.
    const saved = JSON.parse(localStorage.getItem('historyCards'));
    delete saved.containers.metric;
    localStorage.setItem('historyCards', JSON.stringify(saved));
  })()`);
  const beforeViewsReload = pageLoads;
  await command('Page.reload');
  await waitFor(() => pageLoads > beforeViewsReload, 'multi-view reload');
  await waitFor(`!!historyCards.get('containers')?.chart && !!${ramView}?.chart`, 'restored independent views');
  assert(await evaluate(`(() => {
    const cpu = historyCards.get('containers'), ram = ${ramView};
    return ram.card.nextElementSibling === cpu.card && cpu.unitType === 'cpu_percent' && ram.unitType === 'memory_gib'
      && cpu.card.querySelector('.history-range-input').value === '120' && ram.card.querySelector('.history-range-input').value === '6'
      && cardWidthChoices[cardKey(cpu.card)] === false && cardWidthChoices[cardKey(ram.card)] === false
      && !ram.card.querySelector('.card-info-panel').hidden && cpu.card.querySelector('.card-info-panel').hidden;
  })()`), 'legacy and extra views retain order, width, ranges, fields and independent Info state');
  await evaluate(`(() => {
    const ram = ${ramView}, key = cardKey(ram.card), field = ram.card.querySelector('.field-select');
    window.comparisonKey = key;
    field.value = 'cpu_percent'; field.dispatchEvent(new Event('change'));
  })()`);
  await waitFor(`${ramView}.card.querySelector('h2').textContent.includes('CPU (%)')`, 'updated view title');
  assert(await evaluate(`${ramView}.id === ${JSON.stringify(ramViewId)} && cardKey(${ramView}.card) === window.comparisonKey`), 'changing view does not change layout identity');
  await evaluate("historyCards.get('containers').card.querySelector('.history-close-btn').click()");
  await evaluate("document.querySelector('button[data-history-metric=containers]').click()");
  assert(await evaluate(`!historyCards.has('containers') && [...historyCards.values()].filter(e => e.metric === 'containers').length === 1
    && document.activeElement === ${ramView}.card.querySelector('h2')
    && document.querySelector('button[data-history-metric=containers]').classList.contains('active')`), 'H focuses the remaining view without closing it or creating another');
  await evaluate(`${ramView}.card.querySelector('.history-close-btn').click()`);
  assert(await evaluate(`(() => {
    const key = ${JSON.stringify('history:' + ramViewId)};
    return !JSON.parse(lsGet('cardOrder') || '[]').includes(key)
      && !Object.hasOwn(JSON.parse(lsGet('cardWidths') || '{}'), key)
      && !panelOpen('info:' + key);
  })()`), 'closing an extra view removes only its order, width and Info state');
  assert(await evaluate("!document.querySelector('button[data-history-metric=containers]').classList.contains('active')"), 'H stays active until the final view closes');
  await evaluate("createHistoryCard('containers', 120)");
  await evaluate("createHistoryCard('physical-drives', 24)");
  await waitFor("!!historyCards.get('physical-drives')?.chart", 'physical drive numeric history');
  await evaluate("(() => { const s = historyCards.get('physical-drives').card.querySelector('.field-select'); s.value = 'power_state'; s.dispatchEvent(new Event('change')); })()");
  await waitFor("!!historyCards.get('physical-drives').card.querySelector('.svc-cell-asleep, .svc-cell-mixed')", 'drive sleep observations');
  const driveViewId = await evaluate(`(async () => {
    const entry = await addHistoryView('physical-drives', historyViewOptions('physical-drives').find(v => v.unit === 'temperature_c'));
    return entry.id;
  })()`);
  assert(await evaluate(`historyCards.get('physical-drives').hasGrid && !!historyCards.get(${JSON.stringify(driveViewId)}).chart`), 'drive sleep grid and numeric temperature view can coexist');
  await evaluate(`removeHistoryCard(${JSON.stringify(driveViewId)}); saveHistoryCards()`);
  assert(await evaluate("!historyCards.get('physical-drives').chart && [...historyCards.get('physical-drives').card.querySelectorAll('.trace-btn')].every(b => b.hidden)"), 'state view replaces chart and hides numeric trace controls');
  await evaluate("historyCards.get('physical-drives').card.scrollIntoView({block: 'start'})");
  await settle();
  await evaluate("historyCards.get('physical-drives').card.querySelector('.history-add-view-btn').click()");
  await settle();
  await checkPickerBounds('portrait history views');
  await viewport(568, 320);
  await checkPickerBounds('landscape history views after resize');
  await viewport(568, 260);
  await checkPickerBounds('history views with less vertical space');
  const lastViewChoice = await evaluate(`(() => {
    const picker = document.querySelector('.dropdown-picker');
    const last = picker.querySelector('button:last-child');
    picker.scrollTop = picker.scrollHeight;
    const box = last.getBoundingClientRect(), bounds = picker.getBoundingClientRect();
    return { x: box.left + box.width / 2, y: box.top + box.height / 2,
      scrollable: picker.scrollHeight > picker.clientHeight,
      visible: box.top >= bounds.top && box.bottom <= bounds.bottom,
      field: historyViewOptions('physical-drives').at(-1).unit };
  })()`);
  assert(lastViewChoice.scrollable && lastViewChoice.visible, 'last history choice is reachable by scrolling within the popup: ' + JSON.stringify(lastViewChoice));
  await command('Input.dispatchMouseEvent', { type: 'mousePressed', x: lastViewChoice.x, y: lastViewChoice.y, button: 'left', clickCount: 1 });
  await command('Input.dispatchMouseEvent', { type: 'mouseReleased', x: lastViewChoice.x, y: lastViewChoice.y, button: 'left', clickCount: 1 });
  await waitFor("!document.querySelector('.dropdown-picker') && [...historyCards.values()].filter(e => e.metric === 'physical-drives').length === 2", 'last menu choice creates a view');
  assert.equal(await evaluate("[...historyCards.values()].find(e => e.metric === 'physical-drives' && e.id !== 'physical-drives').unitType"), lastViewChoice.field);
  await evaluate("removeHistoryCard([...historyCards.values()].find(e => e.metric === 'physical-drives' && e.id !== 'physical-drives').id); saveHistoryCards()");
  await viewport(360, 740);
  checkLayout(await layout(), 'mobile drive state history');
  assert(await evaluate(`(() => {
    const card = historyCards.get('physical-drives').card, info = card.querySelector('.card-info-panel');
    return info.hidden && info.textContent.includes('Split cells contain multiple states')
      && !card.querySelector('.chart-container').textContent.includes('Split cells');
  })()`), 'timeline guidance lives in Info, not the plot');
  await evaluate("historyCards.get('physical-drives').card.querySelector('.card-info-btn').click()");
  assert(await evaluate("!historyCards.get('physical-drives').card.querySelector('.card-info-panel').hidden"), 'timeline explanation is accessible from Info');
  await evaluate("historyCards.get('physical-drives').card.querySelector('.card-info-btn').click()");
  assert(await evaluate("['net-accounting-note', 'disk-accounting-note'].every(id => document.getElementById(id).closest('.card-info-panel'))"), 'accounting explanations live in Info');
  assert(await evaluate("historyCards.get('physical-drives').card.querySelectorAll('.svc-axis span').length > 0"), 'phone timeline retains time labels');
  await capture('drive-state-history-mobile');
  await viewport(768, 1000);
  await settle();
  checkLayout(await layout(), 'resized drive state history');
  await evaluate("(() => { const s = historyCards.get('physical-drives').card.querySelector('.field-select'); s.value = 'temperature_c'; s.dispatchEvent(new Event('change')); })()");
  await waitFor("!!historyCards.get('physical-drives').chart", 'return to numeric drive history');
  assert(await evaluate("!historyCards.get('physical-drives').gridObserver && !historyCards.get('physical-drives').card.querySelector('.history-grid-container') && [...historyCards.get('physical-drives').card.querySelectorAll('.trace-btn')].every(b => !b.hidden)"), 'numeric view restores controls and releases grid observer');
  await evaluate("removeHistoryCard('physical-drives'); createHistoryCard('physical-drives', 24, {unit: 'power_state'})");
  await waitFor("!!historyCards.get('physical-drives')?.hasGrid", 'restored drive state selection');
  assert(await evaluate(`(async () => {
    const entry = historyCards.get('physical-drives'), box = entry.card.querySelector('.chart-container');
    const before = box.innerHTML;
    await loadHistoryData('physical-drives', 24, {ok: false, errorType: 'network'});
    return box.innerHTML === before && entry.hasGrid;
  })()`), 'a failed refresh retains the last drive timeline');
  await evaluate("window.scrollTo(0, 0)");
  await viewport(1480, 1100);

  // Real Chart.js must recalculate display units when a large series is hidden.
  assert(await evaluate(`(() => {
    const canvas = document.createElement('canvas');
    canvas.id = 'capacity-axis-test'; document.body.append(canvas);
    const records = [{ timestamp: '2026-11-30T12:00:00Z', zfs: { pools: [
      { id: 'small', name: 'small', used_bytes: 1024 ** 4 },
      { id: 'large', name: 'large', used_bytes: 3 * 1024 ** 4 }
    ] } }];
    const original = JSON.stringify(records);
    const chart = createHistoryChart(canvas.id, 'zfs', records, 'used_gb');
    const large = chart.data.datasets.findIndex(ds => ds.label === 'large');
    const title = () => chart.scales.y.options.title.text;
    const expanded = title() === 'TiB' && chart.data.datasets[large].data[0] === 3072;
    const ticks = chart.scales.y.ticks;
    const formatted = ticks.every((tick, i) => tick.label === axisNumber(tick.value / 1024, i,
      ticks.map(t => ({ value: t.value / 1024 }))));
    const round = ticks.length > 2 && ticks.every(tick => Number.isInteger(tick.value / 512))
      && chart.scales.y.options.ticks.stepSize === 512;
    chart.setDatasetVisibility(large, false); chart.update('none');
    const reduced = title() === 'GiB' && chart.scales.y.options.ticks.stepSize === undefined;
    chart.setDatasetVisibility(large, true); chart.update('none');
    const restored = title() === 'TiB' && chart.scales.y.options.ticks.stepSize === 512;
    chart.destroy(); canvas.remove();
    return expanded && formatted && round && reduced && restored && JSON.stringify(records) === original;
  })()`), 'capacity axes change units without changing data');

  // Custom names must not create horizontal scrolling on a small phone.
  await viewport(360, 740);
  await evaluate(`createDropdownPicker(themeSelectBtn, {
    options: themeOptions(['custom'.repeat(30)]), currentValue: 'default', onSelect() {}
  })`);
  await settle();
  assert(await evaluate(`(() => {
    const picker = document.querySelector('.dropdown-picker');
    return picker.scrollWidth <= picker.clientWidth;
  })()`), 'long custom theme names wrap inside the picker');
  await press('End');
  await press('Tab');
  assert(await evaluate("!document.querySelector('.dropdown-picker') && document.activeElement === themeSelectBtn"), 'Tab out closes the picker and restores focus');
  await evaluate("themeSelectBtn.textContent = 'custom'.repeat(30)");
  assert(await evaluate("document.documentElement.scrollWidth <= innerWidth"), 'long selected theme name fits the mobile toolbar');
  await evaluate("themeSelectBtn.textContent = 'Default'");
  await evaluate("createDropdownPicker(themeSelectBtn, { options: themeOptions([]), currentValue: 'default', onSelect() {} })");
  await settle();
  await command('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' });
  await command('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
  assert(await evaluate("!document.querySelector('.dropdown-picker') && document.activeElement === themeSelectBtn"), 'selecting the current theme preserves keyboard focus');
  assert(await evaluate(`(async () => {
    const add = document.addEventListener, remove = document.removeEventListener;
    const pending = new Set();
    document.addEventListener = function(type, handler, ...rest) {
      if (type === 'mousedown') pending.add(handler);
      return add.call(this, type, handler, ...rest);
    };
    document.removeEventListener = function(type, handler, ...rest) {
      if (type === 'mousedown') pending.delete(handler);
      return remove.call(this, type, handler, ...rest);
    };
    try {
      createDropdownPicker(themeSelectBtn, { options: themeOptions([]), onSelect() {} }).close();
      await new Promise(resolve => setTimeout(resolve, 20));
      return pending.size === 0;
    } finally {
      for (const handler of pending) remove.call(document, 'mousedown', handler);
      document.addEventListener = add; document.removeEventListener = remove;
    }
  })()`), 'closing immediately cancels the deferred outside-click listener');

  for (const theme of themes) {
    activeTheme = theme;
    await viewport(1480, 1100);
    // Each theme starts with the same layout and no restored history cards.
    await evaluate(`localStorage.clear(); ${theme === 'default' ? '' : `localStorage.setItem('horatioTheme', ${JSON.stringify(theme)})`}`);
    // Page.reload acknowledges the request before replacing the old document.
    // Its already-populated charts must not satisfy the next readiness check.
    const previousLoads = pageLoads;
    await command('Page.reload');
    await waitFor(() => pageLoads > previousLoads, 'new document load');
    await waitFor("typeof charts === 'object' && charts.cpu?.data.datasets[0].data.some(Number.isFinite) && document.querySelectorAll('.plugin-card').length > 0", 'live and plugin data');
    await settle();
    assert.equal(await evaluate("document.getElementById('theme-select').textContent"), theme.replace(/(^|-)([a-z])/g, (_, sep, letter) => (sep ? ' ' : '') + letter.toUpperCase()));
    // A picker label alone does not prove its stylesheet loaded. Check both the
    // CSSOM and colors read at startup by canvas charts against the source file.
    const themePath = theme === 'default' ? 'static/style.css' : `themes/${theme}.css`;
    assert(await evaluate(`[...document.styleSheets].some(sheet => sheet.href?.endsWith(${JSON.stringify('/' + themePath)}) && sheet.cssRules.length > 0)`), theme + ': stylesheet loaded');
    await waitFor("document.querySelectorAll('#containers-content tbody tr').length === 3", 'themed container readings');
    assert(await evaluate(`(() => {
      const cpu = PROCESS_COLUMNS.find(c => c.key === 'cpu_percent');
      const ram = PROCESS_COLUMNS.find(c => c.key === 'memory_rss');
      const probe = document.createElement('span');
      return [...document.querySelectorAll('#containers-content tbody tr')].every(tr => {
        const row = dataCache.containers.data.rows.find(r => r.container_id === tr.cells[0].title);
        if (!row || row.state !== 'running') return false;
        const process = {cpu_percent: row.cpu_percent, memory_info: {rss: row.memory_bytes}};
        return [cpu.color(process), ram.color(process)].every((color, i) => {
          if (!color) return !tr.cells[i + 2].style.color;
          probe.style.color = color;
          return getComputedStyle(tr.cells[i + 2]).color === probe.style.color;
        });
      });
    })()`), theme + ': container CPU and RAM match Processes colors');
    const source = fs.readFileSync(path.join(root, themePath), 'utf8');
    for (const token of ['--bg-card', '--text-primary', '--text-muted']) {
      const expected = source.match(new RegExp(token + ':\\s*([^;]+);'))[1].trim();
      assert.equal(await evaluate(`getCssColor(${JSON.stringify(token)})`), expected, theme + ': ' + token);
    }
    assert(await evaluate("charts.cpu.options.scales.y.ticks.color === getCssColor('--text-muted')"), theme + ': canvas uses theme colors');
    await evaluate("document.getElementById('theme-select').click()");
    await waitFor("document.querySelectorAll('.dropdown-picker-item').length > 1", 'theme picker');
    const listed = await evaluate("[...document.querySelectorAll('.dropdown-picker-item')].map(el => el.dataset.value)");
    assert.deepEqual([...listed].sort(), [...themes].sort(), theme + ': discover every shipped theme');
    await settle();
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.dropdown-picker-heading')].map(el => el.textContent)"),
      ['Everyday', 'Retro', 'Cinematic', 'Accessibility'], theme + ': theme groups');
    assert(await evaluate("[...document.querySelectorAll('.dropdown-picker-item')].every(el => el.querySelectorAll('.theme-swatch').length === 4)"), theme + ': palette samples');
    assert.equal(await evaluate("document.activeElement.dataset.value"), theme, theme + ': selected theme receives focus');
    if (theme === 'classic') {
      await press('ArrowDown');
      await press('ArrowUp');
      assert(await evaluate(`(() => {
        const style = getComputedStyle(document.activeElement);
        return document.activeElement.matches(':focus-visible') && style.outlineColor === 'rgb(255, 255, 255)' && style.backgroundColor === 'rgb(0, 0, 128)';
      })()`), 'Classic selected theme has a visible white keyboard focus ring on navy');
    }
    assert.equal(await evaluate("document.querySelectorAll('.dropdown-picker-item[aria-pressed=true]').length"), 1);
    await checkPickerBounds(theme);
    assert(await evaluate("document.querySelector('.dropdown-picker').scrollHeight <= document.querySelector('.dropdown-picker').clientHeight"), theme + ': desktop fits every theme without scrolling');
    await capture(theme + '-picker');
    await press('Home');
    assert.equal(await evaluate("document.activeElement.dataset.value"), 'default');
    await press('ArrowDown');
    assert.equal(await evaluate("document.activeElement.dataset.value"), 'light');
    await press('ArrowUp');
    assert.equal(await evaluate("document.activeElement.dataset.value"), 'default');
    await press('End');
    assert.equal(await evaluate("document.activeElement.dataset.value"), 'print');
    await press('Escape');
    assert(await evaluate("!document.querySelector('.dropdown-picker') && document.activeElement.id === 'theme-select' && document.activeElement.getAttribute('aria-expanded') === 'false'"), theme + ': Escape restores trigger focus');
    // Keep the open picker within the viewport when rotating a phone.
    await viewport(360, 740);
    await evaluate("document.getElementById('theme-select').click()");
    await waitFor("document.querySelector('.dropdown-picker') !== null", 'portrait picker');
    await settle();
    await checkPickerBounds(theme + ' portrait');
    // A landscape phone has less height than the theme list. Keyboard users
    // must still reach its final option without scrolling the whole page.
    await viewport(568, 320);
    await settle();
    await checkPickerBounds(theme + ' short screen');
    await press('End');
    assert(await evaluate(`(() => {
      const p = document.querySelector('.dropdown-picker'), r = p.getBoundingClientRect();
      const selected = document.activeElement.getBoundingClientRect();
      return p.scrollTop > 0 && selected.top >= r.top && selected.bottom <= r.bottom;
    })()`), theme + ': final option scrolls into view');
    await press('Escape');
    await viewport(1480, 1100);

    await evaluate("createHistoryCard('cpu')");
    await waitFor("historyCards.get('cpu')?.chart?.data.datasets.some(ds => ds.data.some(Number.isFinite))", 'history values');
    assert(await evaluate(`(() => {
      const card = historyCards.get('cpu').card;
      const add = getComputedStyle(card.querySelector('.history-add-view-btn'));
      const trace = getComputedStyle(card.querySelector('.trace-btn'));
      return ['backgroundColor', 'backgroundImage', 'color', 'borderColor', 'borderWidth', 'boxShadow']
        .every(property => add[property] === trace[property]);
    })()`), theme + ': Add view follows the history button styling');
    const focus = await evaluate(`(() => {
      const el = historyCards.get('cpu').card.querySelector('.history-range-input');
      el.focus(); const style = getComputedStyle(el);
      return { style: style.outlineStyle, width: parseFloat(style.outlineWidth) };
    })()`);
    assert(focus.style !== 'none' && focus.width >= 2, theme + ': visible input focus');
    await evaluate("document.activeElement.blur(); document.querySelector('.grid').prepend(historyCards.get('cpu').card); window.scrollTo(0, 0)");
    await settle();
    const desktop = await layout();
    await checkProcesses(theme + ' desktop');
    checkLayout(desktop, theme + ' desktop');
    await capture(theme + '-desktop');
    await viewport(420, 900);
    const narrow = await layout();
    checkLayout(narrow, theme + ' narrow');
    await capture(theme + '-narrow');
    // Cover a small phone and the tablet grid, not just a generous phone width.
    for (const [width, height] of [[360, 740], [768, 1024], [1024, 900]]) {
      await viewport(width, height);
      await checkProcesses(`${theme} ${width}px`);
      checkLayout(await layout(), `${theme} ${width}px`);
      if (width === 1024) {
        assert.equal(await evaluate("getComputedStyle(document.querySelector('.grid')).gridTemplateColumns.split(' ').length"), 2, theme + ': tablet caps columns at two');
        assert(await evaluate(`(() => {
          const grid = document.querySelector('.grid'), original = grid.style.getPropertyValue('--grid-columns');
          grid.style.setProperty('--grid-columns', '1');
          const count = getComputedStyle(grid).gridTemplateColumns.split(' ').length;
          grid.style.setProperty('--grid-columns', original);
          return count === 1;
        })()`), theme + ': tablet preserves a one-column preference');
      }
    }
    await viewport(420, 900);

    const states = await evaluate(`(() => {
      const card = document.querySelector('[data-card-id="system-info"]');
      const original = card.className;
      const result = {};
      // Disable transitions only on the probe so these are final computed styles.
      const transition = card.style.transition;
      card.style.transition = 'none';
      for (const state of ['', 'warning', 'critical', 'no-data']) {
        card.classList.remove('warning', 'critical', 'no-data');
        if (state) card.classList.add(state);
        const style = getComputedStyle(card);
        result[state || 'normal'] = [style.backgroundColor, style.borderColor, style.borderWidth, style.borderStyle];
      }
      card.className = original; card.style.transition = transition;
      return result;
    })()`);
    for (const state of ['warning', 'critical', 'no-data']) {
      assert.notDeepEqual(states[state], states.normal, theme + ': visible ' + state + ' state');
    }

    await media([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    assert.equal(await evaluate('motionEnabled()'), false, theme + ': reduced motion');
    assert.equal(await evaluate("getComputedStyle(document.querySelector('h1'), '::after').animationName"), 'none');
    await media([]);
    if (theme === 'print') assert.equal(await evaluate('motionEnabled()'), false, 'Print never interpolates');
    if (theme === 'classic') {
      assert(await evaluate(`(() => {
        const card = document.querySelector('[data-card-id="system-info"]');
        const frame = card.getBoundingClientRect();
        const title = card.querySelector('.card-header').getBoundingClientRect();
        const toolbar = card.querySelector('.card-toolbar').getBoundingClientRect();
        return toolbar.top >= frame.top + 3 && toolbar.left >= frame.left + 3
          && toolbar.right <= frame.right - 3 && toolbar.bottom <= title.top
          && title.left >= frame.left + 3 && title.right <= frame.right - 3;
      })()`), 'Classic control bar and title strip stay inside the frame, in that order');
      const classic = await evaluate(`(() => {
        const button = document.querySelector('.card-toolbar button'); button.focus();
        const ring = getComputedStyle(button).outlineColor;
        button.blur();
        return { ring, statusBackground: getComputedStyle(document.querySelector('.status')).backgroundColor };
      })()`);
      assert.equal(classic.ring, 'rgb(255, 255, 255)', 'Classic focus ring contrasts with the navy toolbar');
      assert.equal(classic.statusBackground, 'rgb(192, 192, 192)', 'Classic dark status text has a gray field');
    }
    if (theme === 'ripple') {
      assert(await evaluate("[...document.querySelectorAll('.card,.card-toolbar,.top-controls')].every(el => getComputedStyle(el).backdropFilter === 'none')"), 'Ripple avoids per-card and toolbar filters');
      await media([{ name: 'prefers-reduced-transparency', value: 'reduce' }]);
      assert.equal(await evaluate("getComputedStyle(document.querySelector('.card:not(.warning):not(.critical):not(.no-data)')).backgroundImage"), 'none');
      await evaluate("document.getElementById('theme-select').click()");
      await waitFor("document.querySelector('.dropdown-picker') !== null", 'opaque picker');
      assert.equal(await evaluate("getComputedStyle(document.querySelector('.dropdown-picker')).backdropFilter"), 'none');
      await closePicker();
      await media([]);
    }
    results.push({ theme, desktop, narrow, focus, states });
    console.log(`PASS ${theme}: charts, picker, focus, layout and motion`);
  }

  // Ctrl-click on the width toggle opens the card alone instead of toggling.
  activeTheme = 'single card';
  assert.equal(await evaluate(`(() => {
    const button = document.querySelector('[data-card-id="cpu"] .card-width-btn'), pressed = button.getAttribute('aria-pressed');
    const opened = []; const open = window.open; window.open = url => { opened.push(url); };
    button.dispatchEvent(new MouseEvent('click', { bubbles: true, ctrlKey: true }));
    button.dispatchEvent(new MouseEvent('auxclick', { bubbles: true, button: 1 }));
    window.open = open;
    return button.getAttribute('aria-pressed') === pressed ? opened.join(' ') : 'width toggled';
  })()`), '?card=cpu ?card=cpu', 'ctrl- and middle-click open the card alone and leave its width');
  const loads = pageLoads;
  await command('Page.navigate', { url: `http://127.0.0.1:${server.address().port}/?card=cpu` });
  await waitFor(() => pageLoads > loads, 'single-card document load');
  await waitFor("typeof charts === 'object' && !document.title.endsWith('Loading...')", 'single-card config');
  await viewport(1280, 800);
  const solo = await evaluate(`(() => {
    const shown = [...document.querySelectorAll('.grid > .card')].filter(card => card.offsetParent).map(cardKey);
    const saved = localStorage.getItem('cardWidths'); lsSet('cardWidths', '{"cpu":true}');
    const chart = document.querySelector('.solo-card .chart-container').getBoundingClientRect().height;
    return { shown, unsaved: localStorage.getItem('cardWidths') === saved, tall: chart > innerHeight * 0.6,
      layoutHidden: !document.getElementById('layout-controls').offsetParent, title: document.title };
  })()`);
  assert.deepEqual(solo.shown, ['cpu'], 'only the chosen card is shown');
  assert(solo.unsaved && solo.tall && solo.layoutHidden, 'single card saves nothing, fills the window, hides layout controls ' + JSON.stringify(solo));
  assert(solo.title.startsWith('CPU Usage — '), 'tab title names the card: ' + solo.title);
  console.log('PASS single card view');
  assert.deepEqual(errors, [], 'no browser runtime or console errors');
  console.log(`PASS all ${themes.length} themes`);
}

main().catch(async error => {
  console.error(`${activeTheme}:`, error);
  process.exitCode = 1;
  try { await capture?.(activeTheme + '-failure'); } catch { /* Browser may have exited. */ }
}).finally(() => {
  fs.writeFileSync(path.join(artifacts, 'results.json'), JSON.stringify({ results, errors }, null, 2));
  for (const { timer } of pending.values()) clearTimeout(timer);
  browser?.kill();
  server.close();
});
