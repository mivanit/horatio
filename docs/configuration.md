# Configuration

The Python installer creates the per-machine, gitignored `config.json` from
[`config.example.json`](../config.example.json) and keeps it on subsequent installs.
Restart `horatio` after editing server settings; reload the page for display changes.
The [Lua backend](../lua/README.md) uses `www/config.json`; follow its instructions
for editing and restarting. Backend-specific settings are marked below.

**The dashboard serves `config.json` to every visitor. Put no passwords or tokens
in it, including in target URLs.** The root collector has its own configuration at
[`/etc/horatio/config.json`](../collector/README.md#config-etchoratioconfigjson).

## General settings

| Key | Meaning |
|---|---|
| `title`, `title_emoji` | Page title and heading. |
| `ping_targets` | `[{"address": "host"}]`, pinged every poll and recorded to history. |
| `hidden_cards` | Card ids hidden by default, e.g. `["swap", "gpu-mem"]`; see [choosing cards](#choosing-cards). |
| `card_order` | Host default card order, overridden by browser layout preferences; see [card ordering](card-order.md). |
| `drive_presence` | Python/Linux missing-drive monitoring, enabled by default; `include`/`exclude` by hardware ID, port, bus or model (USB and removable media opt-in), `critical` drives, watched `bays`, and retirement are described in [drive presence](drive-presence.md). |

Phone notifications are not set in `config.json`, because their topic name is a
secret. They go in `notify.json`; see [notifications](notifications.md).

## Service checks

Python backend only. `http_targets` is a list of `{name, url}` objects for the
Services card and its outage history. Absent or `[]` disables checks and hides the
card, which is the default.

A target is up when its request, after redirects, returns a status below 400.
An optional `"status": 401`, for example, requires that exact status instead.
`"insecure": true` skips the TLS certificate check for a self-signed certificate.
A failed request is repeated once after 2 seconds before it counts as down.
Down targets raise dashboard alarms by default (`"alarm": true`). Set
`"alarm": false` on a target to disable its alarms while keeping its checks,
Services card status and outage history.

| Key | Meaning | Default | Range |
|---|---|---|---|
| `services.check_interval` | Seconds between check rounds. | 60 | 10–3600 |
| `services.timeout` | Maximum total seconds for one request. | 5 | 1–30 |

Each round appends one line to `logs/services.jsonl`, which is never rotated or
deleted: about 0.1 MB a day per target at a 60-second interval.

To watch another Horatio, use its `/api/version`. A Horatio that is down checks
nothing, so its own downtime shows as “no checks”, not as an outage. Have two boxes
watch each other. See the [API reference](api.md) for current results and outage
history responses.

## Plugin cards

Python backend only. `plugin_cards` adds cards from your own scripts: each entry
names a script in `plugins/`, which Horatio runs on a schedule and whose JSON
output becomes one or more cards, with values, meters, charts, text rows, a
warning or critical level, optional history, and rows on the Alarms card.
Absent or `[]` adds none, which is the default. These have nothing to do with
Glances plugins.

```json
"plugin_cards": [
  {"id": "nas", "plugin": "examples/http-json.py", "title": "NAS", "interval": 30,
   "history": true, "options": {"url": "http://nas.lan:8080/api/status"}}
]
```

| Key | Meaning | Default | Range |
|---|---|---|---|
| `id` | Entry name: `[a-z0-9][a-z0-9_-]{0,31}`, unique. | required | |
| `plugin` | File name in `plugins/`, or `examples/<name>`. | required | |
| `title` | Title of a card that sets none. | the `id` | |
| `info` | Public Info-panel text for every card of this entry; overrides the script's (`""` hides help, omitted/`null` uses the script's). Plain text, cut to 600 characters. | none | |
| `interval` | Seconds between runs. | 60 | 10–86400 |
| `timeout` | Seconds a run may take. | 10 | 1–60 |
| `history` | Store the cards' values in the history file. | `false` | |
| `args` | Command-line arguments (a list of strings; no shell). | `[]` | |
| `options` | Any JSON object, passed to the script on stdin. | `{}` | |

A wrong entry stops the server at start with a message naming it. A missing or
failing script does not: its card shows the error, and `/api/plugin-cards` has a
failure report with the script's output. Like the rest of `config.json`, an entry is
served to every visitor: keep tokens in a file in `plugins/` that the script reads.
[plugins/README.md](../plugins/README.md) is the full contract: what a script
receives and prints, the widgets, debugging, and what a plugin may do.

## History

| Key | Meaning | Default |
|---|---|---|
| `history.record_interval` | Seconds between records. | 600 |
| `history.min_record_interval` | Python: minimum seconds between manual “record now” requests; `0` disables the limit. | 60 |
| `history.sample_duration`, `history.sample_count` | Python: average `sample_count` samples over `sample_duration` seconds per record. | 10 seconds, 5 samples |
| `history.max_gap_seconds` | Leave a gap in charts when records are further apart than this; `0` joins everything. | 3600 |
| `history.max_hours` | Python: largest history window any read serves, in hours. | 8760 |
| `history.max_read_mb` | Maximum history tail read per request, in MiB (a number; Python accepts 0.001–65536 and uses the default otherwise). Restart after changing. | Python: 192; Lua: 4 |
| `history.max_file_mb` | Lua: history file size that triggers archiving its older half. | 16 |
| `history.ping_enabled` | Python: ping the `ping_targets` during each record and store the results. | `true` |
| `history.processes_enabled`, `history.process_count` | Python: record processes, and how many top processes to select by CPU and by memory. | `false`, 10 |

The Lua backend uses one one-second sample and a fixed 60-second manual-record
limit; `sample_duration`, `sample_count`, and `min_record_interval` do not configure
those values. Its timer/cron scheduling is described in the
[Lua guide](../lua/README.md).

### Read limits and rotation

History is kept forever by design. There is no automatic deletion or expiry of
measurement, service-check, or alarm-event history. The limits below control
reads and compression, not retention; neither an age limit nor storage pressure
causes Horatio to purge old history. See the [retention policy](operations.md#logs-and-history).

On Python, `history.max_hours` accepts 0.1–8760 hours and clamps larger requests to
`/api/history`, `/api/history/field/<name>`, and `/text`. Lower it on a small box:
a year-long window parses up to `history.max_read_mb` of the history tail into memory.
Both backends accept a positive number of MiB, including fractions. A larger read
budget can cover more records but requires more memory to parse them. The default
is 192 MiB on Python (about a day on a busy box with a BMC) and 4 MiB on Lua; neither guarantees a fixed duration, since
record sizes and recording intervals vary. For example, `"max_read_mb": 32` inside
the `history` object sets a 32 MiB budget after restarting Horatio.

On Lua, once `logs/history.jsonl` exceeds `history.max_file_mb`, its older half is
gzipped beside it and the live file retains its newest half. The default 16 MiB
holds some months of records. Rotation runs in a background process so a large
file cannot time out a request. It needs free space for both the compressed
archive and retained half, and never deletes history. Failures are logged to
syslog and retried after the next record. History requests read at most the newest
`history.max_read_mb` and report `truncated` when the requested range does not fit.

For log locations and restoring combined histories, see
[operations](operations.md#merging-history).

### Process history

With `history.processes_enabled`, each Python history record includes the top
`process_count` processes by CPU and by memory, plus any holding GPU memory.
Rows always have `pid` and `name`; when known and non-zero, they also include
`ppid`, `create_time`, `user`, `status`, `threads`, `cpu_percent`, `rss_mb`,
`disk_read_kbps`, `disk_write_kbps`, `gpu_mem_mib` with `gpus`, and
`gpu_util_percent`.

Process rows increase record size, so the configured history read budget covers
a shorter time window. Process data is retrieved separately through the
[history field API](api.md).

### Runtime recording settings

On Python, recording settings can also be changed from the page with the dashboard
password. Those changes revert to `config.json` on restart. Lua does not support
runtime settings changes; edit `www/config.json` and restart its service.

## Card thresholds

### Filesystem alarms

Python backend only; Lua ignores `filesystem_alarms`. Python checks non-ZFS
filesystem capacity and inode usage independently of the card's
`thresholds.disk_percent` colour setting. Both default to warning at 85% and
critical at 95%; configure them with:

```json
"filesystem_alarms": {
  "capacity": { "warning_percent": 85, "critical_percent": 95, "clear_margin_percent": 5 },
  "inodes": { "warning_percent": 85, "critical_percent": 95, "clear_margin_percent": 5 }
}
```

Limits require `0 < warning < critical <= 100`. A raised alarm holds until the
reading drops `clear_margin_percent` (default 5, `0 <= margin < warning`) below
its threshold: with the defaults, a warning clears below 80% and a critical alarm
falls back to warning below 90%. A filesystem hovering at 85% is one alarm, not
one per crossing. While a reading is held below its threshold, the alarm text says
where it clears (a warning) or drops to warning (a critical alarm). `0` clears at
the threshold. Checks use the configured
filesystem selection. Unknown readings or a failed collection do not clear a
previous fault. ZFS datasets are excluded; pools retain their existing ZFS rules.
These alarms use source `dashboard`, keys `filesystem/<filesystem id>/capacity`
and `filesystem/<filesystem id>/inodes`, and the existing alarm history/lifecycle.
A filesystem without a `/dev/disk/by-uuid` alias has an ID that changes on every
boot; its keys use `mount:<mount point>` in place of the ID, so its alarm
survives a reboot.

A root collector that is installed but not reporting (no snapshot, stale or
unreadable) raises a critical `collector/state` or `collector/sensors` alarm, sent
to the phone even when already broken at startup. A freshly installed collector
is given until its stale limit for its first snapshot; an uninstalled one clears.

If the checks themselves fail, a critical alarm `filesystem/checks` ("Filesystem
capacity checks failing") is raised: at once for data nothing expected, such as a
disk or mount in an odd state, and after three failed passes (about 90 seconds)
when Glances cannot be reached or answers with an HTTP error. Earlier filesystem alarms are held, not cleared,
and three consecutive successful tracker checks clear the check-failure alarm.

Local filesystem collection has a 10-second deadline. When the alarm tracker
encounters a timeout, it raises the critical check-failure alarm without a grace
period, including a notification when configured, even on startup. Live reads
and recording use the same bounded worker; their timeouts do not independently
raise alarms. A persistent stall is detected on the next tracker pass, while one
that recovers between checks may not produce an alarm. A stuck
filesystem therefore does not exhaust the shared worker threads or indefinitely
block other alarm updates. No new filesystem worker starts until the old one
returns; missing observations stay unavailable. Excluded filesystems are filtered
before inode collection. Horatio reports the failure; it does not repair or unmount
the filesystem.

### Alarm lifecycle

Python backend only; Lua has no alarms and ignores `alarm_latch`.
`alarm_latch` defaults to `[]`. Each entry is `source:keyglob`, using
shell-style globs against alarm keys. Supported sources are `state`, `sensors`,
`dashboard`, `plugin_cards` and `containers`. For example:

```json
"alarm_latch": ["plugin_cards:card/nas.*", "state:smart/*"]
```

A matching fault that passes its normal clearing checks is recorded as cleared
but stays visible as **Cleared, not closed** until closed with the settings
password. Returning faults reopen the occurrence. Unknown readings remain held,
not resolved. A resolved latch does not age out; removing a pattern does not
silently close existing latches. History is permanent. Restart after config edits.

`alarm_held_expire_days` controls how long an unchecked alarm remains a current
concern: 30 days by default, a positive number of days (up to 36500), or `null`
to disable automatic expiry. At least three unchecked observations are still
required. A successful check resets the unchecked period. Active detected faults
and resolved latches do not expire under this setting. Expiry records **expired
without re-check**, never recovery. Manual closure remains available. No event
or measurement history is deleted; the journal's observation window is unchanged.

### Display thresholds

`thresholds.*_percent`, `thresholds.temp_celsius`, `thresholds.network_mbps`,
`thresholds.disk_io_mbps`, and `thresholds.ping_ms` control orange-card warnings.
The [example config](../config.example.json) lists the defaults.

For the segmented power bar:

| Key | Meaning |
|---|---|
| `thresholds.power_psu_watts` | Rating shown as a dashed marker, used to show the selected measured total as a percentage and warn near capacity; absent means no PSU warning. |
| `thresholds.power_max_watts` | Bar scale in watts; defaults to 110% of the largest of the PSU rating, displayed power, and 50 W. The scale expands to fit larger readings. |
| `thresholds.power_warn_fraction` | Orange threshold as a fraction of the PSU rating. |

The default power card shows a segmented bar and legend. Info lists all readings
and their configuration selectors. The bar includes CPU packages, discrete GPUs
and separate RAPL DRAM (system RAM) readings. Core/uncore counters overlap CPU
package power and are not added. A whole-machine meter remains authoritative
(BMC preferred): adding RAM segments reduces Other, not the measured total.
Without that meter, the headline shows `≥` the known component subtotal, or
**Total unavailable** when no components are known. The PSU warning uses the same
selected components. Inconsistent components exceeding a measured total cause
the bar to show that total alone.

`power_components` has optional `include` and `exclude` lists, both empty by
default; any other key stops the server at startup:

```json
"power_components": {
  "include": ["hwmon:Peripheral Power"],
  "exclude": ["rapl:DRAM 0"]
}
```

Entries match exact `source:original label` strings or the source/locator selector
shown in Info. They do not use display aliases or boot-specific IDs. Exclusion
wins; recognized duplicate meters for a CPU, RAM domain or GPU still count only
once, using the largest reading. Include a custom meter only when it measures
an independent component; exclude overlapping defaults if necessary. Whole-machine
and PSU-input meters cannot be included as components. These settings affect the
bar, legend, lower bound and warning together. They never remove individual readings
from Info or history, or rewrite historical measurements.
Reload the dashboard after changing `power_components`.


## Sensors

### Voltage display

Dashboard `config.json` supports display-only voltage selection and labels:

```json
"voltage": {
  "include": ["ipmi:*", "Vcore", "+12V"],
  "exclude": ["Aux input"],
  "labels": {"ipmi:10.1:60h": "PSU input"}
}
```

Rules match a channel's `selector` or original label (or its normalized ID),
case-sensitively. BMC selectors are `ipmi:<entity>:<sensor-number>` (for
example `ipmi:10.1:60h`); hwmon selectors are the hwmon `id`, so hwmon channels
are usually easiest to match by label.
`*` matches any text and `?` one character; other characters are literal.
Omitting `include` shows all channels; `include: []` shows none. Exclusions win.
The first matching label wins and overrides `sensor_labels` for voltage; labels
do not rename legacy history series (including OpenWrt history), though include
and exclude still apply. The section is checked at startup like `filesystems`: a
wrong type or unknown key stops the server with a message naming it. Rule changes
apply to the live card and history charts after a page reload; they do not
change recorded data, polling, or alarms. Use actual selectors from the API or
reading hover details instead of the illustrative selector above.

Discrete status flags (power-good and similar, reading "State Asserted" or
"State Deasserted") are grouped into one count and are not written to history,
since they never carry a number. A numeric sensor without a reading still
appears individually as unavailable. IPMI's generic digital state distinguishes
asserted from deasserted, not healthy from faulty (see the
[IPMI generic event table](https://www.intel.com/content/dam/www/public/us/en/documents/product-briefs/platform-event-trap.pdf#page=11)),
so only power-good flags are judged, by the collector setting
`power_good_fault_state`. Per-table polling and that setting belong in the
separate collector config `/etc/horatio/config.json`; see
[collector configuration](../collector/README.md#config-etchoratioconfigjson).

### Labels and temperature limits

`sensor_labels` gives display names to temperature, fan, and power sensors, for
example `{"loc1": "I350 NIC"}`. Python accepts the normalized measurement ID,
the hwmon `id` selector returned by `/api/4/sensors`, or the original label.
Prefer an ID to distinguish equal names. New temperature, fan and power history
stores source-qualified IDs and `sensor_meta` descriptors; display aliases never
change identity. Old history remains readable. Lua temperature history adds physical
identity to the sensor name where available; display aliases still use the name.
`temp_labels` is the older
setting and is still read; `sensor_labels` wins where both name a sensor.

New sensor records include their identity-to-label metadata, so history can be drawn
before the first live poll and after hardware disappears. An older fan ID without
metadata uses its configured alias, or a label derived from its chip, channel and
controller. When a name-based series has an identified counterpart in the same
metric and selected window, the old series keeps its raw name. Live inventory and
other metrics never determine whether a history series is legacy.

Known labels do not gain path suffixes merely because they are equal. Their
readings and visibility remain separate; duplicate fan names and history labels
show identity details in tooltips. Generated summaries (`Max` and core/fan bands)
cannot overwrite real sensors with those names, and percentage
fans remain separate from RPM readings. No history records are renamed or merged.

A chart remembers hidden lines only while their series remain in its selected
range. A series that leaves the range returns visible; an empty range resets all
selections. This is an accepted limit: retaining selections for absent series
would add separate state and rules for its lifetime and reset behavior.

`temp_thresholds` sets individual limits in °C for sensors that run hot by design,
for example `{"I350 NIC": 95}`. Use the sensor's own name or its
`sensor_labels`/`temp_labels` name, normalized ID, or hwmon selector; the card's short forms “Pkg”, “NVMe”, and “Cores”
are not names. The sensor turns orange at this limit instead of its source's limit
or `thresholds.temp_celsius`.

Physical Drives uses the same SMART temperature warning limit and configured
override as Temperatures: normally 5°C below the reported drive trip limit, or
50°C when no limit is reported. The physical card marks readings at that warning
limit; this does not change the collector's hardware-alarm policy.

In Python's `/text`, the Temperatures line's `max` is coloured by the sensor nearest
its own limit, and a GPU row's temperature by `GPU N`'s limit. The history `MaxT`
row still uses `thresholds.temp_celsius`.

GPU fans report a percentage, not RPM. The Fans card draws them as bars against a
second, 0–100% axis. Their history appears as dashed lines against a percentage
axis inside the plot. New records identify units through `sensor_meta.fans`;
older `gpu_fans` records remain supported.

### Fan rules

Python backend only. `fans` contains rules keyed by a stable fan `id` from
`/api/4/sensors` (for example `@platform/nct6775.656/nct6775/fan1`), or by a
`sensor_labels` alias for that id, plus a `default` rule. Rules merge
default → alias → id, identically when a fan is present or missing. The server
reads them at startup.

- Below `min_rpm` is an alarm; `"on_low": "note"` makes it a note.
- `"min_rpm": null` disables an inherited minimum.
- `hide_if_zero` defaults to true. It hides a zero reading only if the fan has no
  minimum and has not been seen turning since the server started. This memory is
  not persisted: a fan without a minimum that stopped before a restart is hidden
  again afterwards. To keep zero-RPM fans visible, set
  `"fans": {"default": {"hide_if_zero": false}}`. Give important fans a positive
  `min_rpm`: they are never hidden by this rule and alarm when they stop, unless
  configured with `"on_low": "note"`.

Desktop boards report unused fan headers as 0 RPM indefinitely. Hiding those
headers by default keeps the fan display useful; minimum-speed rules distinguish
important stopped fans from unused headers.

An explicitly ruled missing fan keeps its alarm. Unreadable fans covered only by
the default rule remain unchecked in alarm history. Old Linux display-name rules
must be updated to ids: ordinal names can move to another device and are never
silently reassigned. Without a stable physical path, the reading stays visible
with a setup note. Current low readings still evaluate default and matching
label/alias rules, but their alarms cannot be tracked across observations.

Current fan charts prefer configured aliases, then the sensor's original label.
History uses the simple label rules above. This never combines separate history keys.
An upgrade can therefore leave old and new records with different names or
separate lines; see [history identities across upgrades](operations.md#history-identities-across-upgrades).

Alarm raising is deliberately immediate, while clearing requires three clean
observations. Readings repeatedly crossing a limit can still produce repeated
alarm events; see [alarm behavior and threshold tuning](operations.md#alarms).

The live core-temperature band keeps the actual minimum/maximum range, while
its colour follows the core in the most severe state against its own limits.
A cooler core can therefore trigger the warning. A configured temperature limit
of zero is valid in both dashboard and text output.

### Hidden sensors

Python backend only. `sensor_hide` lists regular expressions for sensors to leave
out everywhere: cards, history, and fan rules. They match from the start of a
sensor's own name, stable fan id, or `sensor_labels` name, for example
`["unknown.*", "nouveau"]`. Use stable fan ids or aliases of ids to keep exclusions
effective after a device disappears.

The list is empty by default. Glances' `hide=unknown.*` was never in effect because
Horatio ran Glances without a config file. The server reads `sensor_hide` at startup.

## ZFS

Python backend only. `zfs_pools` names pools that must exist; each missing pool is
an alarm. Pools are also expected once seen (remembered in `logs/zfs-pools.json`),
or when a disk's label says `zfs_member`.

`zfs_scrub_max_days` sets the oldest a finished scrub may be. The default is 38 days:
Ubuntu scrubs on the second Sunday of each month, up to 35 days apart. Read-only
`zpool status` needs no root where `/dev/zfs` is mode 0666, as with zfsutils-linux's
udev rule. The server reads both settings at startup.

## Disk I/O accounting

The Python dashboard and recorder measure **host-visible whole-device activity**,
including unmounted disks and ZFS members. Inventory comes from `/sys/class/block`;
partitions, software RAID/device-mapper layers, other stacked devices, optical
and loop/RAM devices are excluded. A VM's virtual hardware disks count as devices
visible to that guest. This is not filesystem or pool throughput: a mirror write
counts once per physical member. Mount display filters do not affect these totals.

Discovery is automatic. Optional `disk_io` settings select whole devices and rename
labels; restart the server after changing them:

```json
"disk_io": {
  "include": ["*"],
  "exclude": [],
  "labels": {"sda": "System disk"}
}
```

`include` and `exclude` accept shell-style patterns matching the device name or
`id` reported by `/api/disk-io`; exclusion wins. Empty `include` selects nothing.
`labels` maps an exact device name or ID to a label (ID wins). Selecting a partition
or logical RAID layer cannot add it to this accounting layer. An unmatched include
pattern is reported as an issue. Labels affect presentation, not series identity.
Prefer an ID for overrides that should survive kernel device renumbering.

IDs use a unique WWID or model/serial where available (a VM's virtio disk uses
the serial set for it), then udev's model_serial
for the device (`/run/udev/data`; many SATA SSDs have no WWID, and sysfs shows no
serial for SATA disks). That covers disks in USB enclosures that pass the disk's
own identity through, which udev reports as `ata`. It is not used when udev only
has the USB bridge's serial (`ID_BUS=usb`), which stays with the enclosure when
the disk is swapped, or when the drive reports a blank serial and udev has only
its model. If those are missing or ambiguous, an explicitly
boot-scoped ID prevents joining unrelated disks across
boots; such devices start a new history series after reboot. Unusual multipath
and hardware RAID topologies still need validation; devices behind a hardware RAID
controller are only visible at the level the controller exposes to the OS.

Missing readings or uncertain classification make the affected total unavailable,
while known per-device rates remain visible. Zero means a measured idle device.
The API provides a separate known subtotal and completeness flags. History records
carry `accounting_basis: "whole_devices_v1"`, device identities, and sample coverage;
statistics use complete observations only, summing devices within each observation.
A device-set change during a burst leaves that burst's total unavailable.

Old history is kept unchanged forever. Records without the accounting marker retain
the legacy mount-selected meaning (or its old count-all fallback); missing past ZFS I/O
cannot be reconstructed. History charts separate legacy/device series and leave a
break when the total's accounting basis or device selection changes. Tooltips name
that basis and show coverage. Physical Drives and Filesystems have separate cards and histories. ZFS dataset
speeds use independent objset counters where available; other filesystems
report unsupported speeds. Pool capacity is shown separately in ZFS Pools.

Physical Drives also shows the fill and used/size GiB of each filesystem or pool
associated with a device. Its History field selector offers associated usage,
size and fill, alongside hardware capacity, temperature, tests and device I/O.
Associated series keep one identity per device/resource pair; hardware fields
keep one per device. Pool fill is logical allocated/size, not bytes written to
mirror copies. Two mirror partitions on one disk show the pool once. Never sum
these repeated resource measurements across drives. Physical allocation accounting
is deferred. Last known associations and available capacity readings remain
visible when the collector is stale or the drive is no longer independently
identified. The live bars say **(unverified)** when the association is not
current and **(stale)** when only the capacity reading is old; history uses
dashed segments and hover notes explaining which.
SMART failure alone does not mark capacity uncertain. Missing values are never
invented, and one pool's capacity failure does not hide another pool's readings.
Failed refreshes retain the last known drive, filesystem and pool capacity with
an explicit warning; they do not reset the successful-fetch timestamp. A successful
refresh replaces the old readings and clears that warning.

**Filesystems / Datasets** history combines mounted filesystems and independently
collected ZFS datasets, including unmounted datasets. Used GiB includes ZFS children
and snapshots where recorded; reported used/referenced and snapshot-used GiB remain
separately selectable. Dataset fields use dataset names and GUIDs; filesystem
fields keep mount labels. Shared available space is not a quota. Parent and child
usage overlaps and must not be summed. **ZFS Pools** remains a separate view.
Both views retain capacity values present in stale records, using the same dashed
lines, triangle points and hover notes as Physical Drives. A fresh filesystem
reading is not marked stale just because its separate dataset observation is old.
No values are filled into missing records, and snapshot-age history keeps its
existing freshness rules.
Removing ZFS does not disable access to its recorded history or the dataset
snapshot field. Show All skips ZFS views when no ZFS is currently present; they
can still be opened manually or restored from saved views.

Existing reported/reference fields and IDs retain their meaning; legacy records
keep their labelled reported-usage curves. Unknown newer quantities remain gaps.
The identity cache retains the last successful dataset listing during failures,
but does not supply stale usage or persist unknown identities across restarts.

## Network accounting

The Python dashboard and recorder report **traffic entering or leaving the
machine**: the sum of its hardware network interfaces. Bridges, veths, tunnels,
bonds and VLANs carry bytes a hardware interface has already counted, so they are
left out of the total. Without this, an upload forwarded into a Docker container
appears once as "in" on the network card and twice more as "out" on the bridge
and the veth. Hardware is decided from `/sys/class/net`: an interface that does
not resolve under `devices/virtual/net`. A VM's virtual network card counts as
hardware for that guest.

Every interface except `lo` keeps its own in/out rates on the **Network
Interfaces** card and in history, marked "(not in total)" when it is not counted.

Discovery is automatic. Optional `network_io` settings change the selection and
rename labels; restart the server after changing them:

```json
"network_io": {
  "include": ["eth0", "ppp0"],
  "exclude": [],
  "labels": {"eth0": "LAN"},
  "hide": ["veth*"]
}
```

`include` and `exclude` accept shell-style patterns matching interface names;
exclusion wins. **A given `include` replaces the automatic choice** and may name any
interface, hardware or not, so `["*"]` counts everything again. Leave `include` out
to keep hardware-only counting and use `exclude` to drop one interface from it,
for example a hardware interface that only repeats another's traffic. `labels`
maps an exact interface name to a label. An excluded interface stays visible on
the Network Interfaces card.

`hide` lists patterns (`*` and `?`) of interfaces to leave off the Network
Interfaces card and its history chart; by default every interface is shown. It is
display only: hidden interfaces are still measured and recorded, a hidden
interface that is counted stays in the total, and removing the pattern shows its
past history again. The page reads it on load.

If no interface is selected (no hardware interface is visible, as inside a
container, or `include` matches nothing), the total is unavailable and the
reason is shown; Horatio does not fall back to adding every interface. A missing
reading on a counted interface makes that sample's total unavailable, not smaller.

History records carry `accounting_basis: "physical_interfaces_v1"` and the
per-interface rates. Old history is kept unchanged: records without the marker
hold the earlier sum of every interface except loopback. The Network history
chart leaves a break where the basis or the counted interfaces change, and its
tooltip names what each total covers.

### Lua backend

The Lua backend counts **the interface holding the default route**, which on a
router is the WAN port: the total is traffic to and from the internet. A router
forwards, so adding every interface counted a download where it arrived, again on
the bridge, and again on the radio or LAN port it left through; a switch's CPU
port also repeats its LAN ports. The route comes from `/proc/net/route` (IPv4,
main table, lowest metric). Its records carry
`accounting_basis: "default_route_v1"`.

`network_io` works the same way, with patterns limited to `*` and `?`: a given
`include` replaces the default-route choice. Set it when:

- the uplink is IPv6-only, since no IPv4 default route exists;
- more than one interface carries internet traffic. Only the lowest-metric
  default route counts, so a full-tunnel VPN (`wg0` or `tun0` with a lower
  metric) is counted instead of the WAN, and dual-WAN or mwan3 counts one uplink;
  list the interfaces you want in `include`;
- the uplink is PPPoE or a VLAN and flow offloading (software or hardware) is
  on. The default-route interface is then a sub-interface whose counters miss
  offloaded traffic; name the physical port instead;
- the total should cover something else, such as the LAN bridge.

Without a default route and without `include`, the total is unavailable; while an
uplink is down, that is a gap, not zero. Live rates from this backend have a
resolution of 0.01 MB/s.

## Filesystems, pools, and self-test evidence

The **Physical Drives** card shows hardware size, health, membership and physical
activity, plus labelled fill bars for each associated filesystem or pool. These
show the resource's fill, not an estimate of the disk's physical allocation.
The **Filesystems** card shows space reachable at each mount, with bind aliases
collapsed by resource identity, not by equal usage measurements. `filesystems`
accepts `include`, `exclude`, and `labels` like `disk_io`; selectors match filesystem
IDs, source names (including ZFS dataset names), or mount paths. Defaults discover
all visible filesystems. Changes require a server restart. The two selections are
independent. UUIDs and ZFS GUIDs preserve identity across mount renames; unknown
identities are explicitly boot-scoped. Btrfs subvolumes remain separate.

ZFS filesystem rows show **referenced bytes and available bytes**, not a fabricated
pool-size denominator. Available space is shared and must not be summed across
datasets. Pool allocated/free/size and utilization belong to **ZFS Pools**. These
read-only queries work with tabular `zpool list` / `zfs list`, including versions
without JSON pool health. They use the service's existing privileges; unreadable
capacity and snapshot evidence are visible, not interpreted as healthy or empty.

ZFS dataset I/O uses `/proc/spl/kstat/zfs/*/objset-*` byte counters, when exposed.
It measures the dataset operations counted by OpenZFS, not physical pool traffic;
caching, compression, redundancy and maintenance traffic can make the two differ.
The first sample, counter reset, absent kstat or stale observation leaves a gap.
Other filesystem types have no independent rate provider here: the API marks their
I/O unsupported, and the card omits unknown rates.
Filesystem rates follow the filesystem polling interval, not the fast disk poll.

Pool capacity defaults to a warning at **80%** and critical at **90%**:

```json
"zfs_storage": {
  "capacity": { "warning_percent": 80, "critical_percent": 90 },
  "snapshots": {
    "tank/library": {
      "max_age_hours": 2,
      "grace_minutes": 15,
      "pattern": "autosnap_*"
    }
  }
}
```

Snapshot rules are opt-in and machine-specific, for ZFS filesystems or volumes.
The pattern matches the snapshot
name after `@`; only snapshots of the exact configured dataset count, not its
children. The newest matching creation time is compared with age plus grace.
Missing datasets/snapshots, overdue snapshots, future/invalid timestamps and command
failures are distinct. Unreadable evidence does not clear a previous freshness
alarm. A snapshot's existence does not establish successful backup or restoreability.
Choose a pattern after checking the snapshot names your scheduler actually uses;
no host-specific paths or Sanoid naming rules are hardcoded.

The root collector **only reads SMART evidence**; Horatio never starts a test.
It reports the latest test, latest long-test attempt and latest successful long test
separately for ATA, NVMe and SCSI. Aborted, failed and short tests do not reset the
successful-long-test age. Upgrade the installed collector to get these fields.
For ATA drives, the current execution status supplies the running-test indication;
historical log entries are the fallback when that status is unavailable.

```json
"smart_selftests": { "max_days": 8, "drives": { "DRIVE_SERIAL": 14 } }
```

This setting belongs in the collector's `/etc/horatio/config.json` (as with SMART
baselines). The default is eight days: a weekly smartd schedule plus a day's slack,
since a weekly test that finishes later than the week before would otherwise be
overdue for those hours. Overrides use serial numbers. SMART logs
usually provide powered hours, **not calendar completion dates**. Horatio records
those hours and the observation time, reports age as a lower bound in powered days,
and flags overdue when that lower bound exceeds the configured age. A smaller
powered age does not prove a recent calendar date. `completed_at` remains null;
no dates are invented. Successful results are retained in the collector snapshot
by unambiguous serial/model/protocol identity, even across standby or log rollover.
A later readable power-on counter can establish age from that retained result.
Without observed success, or with ambiguous or reset clocks, age stays unknown.
A drive whose readable log holds no successful long test (only short tests, say)
gets an info note, "no successful long test on record", so the unknown age is
visible; it does not alarm.
ATA and SCSI self-test logs store a test's power-on hours in 16 bits. Past 65,535
hours (about 7.5 years) an ATA log keeps counting from 0 again and Horatio adds the
missing 65,536; a SCSI log stores 65535 for every later test. A logged 65535 is
therefore treated as unknown, with a note on the drive.
SCSI's absent entries do not establish that no tests ever ran. NVMe failures are
parsed even when smartctl does not set the ATA self-test error exit bit.

Set `smart_selftests` to `null`, `false`, or `0` to disable overdue warnings on
all drives. The same values work for `max_days` and individual serial overrides:
`{"max_days": 8, "drives": {"DRIVE_SERIAL": null}}` disables only that drive's
overdue warning. A positive serial override can enable the warning when
`max_days` is disabled. Disabling deliberately clears an existing overdue
finding; test results, successful-test ages, and self-test failure alarms are
still reported. Horatio never schedules or starts tests.

Sleeping drives show **asleep**; badge hover and the card's Info show the last
SMART health verdict and its original read time. Old temperature is hidden, and
old running/overdue tests are labelled as last observed. Retention requires the
same boot and kernel disk instance, so a newly discovered sleeping drive may
have no previous reading. Alarms stay held while asleep, including after a
restart; closing a held alarm does not cause retained evidence to reopen it.
Physical Drives history also offers start/stop, power-cycle and head-load counts
where the drive reports them. Sleeping or stale observations leave gaps in these
counter charts rather than inventing new readings. No drive queries were added.

Physical metadata/test evidence, filesystem space/rates, pool capacity and selected
snapshot ages are recorded in separate history fields. Existing history is retained
forever and remains readable; legacy mount-keyed filesystem series are labeled
legacy and do not join new resource IDs. Cached pool checks count once toward alarm
recovery, not once per dashboard refresh.

Protocol references: [OpenZFS list output](https://openzfs.github.io/openzfs-docs/man/master/8/zfs-list.8.html),
[OpenZFS dataset counters](https://github.com/openzfs/zfs/blob/master/module/zfs/dataset_kstats.c),
and smartmontools' [ATA](https://www.smartmontools.org/static/doxygen/ataprint_8cpp_source.html),
[NVMe](https://www.smartmontools.org/static/doxygen/nvmeprint_8cpp_source.html) and
[SCSI](https://www.smartmontools.org/static/doxygen/scsiprint_8cpp_source.html) JSON producers (SVN r5716).

## Rate caps

`limits.network_mbps` and `limits.disk_io_mbps` are ceilings in **MB/s** for each
network interface and each drive. Defaults are 1250 (10 Gbit/s) and 15000,
respectively. They guard against occasional absurd Glances rates. A sample above
its cap counts as the cap, so a spike is shortened, not removed.

Totals are sums of the capped interfaces or drives and are not capped themselves.
Which interfaces the network total adds is described under
[network accounting](#network-accounting). Caps apply
to live cards and to Python history and `/text`; they do not alter raw
`/api/4/*` endpoints or Lua history.

A Python record that hit a cap lists it under `rate_capped`: `metric`, `interface`
or `device` plus `drive`, `samples` of `of`, `raw_max`, and `cap`. The server also
logs it. Each record notes the caps it was taken under in `rate_caps`.

The Python server reads limits at startup; restart after changing them. The page
reads them on load. Records without `rate_caps` (recorded before caps existed) are
clamped when read. Records with it are served as recorded, so a changed cap applies
to new records only.

## Browser settings and themes

Poll interval, chart length, grid columns, card order, card visibility, and theme
live in the browser.

### Choosing cards

Every card has an **×** in its header, beside the history button, that hides it.
**Cards** in the toolbar lists the cards with a checkbox each, to show or hide any
of them; cards this host cannot provide are not listed.

`hidden_cards` in `config.json` sets the default for every browser: a list of card
ids, empty by default. An id is the card's `data-card-id` in `index.html`, such as
`cpu-cores`, `disk-drives` (Device Activity), `drive-health` (Physical Drives),
`network-interfaces`, `swap`, `gpu-mem` or `ip-info`; unknown ids are
ignored. The browser remembers only the cards changed there, so a card you have
not touched keeps following the config. **Reset Layout** forgets the browser's
choices and returns to the config's defaults.

Hiding is display only. A hidden card's data is still collected and recorded, its
history is unaffected, and it is left out of the connection status.

A plugin card's id is `plugin-<entry>.<card>` (for example `plugin-nas.queue`), and
a plugin entry that has not run yet shows as `plugin-<entry>`.

The default order is ordinary built-in cards, Alarms, Processes, custom plugin
cards, then history cards. Existing saved arrangements take precedence; use
**Reset Layout** to restore defaults. It also closes open history cards.

Each card has a controls row: drag dots, History (when available), close, and
Info (when there is an explanation) and a full-width toggle on the left; time
since the last successful refresh and Refresh on the right (plugin cards have no
Refresh: the page cannot make a script run sooner). Ages are coarse: "<10s ago",
then 10-second steps ("20s ago"), then whole minutes and hours. Width choices are
remembered per card in this browser; Reset Layout restores the defaults. Alarms
is full width by default.

Ctrl-click (cmd-click on a Mac) or middle-click the full-width toggle to open
that card alone in a new tab, at `/?card=<id>` (history views use
`history:<view>`, for example `/?card=history:cpu`). Its charts grow taller and
the layout controls are gone. That tab saves nothing to the browser, so the full
dashboard keeps its layout. Live data polls the same as the full dashboard; only
the chosen history view loads history. A history link works in any browser,
with default settings where that view was never saved.

The browser also remembers its open history cards (range, unit, mode, min/max and
place among the cards), which ⓘ panels, drive test details and folded Alarms
sections are open, the CPU Cores order and the process table's sort. Reset Layout
returns all of these, and Columns, to the defaults and closes the history cards. History trace
selections (legend clicks) are not saved. Cards in the same grid row share a height.
The title and current values occupy the row beneath it. Source snapshot ages
remain separate from refresh age. Info contains explanations.

Use **+ view** on a history card to open another view beside it in the card order.
Choose another measurement, or the same one to compare time ranges. The new view
copies the source's range and width; each view has its own measurement, range,
trace selection, refresh and close controls. Views stack on phones. The browser
remembers each view separately, including its position, width and Info panel;
existing saved history layouts keep their settings when upgraded.

**H** opens a history view or focuses an existing one for that card. **Show All**
opens one default view for each available family that has none open; **Hide All**
closes every view. A history card's refresh updates that view; the toolbar's
history refresh updates all of them. Numeric views with the same range and
history field share a request.

History axes switch from GiB to TiB when the visible maximum exceeds 2 TiB
(GB to TB above 2 TB for decimal-unit series), using round tick spacing in the
displayed unit. Only axis presentation changes; tooltips retain the original
units, and stored history is unchanged.

Physical-drive status badges open SMART test details. Capacity bars on that card
show associated filesystems or shared pools, labeled accordingly; they are not
physical allocation totals. Bars need a known capacity reading. When the drive's
association is not current (stale or failed drive health, or collector-only
data), the bar uses the last known membership and is marked "(unverified)". With
a current association but an old capacity reading, it is marked "(stale)", as are
Filesystems rows kept after a failed refresh. A bar for a filesystem or pool of
1 TiB or more gives used/size in TiB. Unknown filesystem I/O is omitted from the Filesystems card.

**CPU Cores** switches between **Highest usage** (the default) and **Core order**. The browser
remembers the choice; labels and tooltips always identify the original core.

The toolbar's Theme picker lists the CSS files in `themes/`. Horatio ships `light`,
`classic`, `high-contrast`, `print` (also for e-ink), and `phosphor`. Any other
`themes/<name>.css` you add appears too. A theme overrides color, font, and shape
variables in `static/style.css` and can restyle any selector. See
[the theme guide](../themes/README.md) for authoring instructions suitable for
handing to an agent along with a description of the desired look. Lua installations
must rerun their installer after adding or updating themes.

## Docker containers (Python backend)

Container monitoring is opt-in. There are two sources: `docker` (the default,
direct state checks with Glances resource metrics) and `collector` (a root-owned
snapshot containing state and resource metrics). Collector mode requires no
Docker socket access for the dashboard or Glances; see
[installation, cadence and failure behavior](container-collector.md).

For direct mode, after checking access to the Docker daemon from Horatio's
service account, add a `containers` block to `config.json` and restart:

```json
"containers": {
  "enabled": true,
  "source": "docker",
  "check_interval": 15,
  "docker_host": "unix:///var/run/docker.sock",
  "expected": [
    { "id": "photos", "engine": "docker", "name": "immich_server" },
    { "id": "files", "engine": "docker", "name": "opencloud" }
  ]
}
```

Use the actual Docker names on your host. `id` is a stable expectation identifier
(1–64 lowercase letters, digits, `_` or `-`); `name` matches one exact Docker name,
without a leading slash. Duplicate IDs or names are rejected. Only Docker is
supported. An empty `expected` list shows discovered containers without runtime
expectation alarms. `enabled` defaults to false; `check_interval` defaults to 15
seconds and accepts 10–300. Configuration changes take effect on restart.

Docker list-all and inspect responses determine lifecycle and health. An expected
container must be running and either healthy or have no health check. No health
check means **not health-tested**, rather than healthy. Paused, restarting,
created, removing, exited, dead and unhealthy states violate the expectation.
Health "starting" is shown as starting up, neither good nor bad: Docker ends it
itself, healthy once a check passes or unhealthy once they keep failing after the
health check's start period, and unhealthy alarms.
A crash loop is a violation too: Docker's restart count (restart policy only)
rising by 2 or more within 10 minutes, since such a container reads "running"
most of the time; one automatic restart is not. It stays a crash loop until 10
minutes pass with no restart, so a slow loop does not clear between crashes.
An increased, reset or unreadable restart count after a collection gap does not
clear an established loop; recovery needs an unchanged count for the full window.
A complete successful inventory without the configured name means “expected
container not observed.” A failed or partial inventory means unknown;
it cannot establish absence or clear an existing alarm. HTTP application checks
remain in `http_targets` and the Services card.

Two bad observations without an intervening good observation raise an alarm,
with a 60-second Horatio startup grace for new incidents. Unknown observations
preserve the bad count without advancing it. Recovery requires two consecutive
good observations; unknown observations reset that recovery count. A collection
gap of over three check intervals resets both counts. Existing incidents survive
restarts; the startup grace does not erase them. Removing an expectation or
disabling monitoring retires its incidents with that configuration reason. Alarm keys are
`containers:expected/<id>` and `containers:collection`, usable with `alarm_latch`.
The collection alarm reports Docker observation failures; unavailable resource
metrics do not establish a runtime failure.

The card shows Name, State, CPU and RAM. CPU and RAM use the Processes card's
color scales (per-core CPU and absolute RAM bytes). State colors distinguish
running, transitional/unknown, stopped and failed containers; configured
expectation failures take precedence. These colors do not add alarm policies
for unconfigured containers. H opens CPU, RAM, network and disk-rate
history. Instances use full Docker IDs, so recreations with the same name remain
separate traces. A scrollable legend keeps every trace selectable on mobile and
supports keyboard navigation. Stored resource history remains accessible after
monitoring is disabled. Histories exceeding 100 measured instances or one million chart points
ask for fewer hours before allocating chart datasets.

Glances supplies CPU, cache-adjusted RAM, and network/disk rates for running
containers. A missing metric stays unknown. CPU can exceed 100% (100% is one
core); network/disk rates are bytes/second. Glances does not provide a dependable
sample timestamp for retained stats, so a successful metrics fetch cannot prove
that an upstream stats stream is advancing. If Glances starts without Docker
access, restore access and restart Horatio; an empty metrics list does not trigger
a restart loop.

Horatio requires Glances >=4.5.9, the Docker SDK and python-dateutil (included in
the locked Python dependencies). It copies Glances' selected configuration into
`logs/glances-containers.conf`, preserving other sections and overriding container
filters and refresh timing. Set `containers.glances_config` to an absolute INI
path to select a specific source config. Glances metrics use running containers;
Horatio's independent Docker inventory includes stopped containers. When disabled,
Horatio disables the Glances containers plugin too.

`docker_host` accepts an absolute Unix socket URL, or a credential-free HTTP(S)
origin. Omitted HTTP/HTTPS ports become 80/443 for both clients. Client-certificate
endpoints and credentials in URLs are unsupported. The Glances child ignores
inherited `DOCKER_TLS_VERIFY` and `DOCKER_CERT_PATH` variables so they cannot select
different connection settings from Horatio's observer; HTTPS still verifies
server certificates. Both clients connect directly to the Docker host. Horatio
adds that host to the Glances child's proxy bypass list, preserving proxy settings
and existing bypasses for other hosts.
Config is served to visitors: keep secrets out of it.

**Access to the Docker socket is root on the host.** Anything that can open
`/var/run/docker.sock` can start a privileged container, so giving the dashboard
the socket means a compromise of the web process, which every visitor on the
network can reach, is a root compromise. The installer never
grants it. Horatio itself only issues GET requests to the list and inspect
endpoints; Glances also reads version, images and container stats. Two ways to
give access:

- **Recommended: a filtering read-only proxy** such as docker-socket-proxy,
  allowing only GET on containers, version and images, and point `docker_host`
  at it (`http://127.0.0.1:2375`). The dashboard then cannot change anything.
- **The raw socket:** a systemd drop-in, `sudo systemctl edit horatio`, with
  `[Service]` and `SupplementaryGroups=docker`, then restart. Only on a box where
  that risk is acceptable.
Rootless sockets under `/run/user/<uid>` may need a specific bind mount through
the service's `ProtectHome` sandbox. Do not broadly disable sandboxing to expose
one socket. No container start, stop or delete controls are provided.
