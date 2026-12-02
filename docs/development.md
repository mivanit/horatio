# Development

[Horatio](../README.md) · [Lua installation](../lua/README.md) · [Demo](README.md)

Run commands from the checkout root.

## Tests and checks

The test suite uses pytest. Node.js 18+ is required for the browser fixtures;
the live integration tests start the real dashboard and Glances on localhost.

```bash
uv sync --locked
uv run --locked pytest --durations=25  # the 25 slowest tests
make format         # Ruff fixes and formatting (changes Python files)
make check-format   # Ruff lint and formatting checks
make typing         # ty type checking
make test           # Linux pytest suite (same as make test-python)
make check          # formatting, typing, and Linux tests; the default target
make test-lua       # native Lua tests; requires Lua 5.1 and Nixio
make test-openwrt-container   # install + --update on real OpenWrt in docker (CONTAINER=podman)
make test-all       # Linux and native Lua suites
make check-all      # formatting, typing, and both suites
```

Tests are grouped by responsibility:

- `tests/unit/`: history recovery, metrics, privacy, authentication, and text/TUI rendering.
- `tests/integration/`: HTTP contracts against a real dashboard and Glances.
- `tests/installers/` and `tests/collector/`: isolated service and hardware fixtures.
- `tests/frontend/`: Node.js fixtures for frontend behavior and history caching,
  plus static-demo checks. These simulate DOM behavior; they do not run a browser
  or verify CSS layout. Check responsive layout and keyboard interaction in a
  browser when changing the UI.
- `tests/lua/`: native Lua checks, including history under UTC and America/New_York.

Pytest fixtures copy application code and `config.example.json` into temporary
directories before importing the server or starting it. Config, passwords, and
history from the checkout are never copied or changed. This isolation also
applies when invoking pytest directly; no snapshot wrapper is needed.

```bash
uv run --locked pytest tests/unit -q           # unit tests only
uv run --locked pytest -m 'not integration'   # omit the live HTTP server
make test PYTEST_ARGS='-k history -v'          # select tests by name
```

The default suite does not require Lua. `make test-lua` and `make check-all`
fail explicitly if the native Lua/Nixio dependencies are unavailable. The additional
HTTP runtime tests require `LUA_RUNTIME`; they are skipped when it is unset and run
in a separate CI job that builds the private Linux runtime.

[GitHub Actions](../.github/workflows/check.yml) runs these Make targets on pushes,
pull requests, and manual dispatches. Formatting, typing, Linux tests, and native
Lua tests run independently, so a formatting/type failure does not prevent the
tests from running. All jobs must pass. Avoid running the mutating `format`
target concurrently with other targets.

Python functions, variables, and fields have explicit type annotations; use
`Literal` for fixed sets of values. Ruff checks function annotation coverage and
`ty` checks type compatibility. Comprehension and lambda bindings are inferred
from their inputs because Python has no syntax for annotating them inline.

CI uses Ubuntu 24.04, Python 3.10 and 3.13, Node.js 22, `uv.lock`, and pinned action
revisions. The native Lua job uses OpenWrt's double/int32 number model, checks
large byte totals in API responses, and runs the history
tests under UTC and America/New_York. It does not boot OpenWrt or exercise real
router services. The workflow starts when these files are pushed to GitHub;
branch protection is configured separately in the repository settings.

The collectors are tested against hand-written fixture directories; recipe in
[`collector/README.md`](../collector/README.md).

## Lua tests

Run the Lua tests from the checkout root:

```sh
make test-lua                   # history runs under UTC and America/New_York
# A native Lua/Nixio build outside the system installation also works:
LUA_CPATH='/path/to/nixio/?.so;;' make test-lua LUA=/path/to/lua5.1
```

The tests use temporary files, forked contenders, and injected I/O failures;
they do not touch recorded history or the host's service configuration.
They require Lua 5.1, native Nixio, gzip, and timezone data. On an OpenWrt box
without GNU Make, run `lua tests/lua/test_handler.lua`,
`lua tests/lua/test_metrics.lua`, and `lua tests/lua/test_history.lua` directly.

### Build native Lua test dependencies

