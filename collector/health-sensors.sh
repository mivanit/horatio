#!/bin/bash
# health-sensors.sh -- root-only snapshot of the FAST sensors (fans, chassis
# temperatures, power, voltage) for the dashboard, once a minute. health-collect.sh does
# the slow, heavy things (SMART, SEL, journal) every 15 minutes; this one exists
# because a power bar or fan chart that is 15 minutes old is useless, and the web
# process must never have root to read IPMI itself.
#
# Same rules as health-collect.sh: every capture's stderr and non-zero exit go to
# a .err sidecar, which becomes a `collector:` alarm (a partial snapshot must not
# read as healthy); output is written to a per-pid temp file and renamed into
# place, mode 0644, so the dashboard (an ordinary user) reads it without privileges. The
# alarms here (sensor status nc/cr/nr, fan ceiling, GPU thermals and ECC) are printed
# by the dashboard's Hardware card while this snapshot is fresh (a stale one is shown
# as unknown, not clear) and by the MOTD script, alongside state.json's.
#
# Sources:
#   - ipmitool sdr type fan / temperature / current / voltage: BMC readings. Dell
#     files "Pwr Consumption" (Watts) under type Current, next to the per-PSU
#     "Current N" (Amps) rows.
#   - Intel RAPL energy counters (/sys/class/powercap, root-only): two reads 1 s
#     apart give per-socket CPU and DRAM watts. A box without RAPL gets no rows
#     and no alarm.
#   - nvidia-smi: per-GPU core and memory (HBM) temperature, the driver's own
#     thermal limits, thermal slowdown state and counters, ECC. The core throttles
#     itself at its max operating temperature; the memory has no throttle of its
#     own, so it can run past its limit while the core looks fine. A box without
#     nvidia-smi gets no rows and no alarm.
#
# The previous snapshot caches each BMC table (fan, temperature, current,
# voltage) between its scheduled reads; a cached table's last-read faults stay
# in `alarms`. Each alarm has a stable key; the dashboard keeps the history.
#
# Usage: sudo systemctl start horatio-sensors.service
# (the timer runs it every 60 s). Optional argv: output path, for testing.

set -uo pipefail
export LC_ALL=C
PATH=/usr/sbin:/usr/bin:/sbin:/bin

OUT="${1:-/var/lib/horatio/sensors.json}"

[ "$(id --user)" -eq 0 ] || { echo "must run as root" >&2; exit 1; }

mkdir --parents --mode 0755 "$(dirname "$OUT")"
tmp=$(mktemp --directory) || exit 1     # no set -e here; an empty $tmp would redirect into /
trap 'rm -rf "$tmp"' EXIT

# Reserve time to publish partial results before systemd's overall deadline.
date +%s > "$tmp/capture-start"
capture_deadline=$((SECONDS + 110))
bounded_timeout() {
    local requested="$1" remaining=$((capture_deadline - SECONDS)) limit
    shift
    if [ "$remaining" -le 2 ]; then
        echo "capture budget exhausted; check skipped" >&2
        return 124
    fi
    limit=$(awk -v requested="$requested" -v remaining="$((remaining - 2))" 'BEGIN {print requested < remaining ? requested : remaining}')
    timeout --kill-after=2 "$limit" "$@"
}

# --- captures ----------------------------------------------------------------
# The plain `|` table (not `-c` CSV) has the same five columns for every sensor:
#   Fan1 | 30h | ok | 7.1 | 17640 RPM
# `|| echo "exit $?"` records a non-zero exit in the sidecar: `timeout` kills
# silently (124), so without it a wedged BMC would look like an empty table.
# No BMC (a laptop, a desktop): skip the IPMI captures instead of alarming; the
# python notes it once as `info`. The tool AND the device node: ipmitool
# installed on a box without a BMC fails every run with "Could not open device
# at /dev/ipmi0 ...", and that is not a fault.
# Per-call limits for the BMC and nvidia-smi: config `ipmi_timeout_s` and
# `gpu_timeout_s`, defaults 20 and 15. Four ipmitool calls plus up to three
# nvidia-smi calls share the capture deadline above. Every call is capped by
# the remaining budget so the timeout sidecar is published before systemd's
# TimeoutStartSec=2min. A missing key or a value that is not
# a positive number means the default; malformed JSON stops the run here.
# BMC table schedules: reuse only this boot's complete snapshot. Failed attempts
# also wait their interval, avoiding a retry storm against an overloaded BMC.
python3 - "$tmp" "$OUT" <<'PLAN' || exit 1
import json, math, os, sys
from pathlib import Path
stage, out = map(Path, sys.argv[1:])
try:
    config = json.loads(Path(os.environ.get("HEALTH_CONFIG", "/etc/horatio/config.json")).read_text())
