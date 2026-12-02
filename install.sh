#!/bin/bash
# Horatio installer and updater. Idempotent: run it after every `git pull`.
#   ./install.sh                 install or update the web service, and the hardware
#                                collector when it is already installed on this box
#   ./install.sh --update [vX.Y.Z]
#                                move this checkout to the newest release (or the one
#                                named), then install it; other flags pass through
#   ./install.sh --collector     also install the root hardware collector (first time)
#   ./install.sh --container-collector
#                                also install root Docker collection (opt-in config)
#   ./install.sh --no-optional   do not offer nethogs / sysstat / phone notifications
#   ./install.sh --grant-capabilities
#                                let nethogs and pidstat see every process (README:
#                                Process permissions); off by default
#   ./install.sh --uninstall     remove the service, the collector, their snapshots and the
#                                nethogs/pidstat capabilities
#                                (the checkout, its config, history and plugins/ stay)
#   ./install.sh -h | --help     print this and exit
set -euo pipefail

# The help is this header, so there is one copy. Checked before anything else, so
# --help works from any user and changes nothing, wherever it appears.
usage() { sed -n '2,/^set -euo pipefail$/{/^set /d;s/^# \{0,1\}//;p;}' "${BASH_SOURCE[0]}"; }
for arg in "$@"; do
    case "$arg" in -h|--help) usage; exit 0 ;; esac
done

# nethogs, getcap/setcap and sendmail live in /usr/sbin, which user shells often lack.
PATH="$PATH:/usr/sbin:/sbin"
# As the user who will run the service: this script calls sudo itself where needed.
# A root run leaves a root-owned .venv, config.json and Chart.js that the service cannot write.
[ "$(id --user)" -ne 0 ] || { echo "Run ./install.sh as your own user, not root or sudo." >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The unit file's ExecStart= and Bind*Paths= are word-split by systemd and the
# path goes through sed: whitespace, | and & would silently produce a broken unit,
# as would systemd's own syntax: : separates Bind*Paths= source:target, % starts a
# specifier, and \ is an escape (sed's too).
unit_safe_path() {   # <what> <path>
    case "$2" in
        *[[:space:]\|\&:%\\]*) echo "Unsupported $1 path (whitespace or one of | & : % \\): $2" >&2; exit 1 ;;
    esac
}
unit_safe_path checkout "$SCRIPT_DIR"
SERVICE_FILE="horatio.service"

WITH_COLLECTOR=0
WITH_CONTAINER_COLLECTOR=0
OPTIONAL=1
GRANT_CAPS=0
UNINSTALL=0
UPDATE=0
UPDATE_REF=""
PASSTHROUGH=()   # every flag but --update, for the updated installer
while [ $# -gt 0 ]; do
    case "$1" in
        --update)
            UPDATE=1
            if [ $# -gt 1 ] && [[ "$2" != -* ]]; then UPDATE_REF="$2"; shift; fi
            shift
            continue ;;
        --collector) WITH_COLLECTOR=1 ;;
        --container-collector) WITH_CONTAINER_COLLECTOR=1 ;;
        --no-optional) OPTIONAL=0 ;;
        --grant-capabilities) GRANT_CAPS=1 ;;
        --uninstall) UNINSTALL=1 ;;
        *) echo "unknown option: $1 (see ./install.sh --help)" >&2; exit 2 ;;
    esac
    PASSTHROUGH+=("$1")
    shift
done
if [ "$UPDATE" = 1 ] && [ "$UNINSTALL" = 1 ]; then
    echo "--update and --uninstall do not go together." >&2
    exit 2
fi

