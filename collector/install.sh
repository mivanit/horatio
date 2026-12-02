#!/bin/bash
# Installs the two root collectors Horatio's hardware cards read:
#   health-collect.sh   every 15 min  -> /var/lib/horatio/state.json
#   health-sensors.sh   every 60 s    -> /var/lib/horatio/sensors.json
# plus their systemd units and, once, the per-machine config. Idempotent: a
# re-run replaces the scripts and units (root-owned copies in /usr/local/bin
# and /etc/systemd/system; the checkout is never executed by root) and keeps
# an existing /etc/horatio/config.json.
#
# Usage: sudo bash install.sh              (../install.sh runs this itself once the
#                                           collector is installed, or with --collector)
#        sudo bash install.sh --uninstall  (units, scripts and snapshots; the config stays)
#        sudo bash install.sh --containers (Docker only, no SMART/BMC dependency)
#        sudo bash install.sh --hardware --containers (both groups)
#        sudo bash install.sh --uninstall --containers (remove only Docker collector)
set -euo pipefail
[ "$(id --user)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
S="$(cd "$(dirname "$0")" && pwd)"
# Stop both timers before either service so uninstall cannot restart a collector.
HARDWARE=0
CONTAINERS=0
REMOVE=0
SELECTED=0
for arg in "$@"; do
    case "$arg" in
        --hardware) HARDWARE=1; SELECTED=1 ;;
        --containers) CONTAINERS=1; SELECTED=1 ;;
        --uninstall) REMOVE=1 ;;
        *) echo "unknown collector option: $arg" >&2; exit 2 ;;
    esac
done
if [ "$SELECTED" = 0 ]; then
    HARDWARE=1
    if [ "$REMOVE" = 1 ] || [ -e /etc/systemd/system/horatio-containers.service ]; then CONTAINERS=1; fi
fi
UNITS=""
if [ "$HARDWARE" = 1 ]; then UNITS="horatio-collect.timer horatio-sensors.timer horatio-collect.service horatio-sensors.service"; fi
if [ "$CONTAINERS" = 1 ]; then UNITS="$UNITS horatio-containers.service"; fi

if [ "$REMOVE" = 1 ]; then
    echo "==> removing selected root collectors"
    for unit in $UNITS; do
        [ -e "/etc/systemd/system/$unit" ] || continue
        systemctl disable --now "$unit"
        rm "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload
    if [ "$HARDWARE" = 1 ]; then
        rm --force /usr/local/bin/health-collect.sh /usr/local/bin/health-sensors.sh
        rm --force /var/lib/horatio/state.json /var/lib/horatio/sensors.json
        install -D --mode 0644 --owner root --group root /dev/null /etc/horatio/collectors-disabled
    fi
    if [ "$CONTAINERS" = 1 ]; then
        rm --force /usr/local/bin/health-containers.py
        rm --force /var/lib/horatio/containers.json /var/lib/horatio/containers.lock
    fi
    rmdir /var/lib/horatio 2>/dev/null || true
    # Only a completed uninstall marks missing snapshots as intentional. The
    # dashboard keeps its alarm memory and history in the checkout's logs.
    echo "    kept /etc/horatio/config.json (this box's tuning; remove it by hand if unwanted)"
    exit 0
fi

echo "==> installing selected root collectors"
if [ "$HARDWARE" = 1 ] && ! command -v smartctl > /dev/null; then
    cat >&2 <<'WARN'

    !!!  smartmontools is NOT installed: the collector cannot read any drive's SMART data.
    !!!  Every run raises the alarm "smartmontools not installed: drives are not monitored"
    !!!  (red Hardware card) until you `apt install smartmontools` and re-run this installer.

WARN
fi

if [ "$HARDWARE" = 1 ]; then
    install -D --mode 0755 --owner root --group root "$S/health-collect.sh" /usr/local/bin/health-collect.sh
    install -D --mode 0755 --owner root --group root "$S/health-sensors.sh" /usr/local/bin/health-sensors.sh
fi
if [ "$CONTAINERS" = 1 ]; then
    /usr/bin/python3 -I -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ is required for container collection"'
    if [ -e /etc/systemd/system/horatio-containers.service ]; then systemctl stop horatio-containers.service; fi
    install -D --mode 0755 --owner root --group root "$S/health-containers.py" /usr/local/bin/health-containers.py
fi
# Per-machine policy (SEL fault phrases, SAS defect baselines, fan ceiling,
# backup timer). Installed only if absent so a box's own tuning survives
# re-runs. Source: this checkout's health-config.json (gitignored, this box's)
# when it exists, else the shipped example.
if [ -e /etc/horatio/config.json ]; then
    echo "    /etc/horatio/config.json exists; keeping it"
else
    src="$S/health-config.json"
    [ -e "$src" ] || src="$S/health-config.example.json"
    install -D --mode 0644 --owner root --group root "$src" /etc/horatio/config.json
    echo "    installed /etc/horatio/config.json from $(basename "$src"); edit it for this box (README.md)"
fi
for unit in $UNITS; do
    install --mode 0644 --owner root --group root "$S/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
if [ "$CONTAINERS" = 1 ]; then
    systemctl enable horatio-containers.service
    systemctl restart horatio-containers.service
fi
if [ "$HARDWARE" = 0 ]; then
    echo "    container collector installed; enable it in /etc/horatio/config.json and restart horatio-containers.service"
    exit 0
fi
rm --force /etc/horatio/collectors-disabled
# Synchronous for a oneshot; a python crash fails the job and stops the install
# here with the traceback. Sensors first: the full run alarms on a missing
# sensors.json. The timers come AFTER: `enable --now` on an installed box fires
# the collect run at once (OnBootSec is long past), which would race this order.
systemctl start horatio-sensors.service \
    || { journalctl --unit horatio-sensors.service --lines 30 --no-pager; exit 1; }
# A failed collect run (one crashed part is enough) still wrote its snapshot with
# the alarm in it, so the timers go on either way; the installer still exits 1.
collect_failed=0
systemctl start horatio-collect.service \
    || { journalctl --unit horatio-collect.service --lines 30 --no-pager || echo "journalctl failed (exit $?)" >&2; collect_failed=1; }
systemctl enable --now horatio-sensors.timer
systemctl enable --now horatio-collect.timer
if [ "$collect_failed" = 1 ]; then
    echo "error: the first collect run failed (log above); the timers are on and will retry" >&2
    exit 1
fi
echo "    first snapshots written"