except FileNotFoundError:
    config = {}
# A bad bmc_tables entry must not cost the other sensors: that table keeps its
# default and the main stage alarms config/bmc_tables with the problems.
TABLES = {"fan": ("fans", 60), "temperature": ("temps", 60),
          "current": ("power", 60), "voltage": ("voltage", 900)}
problems = []
tables = config.get("bmc_tables", {})
if not isinstance(tables, dict):
    problems.append("bmc_tables must be an object")
    tables = {}
problems += [f"bmc_tables.{name}: unknown table (known: {', '.join(TABLES)})"
             for name in tables if name not in TABLES]
try:
    boot = Path(os.environ.get("HEALTH_BOOT_ID", "/proc/sys/kernel/random/boot_id")).read_text().strip()
except OSError:
    boot = None
try:
    previous = json.loads(out.read_text())
except (OSError, ValueError):
    previous = {}
if not isinstance(previous, dict):
    previous = {}
now = int((stage / "capture-start").read_text())
for table, (field, default) in TABLES.items():
    setting = tables.get(table, {"every_s": default})
    every = setting.get("every_s", default) if isinstance(setting, dict) else None
    if setting is not False and (not isinstance(setting, dict) or isinstance(every, bool)
            or not isinstance(every, (int, float)) or not math.isfinite(every) or every <= 0):
        problems.append(f"bmc_tables.{table} must be false or an object with positive "
                        f"every_s, not {json.dumps(setting)}; reading every {default} s")
        setting, every = {"every_s": default}, default
    observed = previous.get(f"{table}_observed_at")
    scheduled = previous.get(f"{table}_scheduled_at", observed)
    valid = (boot and previous.get("boot_id") == boot and previous.get("schema") == 1
             and isinstance(observed, (int, float)) and not isinstance(observed, bool)
             and isinstance(scheduled, (int, float)) and not isinstance(scheduled, bool)
             and 0 < scheduled <= observed <= now and previous.get(f"{table}_status") in ("ok", "error")
             and isinstance(previous.get(field), list)
             and all(isinstance(row, dict) for row in previous[field]))
    # A changed alarm rule must judge a fresh read, not the cached one.
    policy_same = {
        "fan": previous.get("fan_policy") == config.get("fan_rpm_alarm_above"),
        "voltage": previous.get("power_good_policy") == config.get("power_good_fault_state", "asserted"),
    }.get(table, True)
    mode = "disabled" if setting is False else "cached" if (
        valid and policy_same and previous.get(f"{table}_every_s") == every
        # Slack for timer jitter: a run that starts 59 s after the last one
        # still reads a 60-second table.
        and now - scheduled < every - min(30, every / 2)
    ) else "poll"
    plan = {"mode": mode, "every_s": every, "previous": previous if mode == "cached" else {}}
    (stage / f"{table}-plan.json").write_text(json.dumps(plan))
    (stage / f"{table}-mode").write_text(mode)
(stage / "bmc-config-problems").write_text("\n".join(problems))

PLAN