# --- --update: move the checkout to a release, then run the installer it contains ---
# Releases are vX.Y.Z tags (README: Versions and updates). [ref] is anything git can
# check out; without it, the newest release.
die() { echo "Error: $*" >&2; exit 1; }
update_checkout() {
    local git=(git -C "$SCRIPT_DIR") old ref
    [ -z "$("${git[@]}" status --porcelain --untracked-files=no)" ] \
        || die "tracked files have local changes; commit or stash them first."
    # --force: a release tag re-created upstream must not block every later update.
    "${git[@]}" fetch --quiet --tags --force origin \
        || die "git fetch failed (no network, or no origin remote)."
    old="$("${git[@]}" describe --tags --always)"
    ref="$UPDATE_REF"
    if [ -n "$ref" ] && ! "${git[@]}" show-ref --verify --quiet "refs/tags/$ref" \
        && "${git[@]}" show-ref --verify --quiet "refs/remotes/origin/$ref"; then
        ref="refs/remotes/origin/$ref"
    fi
    [ -n "$ref" ] || ref="$("${git[@]}" tag -l 'v*' --sort=-v:refname | grep -Ex 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)" \
        || die "no releases yet; follow main with: git pull && ./install.sh"
    # Unnamed, only ever forward: a checkout ahead of the newest release stays put.
    [ -n "$UPDATE_REF" ] || "${git[@]}" merge-base --is-ancestor HEAD "$ref" \
        || die "this checkout ($old) is not behind $ref; to switch anyway: --update $ref"
    "${git[@]}" checkout --quiet --detach "$ref"
    echo "Updated $old -> $ref. To go back: ./install.sh --update $old"
    # The new installer does the install: it matches the code it installs. Nothing
    # after this line runs from the old script, which git has replaced on disk.
    exec bash "$SCRIPT_DIR/install.sh" ${PASSTHROUGH[@]+"${PASSTHROUGH[@]}"}
}
if [ "$UPDATE" = 1 ]; then
    update_checkout
fi

# The collector counts as installed here when its timer unit exists.
if [ -e /etc/systemd/system/horatio-collect.timer ]; then
    WITH_COLLECTOR=1
fi
if [ -e /etc/systemd/system/horatio-containers.service ]; then
    WITH_CONTAINER_COLLECTOR=1
fi

if [ "$UNINSTALL" = 1 ]; then
    if [ -e "/etc/systemd/system/$SERVICE_FILE" ]; then
        echo "Uninstalling $SERVICE_FILE..."
        sudo systemctl disable --now "$SERVICE_FILE"
        sudo rm "/etc/systemd/system/$SERVICE_FILE"
    fi
    sudo systemctl daemon-reload
    if [ "$WITH_COLLECTOR" = 1 ] || [ "$WITH_CONTAINER_COLLECTOR" = 1 ]; then
        sudo bash "$SCRIPT_DIR/collector/install.sh" --uninstall
    fi
    # Capabilities from --grant-capabilities live on the binaries; take them back.
    for tool in nethogs pidstat; do
        path=$(command -v "$tool") || continue
        [ -z "$(getcap "$path" 2> /dev/null)" ] || sudo setcap -r "$path"
    done
    echo "Done. The checkout, .venv, logs/, plugins/ and config.json are untouched."
    exit 0
fi

command -v uv > /dev/null || { echo "Error: 'uv' not found. Install from https://docs.astral.sh/uv/" >&2; exit 1; }

# --- per-machine config: created from the example once, never overwritten ---
if [ ! -e "$SCRIPT_DIR/config.json" ]; then
    cp "$SCRIPT_DIR/config.example.json" "$SCRIPT_DIR/config.json"
    echo "Created config.json from config.example.json: edit it (title, ping targets, thresholds)."
fi

# --- optional tools, offered only while they are not set up (and only with a terminal) ---
if [ "$OPTIONAL" = 1 ] && [ ! -t 0 ]; then
    echo "No terminal: skipping the optional-tool offers (nethogs, sysstat); run interactively to get them."
    OPTIONAL=0
