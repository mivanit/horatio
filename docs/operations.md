# Operations

[Back to README](../README.md) · [Configuration](configuration.md) · [API](api.md)

These instructions cover the Python backend unless stated otherwise. For Lua on
Linux or OpenWrt, see the [Lua guide](../lua/README.md). Commands run from the
checkout root.

- [Installation options](#installation-options) and [optional tools](#optional-tools)
- [Configuring a deployed host](#configuring-a-deployed-host)
- [Process permissions](#process-permissions)
- [Updates](#updates) and [uninstall](#uninstall)
- [Access and security](#access-and-security)
- [Terminal](#terminal)
- [Logs and history](#logs-and-history), [alarms](#alarms), and [merging history](#merging-history)

## Installation options

```bash
git clone https://github.com/mivanit/horatio ~/horatio
cd ~/horatio
./install.sh               # web service on :8080; run as your user, it calls sudo where needed
./install.sh --collector   # the same, plus the root hardware collector
```

The installer offers to install nethogs and sysstat until they are installed (`--no-optional` silences the offers);
it grants them no extra permissions unless asked (see [Process permissions](#process-permissions)).
Then edit `config.json` (created from `config.example.json`: title, ping targets, thresholds)
and `sudo systemctl restart horatio`; with the collector, also the collector's config at
`/etc/horatio/config.json` (see the collector README; it takes effect on the next 15-min run).
Open `http://<host>:8080`, or from a terminal `curl http://<host>:8080/text` (`/help` lists the options and API). For a live terminal view, see [Terminal](#terminal). The checkout can live anywhere writable by the user who runs it (no
whitespace or `: % \ | &` in the path); the service file is rendered from `horatio.service` with that path and user.

After install, `uv run python python/server.py --set-password` sets the password for the raw history
download, settings changes, and alarm closure/review (stored hashed in `.password`).
Run it as the user the dashboard runs as, not with `sudo`: a root-owned `.password`
cannot be read by the dashboard, and every password then reads as incorrect.

## Configuring a deployed host

The host's operator or agent can tune the installed configuration without changing
application code. Preserve existing keys when editing JSON; installers preserve
both configuration files on updates.

### Container host

Edit `config.json` in the dashboard's installed checkout, then restart `horatio`.
The [container settings](configuration.md#docker-containers-python-backend) cover
the Docker socket/read-only proxy endpoint, monitoring enabled/disabled, check
interval (10–300 seconds), optional Glances config file, and exact expected names.

For a host running Immich or OpenCloud:

1. Discover the actual container names on that host; the names in the example
   are placeholders. Choose stable expectation IDs and include the components
   that must run, such as the application and its database. Leave disposable
   jobs out of `expected`.
2. Choose a collection source. For an unprivileged dashboard, use the
   [root container collector](container-collector.md): install with
   `--container-collector`, enable its root configuration, and set dashboard
   `containers.source` to `collector`. The dashboard needs only the snapshot,
   with no Docker socket access. Its actual cadence is root `containers.every_s`
   (10–300 seconds, default 60); restart `horatio-containers` after changing it.
   In direct mode, confirm the configured Docker endpoint is readable by the
   Horatio service account. Access options are in the container guide.
3. Configure application URL checks separately in `http_targets`; a running
   container does not establish that the application answers correctly.
4. After deployment and restart, inspect `/api/containers`, `/api/services`,
   `/api/alarms` and the dashboard. Check discovered names, expected outcomes,
   metrics availability and history. This is host verification, not something
   fixture tests establish.

Use `hidden_cards`, labels, thresholds and [card_order](card-order.md) for
dashboard defaults. Browser layout overrides take precedence; Reset Layout
restores the configured order. Widths and open history views remain per-browser.
Docker health classification, restart-loop thresholds and
alarm confirmation rules are documented policy, not extra config switches.

### Storage host

Collector settings belong in `/etc/horatio/config.json`, not the checkout's
dashboard config. They are read on the next collector run; the normal hardware
run is every 15 minutes. [The collector configuration table](../collector/README.md#config-etchoratioconfigjson)
lists the supported settings, including SMART timeouts, accepted ATA/SAS error
baselines, and successful-long-test overdue thresholds.

For example, this policy uses eight powered days globally, fourteen for one
drive, and disables only the overdue warning for another:

```json
"smart_selftests": {
  "max_days": 8,
  "drives": { "ACTUAL_SERIAL_A": 14, "ACTUAL_SERIAL_B": null }
}
```

Replace serial placeholders with observed identities. Disabling overdue warnings
does not disable SMART health or failed-test reporting. Horatio reads test results;
the test schedule belongs to smartd or another external scheduler. Dashboard
`temp_thresholds` can adjust displayed sensor warnings, including Physical Drives;
that does not change the collector's hardware-temperature alarm policy.

Per-drive polling intervals and explicit smartctl device-type overrides are not
supported configuration keys. The collector skips drives reporting standby; do not
replace it with a probing command simply to obtain a fresh reading.

## Optional tools

- Linux with systemd; [uv](https://docs.astral.sh/uv/). The optional-tool offers use
  `apt-get`; on other distros install `nethogs` + `libcap2-bin` and `sysstat` by hand.
- Optional, per card:

| Card | Needs |
|---|---|
| GPUs | an NVIDIA driver (`nvidia-smi`) |
| Network Processes | `nethogs`, plus `--grant-capabilities` (see [Process permissions](#process-permissions)) |
| Disk I/O Processes | `sysstat` (`pidstat`); with `--grant-capabilities` it shows every process, not just the service user's |
| System Mail | a local MTA delivering root's mail to the service user's spool: `postfix` ("Local only") plus `bsd-mailx`, with `root: <user>` in `/etc/aliases` and `newaliases` |
| Temperatures, Fan Speeds, Power | nothing extra on most boxes: the dashboard reads Linux hwmon itself (`hwmon.py`; no root, no collector): every chip's temperatures, fans and power, e.g. an AMD CPU's power estimate or an ACPI power meter. A desktop board's fan chip often needs its Super I/O driver loaded first (`sudo sensors-detect`, then the module it names in `/etc/modules-load.d/`); the Alarms card says so when a desktop has no fan readings. The root collector adds what needs root (below) |
| Hardware alarms (Alarms card), Drive Health, BMC fans/temps/watts, CPU/DRAM watts | the root collector (`--collector`): `smartmontools` (required: without it the Alarms card alarms); optionally `ipmitool` + a BMC for fans/temps/system watts, Intel RAPL for CPU/DRAM watts and `nvidia-smi` for GPU memory temperatures and thermal alarms, skipped when absent. See [`collector/README.md`](../collector/README.md) |

## Process permissions

Seeing other users' processes needs root-level access that the dashboard does not have:
nethogs must capture packets and map sockets to processes, and pidstat must read each
process's I/O counters (`/proc/<pid>/io`, readable only by its owner). By default the
installer grants neither, so the Network Processes card shows an error and the Disk I/O
Processes card shows only the service user's processes.

`./install.sh --grant-capabilities` attaches Linux file capabilities to the two binaries
(`nethogs`: `cap_net_admin,cap_net_raw,cap_dac_read_search,cap_sys_ptrace`; `pidstat`:
`cap_dac_read_search,cap_sys_ptrace`). The service then sees every process. The tradeoff:
capabilities belong to the binary, not the service, so **every local user** who runs
`nethogs` or `pidstat` gets them. Anyone with a login on the box can see every process's
network and disk activity, and a bug in either tool could let them read any file
(`cap_dac_read_search`). Nothing is exposed over the network. Reasonable when you are the
only one with a login on the box; skip it otherwise.

`./install.sh --uninstall` removes them; by hand, `sudo setcap -r "$(command -v nethogs)"`
(likewise `pidstat`). Installs from before this flag existed gave nethogs its capabilities when you
accepted the nethogs offer; those stay until removed.

## Updates

```bash
./install.sh --update            # to the newest release; see Versions and updates
```

On a checkout that follows main (or one from before `--update` existed, once), the same is
`git pull && ./install.sh`. Either way the install is idempotent: re-syncs the venv, fetches Chart.js if it is missing or fails its checksum, re-renders the unit, restarts the service,
and re-installs the collector when it is installed on this box (its first run is synchronous,
a minute or three on a box with many drives). The optional-tool offers repeat until the tool
is installed, or pass `--no-optional`. Pass `--grant-capabilities` on updates only if you want to
(re)apply the process permissions; a package upgrade of nethogs or sysstat drops them. `config.json`, `/etc/horatio/config.json`, `.password`,
`logs/` and your own files in `plugins/` are never touched (only `plugins/README.md`
and `plugins/examples/` are shipped).

After pulling a source update, run the installer before restarting the service.
The Python entrypoint is `python/server.py`, a launcher for the `horatio` package
beside it (`python/horatio/`); there is deliberately no root-level `server.py`
compatibility launcher. The installer updates the service command.

Linux `--update main` resolves the freshly fetched remote branch. OpenWrt updates
serialize with `.update-lock` and clean only their own temporary directory. After
a killed update, verify no update is running before removing a stale lock. Existing
configuration backups are preserved using numbered names, and failed readiness
checks return failure. Updates still modify the installation in place; this is
not automatic rollback or power-loss recovery.

### Versions and updates

Releases are `vX.Y.Z` git tags, with notes in [`CHANGELOG.md`](../CHANGELOG.md).
`make release` requires a clean `main` checkout and a version greater than
`VERSION`; it prints an atomic branch-and-tag push command. `VERSION`
holds the number and changes only in a release, so `main`'s `VERSION` is the newest one.
The page footer shows the running version, and `GET /api/version` gives `{version, build}`
(`build`: the commit `install.sh` installed, from `git describe`, or null).

`./install.sh --update` fetches tags, checks out the newest `vX.Y.Z` and runs that
version's installer; flags such as `--collector` pass through. It refuses when tracked files
have local changes, or when the checkout is not behind that release (a checkout on main
past it). `./install.sh --update v1.2.0` goes to the version named, older ones included. It
prints how to go back. A release checkout is a detached HEAD, so plain `git pull` fails
there; use `--update`.

For release creation, see [Development](development.md#releases).

## Uninstall

```bash
./install.sh --uninstall
```

Removes the service, the collector's units, scripts and snapshots, and the file
capabilities on `nethogs` and `pidstat` (see [Process permissions](#process-permissions)). The checkout, its
`config.json`, `logs/`, `plugins/` and `/etc/horatio/config.json` stay; delete them by hand.

## Access and security

Use a trusted LAN, not public interfaces. The Python dashboard binds to all
interfaces and is unauthenticated except for the raw history download, settings
changes, and alarm closure/review. Unauthenticated data includes local IP
addresses, mail subjects, drive models and serials, and the Glances metrics; the Glances
proxy forwards only the plugins the UI reads (cpu, percpu, mem, memswap, gpu, network, diskio,
load, uptime, system, fs; sensors come from the server's own hwmon reader), so Glances' process views with full command lines are
unreachable, and the dashboard's own process list strips arguments. The web process
runs as an unprivileged user and never runs `sudo`, `smartctl` or `ipmitool`: the collector
runs as root on its own timers and the web process only reads the JSON it writes. The unit
sandboxes it: everything is read-only except the checkout's `logs/` (`ProtectSystem=strict`),
and `/home`, `/root` and `/run/user` are empty (`ProtectHome=tmpfs`) except the checkout and the
venv's Python, bound back in read-only. The checkout itself is read-only to the service because
root runs code from it (`collector/install.sh` copies the collector scripts, `install.sh`), and
`.password` and `notify.json` are written only by `python/server.py --set-password` and `--setup-notify`, run by hand. The IP card and each history record ask `api.ipify.org` for the public address.

Process labels retain recognized script paths or Python module names, but omit inline code
and unrecognized interpreter options. This protects live data and new history records;
upgrading does not scrub previously stored process names, which remain visible through the
process-history API when those records are in range.

The password does not protect the dashboard or ordinary JSON endpoints. Set it
with `uv run python python/server.py --set-password`; it is stored hashed in
`.password`. See [API authentication](api.md#authentication) for scripts.
`config.json` is served to visitors: do not put passwords or tokens in it. The
ntfy topic and token for [notifications](notifications.md) live in `notify.json`,
which is created readable by its owner only and is never served.

[Plugin cards](../plugins/README.md) run scripts from `plugins/` as the service user,
with all of its access: they can read the checkout, reach the network, and write
under `logs/`, including `logs/alarm-actions/`, which closes alarms. Install only
scripts you trust. Horatio checks what a script prints, but a script's stdout and
stderr appear in `/api/plugin-cards` when it fails, unauthenticated: a plugin must
never print a secret.

## Terminal

Two ways to view a box from a terminal, both without a browser:

**One-off report.** Prints the current snapshot and recent history, then exits:

```bash
curl "http://<host>:8080/text?width=$COLUMNS"     # colour, unicode
curl http://<host>:8080/text?style=simple         # plain ASCII, for scripts and agents
```

**Live view (`python/tui.py`).** Fills the terminal and redraws every 2 s. Keys are listed at the bottom (q quits, v switches view, t table, +/- history window). It detects terminal size, colour depth and UTF-8; `--color` and `--style` override. Standard library only, Python 3.8+, Linux or macOS.

- **From anywhere, nothing installed.** The box serves the script, and the served copy already knows the box's address:
  ```bash
  curl -fsS http://<host>:8080/tui.py | python3 -
  ```
  This runs whatever the server sends, which is fine on your own network. Otherwise save it, read it, then run it: `curl -fsS -o tui.py http://<host>:8080/tui.py && python3 tui.py`.
- **From a horatio checkout.** `python3 python/tui.py` on the box itself connects to `http://localhost:8080`. Elsewhere, `python3 python/tui.py http://<host>:8080`, or set `HORATIO_URL`.

`http://<host>:8080/help` has the full list of options, with the box's real address filled in.

## Logs and history

Everything the dashboard remembers is in the checkout's `logs/` (the only directory its
service may write), as JSON lines. Measurements and events are separate files because they
are different things: one is a bulky sample on a schedule, the other a rare, small fact.

| file | one line per | written |
|---|---|---|
| `history.jsonl` | sample of the machine: CPU, memory, temperatures, fans, power, drives, GPUs, ping, processes | every `history.record_interval` |
| `services.jsonl` | round of `http_targets` checks | every `services.check_interval` |
| `events.jsonl` | alarm observations, clearing, closure/review (with optional notes), new evidence, boots and gaps | when it happens; nothing while an alarm just stays |
| `alarms-state.json` | (not a log) what the alarm history currently holds, so a restart continues it | atomically replaced on alarm updates and every completed plugin observation; otherwise about once a minute |
| `alarm-actions/` | local agent action requests and result receipts; see [file interface](alarm-actions.md) | requests submitted by agents; results written by the server |
| `server.log`, `glances.log` | the server's own messages | `server.log` is renamed to `server.log.<time>` at 5 MiB, never deleted or compressed (a failed rename raises `log/rollover`); `glances.log` is appended |

**Permanent history retention is an intentional design choice.** Measurement,
service-check, and alarm-event history is kept forever; Horatio does not
automatically delete or expire old records, including under storage pressure.
Capacity monitoring should report storage use without purging history. Any manual
removal is an explicit operator decision, not a scheduled retention policy.

The Python backend does not rotate these history JSON-lines files. The Lua backend
[rotates history into gzip archives](../lua/README.md#openwrt). `/var/lib/horatio/` holds only the collectors'
two current snapshots, not history.

Compression preserves old records. Dashboard time ranges, bounded reads, and
`history.max_hours` limit what a request displays or reads, not what is retained.
The rotating diagnostic logs (`server.log` and `glances.log`) and replaceable
current-state files are separate from this permanent historical record.

Every Python server start logs the Horatio version and installed Git build in
`logs/server.log` and, under systemd, the service journal. This records when an
upgraded build starts without adding an alarm event. The build comes from the
installer's `.build` stamp; it is `unknown` when no Git build stamp is available.

### History identities across upgrades

Use **H** on Filesystems, Physical Drives or ZFS Pools to chart space over time.
The field selector switches between usage and other measurements. Filesystem
history also includes unmounted ZFS datasets; drive history also offers hardware
capacity and associated resource fill. New space views start in GiB. Device Activity and Snapshot Freshness stay separate.
Drive-fill series describe a filesystem or pool, not physical block allocation;
do not sum them across mirror members. Legacy usage curves retain their original
reported meaning and label. Missing newer measurements remain gaps.

New Python sensor records use `sensor_schema: 1` with source-qualified IDs and
recorded labels, units and thresholds. GPU UUIDs and SMART serials provide hardware
identity when available. A hwmon path or BMC entity identifies a source channel,
not proof that hardware at that location was never replaced. Missing stable IDs
use boot-scoped identities (or a process token if the boot ID is unavailable).
Ambiguous duplicate IDs are observation-scoped, preserving both readings without
inventing continuity. RAPL domains are boot-scoped. This schema covers sensor
readings. GPU utilization and memory history also use UUIDs when available,
otherwise boot/process-scoped indexes; old index-only records remain separate.

Mixed history windows keep older sensor series separate and label them legacy.
No old record is migrated, deleted, or silently joined to a new identity.

An upgrade that changes sensor keys can split one physical sensor into separate
history lines. Old records still render, but their labels may differ from new
records. Horatio deliberately keeps those keys separate: a label that uniquely
matches a device today does not prove which device produced an older reading.
Neither history nor remembered alarms are automatically merged by label or GPU
index. Display aliases change names only; they do not join series. Obsolete held
alarms can be retired as described below.

History settings shows the total bytes and file count of retained metric,
service and event logs and their archives (router: metric history). It scans file
metadata on demand, not record contents. Measurement errors are shown explicitly.
History remains intentionally permanent; storage reporting never prunes files.

## Alarms

Plugin-card alarms also use this persistent lifecycle and event log, with source
`plugin_cards` and the existing `card/<entry>.<card>` keys. Failed runs hold prior
alarms; a successful clear closes them unless `alarm_latch` matches. The optional
[`alarm_latch`](configuration.md#alarm-lifecycle) setting retains resolved alarms
as **Cleared, not closed**, with a password-protected closure action. This is
different from an unchecked fault: the recovery was observed and logged, but an
operator still needs to close it. Returning faults reopen it. No history is deleted.

Non-ZFS filesystem byte/inode capacity checks also use this lifecycle, as
`dashboard` alarms. Their configurable warning/critical defaults are 85%/95%.

`events.jsonl` covers hardware and host alarms: the two root collectors' (by the `key`
each gives in `alarm_items`) and the server's own fan rules and host checks. Each line has `timestamp`,
`source` (`state`, `sensors`, `dashboard` or `plugin_cards`) and `event`:

| `event` | when | other fields |
|---|---|---|
| `raised` | an alarm appears | `key`, `text`, `value`, `since`; `initial: true` when it was already there the first time its source was seen |
| `changed` | its reading or severity changes, or new evidence arrives | occurrence fields; severity changes include `reason: "severity"`, `was` and `severity`; new evidence includes `reason: "new_evidence"` and `evidence` |
| `cleared` | it is gone, and the snapshot says it `checked` for it | the same, plus `active_for_s`; `after_boot: true` when the box rebooted in between (counters that reset at boot) |
| `expired` | it could not be re-checked for `alarm_held_expire_days` (default 30) and at least 3 snapshots; `null` disables expiry (a drive that is gone) | the same, plus `unchecked_since` |
| `retired` | an operator or local agent explicitly closes a held or resolved latched alarm | occurrence fields, `unchecked_since` or `cleared_at` for a resolved latch, optional `note`, and `action_id` for file actions; this records closure, not proof of recovery |
| `reviewed` | an operator marks journal/BMC evidence as reviewed | occurrence identifiers, reviewed evidence and optional `note` |
| `reopened` | new evidence arrives, review evidence becomes unavailable, or a latched fault returns | occurrence identifiers and reason; the alarm needs attention again |
| `boot` | the 15-min snapshot shows a new boot | `id`, `kernel`, `previous: {clean, ended, kernel}` |
| `gap` | a source was not seen for more than three of its intervals (box off, timer stopped), or the server itself was not running | `from`, `to` |

An alarm that is absent only because it could not be looked at (a failing drive that is
asleep, a BMC that timed out, a fan that stopped answering) is kept, not cleared; the
Alarms card shows it as "not re-checked". The 60 s snapshot's alarms and the fan rules
must be checked and absent under the current rules three times in a row to clear.
The 15-minute snapshot's alarms clear after one checked observation without the
alarm; they do not use the three-observation rule.
An unchecked snapshot or another observation of the fault resets the count.
BMC tables read less often than every minute (`bmc_tables` in the collector
config) count only their actual reads: a scheduled skip neither advances nor
resets the count. Between reads, a fault the last read reported stays active;
one the last read found clean is clearing and, like any clearing alarm, is not
listed. A 900-second voltage table therefore takes about 30 minutes to clear.
Raising is immediate on the
first bad reading, with no debounce, so a real fault is not delayed. A value fluctuating
across its limit can still raise an alarm, clear after three checks without it, and
raise it again; each transition adds a line to `logs/events.jsonl`.

For a fan, lower its `min_rpm` under `fans` in `config.json` if the minimum is too
close to its normal speed, or use `"on_low": "note"` to show low readings without
raising an alarm. Fan rules are read at server startup, so changes require a
restart. GPU temperature warnings use `gpu_temp_alarm_margin_c` in the collector
config (`/etc/horatio/config.json`).

While the server is not running nothing is recorded: an alarm that
both came and went in that time is missed, and the next line is a `gap` with
`source: "dashboard"`. A `gap` on `state` or `sensors` means that collector's snapshots
stopped while the server was running. Service outages are not repeated here;
`services.jsonl` has every check.

After deliberately removing, replacing or repairing hardware, use **Close unchecked alarm** beside its
held alarm on the Alarms card. It requires the dashboard password set with
`uv run python python/server.py --set-password`. Retirement removes that occurrence
from current concerns and preserves its event history; a new observation of the
fault raises a new alarm. Ordinary active faults cannot be retired. If the alarm changes
while the dialog is open, refresh and review it again. This also handles obsolete
label/index alarm keys from upgrades without guessing which current device they
belonged to.

For an intentionally removed ZFS pool, **Retire removed pool** uses the same alarm
workflow. It forgets the automatically remembered expectation, preserving history.
The server refuses if configuration, imported pools, or discovered member disks
still expect the pool. It never destroys, exports, or relabels ZFS storage, and a
pool discovered again is monitored again. Expectation removal and alarm closure
are separate writes; a partial failure is reported explicitly and can be retried.

When a source becomes stale or unavailable, its previous faults remain visible as
**last known; not rechecked**, separate from confirmed current faults. This does
not clear or retire them. Alarm-memory, event-log, and remembered-pool persistence
errors appear as degraded history. A successful later write cannot recover evidence
lost during a failed read; that warning remains for the server process.

Held alarms also expire after `alarm_held_expire_days` (default 30; `null`
never) without a check and at least three unchecked snapshots. Expiry records missing evidence, not recovery.

These are intentionally separate rules: a successful check resets the unchecked
expiry period, and an unchecked observation breaks the consecutive clearing
checks. Alternating checked-absent and unchecked observations can therefore retain
a sensor alarm indefinitely. We keep this conservative behavior rather than
infer recovery from scattered successful checks or expire an alarm that is still
being checked. Investigate a flaky source; use explicit closure while the alarm
is held when repair or removal has been confirmed.

This is intentional even when a repair removes the original evidence. Removing
a faulty disk or DIMM, or uninstalling a GPU driver, does not by itself tell the
tracker that the fault was fixed. Confirm the repair before retiring the old
alarm; a missing reading alone is not a healthy reading. An optional closure
note records what you did, such as "replaced fan"; it stays in the event history.

Use **Mark reviewed** for journal or BMC event evidence you have investigated.
This moves it out of the current concerns into reviewed evidence; it does not
declare the machine healthy. A new underlying log entry brings the alarm back,
even if its display name and alarm key are unchanged. Old entries simply aging
out of the collector's window do not require another review. Incomplete captures
or evidence groups larger than 256 entries cannot be reviewed; their alarms
remain visible. Review and closure through the dashboard require its password.
If previously reviewed evidence cannot be re-checked, its held row shows
"Previously reviewed" and the saved note alongside the unchecked warning.
This remembers the investigation without implying a fresh successful check.

The **H** or **Alarm history** button on the Alarms card opens the full-width
history card. It shares time-range controls with the other history cards.
Select an alarm lane to read its dated events and notes. Expand an event for its
original reading, first-observed time and observed duration. Notes stay visible;
the symbol key and technical identifiers are expandable. The small Hardware
card shows three recent events with relative ages; tooltips and history details
retain exact timestamps. Diagnostic commands are under **Hardware details**.

Expanded details survive a refresh, but keyboard focus inside event details or
the symbol key does not. Focus on an alarm lane follows that lane when rows
reorder. Losing focus inside the expanded details is an accepted limitation.

The history card is a fetched snapshot, not a live view: its concerns show an
**As of** time and update when you refresh the card. The small Alarms card
continues to follow live polling. Markers show recorded events, not continuous
healthy/unhealthy intervals. Concerns are shown separately from the timeline,
including those first observed before the selected range. Clearing, operator
closure, expiry without a check, and review have different meanings. **Cleared**
means the source checked the alarm and no longer reported it under the current
rules. A rule change, a counter reset or old log entries aging out can clear an
alarm without proving that hardware was repaired.

The card reports incomplete reads and keeps previously loaded history when a
refresh fails. It does not promise a complete archive for a selected time range.
Agents can inspect alarms, submit closure/review with optional notes, and verify
results through the [API or local request files](alarm-actions.md), using the
same occurrence/evidence checks. The guide includes examples and conflict/retry
handling. Submit request files rather than editing the server-owned state or
history; a closure's note survives in the event log after its state entry is gone.

Each event's `timestamp` is its observation time: collector events use the
snapshot's timestamp, while operator actions use the action time. The tracker
normally checks every 30 seconds, but delayed processing or startup can record
an older observation. Lines from different sources need not be in time order.
A pass is appended in one write. An interruption or failed state save after the
append can repeat an event; the log and `alarms-state.json` are not one atomic
transaction.

```bash
tail logs/events.jsonl                                   # what changed lately
curl -s localhost:8080/api/alarms | python3 -m json.tool # what is wrong now, since when
```

### Shutdown and interrupted writes

The Python server waits for an in-flight alarm update to finish before releasing
its write lock during shutdown. There is no application timeout on that wait:
stopping the wait would not stop a thread blocked in disk I/O, and a later writer
could otherwise race it and overwrite newer state.

A hung filesystem can therefore prevent a graceful shutdown. The installed
service relies on the host's systemd stop timeout and kill policy rather than
adding another timeout inside Horatio. A manually launched server has no such
service-manager deadline. Forced termination or power loss can interrupt writes;
the alarm event log and saved alarm state are not a single atomic transaction.
As noted above, interruption between them can repeat an event after restart.

### Dashboard alarm sources

The dashboard's own source (`dashboard`) covers fans below their configured
`min_rpm`, setup hints (a desktop with no fan readings, or a VM), and host checks:

- `/run/reboot-required` is a note until it is a week old, then an alarm. Its age
  is the file's birth time.
- An NVIDIA kernel module that differs from the installed library alarms at
  once: `nvidia-smi` and GPU readings fail until a reboot. The message says
  whether rebooting into the same kernel fixes it.
- ZFS alarms (`zfs/` keys, from `zfs.py`) cover a pool not ONLINE, device or data
  errors, a pool never scrubbed, a scrub older than `zfs_scrub_max_days`, an
  expected pool missing, unhealthy spare disks, or unreadable state while pools
  are expected. Spare state is checked separately from I/O counters; a missing
  spare retains its prior alarm until explicitly retired or observed healthy.
  A scrub in progress is a note.

See [sensor and ZFS configuration](configuration.md) for rules, the
[collector guide](../collector/README.md) for hardware troubleshooting and raw
snapshot contracts, and the [alarms API](api.md#hardware-and-alarms) for response fields.

## Merging history

For moving to a new box, combining a router's and a server's, or folding a
router's gzipped archives back into one file: `scripts/history-merge.sh -o merged.jsonl
logs/ other-box-logs/ some.jsonl.gz` reads `logs/` directories or single files, sorts by
timestamp, and drops only byte-identical lines. It never changes its inputs or overwrites
`-o`. To use the result, stop the dashboard, keep the old `logs/history.jsonl`, and put the
merged file in its place. It runs on BusyBox too, but holds the data in RAM there, so merge
large histories on a Linux box.
