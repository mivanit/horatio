# Missing-drive monitoring

The Python/Linux dashboard remembers whole drives with reliable hardware
identities and warns when they disappear, including drives outside a pool and
unmounted burn-in disks. It is on by default after installation or upgrade.
The first successful inventory establishes expectations; it does not import
drives from old history or SMART test records.

The dashboard uses kernel/udev metadata on its normal alarm-check cycle. It makes
no SMART requests and does not wake sleeping disks. It works independently of
the root SMART collector. A drive that is still connected but cannot answer
SMART remains present; its existing health alarms are separate.

## Configuration

In the dashboard's `config.json`:

```json
"drive_presence": {
  "enabled": true,
  "exclude": ["wwid:naa.example"]
}
```

Both settings are optional. Exclusions match exact remembered hardware IDs, not
device names, wildcards, or display aliases. Obtain real IDs from
`/api/storage-health` → `drive_presence.drives`. Use an exclusion for a drive that
is intentionally detached routinely. Restart the dashboard after changes.

Disabling or excluding monitoring preserves expectations and closes existing
presence alarms with a policy-change event. It does not record a recovery.
Re-enabling resumes the saved expectations. `disk_io` display filters do not
change presence monitoring.

## Missing, returned, and retired drives

A missing-drive warning identifies the drive, model, and last observed presence.
This is an observation time, not an exact unplug time. Warnings persist across
reboots and have no age-based expiry. A missing expected drive discovered after
boot can notify normally; there is no added boot quiet period.

Returning under a different device name still counts as the same drive when its
identity is trustworthy. Recovery uses the normal consecutive successful-check
rules. Configured alarm latching still applies. Closing a resolved alarm leaves
the expectation intact.

Use **Retire removed drive** in the alarm controls for an intentional permanent
removal. The settings password is required. Horatio checks that the same alarm
is still current and that the drive is reliably absent before removing its
expectation. The action is recorded in alarm history. A returned or uncertain
drive cannot be retired. If a retired drive later returns, it is learned again.

## Uncertain identity and saved state

An unreadable inventory, an unidentified device, or a duplicated identity is not
proof of absence or recovery. Horatio shows a presence-coverage warning and keeps
existing faults unresolved. Reliable positive matches still establish presence.
Duplicate identity evidence survives restarts so one remaining duplicate cannot
silently stand in for the original drive. If a complete scan shows no possible
matching device, intentional removal can still be retired.

Drive expectations share `logs/alarms-state.json` with alarm memory. Learning a
new expectation forces a save. A save failure appears in the alarm persistence
status; until it is resolved, new expectations may not survive a restart.

An invalid registry blocks drive-state changes rather than silently learning a
new baseline. Invalid JSON is preserved as evidence inside the blocked registry;
if the file cannot be read at all, Horatio refuses to overwrite it. Stop the
dashboard, preserve the damaged file, restore valid drive state from a backup or
repair the reported readability problem, and restart. Other alarm sources can
continue reporting in memory while drive monitoring is blocked. There is no
automatic reconstruction from SMART/history. Deliberately deleting all saved
state loses the baseline and is not equivalent to retiring individual drives.

This feature is not implemented by the Lua/OpenWrt backend.