fi
# The offers install via apt; elsewhere they print the package to install by hand.
apt_or_tell() {   # <package>
    if command -v apt-get > /dev/null; then
        sudo apt-get install -y "$1"
    else
        echo "No apt-get here: install '$1' with your package manager, then re-run ./install.sh" >&2
        return 1
    fi
}
# A whole-line answer, y or n in either case; anything else (Enter, "yes", a typo)
# stops the install, so a stray answer is never taken for this or a later question.
# Intentional, per the maintainer: a bad answer aborts at once. Do not change this
# to default to "no" on Enter or to ask again.
yes_no() {   # <question>: succeeds on y, fails on n
    local answer=""
    read -r -p "$1 [y/n] " answer || true
    case "$answer" in
        [Yy]) return 0 ;;
        [Nn]) return 1 ;;
    esac
    echo "Error: answer y or n (got '$answer'). The install stopped; rerun the installer." >&2
    exit 1
}
if [ "$OPTIONAL" = 1 ]; then
    if ! command -v nethogs > /dev/null; then
        echo "=== Optional: the Network Processes card needs nethogs ==="
        if yes_no "Install nethogs?"; then
            apt_or_tell nethogs
        else
            echo "Skipped: the Network Processes card will show an error (offered again next run; --no-optional silences it)."
        fi
    fi
    if ! command -v pidstat > /dev/null; then
        echo "=== Optional: the Disk I/O Processes card needs sysstat (pidstat) ==="
        if yes_no "Install sysstat?"; then
            apt_or_tell sysstat
        else
            echo "Skipped: the Disk I/O Processes card will show an error (offered again next run; --no-optional silences it)."
        fi
    fi
fi

# --- Process permissions (opt-in; README: Process permissions) ---
# Without capabilities nethogs cannot capture packets at all and pidstat sees only
# this user's processes. With them,
# every local user who runs either tool sees every process, and a bug in it could
# read any file, so only on request. The unit's CapabilityBoundingSet= allows these.
if [ "$GRANT_CAPS" = 1 ]; then
    command -v setcap > /dev/null || apt_or_tell libcap2-bin
    if command -v nethogs > /dev/null; then
        sudo setcap cap_net_admin,cap_net_raw,cap_dac_read_search,cap_sys_ptrace+ep "$(command -v nethogs)"
        echo "Granted nethogs packet capture and process inspection (Network Processes sees every process)."
    fi
    # /proc/<pid>/io needs both: file read permission and ptrace-style access.
    if command -v pidstat > /dev/null; then
        sudo setcap cap_dac_read_search,cap_sys_ptrace+ep "$(command -v pidstat)"
        echo "Granted pidstat process inspection (Disk I/O Processes sees every process)."
    fi
    command -v nethogs > /dev/null || command -v pidstat > /dev/null \
        || echo "--grant-capabilities: neither nethogs nor pidstat is installed, nothing granted."
else
    path=$(command -v nethogs) && [ -z "$(getcap "$path" 2> /dev/null)" ] \
        && echo "Note: without capabilities nethogs cannot capture, so Network Processes shows an error; see --grant-capabilities (README: Process permissions)."
    path=$(command -v pidstat) && [ -z "$(getcap "$path" 2> /dev/null)" ] \
        && echo "Note: Disk I/O Processes shows only $(id --user --name)'s processes; see --grant-capabilities (README: Process permissions)."
fi

# --- System Mail card prerequisites (check only; MTA setup is outside this repo) ---
# Tested by absolute path rather than `command -v`: a non-root PATH often omits /usr/sbin.
if [[ ! -x /usr/sbin/sendmail || ! -x /usr/bin/mail ]]; then
    echo "=== System Mail card: no local MTA ==="
    [[ -x /usr/sbin/sendmail ]] || echo "  /usr/sbin/sendmail missing: nothing will ever be delivered to /var/mail."
    [[ -x /usr/bin/mail ]] || echo "  /usr/bin/mail missing (bsd-mailx): smartd's mail hook exits before sending."
    echo "  The card will show 'No mail spool yet'. It needs a local-only MTA (postfix) delivering"
    echo "  root's mail to this user's spool via /etc/aliases (README: System Mail card)."
    echo ""
fi

# The commit being installed, for /api/version: the sandboxed service never runs git.
# Best effort: a git problem here must not stop the install, only blank the build.
if ! { command -v git > /dev/null \
        && git -C "$SCRIPT_DIR" describe --tags --always --dirty > "$SCRIPT_DIR/.build" 2> /dev/null; }; then
    rm -f "$SCRIPT_DIR/.build"
