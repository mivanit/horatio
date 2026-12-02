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

In the dashboard's `config.json` (all keys optional; restart after changes):

```json
"drive_presence": {
  "enabled": true,
  "include": ["serial:WD Elements:WX12345"],
  "exclude": ["model:Scratch*", "wwid:naa.example"],
  "critical": ["path:pci-0000:00:17.0-ata-*"],
  "bays": ["pci-0000:00:17.0-ata-3"]
}
```

A selector is an exact remembered hardware ID (`wwid:`, `serial:` or `udev:`),
or a glob on what udev reports: `path:` (`ID_PATH`, the port or bay), `bus:`
(`ata`, `nvme`, `scsi`, `usb`, ...) or `model:`. Find the values in
`/api/storage-health` → `physical_drives`: each connected drive's `path`, `bus`,
`removable` and `identity_candidates` (its hardware IDs). Drives that are being
watched are also in `drive_presence.drives`; ignored USB and removable drives are
only in `physical_drives`. Kernel names such as `sda` are never selectors; they
change between boots.

- **USB drives and removable media are ignored by default**: backup disks are
  unplugged on purpose. A USB enclosure is recognized by its bus or its path, even
  when it passes the disk's identity through. A drive whose bus is unknown is
  watched.
- `include` opts drives in, and wins over everything else: `"bus:usb"` watches
  all USB drives; an ID watches just that one.
- `exclude` stops watching matching drives (never learned, never missing).
- `critical` makes a matching drive's or bay's missing alarm critical instead of
  a warning.
- `bays` lists exact `ID_PATH` values of ports that must always hold a drive,
  whichever drive that is. Only an empty bay raises the bay alarm. Drives are
  also remembered by their own identity, wherever they are plugged in:
  - Moving a drive to another port alarms only the bay it left; the drive is
    still present.
  - Swapping in a new drive leaves the bay satisfied, but the old drive alarms
    as missing until you retire it.
  - Pulling a drive out raises both alarms.

  Bay alarms are not retirable; remove the bay from `bays` instead.

A device of size 0 (an empty card-reader slot, empty virtual media) is not a
drive and is skipped. Disabling, excluding or un-baying preserves expectations
and closes existing alarms with a policy-change event, not a recovery.
Re-enabling resumes the saved expectations. A USB drive learned by an earlier
version is now excluded by default; include it to keep watching it. `disk_io`
display filters do not change presence monitoring.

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

Alarms are cheap and configurable, so doubt stays local. A device that cannot be
identified uniquely raises the presence-coverage warning naming it (exclude it to
silence that), but other drives are still checked, and a remembered drive it
might be can alarm as missing. A drive whose own identity is duplicated by
another device or conflicts with what was recorded (a different WWID or serial)
is held unknown with that warning instead: neither missing nor recovered.
Duplicate identity evidence survives restarts, so one remaining duplicate cannot
silently stand in for the original drive. Retirement cannot resolve an identity
conflict while a drive is connected or its absence is uncertain.

An incomplete inventory holds every drive not seen in it, and every bay, unknown,
with the reason in the coverage warning. That covers an unreadable
`/sys/class/block`, and also a single device whose type cannot be read ("Cannot
classify device …"). Drives that were seen stay present. A held drive cannot be
retired. Once a complete scan shows no device that could be the drive, it is
missing, and an intentional removal can be retired.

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
