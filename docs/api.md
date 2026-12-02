# API reference

This reference describes the Python backend. The [Lua backend differences](#lua-backend-differences)
apply on both ordinary Linux and OpenWrt. For terminal usage, installation, and
password setup, see [operations](operations.md).

## Authentication

Most endpoints are unauthenticated, including the dashboard, config, live metrics,
and history queries. These Python endpoints require the dashboard password:

| Endpoint | Where to pass the password |
|---|---|
| `GET /api/history/raw` | `X-Dashboard-Password` header, or `password` query parameter |
| `POST /api/history/settings` | `password` field in the JSON body, alongside the settings |
| `POST /api/alarms/retire` | `password` field in the JSON body, alongside the occurrence identifiers |
| `POST /api/alarms/review` | `password` field in the JSON body, alongside the occurrence and evidence identifiers |

These endpoints return 503 when no password is configured. Setting a password does
not protect the other endpoints; see the [security model](operations.md#access-and-security).

## Metrics and host information

| Endpoint | Response |
|---|---|
| `GET /api/4/<plugin>` | Glances REST API for `cpu`, `percpu`, `mem`, `memswap`, `gpu`, `network`, `diskio`, `load`, `uptime`, `system`, and `fs`; other plugins return 404. The sensor and filesystem exceptions are below. |
| `GET /api/4/fs` | Filesystem rows with `id`, `identity_scope`, `name`, `mounts`, space and independent `read_mbps`/`write_mbps` plus `io_status`; bind aliases collapse by resource identity. ZFS dataset names remain dataset names; only absolute device paths are resolved. |
| `GET /api/disk-io` | Python whole-device activity, independent of mounts; see the contract below. |
| `GET /api/network-io` | Python traffic entering or leaving the machine, plus every interface's own rates; see the contract below. |
| `GET /api/containers` | Opt-in Docker lifecycle/health, Glances resource metrics and expected-name outcomes; [container contract](#get-apicontainers-python). |
| `GET /api/processlist` | The process list used by the UI, with arguments stripped. |
| `GET /api/list-endpoints` | Implemented API routes (relative to `/api`) and `backend: "python"`; a listed route does not imply its collector or data is available. |
| `GET /api/version` | `{version, build}`: the running release and the commit `install.sh` installed on a git checkout (`null` otherwise). |
| `GET /api/cpu-info` | CPU details from `/proc/cpuinfo`. |
| `GET /api/gpu-processes` | Per-(GPU, pid) memory, plus `gpu_util_percent` and `gpu_mem_util_percent` from `nvidia-smi pmon`. Utilization is `null` when the driver had no sample for that pid, pmon is unavailable or slow, or the GPU is beyond pmon's first four. |
| `GET /api/network-processes` | Per-process network bandwidth from nethogs. |
| `GET /api/disk-processes` | Per-process disk I/O from pidstat. |
| `GET /api/ping` | Pings to the configured targets. |
| `GET /api/ip-info` | LAN, public, and Tailscale IP addresses. |
| `GET /api/mail` | `count` and the newest 10 `{date_epoch, subject}` entries; always 200, with `status` of `ok`, `missing`, or `error`. |

### `GET /api/4/sensors`

Linux hwmon readings served by the dashboard in Glances' sensor shape: `type`
(`temperature_core`, `fan_speed`, `power`, or `voltage`), `label`, `value`, `unit`, `warning`,
and `critical`. Power rows also carry `total`, true only for a whole-machine reading.

Temperature labels preserve Glances' names. Fan labels are
`<chip> fan<N>` or the kernel's label; fan rows also expose stable `id` values used
by the configured `fans` rules. See [sensor configuration](configuration.md#sensors).

Python rows also include a normalized `measurement` descriptor: `id`, `source`,
`metric`, `label`, `value`, `unit`, `identity_scope`, and applicable thresholds,
`kind`, and power `role`. Treat the ID as opaque; a display label is not an ID.
Temperature and power channels expose raw hwmon `id` selectors too.

Voltage channels also carry physical device/channel IDs, use volts (`V`), and
include battery and USB-C hwmon inputs. Faulty, disabled or unreadable inputs are
null. Labels are the driver's own or `chip inN`; an unlabeled motherboard input
may be a divider-pin reading, not a calibrated supply rail. No rail names,
scaling factors or voltage alarm limits are inferred.
When no physical channel identity can be established, voltage readings remain
visible live with `identity_scope: "observation"` and are omitted from persistent
history rather than joining unrelated inputs by their display labels.

### `GET /api/gpu-info`

NVIDIA GPU details, including `fan_percent`: a percentage of the fan's maximum,
since nvidia-smi gives no RPM; `null` on a passive card. Each GPU includes its UUID
when available and a `measurements` list for temperature, fan and power readings.
The Python `/api/4/gpu` proxy also adds temperature descriptors to Glances rows.
New history stores GPU fan readings with explicit `%` units in the sensor schema
described below. Older `gpu_fans` and `fan_labels` records remain readable. See
[sensor configuration](configuration.md#sensors) for how GPU fans are displayed.

### `GET /api/network-io`

Returns `accounting_basis: "physical_interfaces_v1"`, `issues`, `rate_capped`, and
`interfaces`: every interface except `lo`, each with `interface`, `name` (display
label), `counted`, `in_mbps`, and `out_mbps` in decimal MB/s. `in_mbps` and
`out_mbps` at the top level are the sums over counted interfaces, with
`in_complete` and `out_complete`. An incomplete total is `null`, never a partial
sum; per-interface rates remain available. Nothing counted, a failed read and a
malformed row are reported in `issues` with HTTP 200. Raw `/api/4/network`
remains the unmodified Glances response.

Python history's `network` uses the same basis: `in_mbps` and `out_mbps` are
`{avg,min,max}` over the complete observations of the burst, and `interfaces`
holds the same statistics per interface. Counted interfaces are always listed;
others only when they carried traffic. `issues` is present only when not empty,
and `collection.network_complete` counts the complete observations per
direction. Records without `accounting_basis` hold the earlier sum of every
interface except loopback. See
[network accounting](configuration.md#network-accounting) for selection.

### `GET /api/disk-io`

Returns `accounting_basis: "whole_devices_v1"`, `observed_at` (epoch seconds),
`status` (`ok`, `partial`, `unavailable`, or `empty`), `issues`, `rate_capped`, and
`drives`. Each drive has `id`, `identity_scope` (`hardware` or `boot`), `device`,
`name` (display label), `read_mbps`, and `write_mbps` in decimal MB/s.

Each direction has a `*_complete` flag, a `*_mbps` total, and a `known_*_mbps`
subtotal. An incomplete total is `null`; known per-device measurements remain
available. Errors in the source or topology are represented in this response
with HTTP 200 and explicit availability, rather than an idle-looking zero.
`observed_at` is the normalization time, not a guarantee of the upstream counter's
age. Raw `/api/4/diskio` remains the unmodified Glances response.

Python history's `disk_io` uses the same accounting basis and device IDs, with
`{avg,min,max}` statistics. `samples`, `read_samples`, `write_samples`, the
completeness flags, and `topology_changed` describe the sampling burst; per-device
rows also count valid observations in each direction. Read/write statistics use
only complete observations; known subtotals are stored separately. See
[disk accounting configuration](configuration.md#disk-io-accounting) for selection,
identity fallback, physical-vs-logical semantics, and legacy history compatibility.

## Hardware and alarms

The [collector reference](../collector/README.md) describes the snapshots, raw
`alarm_items`/`checked` contract, and collection rules. These endpoints add the
dashboard's status and alarm-history information.

For valid collector snapshots, `/api/storage-health` and `/api/sensors` enrich
`alarm_items` with `since` and expose unchecked occurrences as `alarm_held`.
Reviewed evidence is separated into `alarm_reviewed` and removed from the
served `alarms`/`alarm_items` lists. The collector's snapshot files remain raw;
review and closure state belongs to the server.

For copyable API and file examples, occurrence selection, and error handling,
see [alarm actions for agents](alarm-actions.md).

### `GET /api/storage-health`

The 15-minute collector snapshot: `alarms`, `info`, drives, md, ECC, SEL, backup,
failed units, and journal errors. Always returns 200, with `status` of `ok`,
`stale`, `missing`, or `error`, and `age_sec`. A source the box does not have
(such as a BMC or ECC reporting) is `null` with one `info` note.

Also includes the server's `sensor_alarms`, `sensor_notes`, and `sensor_alarm_held`
regardless of the collector's state, plus its own ZFS readings:
`zfs: {status, error?, pools: [{name, state, errors, data_errors, scan}]}`,
where the ZFS `status` is `ok`, `error`, or `absent`.

Python/Linux also exposes `drive_presence`, the scheduled tracker's remembered
drive inventory (each drive with its `path`, `bus` and `removable` facts for
selectors), configured `bays` and coverage status. Reading this endpoint does not learn drives
or advance recovery. Monitoring is on by default; see
[identity, exclusions and retirement](drive-presence.md).

### `GET /api/sensors`

The root collector's 60-second snapshot: `fans`, `temps`, `power`, `voltage`, `gpus`, and
`alarms`, with the same status/age fields as storage health. It is stale after
300 seconds. GPU rows include nvidia-smi temperatures, driver limits, thermal
slowdown, and ECC. Power rows carry `unit` and `total` (true for the BMC's
whole-machine reading).

`voltage_status` is `ok` for a completed voltage capture (including an empty
table), `disabled` when BMC voltage polling is switched off, `unavailable` when there is no BMC, or `error` for a failed or malformed
capture. Partial voltage values become null on error, retaining channel
descriptors. BMC voltage IDs include the sensor number and entity, so duplicate
labels or reordered rows cannot join different channels in history. A BMC voltage
sensor whose status is `nc`, `cr` or `nr`, or a power-good flag (`PG` as a word
in its name, `kind` `discrete`) in the fault state the collector's
`power_good_fault_state` names ("State Asserted" by default), raises a
`bmc/voltage/ipmi:<entity>:<sensor-number>` alarm (for example
`bmc/voltage/ipmi:3.1:61h`). Discrete flags are not written to history. Recovery checks use the same
channel identity, so renaming a label preserves the occurrence and a healthy
channel cannot clear a different channel's alarm. Unidentified or duplicate-ID
voltage rows can report faults but cannot establish recovery. Older name-based
alarms cannot be safely reassigned; they follow the existing held-alarm expiry
or manual closure rules. Voltage is captured after the existing GPU health
reads, within the remaining capture budget.

`voltage_every_s` is the configured polling interval (default 900 seconds; null
when disabled). `voltage_observed_at` is the last attempt's Unix timestamp, null
when disabled/unavailable; on error it is not a successful reading time.
`voltage_polled` is true only when this snapshot attempted a voltage read.
Scheduled snapshots reuse the last table and status without advancing its time
or counting toward alarm recovery. `voltage_alarm_items` and `voltage_checked`
retain findings and coverage from that attempt. Its findings are also listed in
the current `alarms`/`alarm_items`: still active, not held, and not retirable
while the last read reports them. Its coverage is not repeated in `checked`.
The alarm tracker consumes each original read once, so clearing needs three
actual clean reads.
Normalized voltage measurements carry this
`observed_at` and a `retained` boolean. History preserves retained values with
those fields, drawing cached stretches dashed and showing the original read
time on hover; a recorder need not coincide with the short-lived polled snapshot
to retain the evidence. Failed reads remain null. Disabling BMC voltage does not
disable hwmon.

The same fields are provided with `fan_`, `temperature_`, and `current_`
prefixes, each defaulting to 60 seconds; `<table>_status` takes the same values
as `voltage_status`. Their row arrays remain `fans`, `temps`, and `power`. A
fan, temperature or current table in `error` keeps the values of the lines it
parsed; only voltage values become null. `<table>_scheduled_at` is the collector start time used to schedule
the next read; `<table>_observed_at` is the actual table attempt time. All BMC
normalized readings carry their own `observed_at` and `retained` fields. RAPL
power remains fresh and independent when BMC current polling is cached or off.
Voltage rows with explicit `State Asserted`/`State Deasserted` text have
`kind: "discrete"`; the UI groups them into one count. Voltage descriptors also
expose `selector` (`ipmi:<entity>:<sensor-number>` for BMC channels, the hwmon
`id` otherwise) for display configuration. `fan_policy` and `power_good_policy`
record the `fan_rpm_alarm_above` and `power_good_fault_state` rules the cached
fan and voltage tables were judged with; a change forces a fresh read.

Python `/api/sensors` and `/api/storage-health` also expose `measurements` lists
using the same descriptors as recording (collector sensors and SMART temperatures,
respectively). Stale snapshots provide no normalized readings. Compatibility
`power_rows` contains individual meters; it does not synthesize a PSU-input sum.

### `GET /api/alarms`

Current concerns and when they began:

| Field | Meaning |
|---|---|
| `schema` | `1` identifies the normalized alarm presentation used by the dashboard. |
| `now` | Server time in epoch seconds when this response was assembled; individual sources have their own observation times. |
| `active` | `{source, key, text, value, since, initial}` rows from the sources below. |
| `sources` | Each source's `status`, with available `ts`, `age_sec`, collector `expected`, `detail`, and `path`. A status other than `ok` means unknown, never clear; `missing` with `expected: false` means not configured. |
| `held` | Previously observed alarms that could not be re-checked, such as a failing drive that is asleep. |
| `reviewed` | Journal or BMC event evidence already reviewed by an operator. New evidence returns it to `active`. |
| `last_known` | Faults from unavailable/stale sources, with `last_observed` when known. These are retained evidence, not current confirmation or permission to retire/review. |
| `latched` | Resolved alarms awaiting explicit closure; `cleared_at` identifies the observed recovery. |
| `persistence` | Named read/write error messages for alarm memory, events, or remembered pools. Read-loss warnings remain visible for the server process even after later writes succeed. |
| `notes` | The server's setup hints and other notes, such as a reboot pending under a week or a scrub in progress. |
| `recent` | Up to 50 parsed events from the last 256 KiB of `logs/events.jsonl`, in file order. An unreadable or missing log returns an empty list; use `/api/alarms/history` for explicit read errors and completeness flags. |
| `retirement` | Metadata advertising whether retirement is supported and a password is configured. |
| `review` | Metadata advertising whether evidence review is supported and a password is configured. |

Held rows include `unchecked_since` (epoch seconds). Reviewable rows include
`evidence`, an array of opaque underlying-entry tokens. Reviewed rows also carry
`reviewed: {timestamp, note, evidence}`; `timestamp` is the review's epoch time.
Held rows can also carry this saved review. It describes previously inspected
evidence, not a successful current check; the row remains in `held` and cannot
be reviewed again while held.
Use the current row's `evidence` when submitting a review, not an older review's
tokens. Both capability objects contain `supported` and `password_configured`
booleans. Availability does not guarantee an individual row is actionable.

The sources are `state` (the 15-minute snapshot), `sensors` (the 60-second
snapshot), `dashboard` (fan rules, host checks, filesystem capacity,
`collector/state` / `collector/sensors` when a root collector stops reporting,
and the server's own faults: `hwmon/read` when a hwmon sensor read hangs for
over 10 seconds, `glances/stuck` when Glances survives SIGKILL (a hung kernel
call) and `filesystem/checks` when the filesystem checks fail, all critical,
and the warning `log/rollover` when `server.log` cannot be renamed),
`services` (a down target
unless it has `"alarm": false`, counted while the checks are fresh),
`containers` (confirmed expected-container faults and Docker collection failures), and
`plugin_cards` (a [plugin card](#get-apiplugin-cards) at warning or critical).
`sources.services.alarms` counts the targets that can raise one.
Rows can carry `severity` (`warning` or `critical`); a row without it is critical.
Fresh sources supply `active`/`held`/`reviewed`; unavailable sources supply
`last_known` from retained evidence. Source loss does not mutate alarm occurrences
or emit recovery events. The Alarms card and alarm history use this same response.

Service rows keep their separate service history and have no retirement or review.
Plugin-card alarms use the shared persistent alarm tracker and event log. Their
unchanged key is `card/<entry>.<card>`, with source `plugin_cards`; `since` stays
the same across warning/critical changes and restarts, and `initial_severity`
records the first observed level. A failed or pending run leaves open alarms
held, never cleared. Held plugin alarms support retirement but not evidence review.
`sources.plugin_cards` has
`status`: `ok` if any entry is currently healthy, `error` if none is healthy
and at least one is failing, or `pending` if all are pending. `ts` is the oldest
latest good run among currently healthy entries; `cards` counts their cards.
`partial: true` appears only when healthy entries coexist with failing or pending
entries. `failing` lists the ids of entries whose latest run failed, sorted, and
appears only when there is at least one; the Alarms card shows them as a warning
instead of "all clear".

`since` is epoch seconds from the server's alarm history; for a service outage it
is the first failed check. `initial: true` means an alarm was already present when
history began, so its real start is unknown. With collectors too old to supply
alarm keys, `key` and `since` are `null`.

See [alarms](operations.md#alarms) for the host checks, lifecycle, and interpretation
of stale or held findings; [configuration](configuration.md) owns the configurable rules.

The dashboard source can report `partial: true` when a host check cannot establish
coverage, including incomplete ZFS counters or scan information. Present findings
remain actionable; an empty finding list is not an all-clear for those checks.
Collector timestamps more than five seconds in the future are unavailable evidence.

### `POST /api/alarms/retire`

The additive `latched` array in `/api/alarms` contains resolved alarms awaiting
manual closure under `alarm_latch`. These carry `cleared_at` and retain their
original occurrence identity. Submit `{source, key, since, cleared_at, password}`
to close one (optional `note`). A returned fault or changed occurrence rejects
the old action with 409. Retirement never deletes historical events.

An active or held missing-pool row can advertise `retirement: "pool"`. For that row,
send `{source: "dashboard", key: "zfs/<pool>/missing", since, password, note?}`
to this same endpoint; `unchecked_since` is not required. The server rechecks
configuration, imported pools and disk labels, then removes the automatically
remembered expectation and closes the occurrence. Explicitly configured,
imported, or member-labelled pools cannot be retired this way. Later discoveries
are monitored again; no permanent ignore rule is created.

Pool expectation removal and alarm persistence are separate writes. On partial
failure the error says if the expectation was already removed; refresh before
retrying. A successful pool retirement records `reason: "pool_removed"`.

A last-known collector fault can advertise `retirement: "collector"` after
intentional uninstallation. Submit `{source, key, since, retirement: "collector",
password, note?}`. The server rechecks the occurrence, trusted uninstall marker,
absence of collector units and missing snapshot. Stale or unreadable snapshots
cannot authorize removal. Success records `reason: "collector_removed"`; no
retained history or hardware is changed.

Close another held occurrence with a JSON body containing
`{source, key, since, unchecked_since, password, note?}`. The optional `note` is a
string of at most 2,000 characters, saved with the `retired` event. Copy the
occurrence identifiers from `GET /api/alarms`. Returns 409 if that occurrence changed or is no longer held,
and 503 when no password is configured. The GET response's `retirement` metadata
advertises availability. See [operations](operations.md#alarms) for the UI workflow
and what retirement means.

Notes are readable through alarm history by anyone with dashboard access; the
password protects writing them, not reading them.

### `POST /api/alarms/review`

Mark existing journal or BMC event evidence as reviewed, using
`{source, key, since, evidence, password, note?}`. Copy `evidence`, an array of
1–256 nonempty opaque entry identifiers (each at most 128 characters), from the
current alarm. Only source `state` with a `journal/*`, `sel/memory`, or
`sel/hardware` key is eligible. The optional note has the same
limit as retirement. The server checks the occurrence and fresh evidence before
saving; a changed occurrence or evidence returns 409. Live conditions such as a
stopped fan cannot be reviewed away. Reviewed evidence stays in history and is
listed separately from current concerns. A new underlying log entry makes it
unreviewed again; older entries aging out do not.

Both actions return HTTP 200 with `{status: "retired" | "reviewed", source, key}`
on success, or a JSON `{error}` on rejection. They are occurrence-specific:
repeating a successful action can return 409. After a timeout, inspect current
state and history before retrying. See the
[agent guide's error table](alarm-actions.md#verify-file-results-and-handle-failures)
for validation, authentication, conflict, and storage errors.

Local agents can submit the same actions through request files without HTTP or a
dashboard password; see [alarm actions for agents](alarm-actions.md). Directly
editing the server-owned state or event log is not a supported action interface.

### `GET /api/alarms/history`

Takes `hours` (default 24), returning `{cutoff, now, events, truncated, skipped}`.
`cutoff` and `now` are epoch seconds. Events are sorted by observation time and
retain their log fields, including notes and occurrence identifiers. This is
hardware/host alarm history; service outages have their own history endpoint.

The reader scans at most 4 MiB from the end of `logs/events.jsonl`. `truncated`
means earlier bytes were not inspected, so relevant events may be missing;
`skipped` counts unusable records. A missing file means no recorded history,
whereas an unreadable file is an error. An empty event list does not mean the
machine was healthy: an ongoing fault may produce no events in the range.

`cleared` means the source checked the alarm and no longer reported it under the
current rules. This can follow a healthy reading, a rule change, a counter reset
or old log entries aging out; it does not establish that hardware was repaired.
`retired` means an operator closed an unchecked alarm, and `expired` means
evidence remained unavailable. `reviewed` records an operator review;
`reopened` records new evidence after review, or
review becoming inapplicable because complete evidence is unavailable
(`reason: "evidence_unavailable"`).

| Event | Additional meaning or fields |
|---|---|
| `raised` | First recorded observation of this occurrence; `initial` distinguishes an already-present finding. |
| `changed` | Updated reading (`value`, with previous `was`) or new underlying entries (`reason: "new_evidence"`). |
| `cleared` | No longer reported after the required checks; `active_for_s` is observed elapsed time, not proof of an uninterrupted fault. |
| `retired` | Explicit closure, with `unchecked_since` for held alarms or `reason: "pool_removed"` / `"collector_removed"` for intentional removal, and optional operator `note`. |
| `expired` | Held too long without a re-check; includes `unchecked_since`. |
| `reviewed` | Operator reviewed this `evidence`, with optional `note`. |
| `reopened` | Review no longer applies; `reason` is `new_evidence` or `evidence_unavailable`. |
| `boot`, `gap` | Source/tracker context rather than a specific alarm. Gap events include `from` and `to`. |

Events have an ISO timestamp and `source`; alarm-specific events also have `key`
and `text`, with occurrence fields such as `since` when known. Use
`(source, key, since)` to associate events with an occurrence; `(source, key)`
groups recurrences. File-action events additionally have `action_id`, matching
their request/receipt filename. API actions do not supply that field.

These are observations, not a continuous health trace. `initial: true` means
the fault was already present when first observed, and `after_boot: true` on a
clear event indicates it cleared after a reboot.

## Service checks

Configure targets with [`http_targets`](configuration.md).

### `GET /api/services`

Top-level `stale: true` means no check round has finished for several intervals;
the card and `/text` show the old results as stale. Each target has:

| Field | Meaning |
|---|---|
| `ok` | Whether the check passed; `null` before its first check. |
| `alarm` | Whether a failed check is listed in `/api/alarms` (the target's `"alarm"`, default `true`). |
| `status`, `ms`, `error`, `checked` | HTTP status, request duration, error, and check time. |
| `down_since` | Epoch of the first failed check in the current outage, at most a week back; `null` when up. |
| `uptime` | `{up, checks}` counts over the last `1`, `24`, and `168` hours. `checks: 0` means nothing was checked in that window. |

### `GET /api/services/history`

The outage grid, taking `hours` (default 24). For each target, `count` pairs of
`[passed, failed]` checks, one per `bucket_sec` seconds from `start`, with at most
300 buckets. `[0, 0]` means no checks in that bucket. `truncated: true` means the
log could not be read back as far as `start`.

## Plugin cards

Python backend only. Configure entries with [`plugin_cards`](configuration.md#plugin-cards);
the script contract is [plugins/README.md](../plugins/README.md).

### `GET /api/plugin-cards`

Always 200 and read-only: it answers from memory and never starts a run.

| Field | Meaning |
|---|---|
| `now` | Server time, epoch seconds. |
| `entries` | Per entry id: `{status, detail, ts, duration_ms, failure}` for its latest run. |
| `cards` | Every card, in config order and then the script's order. |

An entry's `status` is `pending` (no run has finished since the server started),
`ok`, or `error` with `detail`. A loop that misses its own deadline reads as
`error` with `detail: "runner stalled"`. `failure` is `null` after a good run;
after a failed one it is a report meant for debugging:

| Field | Meaning |
|---|---|
| `kind` | `not_found`, `not_executable`, `spawn_failed`, `timeout`, `exit_status`, `output_too_large`, `invalid_json`, `invalid_output`, `script_error`, `internal_error`, or `runner_stalled`. |
| `where`, `problem`, `got` | For `invalid_output`: the path into the output (`cards[0].series.depth.value`), the rule broken, and the value found, as JSON. For `invalid_json`: the parser's line and column and its message. |
| `argv`, `exit_code` | The configured plugin and arguments; the exit status, `null` when the run was killed. |
| `stdout`, `stdout_bytes`, `stdout_truncated` | The first 4 KiB the script printed, its full size, and whether it was cut. |
| `stderr`, `stderr_truncated` | The first 2 KiB of its error output. |
| `contract` | A link to the output rules. |

Both excerpts are visible to anyone who can open the dashboard; a plugin must
not print secrets to either.

Each card has `id` (`<entry>.<card>`; a placeholder for an entry with no good run
yet has the bare entry id), `entry`, `title`, `plugin`, `interval`, `history`,
`wide`, `info`, `status`, `detail` and `ts` (when the entry's latest run started). A card
whose `status` is `ok` also has `level` (`ok`, `warning` or `critical`),
`level_since`, `summary`, `series` (`{<key>: {value, label, unit}}`), `widgets`
(the layout, with defaults filled in), and `points`: its live chart window, up to
240 runs, as aligned columns `{t: [...], series: {<key>: [...]}}` for the charted
series, with one all-null series row at the start of each outage. Changing a
series' unit starts a fresh live trace for that series; stored history is unchanged.
A failing entry's cards keep their title but have `level: null` and no values:
a failed run is never shown with old values.

Each card's `info` is the effective public Info text (string or `null`): an entry's
configured string overrides script text, including an empty string to hide help.
Omitted/null config falls back to the last successful script text. Before any
successful run, the placeholder exposes configured text or `null`.

## History and recording settings

### `GET /api/history`

History records for `hours` (default 24), without the heavy fields `temps` and
`processes`, or `ip`. Where cpufreq sysfs exists, records also carry `cpu_freq`:
min/median/avg/max MHz over every core and burst sample, plus the hardware range.

New Python records carry `sensor_schema: 1`. Their `temps`, `fans`, `power`, and `voltage`
maps use source-qualified IDs as keys; values are numeric or `null` when unknown.
`sensor_meta` maps each metric and ID to its recorded descriptor, excluding the
redundant ID, metric and value. It retains labels, source, unit, identity scope,
thresholds and roles. Fans include both RPM and percentage readings. `power_totals`
identifies whole-machine meters; `power_total`, when present, selects one measured
total, preferring BMC meters. No component sum or residual is recorded.

The main history response omits `sensor_meta.temps` along with `temps`. Records
without `sensor_schema` retain their older shape. API clients must branch on the
schema rather than interpreting new keys as labels. Stored records are never
rewritten, deleted or merged during this transition.

`since=<timestamp>` (URL-encoded) returns only newer records. Responses include
`cutoff` (the window start, for trimming records a client already holds) and `now`
(the server's clock, for the next `since`), both epoch seconds. With `since`,
`truncated: true` means the read stopped before reaching `since`: refetch without
it. `skipped_lines` counts unreadable lines in everything the server parsed,
which can extend further back than the records returned.

New Python records include `collection` with actual `elapsed_sec` and
`burst_elapsed_sec`, attempted `samples`, readable CPU/network sample counts,
`network_complete` counts per direction, and `failed` source counts. These describe
attempted observations, not continuous coverage between records. `duration_sec`
retains its configured-duration meaning. Total elapsed time includes late IP, GPU,
snapshot, inventory and process reads, but excludes subsequent serialization and
file writing. Burst timing ends after the sampled CPU/network/disk/ping rounds;
the record timestamp keeps its existing position before the IP lookup.
Network completeness covers the counted interfaces
Glances returned, not proof that every host interface was discovered.

Per-GPU utilization/memory history includes `gpus[].id`: UUID when available,
otherwise a boot/process-scoped identity. `gpus[].index` is a numeric NVIDIA slot
or the vendor-qualified Glances ID (such as `amd0` or `intel0`). Other vendors
remain visible alongside native NVIDIA readings. Legacy records remain separate. Recorded
sensor limits and `rate_capped` notes are available in history tooltips.

SMART temperature readings use the physical drive inventory's identity and scope,
including its fallback for ambiguous hardware IDs. This can start a new temperature
series after upgrading; earlier history remains unchanged.

See [history configuration](configuration.md) for recording intervals, read limits,
and rate caps, and [operations](operations.md) for stored files and merging history.

### `GET /api/history/field/{name}`

One heavy field over the range, with `records` shaped as
`[{timestamp, <name>}]`: `temps` for every sensor, or `processes` for per-process
rows when process logging is enabled, or `plugin_cards` for plugin entries with
`history: true`. The corresponding history cards request these fields separately.

A record's `plugin_cards` is `{schema: 1, cards: {<entry>.<card>: ...}}`. A card
there is a reading (`{title, plugin, observed_at, level, series}`, written once per
good run, with every series' value, label and unit), or a failure (`{title, plugin,
status: "error", detail}`, while its entry is failing). A card absent from a record
had no new reading; that says nothing about its health. Floats are rounded to six
significant digits. Takes `hours` and `since` like `/api/history`.
For schema-1 temperatures each row also includes `sensor_schema` and
`sensor_meta.temps`, so it can be rendered without a live sensor inventory.

### Recording and settings endpoints

| Endpoint | Behavior |
|---|---|
| `POST /api/history/record` | Record now, rate-limited. |
| `GET /api/history/raw` | Download `history.jsonl` as recorded, including rates capped when each record was taken, without re-capping. Requires a password. |
| `GET /api/history/settings` | Current recording settings and `storage: {bytes, files, error?}` for retained history files/archives. |
| `POST /api/history/settings` | Update recording settings; JSON body with settings and `password`. Values follow the `config.json` rules: whole numbers as JSON integers in range, flags as `true`/`false`; otherwise 422 and nothing changes. Changes revert to `config.json` on restart. |

See [authentication](#authentication) for password transport and
[configuration](configuration.md) for setting meanings.

## Dashboard and terminal endpoints

| Endpoint | Response |
|---|---|
| `GET /` | Dashboard UI. |
| `GET /config.json` | Config as written, including `http_targets` URLs. Do not put passwords or tokens in those URLs. |
| `GET /themes/index.json` | Theme names for the picker, from `themes/*.css`. |
| `GET /text` | Console report; query options below. |
| `GET /tui.py` | Live terminal client, served so it runs without a checkout. |
| `GET /help` | Plain-text guide to `/text` and the JSON API, written for people and agents. |

For example: `curl "http://<host>:8080/text?width=$COLUMNS"`.

| `/text` query | Values or default |
|---|---|
| `view` | `latest`, `history`, `both` |
| `style` | `unicode`, `ascii`, `simple` |
| `color` | `auto`, `on`, `256`, `16`, `off` |
| `hours` | Defaults to 1–3 based on width and record interval |
| `width` | Defaults to 80 |
| `height`, `live`, `table`, `rows` | Further rendering options; `/help` gives usage on the running server |

See [operations](operations.md) for using the live terminal client.

## Lua backend differences

Both Lua installers use the same API implementation. See the [Lua guide](../lua/README.md)
for installation, configuration paths, and service behavior.

- `/api/4/*` reads Linux directly, without Glances. Supported names are `cpu`,
  `percpu`, `mem`, `memswap`, `network`, `fs`, `sensors`, `load`, `uptime`, and
  `system`; sensors provide temperatures and voltages. GPU, fan, power, host-alarm,
  root-collector, service-check, plugin-card, and process endpoints described
  above are absent.
- `/api/network-io` has the Python shape with `accounting_basis: "default_route_v1"`:
  the counted interface is the one holding the default route, or those named by
  `network_io.include`. An unavailable total omits `in_mbps` and `out_mbps`.
  History's `network` omits `interfaces` when none is listed.
- `/api/cpu-info`, `/api/ip-info`, `/api/ping`, and `/api/version` are available;
  version `build` is always `null`.
- `/api/list-endpoints` returns the Lua routes as `endpoints`, plus `backend: "lua"`
  and `history_metrics` for the supported history charts.
- Temperature readings include a history `key` derived from physical topology
  where available. Readings without a reliable, unique identity remain visible
  live but have `key: false` and are omitted from history with a log diagnostic.
- `/api/4/sensors` also includes hwmon `voltage` readings in volts, including
  battery and USB-C channels exposed through hwmon. Channel identity, rather than
  the display label, keys the history `voltage` map; `voltage_labels` supplies its
  display names. Unknown identities remain visible live but are not recorded.
  Labels are `<driver label or inN> [<chip>/inN]`, unlike Python's, and voltage
  rows have no `warning` or `critical`.
- History reads accept `hours` and report `cutoff` and `now`; they do not filter by `since`.
  They read at most `history.max_read_mb` (default 4 MiB) and report `truncated`
  when the range does not fit. The only `/api/history/field/{name}` route is `temps`.
  Lua history does not apply the Python rate caps. Its records hold `filesystems`
  keyed by mount point with a subset of the Python fields (see
  [Observation detail](#observation-detail-and-retained-evidence)).
- `POST /api/history/record` and `GET /api/history/settings` are available.
  `POST /api/history/settings` returns 501: edit `www/config.json` and restart
  instead. `/api/history/raw` is absent.
- `GET /api/history/tick` lets the installed timer or cron job trigger recording
  when due; it returns `{status: "ok"}`.
- The static dashboard, config, and theme index are served from `www/`.
  `/text`, `/tui.py`, and `/help` are Python-only. Lua HTTP has no authentication.

### Storage resource history

New Python records store `physical_drives`, `filesystems`, `zfs`, and `disk_io`.
The legacy filesystem `drives` projection is derived from `filesystems` for normal
history responses, manual-record responses, and text/TUI output, rather than stored
twice. Existing stored `drives` values remain authoritative, including empty/null
values. Raw exports preserve the stored shape; old records are never rewritten.
Physical rows include identity, hardware size, collector health availability,
self-test evidence, and device read/write stats.
Filesystem rows have their own identity, space and independent rate values (null
when unavailable/unsupported). ZFS pool rows carry GUID-based `id`, size, allocated,
free, utilization and `capacity_severity`; snapshot policy results include dataset,
pattern, creation time, observed age and explicit status. A stale pool observation
must not be plotted as current capacity or snapshot evidence.

`zfs.datasets` additionally carries `usedbysnapshots_bytes`, alongside `used_bytes`
(including descendants and snapshots), `referenced_bytes` and shared
`available_bytes`. Dataset history uses the existing GUID ID and dataset name;
physical-drive fill history derives distinct device/resource pairs from the
recorded associations and filesystem/pool capacities. Neither changes existing IDs.

`GET /api/storage-health` adds `physical_drives` even when the root collector is
missing. I/O include/exclude rules do not hide physical health. Reports that cannot
be associated with current inventory remain separate `collector_only: true` rows;
they do not inherit current device rates or supply current temperature descriptors.
Sleeping rows use `standby: true` and, when the same boot and kernel disk instance
are verified, `smart_retained: true`. `smart_observed_at` is the original SMART
read time (Unix seconds), distinct from the snapshot `observed_at`. Health,
self-tests and counters can be retained; `temperature_c` is null while asleep.
`power_mode` preserves the name already reported by smartctl. Informational
`start_stop_count`, `power_cycle_count` and `load_cycle_count` are numbers or null;
retained counters must not be plotted as fresh samples. Existing IDs are unchanged.
Each row's `power_on_hours` is the drive's own counter as of the collector's last
read (null without a report). The raw collector `drives` remain available. `zfs` includes the existing evaluated
`alarms` and `expected` pool evidence as well as pool/dataset/snapshot information.
`observed_at`
is the capture time; health, capacity, datasets and snapshots have independent
availability. Alarm rows/events can carry `severity: "warning" | "critical"`.
`GET /api/4/fs` keeps Glances-compatible keys but ZFS `size` and `percent` are null:
dataset available space is not the pool's hardware capacity. New clients should use
the resource ID rather than a mount path as a series key.
Filesystem selectors and labels accept the reported source or its canonical device
alias consistently in live and recorded data. Live queries use a separate ZFS rate
baseline, so they do not change recorded measurement intervals. A malformed Glances
filesystem response returns 502 with an empty list; it is not a successful empty
observation.

### Observation detail and retained evidence

Pool capacity is valid per field and pool: `capacity_status: "partial"` does not
invalidate another pool's numeric values or threshold alarms. Unavailable values
are null. Stale physical-drive reports retain `passed` and `self_tests` under their
existing `health_status` and `observed_at`; these are last-observed evidence, not
fresh readings. Stale self-test ages are not plotted as current measurements.

Temperature side-history responses preserve optional `collection` coverage
metadata. Lua filesystem responses include `free` (df's available bytes). New Lua
history records `filesystems` rows with a subset of the Python fields: `id`
(`fs:mount:<mount point>`), `mnt_point`, `used`, `free` and `size` in bytes,
`percent`, `inodes_used` and `inodes_percent`; there is no `fs_type`, `name`,
`mounts`, `identity_scope` or I/O. Earlier Lua records have `drives` and chart as
separate "(legacy)" series. Older records remain readable with gaps for absent
fields. Ordinary alarm `changed` events omit bulk `evidence`; current
alarm rows and review records retain it. These changes affect future records only:
measurement and event history is intentionally kept forever, without automatic
deletion or rewriting.

## Docker containers

### `GET /api/containers` (Python)

Returns the scheduled observer's sanitized snapshot; reading it does not inspect
Docker, advance alarm counters or refresh observation age. Disabled monitoring
returns `enabled: false`, `status: "disabled"`, empty rows and expectations.

With `containers.source: "collector"`, the observer reads the root snapshot
instead of Docker/Glances. `source`, `every_s`, `sample_id` and `source_cursor`
identify its source and effective sampling interval. Collector rows include
`observed_at`, `metrics_observed_at`, boot-bound monotonic observation times,
`started_at`, and per-row `metrics_status`. Partial resource failures leave valid
numeric fields intact; `metrics_status: "partial"` does not invalidate all rows.
Repeated samples retain the original resource times. Stale/missing collection
leaves expected states unknown and resource values null. Full producer and
consumer timing details are in the [collector contract](container-collector.md).

```json
{
  "enabled": true,
  "status": "ok",
  "error": null,
  "metrics_status": "ok",
  "fetched_at": 1796000000.42,
  "age_sec": 4.1,
  "rows": [{
    "id": "docker:<full-64-character-id>",
    "container_id": "<full-64-character-id>",
    "engine": "docker", "name": "photos",
    "state": "running", "health": "none",
    "restart_count": 0, "recent_restarts": 0, "crash_loop": false,
    "cpu_percent": 120.5, "memory_bytes": 268435456,
    "memory_limit_bytes": 2147483648,
    "rx_bytes_s": 12000, "tx_bytes_s": 500,
    "read_bytes_s": 0, "write_bytes_s": null
  }],
  "expected": [{
    "id": "photos", "engine": "docker", "name": "photos",
    "container_id": "<full-64-character-id>",
    "outcome": "satisfied", "reason": "running"
  }]
}
```

State status is `pending`, `ok`, `error`, `stale`, or `disabled`; metrics have their
own status. More than three check intervals without a fresh observation is stale.
Age advances independently of API reads. In direct mode `fetched_at` marks the
completed fetch, not the generation time of Glances stats. In collector mode it
marks the source attempt, or the local availability check when source data cannot
be used; resource observation times remain separate. `health` is `none`, `starting`,
`healthy`, `unhealthy`, or `unknown`. Docker lifecycle is separate from health.
`restart_count` is Docker's RestartCount (restart policy restarts);
`recent_restarts` is its growth over the last 10 minutes seen by this server.
`crash_loop` becomes true at 2 or more and false only after 10 minutes with none.
Missing numbers are null, including rates for stopped containers. CPU is per-core
percentage, RAM excludes reported inactive file cache, rates are bytes/second.

A failed Docker round keeps the prior rows for identity: their `state` and
`health` are the last observed values, to be treated as unknown unless `status` is
`ok`; resource values are null, expectations become `unknown`, and `error` gives
the reason (null on a successful round). Only `ok`
observations can yield `satisfied` or `violated`. Missing expected containers have
an expectation row with a null `container_id`; the card supplies a placeholder.
Glances-only failures leave Docker state checks valid. No raw inspection data,
commands, environment, mounts, labels, or health-check output are returned.

History stores the same snapshot under the heavy `containers` field when enabled.
`GET /api/history/field/containers?hours=24` fetches it separately; regular history
omits it. Numeric traces are identified by engine and full container ID and leave
gaps for unavailable readings. Lua advertises neither endpoint.

`GET /api/alarms` and its history include source `containers`, with stable keys
`expected/<expectation-id>` (critical) and `collection` (warning). They use existing
persistence, notifications, held/latched alarms, and retirement actions.
Configuration retirement events have reason `expectation_removed` or
`monitoring_disabled`; they are not recovery observations or operator actions.