fi

echo "Syncing Python environment..."
# --locked: never rewrite uv.lock on the box; fail loudly if it disagrees with pyproject.
uv sync --project "$SCRIPT_DIR" --locked --link-mode copy
[ -x "$SCRIPT_DIR/.venv/bin/python" ] || { echo "Error: .venv/bin/python missing after uv sync" >&2; exit 1; }

# --- optional phone notifications (ntfy), offered until notify.json exists ---
# Before the restart below, so the service starts with the new settings.
if [ "$OPTIONAL" = 1 ] && [ ! -e "$SCRIPT_DIR/notify.json" ]; then
    echo "=== Optional: alarm notifications on your phone (ntfy; docs/notifications.md) ==="
    if yes_no "Set them up now?"; then
        # A refused answer or a crash stops the install here, before the unit is
        # written and the service restarted: say so, rather than end on setup's
        # own message as if only notifications were affected.
        if ! "$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/python/server.py" --setup-notify; then
            echo "" >&2
            echo "Error: notification setup failed (see above). The install stopped here:" >&2
            echo "  the code and Python packages are updated, but the service file was not" >&2
            echo "  rewritten and the service was not restarted. Rerun the installer." >&2
            exit 1
        fi
    else
        echo "Skipped: no notifications (offered again next run; --no-optional silences it;"
        echo "  python/server.py --setup-notify sets them up any time)."
    fi
fi

# The unit's only writable path; it is a BindPaths= source, so it must exist.
mkdir -p "$SCRIPT_DIR/logs"
# The venv's interpreter prefix, bound read-only into the unit: a uv-managed Python
# (~/.local/share/uv/python) is otherwise hidden by ProtectHome=. Taken from the
# path the venv itself uses (pyvenv.cfg home = <prefix>/bin), not sys.base_prefix:
# uv's venvs go through a minor-version link (cpython-3.12-... -> cpython-3.12.15-...)
# that base_prefix resolves away, and binding only the target leaves the venv's
# python missing inside the unit. systemd resolves the link at each start, so a
# `uv python upgrade` that moves it is picked up on restart.
PYTHON_HOME="$(sed -n 's/^home *= *//p' "$SCRIPT_DIR/.venv/pyvenv.cfg")"
PYTHON_PREFIX="$(dirname "$PYTHON_HOME")"
unit_safe_path Python "$PYTHON_PREFIX"
# The unit hides $HOME and binds this prefix back in read-only. A prefix that is
# $HOME or one of its parents (including /) would bind the whole home back,
# undoing that silently.
prefix_dir="${PYTHON_PREFIX%/}/"   # / -> "/", so a root prefix matches too
case "$HOME/" in
    "$prefix_dir"*)
        echo "Python is installed at $PYTHON_PREFIX, which contains your home folder;" >&2
        echo "the service sandbox can't hide your home with it. Use a uv-managed Python: uv python install" >&2
        exit 1 ;;
esac

echo "Downloading Chart.js..."
# Pinned version + checksum: this file runs in the dashboard's own origin, so a
# tampered or silently-upgraded download must never be served. Bump BOTH together
# on a deliberate upgrade (get the new hash with `sha256sum chart.umd.min.js`).
. "$SCRIPT_DIR/scripts/chartjs-pin.sh"
CHARTJS="$SCRIPT_DIR/static/chart.umd.min.js"
# Verify before replacing: the running service serves this file, so a captive
# portal page or a cut-off download must never land on it.
if echo "${CHARTJS_SHA256}  $CHARTJS" | sha256sum -c --status - >/dev/null 2>&1; then
  echo "Chart.js ${CHARTJS_VERSION} already present."
