from __future__ import annotations

import json
import subprocess

from tests.support import ROOT


def test_drive_retirement_ui(node: str) -> None:
    source = (ROOT / "static/alarms.js").read_text()
    # Exercise the real shared eligibility and dialog functions with a small DOM.
    start = source.index("let alarmRetirementPopup = null;")
    end = source.index("function closeAlarmRetirement", start)
    script = (
        r"""
const assert = require('assert');
const vm = require('vm');
const fields = new Map();
const popup = {style: {}, setAttribute() {}, addEventListener() {}, querySelector(key) {
  if (!fields.has(key)) fields.set(key, {addEventListener() {}, focus() {}});
  return fields.get(key);
}};
const context = {document: {activeElement: null, createElement: () => popup,
  body: {appendChild() {}}, addEventListener() {}}, closeAlarmRetirement() {},
  submitAlarmRetirement() {}, setTimeout() {}};
vm.createContext(context);
"""
        + "vm.runInContext("
        + json.dumps(source[start:end])
        + r""", context);
const current = {retirement: {supported: true, password_configured: true}, sources: {dashboard: {status: 'ok'}}};
const drive = {source: 'dashboard', key: 'drive/' + 'a'.repeat(64) + '/missing',
  since: 1000, text: 'Drive missing', retirement: 'drive', kind: 'active'};
assert.equal(context.alarmAction(drive, current).label, 'Retire removed drive');
assert.equal(context.alarmAction(drive, current).action, 'retire');
assert.equal(context.alarmAction(drive, current, true).enabled, false);
current.retirement.password_configured = false;
assert.equal(context.alarmAction(drive, current).enabled, false);
current.retirement.password_configured = true;
assert.equal(context.alarmAction({...drive, cleared_at: 1100}, current).label, 'Close cleared alarm');
context.openAlarmRetirement(drive);
assert(popup.innerHTML.includes('Confirm that this drive was intentionally removed'));
assert.equal(popup.alarm.key, drive.key);
assert.equal(popup.action, 'retire');
"""
    )
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stdout + result.stderr