Build the pinned Lua/Nixio dependencies used in CI without installing system-wide
modules. Requires a C toolchain, Make, Git, curl, tar, patch, and libcrypt
development files. The [setup script](../scripts/setup-lua-tests.sh) uses the [official Lua archive and checksum](https://www.lua.org/ftp/)
with pinned [OpenWrt number-model patches](https://github.com/openwrt/openwrt/tree/c9c78ac1c71995b1b467c3c5fe99527dbfaf7d71/package/utils/lua/patches)
and a pinned [OpenWrt Nixio source revision](https://github.com/openwrt/luci/tree/75a306df84a020c57a631ef5b4c02ace56d93387/libs/luci-lib-nixio).
Run from the Horatio checkout:

```sh
(
set -eu
native_dir=$(mktemp -d /tmp/horatio-native-lua-XXXXXX)
sh scripts/setup-lua-tests.sh "$native_dir"
LUA_CPATH="$native_dir/luci/libs/luci-lib-nixio/src/?.so;;" \
  make test-lua LUA="$native_dir/lua-5.1.5/src/lua"
)
```

The recipe creates a fresh build directory each time. This runs the existing
tests with native processes and file locks, but still uses the host's C library and utilities. It does not emulate a router.

### HTTP runtime tests

To build and test the runtime without installing a systemd service:

```bash
sh scripts/setup-lua-runtime.sh /tmp/horatio-lua-runtime
LUA_RUNTIME=/tmp/horatio-lua-runtime uv run --locked pytest tests/lua/test_runtime.py
```

### Installed-service and migration tests

CI runs `tests/deployment/test_systemd.py` on separate disposable Ubuntu VMs for
Python and Lua. These invoke the real installers from a checkout under the user's
home, with the shipped systemd restrictions. Python covers fresh installation and
v0.2.1 migration, including credentials, configuration, history and existing root
collectors. It also uninstalls and reinstalls the collectors while the dashboard
runs, checking neutral missing snapshots and preservation of a real journal alarm
and history across a dashboard restart. Lua checks service restart and unattended
recording by the actual five-minute timer; that test intentionally takes several
minutes.

These tests install system services and require a disposable systemd host,
passwordless sudo, the documented backend prerequisites, and a uv-managed Python
under the invoking user's home. They refuse an existing Horatio installation and
are excluded from the default test suite. Python's container acceptance test
also needs Docker and the workload image below. Build it before running the
tests: base Alpine lacks the HTTP server used by the health and traffic checks.
The workload network is internal, so packages cannot be installed at runtime.

```bash
sudo docker build --pull -t horatio-collector-test:local \
  -f tests/deployment/Dockerfile.containers tests/deployment
```

To run one backend:

```bash
HORATIO_SYSTEMD_TEST=1 uv run --locked pytest -v tests/deployment/test_systemd.py -k python
HORATIO_SYSTEMD_TEST=1 uv run --locked pytest -v tests/deployment/test_systemd.py -k lua
```

The OpenWrt migration scenario installs the actual v0.2.1 tag alongside LuCI,
then applies the documented manual source update and renamed installer. It checks
configuration and history preservation, including a gzip archive, continued
recording after restart, and LuCI HTTP responses. Fetch tags before running it:

```bash
git fetch --tags
scripts/openwrt-container-test.sh migrate
```

### Choose a test environment

The appropriate environment depends on the claim being tested:

| What is being checked | Environment | What it does not cover |
|---|---|---|
| Linux APIs and history, frontend logic, mocked installers/collectors | `make test-python` on Linux with the locked Python environment and Node.js | Actual router services or GPU hardware |
| Lua recording locks, interrupted writes, and rotation | `make test-lua` on Linux with real Lua 5.1/Nixio and gzip | OpenWrt's service lifecycle or flash storage |
| Installed Python/Lua services, Python upgrade, unattended Lua timer | Opt-in `tests/deployment/test_systemd.py` on disposable systemd VMs; CI runs both backends | Real GPU, disk and BMC hardware |
| Router fresh install, `--update`, migration into the candidate and LuCI coexistence | `scripts/openwrt-container-test.sh fresh` / `migrate`: the official OpenWrt rootfs booted with procd in docker or podman, with its own UCI, uhttpd, LuCI, apk feeds and BusyBox; CI runs both scenarios | The nginx/LuCI port handoff, real network interfaces, flash storage |
| Router installation and service readiness | A disposable, booted OpenWrt VM with its own UCI, procd, uhttpd, nginx, and BusyBox | Every custom router configuration or physical flash behavior |

The Lua suite checks preservation after application/process failures, not
durability through sudden power loss. A host Nixio build is useful for the Lua
tests; the container covers installing and updating, not the nginx handoff.

### OpenWrt VM checks

For service integration, use a disposable VM of the OpenWrt release being
deployed. The [official x86 images](https://downloads.openwrt.org/releases/25.12.6/targets/x86/64/)
and [QEMU instructions](https://openwrt.org/docs/guide-user/virtualization/qemu)
provide a starting point; a 25.12 guest uses `apk`, while older supported
installations may use `opkg`. Boot the combined disk image with a writable
snapshot, two virtual NICs for LAN/WAN, and host forwards bound to loopback.
Inside a disposable 25.12 guest, install the test and service dependencies:

```sh
apk update
apk add lua luci-lib-nixio luci-lib-jsonc uhttpd uhttpd-mod-lua \
  luci nginx-ssl nginx-ssl-util make zoneinfo-northamerica
```

Copy the source checkout without local config/history, then run
`make test-lua LUA=lua`. Separately exercise real dashboard install, update,
and uninstall, plus the nginx/LuCI port handoff and a deliberately occupied port.
The Python installer fixtures remain mocks even inside a VM. Save the guest disk
and installed-package list if an exact environment must be repeated; package
feeds can change. This VM procedure has not yet been boot-tested for Horatio.

## Releases

To cut a release: `make release V=X.Y.Z` (writes `VERSION`, dates the changelog's
Unreleased section, commits and tags), then `git push origin main vX.Y.Z`.

## Layout

```
horatio/
├── python/                      # server.py (launcher), horatio/ (the server), tui.py (terminal client)
├── tests/                       # pytest suites, browser fixtures, and native Lua checks
├── scripts/                     # development helpers (native Lua/Nixio build, OpenWrt container test)
├── index.html, static/          # Frontend: see "Where frontend code goes"
├── docs/                        # reference guides and demo sources
├── themes/                      # optional stylesheets for the Theme picker (README.md: how to write one)
├── config.example.json          # -> config.json (per machine, gitignored)
├── horatio.service              # systemd unit template (path and user rendered by install.sh)
├── install.sh                   # install / --update / --collector / --uninstall
├── VERSION, CHANGELOG.md        # the release number and what each release changed
├── collector/                   # root collectors, their units, config example, alarm table
├── nginx/                       # optional reverse proxy with subdomains per service
├── lua/                         # Lua backend; install-linux.sh and install-openwrt.sh
├── logs/                        # runtime: history.jsonl, server.log, glances.log
└── pyproject.toml, uv.lock
```

Chart.js (MIT) is fetched at install time; Glances (LGPL) is a Python dependency.

### Where server code goes

`python/server.py` only starts the server. The server itself is the package
`python/horatio/`, one file per area. A file may import only the files above it in
this table; `tests/unit/test_layout.py` fails on an import that points the other way.

| File | What belongs there | May import |
|---|---|---|
| `core.py` | What two or more files share: paths, `config.json` and the settings read from it, the logger, the shared `state`, the Glances HTTP clients, the password check, the JSONL append and tail-read primitives, small numeric and parsing helpers | libraries only |
| `notify.py` | Phone notifications through ntfy: `notify.json`, the messages for alarm events, watching other dashboards, the sender, `--setup-notify` | `core` |
| `processes.py` | Per-process views: `/proc` readers, command-line redaction, the process table, the pidstat and nethogs captures | `core` |
| `system.py` | Host probes: GPU, ping, CPU, public IP, filesystems and disk I/O, network interfaces, ZFS, local mail, the collector's snapshot reader | `core`, `processes` |
| `services.py` | Service checks (`http_targets`): the checker loop, `services.jsonl`, uptime and bucket maths, the down/up events sent as notifications | `core`, `notify` |
| `plugincards.py` | Plugin cards (`plugin_cards`): the script runner and its loops, the output contract, the cards' state and live chart windows, the alarm rows and history block built from them, `/api/plugin-cards` | `core` |
| `containers.py` | Scheduled Docker lifecycle/health observations, Glances resource normalization, `/api/containers` | `core` |
| `container_snapshot.py` | Read-only root snapshot validation and observation scheduling | `core`, `containers` |
| `alarm_state.py` | What is wrong now and what was: the alarm sources (collector snapshots, hwmon sensors, host checks), the alarm memory and the pure tracker over it, the rows the API serves, the events log | `core`, `system` |
| `alarms.py` | Acting on alarms: the tracker loop, `/api/alarms` and its history, retiring and reviewing, the file-drop inbox | `core`, `system`, `services`, `plugincards`, `containers`, `alarm_state`, `notify` |
| `history.py` | The recorder and the history API: collecting a sample, appending records, serving and exporting history, the history settings | `core`, `processes`, `system`, `plugincards`, `containers`, `alarm_state` |
| `text.py` | The plain-text views: `/text` and its renderers, `/help`, `/tui.py` | `core`, `services`, `plugincards`, `history` |
| `app.py` | The FastAPI application: Glances start/stop and its watchdog, lifespan (including the notifier), middleware, logging, the routes that belong to no feature (version, endpoint list, the Glances proxy, index, config, themes), the command line | everything above |

`hwmon.py`, `storage.py`, `drive_presence.py`, `zfs.py`, `hostcheck.py`,
`measurements.py` and `netio.py`
are libraries: they take inputs and return data, with no application state and no
HTTP, and import none of the files in the table.

Rules that keep this working:

- Use another file's names through the module: `from horatio import core`, then
  `core.HISTORY_FILE`. Never `from horatio.core import HISTORY_FILE` (ruff reports it,
  rule ICN003). Tests patch a name on the file that owns it; a from-import elsewhere
  keeps its own unpatched copy, and the test passes without testing anything.
- In a test, patch a name on the file that defines it, for example
  `monkeypatch.setattr(system, "get_zfs", ...)`.
- A route goes on the `router` of the file that owns the feature. `app.py` includes
  every router above the Glances proxy, which matches every remaining `/api/` path;
  a route registered after the proxy would be answered by Glances.
- Runtime settings and handles live on `core.state`. It is the same object as
  `APP.state`, so the files below `app.py` reach it without importing the application.
- `alarm_state._alarm_memory` is replaced, never changed in place: `alarms.py`
  assigns a new value, and readers on other threads keep a consistent copy.
- A new file needs a row here, a place in `IMPORT_ORDER` in
  `tests/unit/test_layout.py`, and an entry under `banned-from` in `pyproject.toml`.

### Where frontend code goes

The page is plain scripts with no build step. `index.html` loads them in this
order, and they share one global scope.

| File | What belongs there |
|---|---|
| `util.js`, `config.js`, `charts.js` | Shared helpers, settings and metric definitions, chart drawing |
| `plugincards.js` | Plugin cards |
| `icons.js` | Inline SVG artwork for card controls (`cardIcon`) |
| `cards.js` | Shared dashboard constants and the cards that show one snapshot: load, CPU, GPU, system, IP, mail, Drive Health, ZFS, Drives, hardware hints |
| `processes.js` | The process table and the per-process captures (nethogs, pidstat) |
| `alarms.js` | The Alarms card, retire and review, the Services card and its outage grid, alarm history, the fan, sensor and power rows |
| `poll.js` | The slow and live polls and the disk and network helpers they share |
| `history.js` | History: fetching and caching, charts, history cards and controls, the History Settings popup |
| `app.js` | Page wiring, loaded last: startup, toolbar selectors, card drag and visibility, manual refresh, the version footer |

Rules that keep this working:

- Code that runs while a file loads (top-level statements, listeners attached at
  load, constants built from function calls) may use only names from that file or
  an earlier one. A function body may call into any file, because it runs after
  all of them have loaded. `tests/frontend/load_order.js` loads the scripts in
  order and fails on a name used before its file has loaded.
- Startup stays in `app.js`, the last file, so nothing runs before every file is in.
- Top-level names are shared by every file, so two files must not define the same one.
- A new file needs a `<script>` tag in `index.html` and a row here; the load-order
  test fails if a file in `static/` is not loaded. The frontend tests that slice the
  sources by marker text (`tests/frontend/dashboard.js`, `plugincards.js`,
  `test_history.py`) list these files in load order too.
