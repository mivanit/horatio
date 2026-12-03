# Changelog

Releases are `vX.Y.Z` git tags (see [versions and updates](docs/operations.md#versions-and-updates)). Add changes under
`## [Unreleased]`; `make release V=X.Y.Z` turns that section into the release.

## [Unreleased]

## [0.7.0] - 2026-12-02

### Summary

Changes since 0.6.0, in short; the full list is under Changes.

- **Dashboard look:** one badge style for every state, one tooltip for every
  hover text (a mouse click copies it), and one way to write times, units and
  missing values (`--`, never a made-up `0`).
- **Processes:** columns fit the card and their numbers; drag a header edge to
  resize, or use the new fit button.
- **ZFS and power:** a bar per pool split by its largest datasets, scrub and
  error badges that follow the pool's alarms, and power parts in their cards'
  colors.
- **Containers, Filesystems, Drive Health:** leaner tiles that keep problems in
  view and move details to Info.
- **Fixes:** an OpenWrt router that cannot read `/proc/stat` or
  `/proc/loadavg` reports no data instead of 0; stopping the dashboard no
  longer waits about 90 s for a stuck Glances, which now pages once.

### Upgrade requirements

- **Python:** run `./install.sh --update`.
- **OpenWrt:** run `sh lua/install-openwrt.sh --update` for the CPU and load
  fix.
- **Configuration:** no new or changed settings.
- **Custom themes:** rules for `.power-bar`, `.power-seg`, `.power-legend`,
  `.status-badge` or `#data-tip-tooltip` no longer match anything; use
  `.segment-bar`, `.segment`, `.segment-legend`, `.hw-pill` (with `-ok`,
  `-warn`, `-bad`, `-info`, `-muted`) and `#ping-tooltip`. See themes/README.md.
- **Behaviour changes to expect:**
  - Readings that are missing show `--` or "No data" where they used to show
    0, including the Network total when an interface reports no rates or there
    is no interface but loopback.
  - The ZFS scrub badge turns red when the scrub is overdue or never ran, and
    on ZFS before 2.3 it reads "scrub unknown".

### Changes

- **Processes columns** are fitted to the card when the table first loads,
  with no horizontal scrollbar unless the number columns alone are wider than
  the card: text columns end in "…" (in full on hover), numbers are never cut,
  even once they grow (each number column fits its widest plausible value). A
  card too narrow for the numbers scrolls and keeps the text columns readable.
  The card's new fit button fits them again, after a resize for example. Drag a
  column header's edge to set your own widths, kept per browser; the fit button
  and Reset Layout drop them.
- **Temperatures and fans:** the hover tooltip is no longer cut off at the
  chart's edge, and a left click copies its text.
- **Memory and GPU memory:** the GiB axis has whole-GiB ticks, not repeated
  labels such as "3 GiB, 3 GiB, 2 GiB".
- **Containers:** state and health are separate colored badges; uptime,
  restarts and a crash loop show under the name; network and disk rates appear
  when the card is wide.
- **ZFS pools:** each pool shows used / size with the percentage on the right,
  then a bar split by its largest top-level datasets, the rest and free space.
  Pool state, the last scrub and any errors are badges; errors are red, and
  zero errors are not shown. The scrub badge follows the pool's alarms (red
  when never scrubbed or overdue) and reads "scrub unknown" when zpool gives no
  scrub details (ZFS before 2.3), rather than claiming there was none.
- **Power colors** follow the cards: CPUs in shades of the CPU blue, RAM in
  the Memory green, each GPU in its GPU-card color, anything else grey.
- **Power and ZFS bars:** hovering a part or its legend entry shows its details
  in the same tooltip as the charts and highlights it; a click copies them.
  Themes set the height with `--segment-bar-height`.
- **One tooltip:** every hover text on the page, chart tooltips included, shows
  at once in the page's own tooltip instead of the browser's; clicking text
  that is not a control copies it with a mouse (a tap on a touch screen only
  shows it). Screen readers get the text as the element's description.
- **One badge style** for states: containers, ZFS, services (up, down,
  pending, stale), hardware findings (critical, warning, unchecked, last
  known) and voltage status flags.
- **Filesystems:** used / size, the percentage on the right and colored read
  and write rates; device, mounts and ZFS space details moved to Info. The
  header shows the fullest filesystem; ZFS Pools' shows the fullest pool.
- **Drive Health:** what a drive holds, its powered-on hours and collector
  notes moved to Info; a read error and grown defects past baseline stay on
  the tile.
- **Headers:** Processes shows "of N" processes, Containers "N / M running".
- **Times** are written one way everywhere: "45s", "12m", "3h 5m", "2d 4h".
- **Units:** sizes are binary (GiB), rates decimal (MB/s). Process network and
  disk rates were KiB/s labelled KB/s; container rates are now in KB/s or MB/s.
- **Missing values** read `--`, never `0`: CPU, memory, swap and load without
  a reading keep their last value and show "No data", and a process seen only
  by nethogs, pidstat or nvidia-smi has a blank CPU cell, not 0.0%. A ping
  target without a latency reads "down". `N/A` and `?` are gone. The Network
  card's fallback total is no data when an interface has no rates.
- **OpenWrt:** a router that cannot read `/proc/stat` or `/proc/loadavg`
  reports no CPU or load reading (the card shows "No data") instead of 0% busy
  or a load of 0 on 1 core, and records no zeros in history.
- **Stuck Glances:** stopping the dashboard no longer waits about 90 s for a
  Glances process stuck in the kernel, and the `glances/stuck` alarm is its
  only notification (the watchdog sent a second one).
- **Themes:** custom themes that styled `.power-bar`, `.power-seg`,
  `.power-legend`, `.status-badge` or `#data-tip-tooltip` need updating: they
  are now `.segment-bar`, `.segment`, `.segment-legend`, `.hw-pill` and
  `#ping-tooltip` (see themes/README.md). The high-contrast theme enlarges the
  new small text.

## [0.6.0] - 2026-12-02

### Summary

Changes since 0.5.0, in short; the full list is under Changes.

- **Missing drives** (Python/Linux, on by default): whole drives are remembered
  by hardware identity and a warning is raised when one disappears, mounted or
  not. USB and removable media are opt-in; `exclude`, `critical` and `bays`
  tune it. Intentional removals are retired from the alarm controls.
- **Root container collector** (Python, opt-in): a separate root service reads
  Docker, so the dashboard and Glances need no Docker socket access.
- **BMC polling per table:** fan, temperature, current and voltage each have
  their own interval or can be turned off; voltage defaults to every 15
  minutes. Readings between polls are cached, marked as such in history, and a
  cached fault stays active.
- **Power-good alarm:** a BMC "PG" flag in its fault state now alarms; before,
  ipmitool reported it as ok.
- **Layout:** `card_order` sets a host-wide card order, and a single card can
  open on its own in a new tab.
- **Voltage display rules:** `voltage.include`, `exclude` and `labels`.
- **Failures that page instead of hanging or spamming:** a hung sensor driver,
  a stuck Glances, alarm state that cannot be saved and journal floods each
  raise one alarm or notification instead of freezing the server or logging
  every few seconds.
- **server.log is never deleted:** it rolls over at 5 MiB into
  `server.log.<time>` files that are kept.

### Upgrade requirements

- **Python:** run `./install.sh --update`. It also updates an installed root
  collector; the new collector is needed for per-table BMC polling, the
  power-good alarm and bounded journal capture.
- **OpenWrt:** run `sh lua/install-openwrt.sh --update` for voltage precision
  and history label filters.
- **Configuration:** every new setting is optional with a default. An invalid
  `drive_presence` or `voltage` block stops the server at startup with the
  reason in the journal, so check the journal after upgrading. An invalid
  `bmc_tables` or `power_good_fault_state` in `/etc/horatio/config.json` is a
  `config/...` alarm instead.
- **Behaviour changes to expect:**
  - Missing-drive monitoring starts on its own. The first scan learns the
    drives present; check `/api/storage-health` → `drive_presence`. A device
    without a unique identity raises a "Drive presence cannot be fully
    verified" warning; exclude it by `path:`, `bus:` or `model:`.
  - On a machine whose BMC reports power-good the opposite way from Dell, set
    `power_good_fault_state` to `"deasserted"` (or `null` to turn it off).
  - BMC voltage is read every 15 minutes instead of every minute; set
    `bmc_tables.voltage.every_s` for another interval.
  - Plugin cards lose the generic Info text; add `info` to show your own.
  - Existing `server.log.1` to `.5` stay; new rotations become
    `server.log.<time>`.
  - Container collector mode: rerun `./install.sh` after changing
    `containers.source`, so the service's Docker socket access follows it.

### Changes

- **Single-card view:** ctrl- or middle-click a card's full-width toggle to open
  just that card in a new tab (`/?card=<id>`), with taller charts. The tab saves
  no layout changes; history-view links work in any browser. See [choosing cards](docs/configuration.md#choosing-cards).
- **Missing drives:** Python/Linux remembers reliably identified whole drives by
  default and warns when one disappears, including unmounted drives outside a
  pool. Intentional removals can be retired from the alarm controls. Uncertain
  identity and unreadable inventory never count as recovery. No extra SMART
  reads are made. Serial metadata discovered later is retained for subsequent
  identity fallback; conflicting serials remain uncertain. `include`, `exclude`
  and `critical` take hardware IDs or `path:`/`bus:`/`model:` globs; `bays`
  alarms when a port is empty, whichever drive was in it. USB drives and
  removable media are ignored unless included; empty card-reader slots are
  skipped. One unidentifiable device is reported but no longer stops checking
  the other drives. A drive behind a SAS HBA that has no WWID is identified by
  its SCSI serial (VPD page 80), and all-zero placeholder IDs are ignored. See [drive presence](docs/drive-presence.md).
- **Configured layout:** `card_order` sets a host-wide default, with browser
  overrides and consistent placement for late plugins and history views.
  Reset Layout restores the configured default. See [card order](docs/card-order.md).
- **Root container collection:** optional `containers.source: "collector"`
  supplies lifecycle, health and CPU/RAM/disk/network metrics without dashboard
  or Glances Docker socket access. The independent root service has a configurable
  10–300-second interval (default 60), handles partial resource failures and
  retains observation times in history. Container-only installation is supported;
  update/install it with `./install.sh --container-collector`, configure both
  sides, and restart the services. See [container collector](docs/container-collector.md).
  Crash-loop restoration preserves container IDs across dashboard restarts and
  source changes, so replacements do not inherit another instance's fault and
  an existing fault still requires an observed quiet period before recovery.
  When the dashboard selects collector mode, the installer hides the Docker
  socket from the dashboard and Glances (`InaccessiblePaths=`), even for a user
  in the `docker` group. Direct mode retains local socket access. Rerun the
  installer after changing the source to update the service's socket policy.
- **BMC polling:** each table supports its own `{"every_s": ...}` interval or
  `false` to disable, under `bmc_tables` in `/etc/horatio/config.json`. Voltage
  defaults to 900 seconds; fan, temperature and current default to 60 seconds.
  Changes apply on the next collector run. A table counts as due up to 30 s
  early, so timer jitter never skips a minute. An invalid setting or unknown
  table name is a `config/bmc_tables` alarm; that table keeps its default and
  the other sensors are still read. RAPL, hwmon and GPU readings remain
  independent. Update the installed root collector to use these settings; an
  existing `/etc/horatio/config.json` is kept, and the defaults apply until you
  add the new keys. See
  [collector configuration](collector/README.md#config-etchoratioconfigjson).
- **Cached sensor readings:** each BMC table keeps its read time and alarm
  evidence between reads. A fault the last read reported stays active (red, not
  retirable) between reads. Clearing counts actual reads only: three clean
  reads in a row, about 30 minutes for voltage at 900 s. Disabled tables and
  failed reads have distinct statuses. History draws cached readings as dashed
  segments with triangle points and shows the read time on hover, including
  fan ranges and temperature maxima that contain cached readings. The Power
  card shows no "Other / unattributed" remainder while the whole-machine meter
  or any component reading is cached.
- **Voltage display:** dashboard `voltage.include`, `exclude` and `labels`
  rules select and rename channels in the card and history without changing
  collection or alarms. They are checked at startup like `filesystems` and
  `disk_io`. Discrete status flags are grouped into one count and are not
  written to history; numeric channels without a reading remain individually
  visible. History hides voltage series with no reading in the range, and the
  rules also match records written before this release.
  Lua history label filters now match its live readings, and Lua JSON responses
  preserve voltage precision instead of rounding readings to two decimal places.
- **Power-good alarm:** a BMC voltage flag with `PG` as a word in its name
  ("VCORE PG", "PS1 PG Fail", "CPU_PG") in its fault state raises an alarm.
  ipmitool reports every such flag as `ok`, so this fault was silent before. The
  fault state is per machine: collector setting `power_good_fault_state`,
  `"asserted"` by default (Dell), `"deasserted"` for the opposite convention,
  `null` = off.
- **History read budget:** the Python `history.max_read_mb` default is now
  192 MiB (was 128), so a full day fits on hosts with BMC sensors.
- **API:** `/api/sensors` adds, for each of `fan`, `temperature`, `current` and
  `voltage`, `<table>_status` (`ok`, `error`, `disabled`, `unavailable`),
  `_every_s`, `_observed_at`, `_scheduled_at`, `_polled`, `_alarm_items` and
  `_checked`. BMC measurements carry `observed_at` and `retained`; voltage
  measurements carry `selector` and `kind`. See
  [the API](docs/api.md#get-apisensors).
- **Process table:** values and units stay on one line, columns have more room,
  and horizontal scrolling stays inside the card on mobile and resized layouts.
- **Plugin card Info:** the generic Info text (script, interval, where failures
  are reported) is gone. A card shows its script's optional `info` text, or the
  entry's `info` from config, which overrides it (`""` hides help; omitted/null
  falls back). Without text the Info button is hidden. Both
  sources are public plain text, limited to 600 characters and cleaned like
  summaries. Script changes take effect on the next run; config changes require
  a restart.
- **server.log is never deleted:** it still rolls over at 5 MiB, now by renaming
  it to `server.log.<time>`, kept forever; before, only the newest five 5 MiB
  files were kept and older ones were deleted. A rename needs no free space, so
  a full disk cannot stop it; if it fails anyway, the `log/rollover` warning is
  raised and the rename is retried once a minute.
- **Stuck sensor driver:** a hwmon read that hangs in the kernel no longer
  freezes the whole server. It is given 10 seconds in its own thread; after
  that the critical alarm `hwmon/read` is raised, fan alarms are held, and
  sensor requests fail at once until the read returns. A timeout also notifies
  when the dashboard has no previous alarm history.
- **Alarm state that cannot be saved** (a full disk) is logged and sent to ntfy
  once per outage instead of a traceback every pass, and no longer stops
  retire/review requests from being answered. Failed saves retry on the next
  tracker pass, and successful recovery clears the persistence error.
- **Journal errors:** capture is bounded by an entry window, 4 KiB per line and
  8 MiB total input. Truncation raises a collection alarm and marks counts as
  partial. Incomplete captures cannot clear previous journal alarms or supply
  complete review evidence.

## [0.5.0] - 2026-12-01

### Summary

Changes since 0.4.0, in short; the full list is under Changes.

- **Docker containers** (Python, opt-in): strict lifecycle and health checks for
  configured expected names, Glances resource readings, a compact live card and
  resource history by container ID. Persistent alarms distinguish unknown
  collection from confirmed missing or unhealthy containers.
- **Phone notifications** (Python backend, opt-in): alarms that are raised,
  come back, change severity or clear, service outages and recoveries, and
  other dashboards that stop answering, sent through your own ntfy server or
  ntfy.sh. `python/server.py --setup-notify` sets them up. Repeats within a day
  arrive silently.
- **Alarm lifecycle**: plugin-card alarms join the persistent alarm history.
  `alarm_latch` keeps chosen resolved alarms on screen until someone closes
  them, and `alarm_held_expire_days` sets how long an unchecked alarm lasts.
  Alarm history shows severity changes.
- **Filesystem alarms**: non-ZFS filesystems alarm at 85% and 95% full, for
  bytes and inodes, and clear 5 points below. A check that itself fails is a
  critical alarm.
- **Storage history**: three views, Physical Drives, Filesystems / Datasets
  (including unmounted ZFS datasets and snapshot usage) and ZFS Pools, opening
  on used space.
- **Storage that cannot be refreshed** keeps its last known values, marked
  "(unverified)" or "(stale)" and drawn dashed in history, instead of
  disappearing.
- **Voltage**: a Voltage card and history for hwmon and BMC voltage channels
  (Python and OpenWrt); a BMC voltage sensor past its own threshold is an alarm.
- **Collector and disk failures page**: a root collector that stops reporting
  is a critical alarm, and a full disk no longer stops alarms reaching the phone.
- **Power**: separate RAM (RAPL DRAM) readings count as components,
  `power_components` includes or excludes readings, and without a
  whole-machine meter the headline shows a `≥` lower bound.
- **Sleeping drives** keep their last real health and test readings, labelled with
  the read time in badge hover and Info. A drive that last read FAILED (or a
  failed self-test) stays red while asleep. Old temperatures are hidden; alarms stay
  held. Physical Drives history adds start/stop, power-cycle and head-load counts
  when reported. Routine standby notes no longer appear as alarm notes.
- **Disk identity**: SATA disks without a WWID keep one history series across
  reboots, using udev's serial.
- **Units**: sizes use binary units (KiB, MiB, GiB, TiB) everywhere, `/text`
  included.

### Upgrade requirements

- **Python:** rerun `./install.sh` (or `./install.sh --update`). It offers
  notification setup; answer N to skip it. The installer also updates an installed
  root collector; its new version is needed for sleeping-drive retention, spin
  counters and BMC voltage alarms.
- **OpenWrt:** run `sh lua/install-openwrt.sh --update` for the new history
  record format.
- **Configuration:** every new setting is optional with a default. An invalid
  `filesystem_alarms`, `alarm_latch`, `alarm_held_expire_days`,
  `power_components` or `containers` (a misspelt key included) stops the server
  at startup with the reason in the journal, so check the journal after upgrading.
- **Dependencies:** Glances 4.5.9 or newer, plus `docker` and `python-dateutil`
  for Glances' containers plugin; `./install.sh` installs them from the lockfile.
- **Docker:** container monitoring is off until `containers.enabled` is true, and
  needs access to Docker, which is root-equivalent; see
  [Docker containers](docs/configuration.md#docker-containers-python-backend). The installer never grants it.
- **Behaviour changes to expect:**
  - Non-ZFS filesystems already over 85% full raise alarms right after the
    upgrade. Change the limits under `filesystem_alarms`.
  - The power `≥` subtotal and the PSU warning include RAM, so they read
    higher. `power_components.exclude` takes it out.
  - SATA disks that now get a udev ID start one new history series, and a
    label set for such a disk's old boot-scoped ID no longer matches.
  - Router (Lua) filesystem charts start new series; earlier lines stay as
    "(legacy)".
  - Filesystems history opens on used space including ZFS children and
    snapshots.

### Changes

#### History views

- History cards support multiple simultaneous views via **+ view**, with separate
  measurements, time ranges, trace selections and refresh controls. Views retain
  their layout and settings across reloads, including existing saved layouts.
  **H** opens or focuses a view; **×** closes only that view. Matching numeric
  views share requests, and the controls wrap on mobile.
- The **+ view** menu stays within short screens, scrolls to every choice and
  repositions when the screen rotates, using the shared dropdown picker.

#### Themes

- The theme picker groups readable names into Everyday, Retro, Cinematic and
  Accessibility, with palette swatches and a checkmark for the current theme.
  Custom files remain discoverable. The list scrolls on short screens and supports
  arrow keys, Home, End and Escape; saved theme choices keep their existing IDs.
- Long custom theme names fit the popup and mobile toolbar. Selecting the current
  theme or tabbing past the list returns focus to the theme button; closing a
  picker immediately also cancels its pending outside-click listener.
- Delayed theme-list requests cancel when the user moves elsewhere and have a
  bounded timeout. Startup validation cannot erase a newer theme selection.
  When the theme list cannot be read, the picker still offers the bundled themes
  and the current one.
  Classic's selected theme option has a visible white focus ring.
- Three more original retro/futuristic themes: Wiretap (violet and acid-green
  workstation), Vector (luminous geometric frames) and Afterglow (quiet charcoal
  with cyan seams). All use static CSS effects and keep plots and text sharp.
- Seven new themes: Parchment, Amber, Slate, Daybreak, Pixel Desk, Tabtop and
  Ripple. Ripple uses a lightweight CSS glass approximation; charts and tables
  stay opaque. The new themes use installed fonts and no external assets.
- Classic has a blue gradient control bar and a pale-blue title/readings strip
  inside each beveled frame; all card controls share its raised/pressed treatment.
- Improved small-text and numeric-scale contrast, visible keyboard focus,
  larger High Contrast labels, and theme-aware ping uptime colors.
- Classic's connection status has a gray field and its blue toolbar uses a white
  keyboard focus ring. Print's numeric scales darken at every step.
- Responsive column limits prevent narrow tablet cards from overflowing; the
  browser theme check covers five widths, loaded stylesheets and alert states.
- System reduced-motion preferences and Print also stop interpolated readings
  and initial chart tooltip fades. Glass themes support reduced transparency.

#### Notifications

- A topic must be 1-64 letters, digits, `-` or `_`, as ntfy requires; setup and
  `notify.json` refuse anything else. Messages still queued at shutdown are logged.
- Phone notifications through ntfy, Python backend only
  ([notifications](docs/notifications.md)). `python/server.py --setup-notify`
  sends them to your own ntfy server or to ntfy.sh with a random topic, and
  saves the settings in `notify.json`, a file visitors cannot fetch. Without
  `notify.json` nothing changes.
- Alarm raises, returns, severity changes and clears, plus service outages and
  recoveries, are sent. Changes are grouped per tracker pass, plugin run or
  service-check round, with no shared batching window. Initial collector and host
  faults are not sent, except filesystem check failures. Plugin faults notify even
  on their first observation, favoring an extra startup alert over a silent fault.
- Dashboards listed under `watch` are checked once a minute, with a message
  after 3 misses in a row and again when they answer. A dashboard behind a
  redirect (http to https, a reverse proxy) counts as answering; sends to ntfy
  do not follow redirects.
- An alarm that comes back within `repeat_quiet_hours` (default 24) of being
  published at its normal priority, at the same or a lower severity, arrives
  silently as an "again" line. A higher severity is always loud, as is a
  returning latched fault. A failed send, a full queue or a cut message never
  starts the quiet period. A review that lapses only because its evidence is
  unreadable is not sent.
- Nothing is retried. A message over 3,500 bytes is cut with a count of the
  rest.
- Setup refuses to run as root (the dashboard could not read the file). URLs
  and tokens are checked when the file is saved and when the dashboard starts.
  A saved token is kept only when the server's scheme, host and port are
  unchanged.
- `./install.sh` offers the setup until it is done, and says plainly when setup
  fails: the code and Python packages are updated, but the service was not
  rewritten or restarted. Its y/n questions take a whole answer, `y` or `n`;
  anything else (Enter, "yes", a typo) stops the install with an error instead of
  being read as "no" or spilling into the next question.

#### Alarms

- Failed event-log writes retain the actual events in memory while observations
  continue, preserving escalation, recovery and recurrence notifications. Quiet
  passes retry pending events; state saves and operator actions wait for the log.
- A failed alarm-state save no longer stalls container collection or startup
  reconciliation. The error remains in the log and API; later observations retry
  saving. Operator actions still require successful persistence.
- A container crash loop survives collection gaps, missing restart counts and
  counter resets until an unchanged count establishes a full quiet window.

- A root collector (`horatio-collect`, `horatio-sensors`) that is installed but
  not reporting, stale or unreadable raises a critical `collector/state` or
  `collector/sensors` alarm, sent even when already broken at startup. Before,
  only the Hardware card turned yellow.
- Alarms are sent to the phone before they are written to the event log, so a
  full disk no longer blocks them; the log failure is sent once, each alarm is
  sent once, and the lines are written when there is room again.
- Plugin runs that finish while Glances or a filesystem read is slow are
  recorded at once instead of waiting on the tracker and showing as stalled. A
  failed save of the alarm memory no longer repeats a plugin's events.
- Plugin-card warning and critical alarms use the persistent alarm history,
  keeping occurrence start and initial severity across restarts. Each completed
  run is recorded once, whatever the tracker is doing. Failed or invalid runs
  hold previous alarms, and held plugin alarms can be retired. Plugin evidence
  review remains deferred.
- New `alarm_latch` patterns (default `[]`) keep matching resolved collector,
  host and plugin alarms visible as "cleared, not closed" until closed with the
  settings password.
- New `alarm_held_expire_days` (default 30; `null` disables expiry) sets how
  long an unchecked alarm stays. Active faults and resolved latches are
  unaffected, and history is never deleted. Expired events read "expired
  without re-check" rather than quoting the current setting.
- New `filesystem_alarms.capacity` and `.inodes` warning and critical
  percentages, default 85 and 95, put non-ZFS filesystems into the alarm
  lifecycle; ZFS pools keep their own rules. A raised alarm holds until the
  reading drops `clear_margin_percent` (default 5) below its threshold, so a
  filesystem hovering at a threshold is one alarm; a held critical says when it
  drops to warning. A filesystem without a `/dev/disk/by-uuid` alias is keyed by
  mount point, so its alarm survives a reboot.
- If the filesystem checks themselves fail, a critical `filesystem/checks`
  alarm is raised (after about 90 seconds when only Glances is unreachable or
  answers with an HTTP error),
  instead of an error stopping the alarm tracker. Local filesystem collection has
  a 10-second deadline shared by live reads, recording and alarm checks. A stalled
  call encountered by the tracker raises the critical alarm without grace and
  notifies even at startup; three consecutive healthy tracker checks clear it. It
  cannot create an unbounded number of workers or indefinitely hold alarm updates.
  Excluded filesystems are skipped before inode collection.
- A ZFS pool or filesystem capacity alarm going from warning to critical is
  recorded as a severity change. Alarm history shows severity transitions and
  initial severity, and unchecked and resolved alarms are counted separately.
- Alarms card rows show their severity colour again (red, orange) instead of
  grey.

#### Storage and history

- Physical Drives history has an **Awake / asleep** view: a timeline of 30-minute
  cells from the collector's readings, counting EPC idle and standby modes
  (`IDLE_B`, `STANDBY_Y` and the like). A drive whose last reading was FAILED, or
  whose self-test failed, stays red while it sleeps; the hover says it is asleep.
- After a failed refresh, the Filesystems and Physical Drives cards stay marked
  failed until a fetch succeeds; a cached copy is never shown as fresh.
- Storage history has three primary views: Physical Drives, Filesystems /
  Datasets and ZFS Pools. New space charts open on used space. Device Activity
  and Snapshot Freshness stay separate. On a box without ZFS, Show All skips
  the ZFS views; they can still be opened by hand.
- Filesystems / Datasets includes unmounted ZFS datasets, with used (children
  and snapshots included), referenced and snapshot-used space. Dataset identity
  is the GUID and survives stale or failed metadata; a successful listing
  replaces renamed and deleted names. Live dataset rows show used, referenced,
  shared available space and snapshot usage.
- Physical Drives fill bars show used/size, in TiB from 1 TiB up, for each
  associated filesystem or pool, and history has a field per device and
  filesystem or pool pair. One pool's capacity failure no longer hides another
  pool's readings, and mirror copies are not added to pool fill.
- A failed storage refresh keeps the last known capacity without resetting
  observation times or the card's outage age. A bar whose drive association is not
  current is marked "(unverified)"; a current association with an old reading is marked
  "(stale)". History keeps stale capacity as dashed segments with a hover note;
  missing readings stay gaps.
- Storage cards restore their warning styling on the first successful refresh
  after a fetch failure, while retaining the original outage age during failures.
- A disk with no WWID and no sysfs serial (many SATA SSDs) is identified by
  udev's model_serial, so its history no longer starts a new series after each
  reboot. Disks in USB enclosures that pass their own identity through count
  too; not when udev has only the USB bridge's serial (it stays with the
  enclosure) or only the model (a blank serial). A VM's virtio disk with a serial
  set keeps one ID across reboots.
- Lua history records `filesystems` rows (bytes, keyed by mount point; a
  subset of the Python fields) instead of `drives`, so router Filesystems charts
  no longer label every line "(legacy)".
- Existing history IDs and series are unchanged, and no history is deleted or
  rewritten.

#### Containers

- Docker container monitoring (`containers` in `config.json`, off by default): a
  Containers card with state, health and Glances CPU, memory, disk and network
  readings, container history keyed by container ID, and alarms for each
  `expected` container that is missing, stopped or unhealthy, raised after two
  bad observations without an intervening good one (after startup grace).
  Health "starting" is shown as starting up and does not alarm. A warning is
  raised when Docker itself cannot be read. Horatio only reads
  Docker (list and inspect); a filtering read-only proxy can stand in for the
  socket.
- Unknown observations preserve failure counts but reset consecutive-good
  recovery counts. A crash loop (2+ automatic restarts in 10 minutes) is a fault
  until 10 minutes pass with no restart,
  and a `docker run --rm` job that disappears
  mid-round is skipped. Collection failures are logged with their reason.
- Container CPU/RAM readings share the Processes color scales. States are
  colored for running, transitional/unknown, stopped and failed containers,
  with configured expectation failures taking precedence.
- Glances bypasses ambient proxies for the configured Docker host, matching
  Horatio's direct connection while preserving other hosts' proxy settings.
- Container history uses a scrollable, keyboard-accessible legend so every
  instance remains selectable on narrow screens and after repeated recreations.

#### Power

- A Voltage card lists every available hwmon/BMC voltage channel, including
  battery and USB-C channels exposed by drivers, with per-channel history.
  Values use volts with millivolt precision; unavailable readings remain gaps.
  Python and OpenWrt preserve physical channel identities without inferring rails
  or applying generic voltage alarm limits. A BMC voltage sensor past its own
  threshold (status `nc`, `cr` or `nr`) is an alarm, like fans, temperatures and
  power.
- BMC voltage history uses sensor numbers to distinguish same-name channels;
  alarms and recovery checks now use those channel IDs too, preserving faults
  across label changes and preventing a healthy sibling from clearing them.
  Alarm labels distinguish same-name channels by sensor number;
  unidentified inputs remain live-only. Failed sources retain their channel names
  and ambiguous channel counts with unavailable values instead of silently
  disappearing. Voltage collection uses the budget left after existing GPU health
  reads.
- Power keeps its bar and legend visible; individual meter details move into
  Info. Without a whole-machine meter, known components show a `≥` subtotal.
- Separate RAPL DRAM readings count as components by default. New
  `power_components.include` / `.exclude` selectors choose independent
  readings; one selection drives the bar, the lower bound and the PSU warning.
  Individual history is unchanged. A misspelt key stops the server at startup.

#### Display and docs

- Explanatory notes on cards and history charts move into each card's Info
  panel. Network gets a header status like Disk I/O's: readings unavailable, no
  selected interfaces or partial readings, plus "Rate cap applied."
- Default layouts put all ordinary cards before Alarms, then Processes, custom
  cards and history. Saved layouts retain their positions; new custom cards
  arrive before history, and Reset Layout restores the default grouping.
- Added deployed-host configuration guidance for container and storage hosts.
  The collector example now matches the documented eight-day long-test age
  default; existing installed configurations are unchanged.
- Sizes use binary units (KiB, MiB, GiB, TiB) on the dashboard, in charts and in
  `/text`; the numbers were already binary.
- History axes display TiB above 2 TiB (or TB above 2 TB for decimal GB
  series), with round tick spacing such as 0, 0.5, 1, 1.5 TiB. Only axis
  presentation changes; recorded values and tooltip units stay unchanged.
- Physical-drive powered-on time is right-aligned and shows hours only; hover
  text adds years and seconds scaled to ks, Ms or Gs.
- Plugin warning and critical row text is coloured. Plugin documentation says
  plugin output is public and which labels are stored permanently.
- The demo's space history shows an upload, a deletion kept by snapshots, and
  cleanup, with unmounted datasets and consistent pool and filesystem numbers.

## [0.4.0] - 2026-11-30

### Summary

Changes since 0.3.0, in short; the full list is under Changes.

- **Plugin cards** (Python backend): a script in `plugins/`, listed in
  `plugin_cards`, becomes cards with values, meters, charts, text rows and a
  warning or critical level. Failing, pending or partial plugin checks show on
  the Alarms card. `plugins/README.md` is the contract.
- **Alarms** (was "Hardware health"): also lists service and plugin alarms,
  shows warnings in orange, and does not say "all clear" while a source is
  stale, failing, pending or unchecked.
- **Storage**: separate Physical Drives, Filesystems and ZFS Pools cards and
  histories. Drives show read-only SMART self-test evidence (long-test age, an
  overdue limit that defaults to 8 days) and power-on hours. ZFS pools get
  capacity thresholds and optional snapshot checks.
- **Sensors and power**: temperature, fan and power readings carry
  source-qualified ids and units (`sensor_schema: 1`), so duplicate names no
  longer overwrite each other. Headline power needs a whole-machine meter.
- **Network and disk totals** count real traffic: hardware interfaces (Python)
  or the default-route interface (Lua) for network, whole devices for disk. New
  Network Interfaces card; `network_io` and disk settings choose what counts.
- **Dashboard layout**: cards can be hidden, widened and reordered. The browser
  remembers the layout, open history cards and their ranges, open panels and
  sorts; Reset Layout clears all of it. Redesigned card controls and top bar.
- **Collector**: one shared time budget per run, removable media skipped with a
  note, sudo command text dropped from journal alarms, duplicate drive serials
  kept apart.
- **History**: a failing source no longer loses the whole record; the read
  budget is configurable (`history.max_read_mb`, Python default now 128 MiB);
  `history.ping_enabled`; more settings in the popup.
- **Internal**: the Python server is the package `python/horatio/`, and the
  frontend is split into several scripts. Entry points and commands are
  unchanged.

### Upgrade requirements

- **Collector:** after updating, run `./install.sh` so the root collector is
  reinstalled; most collector changes here need it.
- **OpenWrt:** older installations must update the source checkout manually,
  preserving `www/`, `config.json`, and `logs/`, then run
  `sh lua/install-openwrt.sh`. See the [migration instructions](lua/README.md#openwrt)
  for the renamed installer.
- **API clients:** history records now carry `sensor_schema: 1` readings with
  source-qualified ids. Older records are unchanged and still readable.
- **Behaviour changes to expect:** network totals drop on hosts with bridges,
  veths or tunnels, which were counted twice before; earlier history keeps the
  old sum. The default long-test limit is 8 days, not 7. On Python, a
  long-range history request can use up to 128 MiB, not 64; set
  `history.max_read_mb` lower on small machines.

### Changes

- The global history range picker's choice is now saved, so open history charts
  reopen at that range after a reload.
- Alarms card: pending or partial plugin checks are a warning ("plugin checks
  pending"), and a plugin-only problem turns on the card's warning border.
- With every card hidden, the header says "No cards shown" rather than claiming
  a connection.
- Power card: the no-breakdown line points to the readings listed below it.
- Python: the default `history.max_read_mb` is now 128 MiB (was 64), so a busy
  box's 24 h charts, at about 40 KiB per record, are no longer cut to about
  13 h. A long-range request can take about twice the memory it did. Lua stays
  at 4 MiB.
- Python: config.json warnings given at startup (an out-of-range history
  setting, say) are now in `logs/server.log` as well as on stderr. They are
  read before the log file opens, so they used to reach only the journal.
- Processes: a saved sort column that no longer exists, or cannot be sorted,
  is ignored, instead of leaving the table unsorted with no header marked.
- Dashboard: the top bar no longer draws over the title or makes the page
  scroll sideways at narrow widths. The controls wrap around a centred title,
  and below 1100 px the title gets its own row. The ZFS Pools "Snapshot
  history" button is an icon like the other card controls (its name is the
  tooltip), so that toolbar fits on one row. The per-card width button is
  hidden on narrow screens, where the grid is always one column. Hiding every
  card no longer turns the header status to a red "Disconnected".
- Collector: the default long-test limit (`smart_selftests.max_days`) is now 8
  days, so a weekly smartd test that finishes a little later than the week
  before no longer shows as overdue for a few hours. A drive whose readable
  self-test log has no successful long test (only short tests) gets the note
  "no successful long test on record" instead of a check that is silently off.
- Collector: removable media (USB sticks, card readers:
  `/sys/block/X/removable` = 1) are no longer queried with smartctl, so a stick
  plugged in for one run no longer leaves an "unreadable" alarm for weeks. Each
  skipped drive gets the info note "sdX: removable media, not SMART-checked", so
  a real disk behind a bay that reports removable is not left out silently.
- Collector: journal alarms and stored samples for sudo lines keep only
  "user : what happened" and drop TTY, PWD, USER and COMMAND, which could hold a
  password typed on the command line. Existing sudo journal alarms retire on
  their own.
- Plugin cards: C1 control characters, DEL and bidirectional overrides or
  isolates in anything a plugin prints become `�`, like C0 controls: in card
  text, in the failure detail (including a bad series name), in the
  stdout/stderr excerpts, and in the server log, where the stderr head is now
  written on one line.
- Plugin cards: a plugin that floods stderr no longer keeps the server reading
  at full speed until its timeout; after about 64 KiB the stderr pipe is paused
  and the plugin blocks, then times out.
- `examples/http-json.py`: a value read from a path starting with `_` or `@`
  (HAL `_links`, `@count`) no longer fails the card, and paths that are the
  same in their first 32 characters get distinct series names (`_2`, `_3`).
- Docs: the Lua backend's network total follows the lowest-metric IPv4 default
  route, so with a full-tunnel VPN or dual-WAN/mwan3 it counts one interface;
  set `network_io.include` to choose.
- Alarms card: a plugin whose script keeps failing is shown as "N plugins
  failing" with a warning row naming it, instead of "all clear".
  `/api/alarms` `sources.plugin_cards.failing` lists those entries.
- Lua backend: when a counted interface is new or its counters started over
  (pppoe-wan reconnecting), that window's network total is unknown, a gap in
  history, instead of a 0 that looks real. Matches the Python backend.
- Physical Drives shows each drive's power-on hours (and years) from its SMART
  counter; `/api/storage-health` physical rows carry `power_on_hours`.
- Long-test age past 65,535 power-on hours: ATA self-test logs wrap their 16-bit
  hours, which is now accounted for, so the overdue check keeps working on old
  drives. SCSI logs stop at 65535; such a test's age is unknown and the drive
  says so instead of silently dropping the check.
- Power bar: a PSU rating equal to `power_max_watts` now shows its dashed line
  at the right edge instead of hiding it. When no reading can be drawn as a part
  (for example only PSU input readings), the card says there is no per-part
  breakdown instead of showing an empty bar. A live card's ↻ waits for the poll
  already running rather than doing nothing, and does nothing while the page is
  paused. Live cards show no refresh age before their first successful fetch.
  The CPU core sort button no longer also reports a pressed state; its label
  says the order. A failed safe write no longer leaves its file handle open.
- The footer always links to GitHub alongside the version. Relative refresh ages
  use 10-second steps below a minute, then whole minutes. Filesystem labels and
  percentages share a baseline; physical-drive rates align beside model/capacity.

- The browser remembers more of the page across reloads: open history cards (with
  their range, unit, mode and min/max choices, and their place among the cards),
  which ⓘ panels, drive test details and folded Alarms sections are open, and the
  process table's sort. Reset Layout clears all of it along with the card order,
  visibility and widths, and closes the history cards. It also returns Columns
  to the default of 3.

- Every card's ⓘ now has an explanation; plugin cards say which script makes them,
  how often it runs and where the failure report is. Plugin cards have no refresh
  button (the page cannot make a script run sooner), and their buttons are named
  after the card. CPU Cores sorts by highest usage by default; the toggle still
  switches to core order. The power meter list and the disk accounting note are
  shown on their cards again instead of only inside ⓘ.
- Card controls use aligned SVG icons and a saved full-width toggle; Alarms is
  full width by default and cards share their grid row's height. Drive status
  badges expand test details, with associated filesystem/pool capacity bars below.
  Unknown filesystem I/O and generic Info filler are omitted.

- `/text`, `/api/history` and `/api/history/field/temps` no longer fail on a
  hand-edited history line whose `sensor_meta` is null or not an object; the
  reading is shown without its metadata. `/text` now applies a `temp_thresholds`
  entry to an old-format reading named like `Tctl [k10temp/temp1]` by its plain
  name, as the dashboard page already did.
- Internal: history, service and event appends share one function, and the
  alarm memory, action receipts and the password file share one safe-write
  helper; a failed alarm-memory write no longer leaves a `.tmp` file behind.
- Dashboard cards use a separate controls row with Info and refresh age. Physical
  Drives and Device Activity are separate cards; test results, powered-on age and
  due thresholds have compact fields. Total Disk I/O is labeled explicitly and
  rate units stay together. Power uses one segmented bar with raw meters in Info.
  CPU Cores can switch between core order and highest utilization, remembered by
  the browser. History data and formats are unchanged.

- `/text`: the history table (`table=1`) keeps the columns that fit the width,
  in the usual order, and says how many it left out; it used to be about 100
  columns wide at any width. A power sensor with a long name is shortened to fit.
  `/api/list-endpoints` now lists `/history/raw`, and a test checks the list
  against the server's routes.
- Plugin error fallback preserves the failed run's timestamp and duration and
  inserts one live-chart gap per outage, even when normal error recording fails.
- Internal: `static/app.js` is split into `cards.js`, `processes.js`,
  `alarms.js`, `poll.js`, `history.js` and `app.js`, loaded in that order by
  `index.html`. Code moved whole and unchanged; `docs/development.md` ("Where
  frontend code goes") says what goes where, and a test checks the load order.
  The page now loads five more small scripts.
- Plugin cards now refresh text rows and chart labels, restart an affected live
  trace when its unit changes, and keep series names separate from timestamps.
  Unexpected processing failures mark readings unavailable. Saved and reset card
  ordering, duplicate history labels and the load example's awk compatibility are
  corrected. Stored history is unchanged.
- Correction to commit `3eaf42f`: unreadable or absent current ATA self-test status
  falls back to historical-log progress; it does not always mean "not running".
- History recording: a failing local read (GPU stats, sensors, the collector
  snapshot, the drive inventory, ZFS, CPU frequency limits, or one disk or
  network sample) is now counted as that source's failure instead of losing the
  whole record. Changing the record interval while a record is being saved no
  longer skips the recorder's bookkeeping. A `history.max_read_mb` that is not
  a number in range (`null`, `"abc"`, `0`) now falls back to 64 with a warning
  instead of stopping startup or reading nothing.
- `/text`: plugin card lines fit the width exactly (they were one column over),
  the Ping line wraps like Services, the Load and cores lines fit at the minimum
  width of 60, and `style=ascii` replaces non-ASCII characters in power labels,
  ping targets, service names, drive mounts, the title and the hostname.
- A collector snapshot whose `ts` is an integer too large for a float is reported
  as a bad snapshot instead of raising. `/api/storage-health` builds each response
  from one version of the alarm memory. `--set-password` creates the password
  file owner-only from the start and replaces it in one step.
- History settings: `history.ping_enabled` in `config.json` sets whether records
  ping (default `true`); before, ping could only be switched off until the next
  restart. The settings popup has a "Samples per record" field, so Reset now
  restores `sample_count` too. `POST /api/history/settings` rejects `true`,
  `10.5` and `"600"` for whole-number settings with a 422, as `config.json`
  already did; it used to store them as 1, 10 and 600.
- Plugin cards: put a script in `plugins/`, add it to `plugin_cards` in
  `config.json`, and its JSON output becomes cards with values, meters, charts of
  several traces, text rows and a warning or critical level. Cards at warning or
  critical are listed in `/api/alarms` (source `plugin_cards`), and entries with
  `history: true` record a `plugin_cards` history field. A failing script shows its
  error on the card, and `/api/plugin-cards` reports what broke, with an excerpt of
  its output. `plugins/README.md` is the contract; `plugins/examples/` has a load
  average script and a JSON-over-HTTP fetcher. Python backend only.
- The "Hardware health" card is now "Alarms": it also lists service-check and
  plugin-card alarms, tagged with where they come from. Its id stays `hardware`,
  so saved layouts and `hidden_cards` are unaffected.
- On the Alarms card, alarms with warning severity are orange instead of red, and
  a card with only warnings is orange. Existing ZFS capacity and snapshot warnings,
  already orange on the ZFS card, change colour here too.

- HTTP service alarms remain enabled by default. Set `"alarm": false` on an
  `http_targets` entry to opt out while retaining checks and outage history.
  This corrects the opt-in default described in commit `dee9e77`.
- Check snapshot freshness for ZFS volumes as well as filesystems, report current
  ATA self-test progress, and timestamp filesystem-rate observations under their
  existing lock so concurrent requests cannot reverse the measurement interval.
- Recover CPU Info after a failed manual refresh, base Network card availability
  on its own totals, preserve last-known alarm timestamps, and use pool-retirement
  wording for held missing-pool alarms. Existing history remains untouched.

- Internal: the Python server is now the package `python/horatio/`, split into
  files by area (`docs/development.md`, "Where server code goes"). `python/server.py`
  remains the entry point, so the service, the installer and the documented
  commands are unchanged, and no endpoint or stored file changes.

- Choose which cards are shown: an × on every card hides it, and Cards in the
  toolbar lists them with checkboxes. `hidden_cards` in `config.json` sets the
  default; the browser remembers its own changes, and Reset Layout returns to the
  default. Hidden cards are still recorded and are left out of the connection status.

- Use physical drive identities for SMART temperature history, keeping duplicate
  serials separate. Preserve AMD/Intel GPU identities in history and temperature
  readings, including machines that also have NVIDIA GPUs. Existing history is
  unchanged. Check history field API schemas against populated records, including
  collection metadata.
- Network totals now cover traffic entering or leaving the machine: hardware
  interfaces only, no longer every interface except loopback. Bridges, veths and
  tunnels repeated traffic the network card had already counted, so an upload
  into a Docker container showed "out" at about twice "in". Totals on such hosts
  drop from this version; earlier history is kept as recorded and labelled as
  the old sum. `network_io` (`include`, `exclude`, `labels`) changes the
  selection. With no hardware interface visible the total is unavailable until
  `network_io.include` names one.
- The Lua backend's network total is now the interface holding the default
  route (a router's WAN port), no longer every interface: forwarded traffic was
  counted on the WAN port, the bridge and the radio or LAN port alike. It serves
  `GET /api/network-io` and records per-interface rates, so the Network
  Interfaces card and its history work on routers. `network_io` selects other
  interfaces; without a default route the total is unavailable.
- Add a Network Interfaces card and history chart with one in/out pair per
  interface, and `GET /api/network-io`. History records store per-interface rates.
  `network_io.hide` leaves chosen interfaces off that card; all are shown by default.

- Remember duplicate SMART serials across collector runs so a sleeping or removed
  disk cannot lend its saved test result to another disk. Scope their alarms by
  boot and device so a healthy duplicate cannot clear another disk's failure.
- Keep valid capacity and alarms from healthy ZFS pools when another pool is unreadable.
  Preserve stale SMART verdicts and retain observed successful long tests across log
  rollover; never start tests or invent completion dates.
- Join live GPUs by identity, retain device trace selections across renames, narrow
  temperature tooltips, and show explicit gaps for unavailable filesystem fields.
  Router filesystem history now includes available space.
- Distinguish alarm refresh failures from collector failures, fold only journal
  overflow, and show an unconfigured drive collector neutrally. Avoid redundant
  persistence warnings and repeated bulk evidence in changed events.
- Preserve temperature collection metadata and start backup grace at first observation;
  use the observation clock for triggers occurring during capture.

- Reuse prepared chart values, line styles and range controls; share the disk and
  network process-capture flow without changing chart or capture behavior.
- Share filesystem source handling and one mount observation per shaping call.
  Recognize kernel root aliases so `/dev/root` does not hide the root filesystem;
  keep source checks for ordinary overmounts.
- Remove the test-only history reader and reuse existing numeric/alarm-response
  helpers. Keep the Chart.js pin in one place for installers and demo builds.

- Make the history read budget configurable with `history.max_read_mb`, retaining
  defaults of 64 MiB on Python and 4 MiB on Lua. This never limits retention.
- Store filesystem history once; derive the legacy drive-usage view for API and
  terminal clients. Keep old records and raw exports unchanged.
- Use normalized GPU descriptors without overriding their limits from another
  snapshot; retain legacy-server fallback and user display overrides.

- Keep the rest of a history record when reading hardware sensors or shaping
  filesystems fails for any reason, not only an I/O error; the failure is counted
  against that source.

- Normalize physical-drive health once for live readings and recording; preserve
  unmatched collector evidence and keep health visibility independent of I/O
  exclusions. Filesystem aliases have consistent selectors and labels.
- Separate live and recording ZFS rate baselines. Update drive-rate text without
  rebuilding health details or depending on the slower health refresh.
- Preserve supplied alarms during incomplete dashboard checks and display existing
  ZFS findings on its card. Failed commands do not invent expected pools, and
  events completing during a ZFS observation are not classified as future events.
- Allow disabling SMART overdue warnings globally or per serial while retaining
  test reports and failure alarms. Remove the declined Lua config fallbacks.
- Fix collector, chart, installer and state fixtures so the full suites complete;
  use the native Nixio filesystem API for Lua history storage accounting.

- Preserve other recorded metrics when filesystem responses are malformed; count
  rejected network rows as incomplete and include late reads in collection timing.
- Carry router temperature-history window bounds through its endpoint; label GPU
  histories using the latest timestamp and show Physical Drives clipping for the
  selected read/write direction. Alarm history now reports partial coverage, and
  Hardware's More issues disclosure keeps keyboard focus through refresh.
- Repair collector fixtures for shared timeout budgets and capture-start timestamps;
  extend existing regression coverage for the corrected contracts.

- Isolate recorder source failures, pace delayed samples without catch-up bursts,
  and expose actual collection timing and partial sample coverage. Preserve
  service-history startup uncertainty and show incomplete ZFS checks explicitly.
- Bound collector commands by a shared publication budget, timestamp capture start,
  reject future snapshots, and preserve backup trigger/grace evidence across reboots.
- Retire intentionally removed collectors through the existing password-protected
  alarm action. Transport up to 128 journal groups, collapsing after eight in the
  dashboard; incomplete or truncated evidence remains unreviewable.
- Use GPU UUIDs for utilization/memory history, show recorded temperature limits and
  rate caps in tooltips, and report retained history storage size in settings.
  Preserve alarm disclosure/dialog focus.
- Validate scrub-age limits. Router history now
  reports its time window; mail cache entries publish coherent keys and results.
- Follow fetched named branches during Linux updates. Serialize router updates,
  preserve earlier config backups and fail on readiness errors. Require clean main
  and increasing versions for releases, with an atomic push instruction.

- Hardware and alarm history share normalized current and last-known fault rows.
  Stale sources retain visible evidence without implying recovery or granting
  action eligibility; alarm/pool persistence failures are visible as degraded history.
- Retire removed, automatically remembered ZFS pools through the existing password-
  protected alarm workflow. Configuration, imported pools and member labels are
  rechecked; history is preserved and partial persistence failures are explicit.
- Scheduled, manual and post-action refreshes share response handling. Post-action
  reads use the existing queue, preventing older polls from overwriting newer
  alarm state and refreshing all storage cards consistently.

- Share NVIDIA query parsing and optional-field fallback between live and recorded
  readings. Drivers without memory-temperature queries retain their other history
  measurements, including UUIDs; nonfinite values stay unavailable.
- Physical Drives uses the same SMART temperature limits and configured overrides
  as Temperatures. Its default warning is now 50°C, matching the shared descriptor,
  instead of a separate 55°C fallback; explicit device limits are preserved.
- Remove superseded sensor helpers and dormant power-stacking logic; regression
  fixtures now exercise the production normalization and threshold paths.

- Normalize Python temperature, fan and power readings with source-qualified IDs,
  explicit units and recorded descriptors shared by live APIs, history and text.
  Duplicate names no longer overwrite other sources. GPU UUIDs identify sensor
  channels when available; uncertain identities explicitly limit continuity.
  Old history remains untouched and readable as separate legacy series.
- Show power meters independently. Headline power requires a measured whole-machine
  total; otherwise it is unavailable. The PSU warning can use known CPU/GPU parts
  without summing overlapping meters or creating a recorded total.
  API clients should support the new `sensor_schema: 1` records.

- Fan history labels use recorded metadata instead of the latest live inventory;
  older IDs honor aliases and have readable fallbacks before the first poll.
  Tooltips distinguish duplicate names. Generated chart summaries and GPU fan
  percentages no longer collide with real sensor names or RPM readings.
- Core-temperature bands respect each core's own limits; a global temperature
  threshold of zero now works in text output too.
- Coalesce slow dashboard polls and serialize manual refreshes with them so an
  older response cannot overwrite a newer one. Reconnect and visibility changes
  wait for configuration and endpoint discovery before starting polling.

- Separate Physical Drives, Filesystems and ZFS Pools views and resource histories.
  Physical capacity is no longer shown as the usage of attached filesystems;
  ZFS dataset space no longer masquerades as pool capacity. Bind aliases use
  resource identity; same-type overmounts are checked against their sources.
- ZFS dataset speeds come from independent objset counters where available;
  other filesystems explicitly report unsupported speeds. Add configurable
  filesystem selection/labels, pool-capacity warning/critical thresholds (80/90%),
  and opt-in snapshot selection, freshness limits and grace periods.
- Read-only SMART self-test evidence distinguishes attempts from successful long
  tests and reports powered-hour age, with a configurable seven-day overdue limit
  and serial overrides. Missing/ambiguous dates remain unknown; NVMe failure
  results are checked independently of the smartctl exit bit. ZFS members name
  their pool in drive membership. Reinstall the root collector for these changes.
- Preserve severity in alarm history, count cached ZFS observations once toward
  recovery, and recognize CANT_OPEN spare failures.

- Python disk I/O now counts host-visible whole devices, including ZFS members
  and unmounted disks, without also adding partition, md, or device-mapper rows.
  Live charts, history, and text snapshots share the same accounting path.
  Mirror writes count each member; this is physical activity, not filesystem speed.
- Disk I/O has configurable selection/labels, device identities, and explicit
  missing/partial data. New history identifies its accounting basis and sample
  coverage; old history stays unchanged and readable, with chart breaks between
  accounting methods or device selections.
- ZFS dataset names in filesystem responses are no longer turned into bogus
  absolute paths under the service's working directory.

## [0.3.0] - 2026-11-25

### Upgrade requirements

- **Python service and collectors:** after updating the source, run
  `./install.sh` before restarting the service. It now launches
  `python/server.py`; there is no root-level compatibility launcher. The installer
  also reinstalls existing collectors so journal/SEL alarms include the evidence
  needed for review. See [Python updates](docs/operations.md#updates).
- **Older OpenWrt installations:** manually update the source, preserving
  `www/`, `config.json`, and `logs/`, then run `sh lua/install-openwrt.sh`.
  The old `openwrt/install.sh` and `lua/install.sh` entrypoints are removed;
  older updaters may not recognize the new path. Follow the
  [migration instructions](lua/README.md#openwrt).
- **Linux fan rules:** update existing display-name selectors to stable fan
  `id` values from `/api/4/sensors`, or aliases of those ids. Defaults still
  apply to all fans. See [fan configuration](docs/configuration.md#fan-rules).
- **API clients:** `GET /api/sensor-alarms` is removed. Update scripts to read
  `GET /api/alarms`, which includes those alarms and the server's `notes`.
  See the [API reference](docs/api.md#hardware-and-alarms).

### Changes

- Held alarms display their previous review and note in the Hardware card and
  alarm history. Their unchecked warning and closure action remain unchanged;
  the API includes valid saved review metadata without recording another event.
- The live TUI keeps `/help` and the header borders visible in narrow terminals.
  It requests the actual width down to 10 columns and reserves space for the
  help link before shortening long titles or omitting the hostname. Metric
  layouts still need at least 60 columns.
- Unchecked alarms retain stored evidence and reviews across collection failures
  and restarts. Identical or aging evidence stays reviewed when checks resume;
  new evidence reopens the review. Establishing a missing evidence baseline no
  longer creates a false "New evidence" event.
- Deeply nested JSON action files receive rejection receipts without blocking
  later requests. Alarm review controls require fresh source evidence, and
  conflict dialogs preserve the server's explanation.
- Alarm history includes unkeyed findings as non-actionable current concerns and
  no longer labels unknown start times as predating the selected range. Its
  empty-timeline message stays below the concerns instead of overlapping them.
- Alarm history labels its concerns with the snapshot time and a refresh hint,
  making clear that they do not update with the live dashboard.
- Reviewed journal alarms retain their review while omitted from the collector's
  displayed rows. History labels say "Cleared" without claiming a repair. The
  Hardware card shows the three latest lifecycle or new-evidence events, newest
  first, and keeps them visible when health refresh fails. Reviewed evidence has
  a neutral count instead of an all-clear state. Memory and backup details start
  collapsed; expanded hardware and alarm identity details survive refreshes.
- Alarm history has a full-width timeline and event details, including clearing,
  operator closure and optional notes. History reads report incomplete ranges.
  Journal/BMC evidence can be marked reviewed; new evidence restores attention
  while old entries aging out do not. Web edits require the dashboard password;
  local agents can submit JSON action files and read result receipts.
- Alarm history shows compact event/time rows with notes visible. Expand an
  event for its original reading, occurrence time and observed duration; the
  symbol key and technical identity are also expandable. Expanded details survive
  refreshes, and keyboard focus follows the same alarm lane when rows reorder.
  Focus inside event and symbol disclosures is still lost on refresh; this minor
  limitation is accepted pending browser keyboard coverage for a broader fix.
  Recent events and unchecked alarms use relative ages in the Hardware card,
  with exact timestamps available in tooltips and history details. Diagnostic
  commands are under Hardware details. Long lane labels and action dialogs fit
  small screens; Drive Health tiles use two rows on mobile and wrap long paths
  and diagnostic notes.
- The [alarm agent guide](docs/alarm-actions.md) covers HTTP and local-file
  inspection, occurrence selection, review and closure, notes, receipts and
  conflict/retry handling. The API reference documents evidence limits, event
  fields and occurrence identifiers. The README now links focused configuration,
  API, operations and development guides.
- The demo's alarm timeline and sampled metrics share fan stalls and a GPU
  overheat, with corresponding workload, power and fan labels. It illustrates
  recurring, unchecked, expired, closed and reviewed alarms and new evidence,
  with stable incident times across refreshes.
- Sensor labels can differ between old and new records after this upgrade, and
  identity changes can split a sensor's history into separate lines. Historical
  keys are preserved rather than merged. Legacy name-based series show their raw
  name when an identity-based counterpart is known; unidentified old fan ids
  show their raw key. Charts no longer add distinguishing path suffixes to equal
  names. Duplicate names remain separate series. Hidden sensor lines stay hidden
  across label changes while present in the chart; leaving the range resets their visibility, and an
  empty range resets all trace selections.
- Unchecked alarm observations reset the clearing count, so clearing requires
  consecutive checked observations without the alarm.
- Python startup logs include the Horatio version and installed Git build, so
  `logs/server.log` and the service journal record when a new build starts.
- CI tests the minimum supported Python 3.10 as well as 3.13. Installed-service
  tests exercise both backends under real systemd, including history across
  restarts, plus Python collector removal/reinstallation. OpenWrt container tests cover
  fresh installs and migration from v0.2.1 with LuCI. Frontend and backend tests
  cover alarm actions, hidden evidence, history refresh failures and disclosure
  state; browser layout remains outside this coverage.
- History timestamp filters accept fractional seconds consistently on Python
  3.10 and newer.
- Alarm writes remain protected through repeated cancellation. A failed write
  during shutdown no longer swallows cancellation, and an older writer cannot
  overwrite a subsequent retirement after its caller is cancelled.
- GPUs without a usable maximum operating temperature or T.Limit pair use the
  reported slowdown temperature and existing warning margin. Successful NVIDIA
  captures clear driver-mismatch evidence independently of PCI-ID parsing;
  missing tools still leave old faults unresolved.
- ZFS spare-state alarms identify each spare by GUID. Unavailable or faulty
  spares warn even while the pool is ONLINE; their absent I/O counters still do
  not prevent pool error recovery.
- Intentional collector uninstall leaves a disabled marker, cleared on reinstall,
  so missing snapshots stop warning without discarding alarm history. Installed
  units, unreadable discovery, and accidental monitoring loss still warn.
- Fan charts prefer their original labels, and temperature-history legends omit
  physical paths unless needed to distinguish equal names. Series identities and
  existing aliases remain intact.
- Known console-login messages about the missing optional `pam_lastlog.so`
  module are ignored; other PAM errors remain visible.
- Documentation now describes endpoint discovery, unidentified fan evaluation,
  and held-alarm expiry accurately.
- Service uptime counting runs off the event loop for the services, alarms, and
  terminal endpoints. Uptime remains successful checks divided by total checks;
  periods without checks do not count as downtime. Service-history bucketing and
  JSON encoding also run in a worker using a consistent snapshot of the checks.
- History recording uses a separate persistent Glances connection pool from
  interactive requests. Startup, scheduled, and manual records share that pool;
  clients close after background tasks finish, including on startup failure.
- Held alarms can be manually retired with the dashboard password. Retirement
  is recorded in the event history, survives restarts and does not suppress a
  newly observed fault. Active alarms cannot be retired.
- Journal faults hidden by the display limit remain active and cannot be retired.
  An unreadable SMART self-test log no longer clears an earlier self-test alarm.
- GPU alarms use PCI addresses rather than display indices. USB/HID and I2C fan
  identities preserve physical topology across bus renumbering; legacy alarm
  keys remain held until explicitly retired or expired. Existing fan display aliases keep
  working, and fans lacking durable identity still report current low readings.
- ZFS spare inventory no longer prevents error recovery. Older power records
  exclude PSU inputs from stacked components; Lua temperature history keeps
  distinct physical channels instead of overwriting equal labels, including
  across USB/HID and I2C bus renumbering.
- History setting changes are serialized; missing GPU process mappings stay
  unknown. Host-check responses use one cached result. Optional unconfigured
  collectors are shown neutrally, while missing expected collectors still warn.
- Lua history controls reflect supported features. `/api/list-endpoints` now
  identifies the backend as `"lua"` instead of `"openwrt"`.
- Mail cache invalidation includes permissions and ownership. Installer test
  timeouts allow for slower hosts without changing production timeouts.

- The Lua installers are named `lua/install-linux.sh` and `lua/install-openwrt.sh`.
  On Linux/systemd, native dependencies are built in the checkout, the service runs as
  the installing user, and a systemd timer records history while the dashboard is closed.

- Source layout: Python modules live in `python/`, and the lightweight Lua backend
  lives in `lua/`. Config, credentials, logs and frontend assets stay at the root;
  the served `/tui.py` URL stays the same. The installer updates the Python service
  entrypoint. The OpenWrt updater can still install older releases using their
  original installer names.
- The static demo includes GPU fan percentages alongside chassis RPM, exercising
  both fan-chart axes in the live view and history. Native backend tests are named
  `test-python` and `test-lua`; previous Make target names remain aliases.
- Alarm clearing requires readable evidence for each rule. Missing BMC/GPU,
  SMART, RAID and memory readings retain earlier alarms; per-device fan and ECC
  alarms survive partial device inventories. NVIDIA driver mismatches remain
  alarms even when the installed library version cannot be inferred.
- Hardware findings and history remain visible without the main health snapshot.
  Host/ZFS checks refresh in the tracker, with pending/stale status in the API.
  Starting or canceling a scrub does not clear an overdue scrub alarm, and older
  ZFS versions retain discovered pools for missing-pool detection.
- Power normalization rejects incomplete PSU sums. Stacked history handles known
  legacy total labels per record, without rewriting old history files.
- The server raises its own host alarms, in `/api/alarms` and on the Hardware card:
  `/run/reboot-required` (a note, an alarm after a week), an NVIDIA kernel module that
  no longer matches the installed library (at once; the text says whether a reboot fixes
  it), and ZFS pools (`python/zfs.py`: not ONLINE, device or data errors, never
  scrubbed, last scrub older than `zfs_scrub_max_days` (38), an expected pool missing, or state
  unreadable while pools are expected). New config keys `zfs_pools`,
  `zfs_scrub_max_days`, `sensor_hide`.
- GPU fans (percent of maximum) on the Fans card against a second axis, and in history
  as `gpu_fans`; `/api/gpu-info` gains `fan_percent`.
- Fans: a fan that stops after turning stays on the card at 0 RPM; a ruled fan that
  cannot be read is an alarm; rules and alarm text use `sensor_labels` names; a
  non-number `min_rpm` is a note. Fan names follow the device, not probe order.
- Power: the history picks the first BMC total like the live card and never stacks a
  second total; more BMC total names; per-PSU inputs are not parts; APU package power
  is not counted twice. Temperatures are sorted like Glances did.
- Alarm history: keys with a `#2` suffix clear; a held alarm needs 3 unchecked snapshots
  as well as 30 days to expire; the server's own alarms it cannot re-check are shown as
  held; a failing sensor read no longer stops the collectors' tracking.
- New `GET /api/alarms`: everything wrong right now in one list (both collector
  snapshots, the server's own fan rules and any service that is down), each with since
  when, plus the newest lines of the event log. Until now the two snapshots each had their own `alarms`
  list and a reader of one missed the other. `GET /api/services` gains `down_since` per
  target: when its current outage began.
- Dashboard: the Hardware health card says since when each issue has been there
  (`since 2026-11-21 17:50 (2 d)`, or `seen since …` when it predates the alarm
  history), keeps showing an alarm that could not be re-checked (`Not re-checked
  for …`; the header then reads `N unchecked` instead of `all clear`), and lists the last
  three lifecycle or new-evidence events under "Alarm history". Several lines of
  one kind in a row share one `check:` hint under Hardware details. The Services card shows when an outage began
  (`down (timeout) since …`). All of it appears once the collectors and the server are
  updated; an older one of either simply shows what it showed before.
- OpenWrt installer (apk): `apk update` runs first (its index is lost at every reboot; a
  failure is a warning), and `uhttpd` is upgraded in one transaction with LuCI's uhttpd
  plugins (`uhttpd-mod-ubus`, `uhttpd-mod-ucode`) when the router has them. Until now only `uhttpd-mod-lua` was named, so a router
  with LuCI kept an old `uhttpd-mod-ubus` beside the new server and LuCI stopped
  answering until that package was upgraded by hand.
- OpenWrt: `/api/4/uptime` uses the Linux backend's format, `1 day, 20:14:03` (was
  `1d 20:14:03`), so a reader of the API needs one parser for both.
- Hardware collector: every alarm now has a stable identity. Both snapshots carry
  `alarm_items` (a `key` for each alarm string, plus a `value` for fault counters such as
  reallocated sectors and ECC counts) and `checked` (what this run really evaluated, so a
  reader can tell an alarm that cleared from one that was merely not looked at: a drive in
  standby, a BMC that timed out, a section that crashed). Drives are keyed by serial, since
  `sdX` letters move between boots. The alarm strings are unchanged. Also new: `schema`
  and `boot_id`. Keys are listed in `collector/README.md`.
- Alarms have a history. The server follows every alarm, whoever decides it (the two
  collectors' by their keys, and its own fan rules), and appends a line to
  `logs/events.jsonl` when one is `raised`, `changed` in value (`8 -> 9` reallocated
  sectors) or `cleared`; nothing is written while it just stays. An alarm that could not
  be re-checked (a failing drive that is asleep) is kept instead of being reported as
  gone, and the 60 s snapshot's alarms and the fan rules must be checked and absent
  three times in a row to clear. Unknown observations reset that count; raising is
  immediate, so a reading fluctuating across its threshold can still raise and
  clear repeatedly. The log also records a `boot` and a `gap` when a source, or the
  server itself, was not running. The collectors keep no state, as before. See
  [logs and history](docs/operations.md#logs-and-history).
- Hardware collector: the journal alarm is now one line per distinct error-level message,
  `journal: <unit>: <message> (N in 24h, first …, last …)`, oldest first and at most 8,
  instead of `journal: N error-level messages … latest: <one of them>`, which could hide
  an important message behind a harmless later one. New config key `journal_ignore`
  (a list of regexes) drops noise particular to a box.
- Hardware collector: the ATA attribute alarm is one line per attribute
  (`sde: reallocated=8`, `sde: pending=2`) instead of one joined line, and new config key
  `smart_baseline` (`{serial: {attribute: count}}`) accepts what a drive already has: the
  alarm returns as `sde: reallocated=9 (baseline 8)` only when the count grows.
- Hardware collector: `state.json` has `boot`, with how the previous boot ended (`clean`,
  its last log time and kernel). An unclean end (power cut, hang) is an `info` note for a day.
- Power card without a whole-machine reading (no BMC or meter): with `power_psu_watts`
  set, the measured parts warn once they alone pass the warning line, since the machine
  then draws at least that much. The meta line names the line in watts.
- `./install.sh -h` / `--help` prints the installer's options and exits, from any user,
  without changing anything.
- Sensors on any Linux box: the dashboard reads Linux hwmon itself (`python/hwmon.py`,
  no root, no collector) instead of Glances' sensors plugin, which is now switched off. It serves
  `/api/4/sensors` in the same shape, so the cards, the OpenWrt backend and history read
  one format. Existing `temp_labels` remain supported; physical identities can
  distinguish equal labels and split old and new history as described above.
  - Fans: every chip's fans, including boards whose fan chip keeps its readings under
    `hwmonN/device/` (Fintek, older ITE), which Glances dropped whenever another chip
    (e.g. the GPU) had a fan. Named `<chip> fan<N>` or by the kernel's label.
  - Power: chip readings join the power bar and history, e.g. an AMD FX/Opteron CPU's
    own estimate as "CPU (est.)", an ACPI power meter as the whole machine's draw.
    Battery and charger "power" (a charge rate) is left out.
  - Disconnected and faulty inputs (fault or disabled flags, -128 °C) are dropped
    without renaming the sensors after them; backwards BIOS limits are put in order.
  - config.json `fans`: per-fan `min_rpm` (an alarm, or a note with `"on_low": "note"`)
    and `hide_if_zero` (default on: empty fan headers no longer show as 0 RPM fans),
    plus a `default` rule. Alarms appear on the Hardware card, also on a box without the
    collector, and at `/api/alarms` for login scripts.
  - Hints on the Hardware card: a desktop with no fan readings is told to run
    `sensors-detect` and load its Super I/O driver; a VM is told it has no sensors.
  - config.json `sensor_labels` renames any sensor (fans and power too);
    `temp_labels` is still read.
- Power card: which reading is the whole machine is said by the data, never guessed from
  names: the collector marks the BMC's row `total` and every row's `unit`, hwmon rows say
  `total`, and history records name it in `power_total` (older records: the BMC's
  "Pwr Consumption", as before). The BMC wins over an hwmon power meter. Segment colours
  follow what a part is (CPU, DRAM, GPU), so "CPU (est.)" is coloured as a CPU.
- Power card: the dashed PSU line and its warning appear only when `power_psu_watts` is
  set, and without `power_max_watts` the bar scales to the reading (a 60 W desktop gets
  a 100 W bar). The example config no longer ships 1200 W / 1100 W, which every new box
  copied: remove them from your `config.json` if they are not your machine's.

- Hardware card: a box without a BMC or without ECC reporting no longer shows
  "BMC log, memory events: 0 lifetime" or "ECC since boot: 0 corrected", which read as
  healthy counts of something that is not being measured. The collector writes `null`
  for those sources with one note each ("no BMC …", "no ECC reporting (no DIMMs under
  EDAC): memory errors are not monitored"), and the Memory section's `check:` hint names
  only the tools for what is present.

## [0.2.1] - 2026-11-18

- History cards line up: every chart and the Services grid show the whole requested
  range on a plot of the same width, with the same time ticks, so one moment is at the
  same place on every card. A box with less history than the range shows it at the
  right of a partly empty chart instead of stretched across it. In the Services grid
  the target's name now sits on its row and the uptime is to the left. The name is a
  link to the target's address, and each cell's tooltip names the target and says
  how many of its checks failed.
- Ping history is no longer squeezed into the middle of its chart.
- History time axes have ticks at round times (every 5 minutes for an hour, every few
  hours for a day, with the date at midnight) instead of one label for a short range.
  History y axes name their unit and shorten large numbers (`12.5k`, `2M`).

## [0.2.0] - 2026-11-18

- OpenWrt `--update` (these apply to updates made after this release: a router updates
  with the script it already has): `--update vX.Y.Z` always downloads and reinstalls,
  the current version included, so an update that stopped partway can be repaired or
  undone; a cut-off download is refused before anything is unpacked; the temporary
  folder of an update that was killed is removed by the next one. If the install step
  of an update fails, run `sh openwrt/install.sh`.
- OpenWrt installer: failures of `opkg update` and of the optional `coreutils-timeout`
  install are shown instead of hidden; when `network.lan.ipaddr` is not set, the
  installer names the address it guessed and how to override it.
- OpenWrt: a `www/config.json` that is not valid JSON is reported in `logread` (the
  backend runs on defaults); a quoted or non-numeric `history.record_interval` or
  `history.max_file_mb` no longer breaks the backend.
- `scripts/history-merge.sh`: a failed write (full disk) under BusyBox is an error, not
  a shorter merge reported as a success.
- Hardware collector: a failing `systemctl` call while checking that the backup timer
  exists is an alarm (`collector: backup-timer: ...`), not "no run on record".
- Service checks: with a timeout longer than the check interval, a healthy checker with
  one hanging target no longer reads as stale for a few seconds each round.
- `/text`: a GPU row's temperature is coloured by `temp_thresholds["GPU N"]` when set.
- `tui.py`: an address without `http://` works.
- History charts: on long ranges a single record between two outages is drawn as a
  point instead of nothing.
- Dashboard: a failed services request clears the "all up" header and the red border
  of the last good answer. Sensor names of 7 characters fit under their bars on the
  smallest card.

- `temp_labels` in `config.json` gives temperature sensors display names on the card and
  in its history chart (records keep the original names). `temp_thresholds` gives single
  sensors their own limit, on the card and in `/text`'s Temperatures line.
- History charts no longer draw a line across a stretch with no records longer than
  `history.max_gap_seconds` (default one hour; `0` restores the old behaviour).
- Service checks: when no round has finished for several intervals, `/api/services`
  says `stale: true` and the card and `/text` show the results as stale, not as the
  last "up". This also covers a first round that never finishes after a start with no
  log. An unexpected error in a check is logged with its traceback.
- Hardware collector: a `backup_timer` that names no existing unit is an alarm at once
  (`collector: backup-timer: no such timer`).
- Dashboard: a failed GPU or ping request shows its card again when the card was hidden,
  so the header never counts a failure you cannot see.
- Dashboard: a slow or failed public-IP lookup no longer holds back the drive, mail,
  hardware, fan and power cards or the process captures.
- Dashboard: the GPU cards hide on a box with no GPU, and turn red with a gap in the
  chart when GPUs that were there stop reporting. The Ping card hides when ping is
  turned off instead of reading as a failure. Long sensor names keep their start and end
  instead of losing their start. The Services card no longer flashes on load.
- Service checks: a target with a required 3xx `status` is no longer followed past it;
  an unexpected error in one check no longer freezes every target; `/text` no longer
  fails now and then while checks run.
- `/text`: a bad or empty `width`, `height`, `rows` or `hours` gets the usage line or
  the default, not a JSON error.
- History settings: values that are not numbers or booleans are refused instead of
  crashing or silently turning ping or process logging off. An unreadable password
  file is logged.
- History records are stamped before the public-IP lookup, so they are not late during
  an internet outage.
- Hardware collector: a backup timer with no trigger on record within 30 h of boot is a
  note ("has not fired since boot"), not an alarm; systemd keeps the last trigger across
  a reboot only for `Persistent=true` timers. The installer turns the timers on even
  when the first run reports a crash.
- OpenWrt: the read-only system image (`/rom`) is no longer listed as a full drive;
  the installer refreshes opkg's package lists when it has to install something;
  history rotation syncs to flash before replacing the file.
- `tui.py`: no back-to-back refetching when the server is slower than the interval.
- Service uptime: `http_targets` in `config.json` lists URLs the server requests every
  minute (`services.check_interval`). A new Services card shows each one up or down with
  its uptime over the last hour, day and week, and its history card shows outages as a
  grid over time. Results are logged to `logs/services.jsonl`; `/api/services`,
  `/api/services/history` and a `Services` line in `/text` serve them. Off until targets
  are configured; Linux server only.
- Hardware collector: a part of the 15-min run that crashes (a bug, or a value it cannot
  read) is now a `collector: <part> crashed` alarm, and every other part still reports.
  Before, one crash left the whole snapshot stale and hid every other alarm with it.
  The run still exits 1, so root is still mailed.
- Hardware collector: the backup timer's last trigger is read correctly on systemd
  versions that ignore `--timestamp=unix` for `systemctl show` (seen on 255). That
  date reached `int()` and crashed every run.

## [0.1.0] - 2026-11-15

- `scripts/history-merge.sh`: merge the history of several boxes, or a box's archives,
  into one file. Inputs are never changed and an existing output is never overwritten.
- Security: Glances 4.5.6 or newer and urllib3 2.8.0. The newer Glances no longer
  depends on `python-jose`, `ecdsa`, `pyasn1` or `cryptography`.
- OpenWrt `--update`: an update interrupted partway no longer reads as "Already at"
  on the next run.
- OpenWrt installer: installs `coreutils-timeout` when it can, so a hung `df` or
  `tailscale` call cannot stall the dashboard.
- Demo build: refuses an output directory whose replaced names would contain the
  checkout.

## [0.0.1] - 2026-11-15

- Dashboard: live CPU, memory, swap, GPU, network, disk I/O, temperature, power and ping
  cards with history charts, from a FastAPI server wrapping Glances, `nvidia-smi`,
  `ping`, `nethogs` and `pidstat`.
- History recording to `logs/history.jsonl`, with `/api/history` and per-field reads.
- Optional root hardware collector: SMART, RAID, ECC, IPMI fans/temps/power, RAPL.
- `/text` console report and the `tui.py` live terminal view.
- OpenWrt backend in Lua serving the same frontend. The installer upgrades uhttpd with
  its Lua plugin: a plugin newer than uhttpd left the dashboard unstarted.
- Themes picked from the toolbar: light, classic, high-contrast, print (also for e-ink)
  and phosphor, or your own CSS file in `themes/` (see `themes/README.md`).
- Demo site (`docs/`, deployed to GitHub Pages): the real frontend against a fake
  in-browser backend; `make demo` previews it locally.
- Versioning: `VERSION`, `/api/version`, the version in the page footer, and
  `install.sh --update` on Linux and OpenWrt.