else
  CHARTJS_TMP="$(mktemp "$SCRIPT_DIR/static/.chart.XXXXXX")"
  curl -fsSL -o "$CHARTJS_TMP" \
    "https://cdn.jsdelivr.net/npm/chart.js@${CHARTJS_VERSION}/dist/chart.umd.min.js" \
    || { rm -f "$CHARTJS_TMP"; exit 1; }
  echo "${CHARTJS_SHA256}  $CHARTJS_TMP" | sha256sum -c --status - || {
    rm -f "$CHARTJS_TMP"
    echo "Error: Chart.js checksum mismatch: refusing to install an unexpected file." >&2
    exit 1
  }
  chmod 644 "$CHARTJS_TMP"
  mv "$CHARTJS_TMP" "$CHARTJS"
fi

echo "Installing $SERVICE_FILE..."
# The template's placeholders /opt/horatio, User=horatio and @PYTHON_PREFIX@ become
# this checkout, the invoking user (never root: refused at the top) and the venv's
# interpreter prefix.
SERVICE_USER="$(id --user --name)"
# Collector mode never needs Docker access, even if its root service was
# installed separately. Direct mode must keep its configured socket access.
# Rerun the installer after changing source to update this service sandbox.
CONTAINER_SOURCE="$("$SCRIPT_DIR/.venv/bin/python" - "$SCRIPT_DIR/config.json" <<'PY'
import json
import sys

with open(sys.argv[1]) as stream:
    config = json.load(stream)
containers = config.get("containers", {}) if isinstance(config, dict) else None
if not isinstance(containers, dict):
    sys.exit("Error: config.json containers must be an object")
source = containers.get("source", "docker")
if source not in ("docker", "collector"):
    sys.exit("Error: containers.source must be docker or collector")
print(source)
PY
)"
NO_DOCKER=()
if [ "$CONTAINER_SOURCE" = collector ]; then
    NO_DOCKER=(-e '/^ProtectControlGroups=/a InaccessiblePaths=-/run/docker.sock -/var/run/docker.sock')
    # InaccessiblePaths= covers only the socket that exists when the service
    # starts; one Docker creates later is open to the docker group. Group
    # membership is what grants Docker (root-equivalent) access.
    SERVICE_GROUPS=" $(id -nG "$SERVICE_USER") "
    if [[ $SERVICE_GROUPS == *" docker "* ]]; then
        echo "Warning: $SERVICE_USER is in the docker group, which can control Docker (as good as root)." >&2
        echo "  Collector mode does not need it. Remove it with: sudo gpasswd -d $SERVICE_USER docker" >&2
    fi
fi
sed -e "s|/opt/horatio|$SCRIPT_DIR|g" \
    -e "s|^User=horatio|User=$SERVICE_USER|" \
    -e "/^BindReadOnlyPaths=/s|@PYTHON_PREFIX@|$PYTHON_PREFIX|" \
    ${NO_DOCKER[@]+"${NO_DOCKER[@]}"} \
    "$SCRIPT_DIR/$SERVICE_FILE" | sudo tee "/etc/systemd/system/$SERVICE_FILE" > /dev/null

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_FILE"
# restart, not `enable --now`: a reinstall over a running service must pick up the
# re-synced venv and the new unit.
sudo systemctl restart "$SERVICE_FILE"

if [ "$WITH_COLLECTOR" = 1 ] || [ "$WITH_CONTAINER_COLLECTOR" = 1 ]; then
    COLLECTOR_ARGS=()
    if [ "$WITH_COLLECTOR" = 1 ]; then COLLECTOR_ARGS+=(--hardware); fi
    if [ "$WITH_CONTAINER_COLLECTOR" = 1 ]; then COLLECTOR_ARGS+=(--containers); fi
    sudo bash "$SCRIPT_DIR/collector/install.sh" "${COLLECTOR_ARGS[@]}"
fi

# `systemctl status` exits non-zero for a dead service and is noisy on every update;
# check liveness, and only on failure show the journal.
sleep 3
if sudo systemctl is-active --quiet "$SERVICE_FILE"; then
    echo "Done: $SERVICE_FILE is running as $SERVICE_USER (http://localhost:8080)."
else
    echo "Error: $SERVICE_FILE is not running:" >&2
    sudo journalctl --unit "$SERVICE_FILE" --lines 30 --no-pager
    exit 1
fi