read -r IPMI_TIMEOUT GPU_TIMEOUT < <(python3 -c '
import json, math, sys
try:
    config = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    config = {}
def limit(key, default):
    value = config.get(key)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
    return value if ok else default
print(limit("ipmi_timeout_s", 20), limit("gpu_timeout_s", 15))
' "${HEALTH_CONFIG:-/etc/horatio/config.json}")
: "${IPMI_TIMEOUT:=20}" "${GPU_TIMEOUT:=15}"

capture_bmc() {
    local table="$1" capture="$2"
    if [ ! -e "$tmp/no-bmc" ] && { [ ! -e "$tmp/$table-mode" ] || [ "$(cat "$tmp/$table-mode")" = poll ]; }; then
        date +%s > "$tmp/$table-observed-at"
        bounded_timeout "$IPMI_TIMEOUT" ipmitool sdr type "$table" > "$tmp/$capture.txt" 2> "$tmp/$capture.err" || echo "exit $?" >> "$tmp/$capture.err"
    else
        : > "$tmp/$capture.txt"; : > "$tmp/$capture.err"
    fi
}
if ! { command -v ipmitool > /dev/null && [ -e /dev/ipmi0 ]; }; then
    : > "$tmp/no-bmc"
fi
capture_bmc fan fan
capture_bmc temperature temp
capture_bmc current power

# RAPL. First line: the read time (seconds, fractional); then one line per
# domain: "<path> <name> <energy_uj> <max_energy_range_uj>". package-N is CPU
# socket N; on the server its child domain (intel-rapl:N:0) is that socket's
# DRAM. Laptops expose core/uncore/psys children instead, which the python
# skips: they are parts of (or supersets of) the package and would double
# count. On a box without RAPL the glob matches nothing (the `continue` keeps
# the loop's status 0) and the python emits no rows.
rapl() {
    date +%s.%N
    for d in /sys/class/powercap/intel-rapl:*; do
        [ -e "$d" ] || continue
        echo "$d $(cat "$d/name") $(cat "$d/energy_uj") $(cat "$d/max_energy_range_uj")"
    done
}
rapl > "$tmp/rapl1.txt" 2> "$tmp/rapl.err"  || echo "exit $?" >> "$tmp/rapl.err"
sleep 1
rapl > "$tmp/rapl2.txt" 2>> "$tmp/rapl.err" || echo "exit $?" >> "$tmp/rapl.err"

# GPUs. The CSV is one line per GPU, in the order the query names the fields
# (the python's GPU_FIELDS); unreadable fields come back as "[N/A]", "N/A" or
# "[Not Supported]". The throttle counters are microseconds since driver load.
# The limits are not query fields, so they come from the -q text, one block per
# GPU headed by its PCI bus id (the CSV's pci.bus_id, which pairs the two).
# nvidia-smi installed but the driver not loaded fails both captures: a
# `collector:` alarm, on purpose. No nvidia-smi at all: no rows, no alarm.
# gpu-ok records an actual successful query, including a successful retry.
if command -v nvidia-smi > /dev/null; then
    gpu_query=index,pci.bus_id,name,temperature.gpu,temperature.memory,clocks_event_reasons.sw_thermal_slowdown,clocks_event_reasons.hw_thermal_slowdown,clocks_event_reasons.hw_slowdown,clocks_event_reasons_counters.sw_thermal_slowdown,clocks_event_reasons_counters.hw_thermal_slowdown,ecc.errors.uncorrected.volatile.total,retired_pages.pending,power.draw,power.limit
    bounded_timeout "$GPU_TIMEOUT" nvidia-smi --query-gpu="$gpu_query" --format=csv,noheader,nounits > "$tmp/gpu.txt" 2> "$tmp/gpu.err" && : > "$tmp/gpu-ok" || {
        rc=$?
        # Older drivers reject these optional counters instead of returning N/A.
        # Retry only that query error; ordinary driver failures remain alarms.
        if grep -Eq 'Field "clocks_event_reasons_counters\.(sw|hw)_thermal_slowdown" is not a valid field to query' "$tmp/gpu.txt" "$tmp/gpu.err"; then
            gpu_query=${gpu_query//clocks_event_reasons_counters.sw_thermal_slowdown,/}
            gpu_query=${gpu_query//clocks_event_reasons_counters.hw_thermal_slowdown,/}
            : > "$tmp/gpu-no-counters"
            bounded_timeout "$GPU_TIMEOUT" nvidia-smi --query-gpu="$gpu_query" --format=csv,noheader,nounits > "$tmp/gpu.txt" 2> "$tmp/gpu.err" && : > "$tmp/gpu-ok" || echo "exit $?" >> "$tmp/gpu.err"
        else
            echo "exit $rc" >> "$tmp/gpu.err"
        fi
    }
    bounded_timeout "$GPU_TIMEOUT" nvidia-smi -q -d TEMPERATURE > "$tmp/gpu-temp.txt" 2> "$tmp/gpu-temp.err" || echo "exit $?" >> "$tmp/gpu-temp.err"
    # A driver updated under the running kernel module: NVML refuses (exit 18,
    # "Driver/library version mismatch" on stdout) until a reboot. The dashboard
    # can enrich this diagnosis, but the observed failure must remain an alarm
    # even when its optional host check cannot find the installed library.
    if grep -qs 'Driver/library version mismatch' "$tmp/gpu.txt" "$tmp/gpu-temp.txt" "$tmp/gpu.err" "$tmp/gpu-temp.err"; then
        for f in gpu gpu-temp; do : > "$tmp/$f.txt"; : > "$tmp/$f.err"; done
        : > "$tmp/gpu-mismatch"
    fi
else
    for f in gpu gpu-temp; do : > "$tmp/$f.txt"; : > "$tmp/$f.err"; done
fi

# Voltage uses the remaining capture budget after the established health reads;
# a slow optional table must not starve GPU thermal/error observations.
capture_bmc voltage voltage

python3 - "$tmp" "$OUT" <<'PY'
import glob, json, math, os, re, sys, time, traceback

tmp, out = sys.argv[1], sys.argv[2]
alarms = []
# Same contract as health-collect.sh: `alarm_items` gives each alarm string a
# stable key (parallel to `alarms`), and `checked` lists the key prefixes this
# run really evaluated with a clean capture. An alarm that is gone and whose
# prefix is not listed is unknown, not cleared (a hung BMC, nvidia-smi failing).
# A prefix P covers key K when K == P or K starts with P + "/".
alarm_items = []
checked = []

def alarm(key, text, value=None):
    """Raise one alarm; see health-collect.sh. Never raises."""
    alarms.append(text)
    item = {"key": f"unkeyed/{len(alarm_items)}", "text": text}
    try:
        used = {i["key"] for i in alarm_items}
        k, n = str(key), 2
        while k in used:
            k, n = f"{key}#{n}", n + 1
        item["key"] = k
        if value is not None:
            item["value"] = value
    except Exception:
        traceback.print_exc()
    alarm_items.append(item)

def check(*prefixes):
    for p in prefixes:
        if p not in checked:
            checked.append(p)

def read(name):
    # Every file read here was written by a redirection in the bash stage above,
    # so a missing one is a bug in this script and should crash into the journal.
    with open(os.path.join(tmp, name)) as f:
        return f.read()

def capture_ok(name):
    """True when the bash stage's capture <name> ran clean (no or empty .err sidecar)."""
    try:
        return not read(f"{name}.err").strip()
    except FileNotFoundError:
        return True

def boot_id():
    try:
        with open(os.environ.get("HEALTH_BOOT_ID", "/proc/sys/kernel/random/boot_id")) as f:
            return f.read().strip()
    except OSError:
        return None

# Same per-machine config file as health-collect.sh. The stages above also read
# it (BMC table schedules, call timeouts). Missing file means defaults;
# malformed JSON fails.
try:
    with open(os.environ.get("HEALTH_CONFIG", "/etc/horatio/config.json")) as f:
        config = json.load(f)
except FileNotFoundError:
    config = {}

state = {"schema": 1, "ts": int(read("capture-start").strip() or time.time()), "boot_id": boot_id(), "info": []}
if os.path.exists(os.path.join(tmp, "no-bmc")):
    state["info"].append("no BMC (ipmitool or /dev/ipmi0 missing): no BMC sensors")
if os.path.exists(os.path.join(tmp, "gpu-mismatch")):
    alarm("gpu/driver-mismatch", "NVIDIA driver/library version mismatch: GPU readings are offline; finish the driver update and reboot")
elif os.path.exists(os.path.join(tmp, "gpu-ok")) and capture_ok("gpu"):
    # NVML answered even if there are no GPUs or a row cannot be parsed. Empty
    # files from a missing tool are not evidence that a previous fault cleared.
    check("gpu/driver-mismatch")

# ---- IPMI sensors ------------------------------------------------------------
def sensors(text, what):
    # Every line is "name | id | status | entity | reading", e.g.
    #   "Fan Redundancy   | 75h | ok  |  7.1 | Fully Redundant"
    #   "Temp             | 0Eh | ok  |  3.1 | 32 degrees C"
    #   "Pwr Consumption  | 77h | ok  |  7.1 | 238 Watts"
    # `what` names the capture (fan/temp/power) in the alarm for a line that is
    # not five fields: a truncated capture or an informational line. Alarmed,
    # not raised, so one odd line never costs the rest of the snapshot.
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 5:
            alarm(f"unparsed/{what}", f"collector: {what}: unparsed line: {line.strip()!r}")
            continue
        name, sensor_number, status, entity, reading = parts
        # "17640 RPM" / "23 degrees C" -> number; "No Reading", "Fully Redundant" -> None.
        # Parsed here, once, so the dashboard never re-parses the string.
        try:
            value = float(reading.split()[0])
            if not math.isfinite(value):
                value = None
        except (ValueError, IndexError):
            value = None
        row = {"name": name, "status": status, "entity": entity, "reading": reading, "value": value}
        if what == "voltage":
            # A status flag ("VCORE PG | State Deasserted") never carries a number.
            row["kind"] = "discrete" if re.fullmatch(r"State (?:Deasserted|Asserted)", reading, re.IGNORECASE) else "sensor"
        if what == "voltage" and re.fullmatch(r"[0-9a-fA-F]{1,2}h", sensor_number):
            # Two channels can share both a name and entity. The BMC's sensor
            # number identifies the channel even when labels or row order change.
            row["channel"] = f"{int(sensor_number[:-1], 16):02x}h"
            row["id"] = f"ipmi:{entity}:{row['channel']}"
        rows.append(row)
    return rows

def label_sensors(rows):
    # Two sensors can share a name (Dell BMCs expose several plain "Temp"); the
    # entity id (e.g. 3.1) tells them apart. The label is stored on the row so
    # the dashboard keys its charts and history by the same string.
    dup = {r["name"] for r in rows if sum(x["name"] == r["name"] for x in rows) > 1}
    for r in rows:
        r["label"] = f"{r['name']} ({r['entity']})" if r["name"] in dup else r["name"]

def sensor_alarms(rows, what):
    label_sensors(rows)
    if what == "voltage":
        labels = [r["label"] for r in rows]
        for r in rows:
            if labels.count(r["label"]) > 1 and r.get("channel"):
                r["label"] += f" [{r['channel']}]"
    # Voltage channels already have the same stable IDs used by history. Names
    # can change, and multiple channels can share both a name and an entity.
    keys = [f"bmc/{what}/{r['id']}" if what == "voltage" and r.get("id")
            else f"bmc/{what}/{r['name']}@{r['entity']}" for r in rows]
    for r, key in zip(rows, keys):
        # `ns` = no reading (unpopulated slot / disabled sensor), normal on Dell;
        # nc / cr / nr are threshold crossings. Discrete sensors (Fan Redundancy,
        # PS Redundancy) are only ever ok/ns: "Redundancy Lost" shows in their
        # reading column and reaches alarms through the SEL patterns, not here.
        if r["status"] not in ("ok", "ns"):
            alarm(key, f"{r['label']}: status {r['status']}")
        # ipmitool prints ok for a power-good flag ("VCORE PG", "PS1 PG Fail",
        # "VCORE_PG") whatever its state: the reading is the only signal.
        elif (what == "voltage" and power_good_fault and r["kind"] == "discrete"
                and re.search(r"(?<![A-Za-z0-9])PG(?![A-Za-z0-9])", r["name"])
                and r["reading"].lower() == f"state {power_good_fault}"):
            alarm(key, f"{r['label']}: power-good fault (State {power_good_fault.capitalize()}; "
                       "config power_good_fault_state sets which state is the fault)")
        # An unidentified or repeated voltage ID cannot establish which prior
        # channel was checked. Keep its findings, but never infer recovery.
        identified = what != "voltage" or (r.get("id") and keys.count(key) == 1)
        if identified and has_bmc and capture_ok(what) and r["status"] in ("ok", "nc", "cr", "nr"):
            check(key)

has_bmc = not os.path.exists(os.path.join(tmp, "no-bmc"))
BMC_TABLES = (("fan", "fan", "fans", 60), ("temperature", "temp", "temps", 60),
              ("current", "power", "power", 60), ("voltage", "voltage", "voltage", 900))
state["fan_policy"] = config.get("fan_rpm_alarm_above")
# Which state of a power-good flag is the fault is the vendor's choice: Dell
# reads "State Deasserted" when healthy and "State Asserted" on a fault. null
# switches the rule off.
state["power_good_policy"] = config.get("power_good_fault_state", "asserted")
power_good_fault = state["power_good_policy"]
if power_good_fault not in ("asserted", "deasserted", None):
    alarm("config/power_good_fault_state",
          f"config: power_good_fault_state must be \"asserted\", \"deasserted\" or null, "
          f"not {json.dumps(power_good_fault)}; using \"asserted\"")
    power_good_fault = "asserted"
else:
    check("config/power_good_fault_state")
try:
    config_problems = read("bmc-config-problems").strip()
except FileNotFoundError:
    config_problems = ""
if config_problems:
    alarm("config/bmc_tables", "config: " + "; ".join(config_problems.splitlines()))
else:
    check("config/bmc_tables")
for table, capture, field, default in BMC_TABLES:
    try:
        plan = json.loads(read(f"{table}-plan.json"))
    except FileNotFoundError:
        plan = {"mode": "poll", "every_s": default}
    mode = plan["mode"]
    state[f"{table}_every_s"] = plan["every_s"]
    state[f"{table}_polled"] = has_bmc and mode == "poll"
    state[f"{table}_observed_at"] = None
    state[f"{table}_scheduled_at"] = None
    state[f"{table}_alarm_items"] = []
    state[f"{table}_checked"] = []
    state[field] = []
    if mode == "disabled" or not has_bmc:
        state[f"{table}_status"] = "disabled" if mode == "disabled" else "unavailable"
    elif mode == "cached":
        previous = plan["previous"]
        state[field] = [r for r in previous[field] if r.get("entity") != "rapl"]
        for suffix in ("status", "observed_at", "scheduled_at", "alarm_items", "checked"):
            key = f"{table}_{suffix}"
            state[key] = previous.get(key, previous.get(f"{table}_observed_at") if suffix == "scheduled_at" else [])
    else:
        try:
            state[f"{table}_observed_at"] = int(read(f"{table}-observed-at"))
        except FileNotFoundError:
            state[f"{table}_observed_at"] = state["ts"]
        state[f"{table}_scheduled_at"] = state["ts"]
        state[field] = sensors(read(f"{capture}.txt"), capture)
        state[f"{table}_status"] = (
            "ok" if capture_ok(capture) and not any(a["key"] == f"unparsed/{capture}" for a in alarm_items) else "error"
        )
        sensor_alarms(state[field], capture)
for r in state["voltage"]:
    r["unit"] = "V"
    if state["voltage_status"] != "ok" or (r["value"] is not None and not r["reading"].endswith(" Volts")):
        r["value"] = None
# What each power row is, written here so no consumer infers it from names: `unit`
# from the reading ("238 Watts" -> W, PSU "1.20 Amps" -> A), and `total` for the
# BMC's whole-machine reading (Dell "Pwr Consumption"; other vendors' "System Power"
# / "Total Power"). Other Watts rows, e.g. per-PSU input power, are parts.
UNITS = {"Watts": "W", "Amps": "A", "Volts": "V"}
BMC_TOTAL = re.compile(r"consumption|sys(tem)?[ _]?power|total[ _]?power|power[ _]?meter", re.IGNORECASE)
# Each PSU's wall input ("PS1 Input Power"): together they are the whole box, so
# never a part next to the CPU; the dashboard sums them when there is no total.
PSU_INPUT = re.compile(r"^(ps|psu|pws)[ _]?\d+.*\binput\b", re.IGNORECASE)
for r in state["power"]:
    words = r["reading"].split()
    r["unit"] = UNITS.get(words[-1]) if r["value"] is not None and words else None
    r["total"] = r["unit"] == "W" and bool(BMC_TOTAL.search(r["name"]))
    # Role survives a missing reading, so consumers can reject an incomplete sum.
    r["psu_input"] = not r["total"] and bool(PSU_INPUT.search(r["name"])) and (
        r["unit"] == "W" or (r["unit"] is None and bool(re.search(r"\bpower\b", r["name"], re.IGNORECASE)))
    )

# `fan_rpm_alarm_above` in the config, for a BMC fan profile changed by hand
# (e.g. Dell's third-party PCIe fan boost turned off): the setting may not
# survive a power-cycle, and a silent revert to full speed is otherwise `status: ok`.
# It also fires while the fans are held at a manual speed above the ceiling, or
# when the BMC spins them up because the box is hot. Absent/null = off.
ceiling = config.get("fan_rpm_alarm_above")
if not state["fan_polled"]:
    pass                         # cached/disabled is not fresh fan evidence
elif ceiling is None:
    check("fans/ceiling")       # explicitly disabled, including older aggregate keys
else:
    for r in state["fans"]:
        key = f"fans/ceiling/{r['name']}@{r['entity']}"
        if r["value"] is not None and r["value"] > ceiling:
            alarm(key, f"fan {r['label']}: {int(r['value'])} RPM over {ceiling} RPM ceiling (boost back on, manual override, or box hot)")
        if has_bmc and capture_ok("fan") and r["status"] in ("ok", "nc", "cr", "nr") and r["value"] is not None:
            check(key)

# ---- GPUs (nvidia-smi) ---------------------------------------------------------
# The --query-gpu fields of the bash stage, in order.
GPU_FIELDS = ["index", "bus_id", "name", "core_c", "mem_c", "sw_thermal", "hw_thermal", "hw_slowdown",
              "sw_thermal_us", "hw_thermal_us", "ecc_uncorrected", "retired_pending", "power_w", "power_limit_w"]

def num(s):
    # "83", "26.25" -> number; "[N/A]", "N/A", "[Not Supported]" -> None.
    try:
        value = float(s)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None

def short_model(name):
    # "Tesla V100-PCIE-32GB" -> "V100", "Tesla P40" -> "P40", "NVIDIA RTX A6000" -> "RTX A6000":
    # the vendor / product-line words dropped, then the form factor and memory size.
    words = [w for w in name.split() if w not in ("NVIDIA", "Tesla", "GeForce", "Quadro")]
    return " ".join(words).split("-")[0] or name

def pci_bus_id(value):
    match = re.fullmatch(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", value, re.IGNORECASE)
    if match is None:
        return None
    domain, bus, slot, function = (int(part, 16) for part in match.groups())
    return f"{domain:04x}:{bus:02x}:{slot:02x}.{function:x}"

def gpu_limits(text):
    # `nvidia-smi -q -d TEMPERATURE`: one block per GPU, headed by its bus id at
    # column 0 ("GPU 00000000:82:00.0"), then indented "Key : value" lines such as
    #   "        GPU Max Operating Temp            : 83 C"
    #   "        Memory Max Operating Temp         : N/A"
    # Absolute limits stay separate from T.Limit's relative readings, which
    # count down toward the threshold as the GPU heats up. N/A becomes None.
    keys = {"GPU Shutdown Temp": "shutdown", "GPU Slowdown Temp": "slowdown",
            "GPU Max Operating Temp": "max_op", "Memory Max Operating Temp": "mem_max_op",
            "GPU T.Limit Temp": "current_tlimit", "GPU Current T.Limit Temp": "current_tlimit",
            "GPU Max Operating T.Limit Temp": "max_op_tlimit",
            "GPU Max Operating T.Limit Temp Specification": "max_op_tlimit"}
    limits, cur = {}, None
    for line in text.splitlines():
        if line.startswith("GPU "):
            identity = pci_bus_id(line.split()[1])
            cur = limits.setdefault(identity, dict.fromkeys(keys.values())) if identity else None
            continue
        key, _, value = line.partition(":")
        if cur is not None and key.strip() in keys:
            cur[keys[key.strip()]] = num(value.split()[0]) if value.split() else None
    return limits

def deg(x):
    return f"{x:g}"         # 86.0 -> "86"

limits = gpu_limits(read("gpu-temp.txt"))
# Absent = 3; null = no temperature rules (the slowdown, ECC and page rules still run).
margin = config.get("gpu_temp_alarm_margin_c", 3)
no_counters = os.path.exists(os.path.join(tmp, "gpu-no-counters"))
state["gpus"] = []
for line in read("gpu.txt").splitlines():
    if not line.strip():
        continue
    parts = [p.strip() for p in line.split(",")]
    if no_counters:
        parts[8:8] = ["N/A", "N/A"]
    if len(parts) != len(GPU_FIELDS) or num(parts[0]) is None:
        alarm("unparsed/gpu", f"collector: gpu: unparsed line: {line.strip()!r}")
        continue
    f = dict(zip(GPU_FIELDS, parts))
    n = int(num(f["index"]))
    bus_id = pci_bus_id(f["bus_id"])
    if bus_id is None:
        alarm("unparsed/gpu", f"collector: GPU {n}: invalid PCI bus identity {f['bus_id']!r}")
        continue
    gpu_key = f"gpu/pci/{bus_id}"
    # "Active" / "Not Active"; an unavailable flag cannot establish recovery.
    # sw is the driver's own
    # capping at max operating temp, hw the board's emergency halving of the clocks.
    # sw_power_cap is deliberately not here: an idle, capped card sits in it.
    throttle = [r for r in ("sw_thermal", "hw_thermal") if f[r] == "Active"]
    us = lambda k: round(num(f[k]) / 1e6, 1) if num(f[k]) is not None else None
    ecc = num(f["ecc_uncorrected"])
    row = {"index": n, "bus_id": bus_id, "name": f["name"], "label": f"GPU {n} ({short_model(f['name'])})",
           "core_c": num(f["core_c"]), "mem_c": num(f["mem_c"]),
           "limits": limits.get(bus_id, {"shutdown": None, "slowdown": None, "max_op": None, "mem_max_op": None}),
           "throttle": throttle, "hw_slowdown": f["hw_slowdown"] == "Active",
           "sw_thermal_s": us("sw_thermal_us"), "hw_thermal_s": us("hw_thermal_us"),
           "ecc_uncorrected": int(ecc) if ecc is not None else None,
           "retired_pending": {"Yes": True, "No": False}.get(f["retired_pending"]),
           "power_w": num(f["power_w"]), "power_limit_w": num(f["power_limit_w"])}
    state["gpus"].append(row)

    lim = row["limits"]
    if margin is not None:
        current, tlimit_top = lim.get("current_tlimit"), lim.get("max_op_tlimit")
        core_top, core_basis = lim["max_op"], "max operating"
        if core_top is None and (current is None or tlimit_top is None):
            core_top, core_basis = lim["slowdown"], "slowdown"
        # The memory has no throttle of its own: the core can sit under its limit
        # while the memory is already past its own.
        for what, temp, top, basis in (("memory", row["mem_c"], lim["mem_max_op"], "max operating"),
                                      ("core", row["core_c"], core_top, core_basis)):
            if temp is not None and top is not None and capture_ok("gpu") and capture_ok("gpu-temp"):
                check(f"{gpu_key}/temp/{what}")
            if temp is not None and top is not None and temp >= top - margin:
                alarm(f"{gpu_key}/temp/{what}", f"GPU {n}: {what} {deg(temp)} C >= {basis} {deg(top)} C - {deg(margin)}")
        if current is not None and tlimit_top is not None and capture_ok("gpu-temp"):
            check(f"{gpu_key}/temp/tlimit")
        if current is not None and tlimit_top is not None and current <= tlimit_top + margin:
            alarm(f"{gpu_key}/temp/tlimit", f"GPU {n}: T.Limit {deg(current)} C <= max operating {deg(tlimit_top)} C + {deg(margin)}")
    if throttle:
        alarm(f"{gpu_key}/slowdown", f"GPU {n}: thermal slowdown active ({', '.join(r.split('_')[0] for r in throttle)})")
    if row["ecc_uncorrected"]:
        alarm(f"{gpu_key}/ecc", f"GPU {n}: {row['ecc_uncorrected']} uncorrected ECC errors since driver load",
              row["ecc_uncorrected"])
    if row["retired_pending"]:
        alarm(f"{gpu_key}/retired_pages", f"GPU {n}: retired pages pending")
    # Index is display-only: removing a card can renumber the survivors. Never
    # check legacy gpu/<index> keys; old evidence remains held until retired.
    # Temperature rules need the second capture; an explicit disable may clear.
    if capture_ok("gpu"):
        if all(f[k] in ("Active", "Not Active") for k in ("sw_thermal", "hw_thermal")):
            check(f"{gpu_key}/slowdown")
        if row["ecc_uncorrected"] is not None:
            check(f"{gpu_key}/ecc")
        if row["retired_pending"] is not None:
            check(f"{gpu_key}/retired_pages")
    if margin is None:
        check(f"{gpu_key}/temp")

# ---- RAPL: CPU and DRAM watts per socket --------------------------------------
# Emitted in the same row shape as the IPMI power rows, so the dashboard's
# power bar and the history recorder treat them like any other Watts reading.
def rapl(name):
    lines = read(name).splitlines()
    if not lines:
        return None, {}
    rows = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 4:
            alarm("unparsed/rapl", f"collector: rapl: unparsed line: {line.strip()!r}")
            continue
        rows[parts[0]] = parts
    return float(lines[0]), rows

t1, r1 = rapl("rapl1.txt")
t2, r2 = rapl("rapl2.txt")
if t1 is not None and t2 is not None and t2 > t1:
    for path, p1 in r1.items():
        p2 = r2.get(path)
        if p2 is None:
            continue
        energy1, wrap_at, energy2 = int(p1[2]), int(p1[3]), int(p2[2])
        delta = energy2 - energy1
        if delta < 0:                       # the counter wrapped between the reads
            delta += wrap_at + 1
        watts = round(delta / 1e6 / (t2 - t1), 1)
        socket = os.path.basename(path).split(":")[1]
        domain = p1[1]
        if not (domain.startswith("package") or domain == "dram"):
            continue                        # core/uncore/psys: inside or above the package
        label = f"CPU {socket}" if domain.startswith("package") else f"DRAM {socket}"
        state["power"].append({"name": label, "label": label, "status": "ok", "entity": "rapl",
                               "reading": f"{watts} Watts", "value": watts,
                               "unit": "W", "total": False, "id": f"{path}:{domain}"})

# ---- collection failures (any non-empty .err sidecar) ------------------------
for path in sorted(glob.glob(os.path.join(tmp, "*.err"))):
    text = read(os.path.basename(path)).strip()
    if text:
        name = os.path.basename(path)[:-4]
        alarm(f"capture/{name}", f"collector: {name}: {text}")
# A scheduled skip must not clear an earlier table capture/parser failure.
for name in ("gpu", "gpu-temp", "rapl"):
    check(f"capture/{name}", f"unparsed/{name}")
for table, capture, field, default in BMC_TABLES:
    if state[f"{table}_polled"]:
        check(f"capture/{capture}", f"unparsed/{capture}")
        prefixes = (f"bmc/{capture}/", f"capture/{capture}", f"unparsed/{capture}")
        if table == "fan":
            prefixes += ("fans/ceiling",)
        state[f"{table}_alarm_items"] = [item for item in alarm_items if item["key"].startswith(prefixes)]
        state[f"{table}_checked"] = [key for key in checked if key.startswith(prefixes)]
# A cached table's last read is still the current evidence: its faults are
# listed with this minute's, so every reader (dashboard, MOTD) sees them.
listed = {i["key"] for i in alarm_items}
for table, *_ in BMC_TABLES:
    if state[f"{table}_polled"]:
        continue
    for item in state[f"{table}_alarm_items"]:
        if (isinstance(item, dict) and isinstance(item.get("text"), str)
                and item.get("key") not in listed):
            listed.add(item["key"])
            alarms.append(item["text"])
            alarm_items.append(item)

state["alarms"] = alarms
state["alarm_items"] = alarm_items
state["checked"] = checked

tmp_out = f"{out}.{os.getpid()}.tmp"     # per-pid so two runs cannot truncate each other
with open(tmp_out, "w") as f:
    json.dump(state, f, indent=1)
os.chmod(tmp_out, 0o644)
os.replace(tmp_out, out)      # atomic; readers never see a partial file
PY
