"""What is wrong right now, and what was: the alarm sources (collector snapshots,
hwmon sensors, host checks), the alarm memory and the pure tracker over it, the
rows the API serves, and the events log.

`_alarm_memory` is replaced, never mutated: alarms.py assigns a new value here.

May import: core, system.
"""

from __future__ import annotations

import _thread
import asyncio
import fnmatch
import json
import math
import os
import re
import stat
import threading
import time
from collections.abc import Collection, Sequence
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Final

from fastapi import APIRouter
from fastapi.responses import Response

from horatio import (
    core,
    drive_presence,
    hostcheck,
    hwmon,
    measurements,
    storage,
    system,
)

router: APIRouter = APIRouter()


COLLECTOR_UNIT_DIRS: Final[tuple[Path, ...]] = tuple(
    Path(path)
    for path in (
        "/etc/systemd/system",
        "/run/systemd/system",
        "/usr/local/lib/systemd/system",
        "/usr/lib/systemd/system",
        "/lib/systemd/system",
    )
)
COLLECTORS_DISABLED_FILE: Final[Path] = Path("/etc/horatio/collectors-disabled")
_collectors_seen: set[str] = set()


def _collector_expected(source: str, snapshot: dict[str, Any]) -> bool:
    """Missing collectors remain expected unless never installed or removed.

    Intentional uninstall leaves a marker without deleting remembered faults.
    Current snapshots and installed units take precedence over that marker;
    failed discovery is unknown, never proof that monitoring was removed.
    """
    if snapshot.get("status") != "missing":
        _collectors_seen.add(source)
        return True
    unit: str = "horatio-collect" if source == "state" else "horatio-sensors"
    for directory in COLLECTOR_UNIT_DIRS:
        for suffix in (".timer", ".service"):
            try:
                (directory / (unit + suffix)).lstat()
                return True
            except FileNotFoundError:
                continue
            except OSError:
                return True
    try:
        if not stat.S_ISREG(COLLECTORS_DISABLED_FILE.lstat().st_mode):
            return True
        with COLLECTORS_DISABLED_FILE.open("rb") as marker:
            marker.read(1)
        return False
    except FileNotFoundError:
        return source in _collectors_seen or source in _alarm_memory
    except OSError:
        return True


@router.get("/api/storage-health")
async def storage_health() -> Response:
    """The collector's hardware health snapshot with alarms. Always 200; ``status`` says
    freshness. ``sensor_alarms`` / ``sensor_notes`` are the server's own (hwmon fan
    rules, setup hints), present whatever the collector's state, so the Hardware card
    shows them even on a box without the collector."""
    snapshot: dict[str, Any] = await asyncio.to_thread(system._get_storage_health)
    hw: dict[str, Any] = await asyncio.to_thread(server_findings, False)
    # One version of the memory for the whole response: the tracker may replace
    # it while this handler waits on the reads above or below.
    memory: dict[str, Any] = _alarm_memory
    result: dict[str, Any] = with_alarm_history("state", snapshot, memory)
    result["expected"] = await asyncio.to_thread(_collector_expected, "state", result)
    result["sensor_alarms"] = hw["alarms"]
    # The same alarms with since when (the server's alarm history).
    result["sensor_alarm_items"] = [
        {k: v for k, v in row.items() if k != "source" and v is not None}
        for row in alarm_rows("dashboard", hw["alarm_items"], memory)
    ]
    # The server's own alarms it could not look at again (a ruled fan whose chip
    # stopped answering, a pool zpool could not read): unchecked, not clear.
    result["sensor_alarm_held"] = [
        {k: v for k, v in row.items() if k != "source" and v is not None}
        for row in held_rows("dashboard", None, memory)
    ]
    result["sensor_notes"] = hw["notes"]
    result["sensor_status"] = hw.get("status", "ok")
    # ZFS pools as the server read them: {status ok|error|absent, error?, pools}.
    result["zfs"] = hw["zfs"]
    boot = core._BOOT_ID or core._MEASUREMENT_SCOPE
    result["physical_drives"] = await asyncio.to_thread(
        lambda: storage.physical_rows(
            system._disk_inventory(),
            core.DISK_IO_CONFIG,
            result,
            boot=core._BOOT_ID or "",
        )
    )
    result["measurements"] = measurements.drives(result["physical_drives"], boot)
    result["drive_presence"] = drive_presence.summary(
        memory.get("dashboard", {}).get("drive_registry")
    )
    return core.json_response(result)


@router.get("/api/sensors")
async def sensors_snapshot() -> Response:
    """The 60 s fans / temps / power snapshot. Always 200; ``status`` says freshness."""
    result: dict[str, Any] = with_alarm_history(
        "sensors",
        await asyncio.to_thread(
            system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
        ),
        _alarm_memory,
    )
    result["expected"] = await asyncio.to_thread(_collector_expected, "sensors", result)
    result["power_rows"] = collector_power_rows(result)
    result["measurements"] = measurements.collector(
        result, core._BOOT_ID or core._MEASUREMENT_SCOPE
    )
    return core.json_response(result)


# ---------------------------------------------------------------------------
# Hardware sensors from hwmon: temperatures, fans, power and voltage. World-readable,
# so the server reads them itself; the root collectors keep only what needs root.
# ---------------------------------------------------------------------------

HWMON_CACHE_SEC: Final[float] = 5.0  # several cards and the recorder read per poll
_hwmon_lock: _thread.LockType = threading.Lock()
_hwmon_cache: dict[str, Any] = {"at": -math.inf, "data": None}
HWMON_READ_TIMEOUT: Final[float] = 10.0
HWMON_READ_KEY: Final[str] = "hwmon/read"
# Set by the Glances watchdog (app.py) while Glances ignores SIGKILL.
glances_stuck: str | None = None
# Set by app.ArchivingLogHandler while server.log cannot be rolled over.
log_rollover_error: str | None = None
_hwmon_work: Future[list[dict[str, Any]]] | None = None
# Fans seen above 0 RPM since the server started: one of these at 0 has stopped,
# it is not an empty header, so hide_if_zero no longer hides it.
_fans_spun: set[str] = set()


def _sensor_hide_patterns() -> list[re.Pattern[str]]:
    """config.json sensor_hide: regexps matched (from the start, like Glances'
    ``hide``) against a sensor's own name and its sensor_labels name. Empty by
    default. A pattern that does not compile is logged and skipped."""
    raw: Any = core._CONFIG.get("sensor_hide")
    patterns: list[re.Pattern[str]] = []
    text: Any
    for text in raw if isinstance(raw, list) else []:
        if not isinstance(text, str):
            continue
        try:
            patterns.append(re.compile(text))
        except re.error as e:
            core.logger.error(
                "config sensor_hide: %r is not a regexp (%s); ignored", text, e
            )
    return patterns


# config.json sensor_hide, read at startup like the other sensor keys.
_SENSOR_HIDE: list[re.Pattern[str]] = _sensor_hide_patterns()


def _sensor_hidden(label: str) -> bool:
    names: list[str] = [label, core.TEMP_LABELS.get(label, label)]
    if label.startswith("@") and label.count("/") >= 2:
        _, chip, channel = label.rsplit("/", 2)
        friendly: str = f"{chip} {channel}"
        names.extend((friendly, core.TEMP_LABELS.get(friendly, friendly)))
    return any(p.match(n) for p in _SENSOR_HIDE for n in names)


def _read_hwmon() -> list[dict[str, Any]]:
    """hwmon.read_sensors() in one daemon thread, outside the shared executor.

    A hung sensor driver blocks a sysfs read in the kernel; it cannot be
    cancelled. Wait at most HWMON_READ_TIMEOUT for it, and while it stays stuck
    fail at once instead of starting another, so no request piles up behind it
    (call with _hwmon_lock held).
    """
    global _hwmon_work
    stuck = TimeoutError(
        f"hwmon sensor read exceeded {HWMON_READ_TIMEOUT:g}s; a sensor driver "
        "may be hung. Fans and temperatures are not being watched."
    )
    if _hwmon_work is not None and not _hwmon_work.done():
        raise stuck
    work: Future[list[dict[str, Any]]] = Future()

    def read() -> None:
        try:
            work.set_result(hwmon.read_sensors())
        except BaseException as error:
            work.set_exception(error)

    _hwmon_work = work
    threading.Thread(target=read, name="hwmon-read", daemon=True).start()
    try:
        return work.result(HWMON_READ_TIMEOUT)
    except FutureTimeout:  # distinct from TimeoutError before 3.11
        raise stuck from None


def get_hw_sensors() -> dict[str, Any]:
    """``rows`` (Glances-shaped, fan rules applied), ``alarms`` and ``notes`` (sync).

    The fan rules and the setup hints run here, in the one place that reads the
    sensors, so the dashboard, history and /api/alarms always agree."""
    with _hwmon_lock:
        now: float = time.monotonic()
        if now - _hwmon_cache["at"] < HWMON_CACHE_SEC and _hwmon_cache["data"]:
            return _hwmon_cache["data"]
        raw: list[dict[str, Any]] = []
        hidden: set[str] = set()
        for r in _read_hwmon():
            identity: str = r.get("id") or r["label"]
            if _sensor_hidden(identity) or _sensor_hidden(r["label"]):
                hidden.update((identity, r["label"]))
            else:
                raw.append(r)

        def excluded(name: str) -> bool:
            return (
                name in hidden
                or _sensor_hidden(name)
                or any(core.TEMP_LABELS.get(n) == name for n in hidden)
            )

        _fans_spun.update(
            r.get("id") or r["label"]
            for r in raw
            if r.get("type") == hwmon.FAN and r["value"] > 0
        )
        fan_rules: Any = core._CONFIG.get("fans")
        fan_rules = {
            n: rule
            for n, rule in (fan_rules.items() if isinstance(fan_rules, dict) else [])
            if n == "default" or not excluded(n)
        }
        known: set[str] = {
            key.removeprefix("fan/")
            for key in _alarm_memory.get("dashboard", {}).get("alarms", {})
            if key.startswith("fan/")
        }
        rows, items, notes, checked = hwmon.fan_status(
            raw,
            fan_rules,
            _fans_spun,
            core.TEMP_LABELS,
            known={n for n in known if not excluded(n)},
        )
        # Deliberate configuration exclusions can resolve remembered alarms;
        # temporarily unreadable sensors cannot.
        checked.extend(f"fan/{n}" for n in known if excluded(n))
        notes = [*notes, *hwmon.setup_notes(raw)]
        data: dict[str, Any] = {
            "rows": rows,
            "alarms": [item["text"] for item in items],
            # The same alarms with their keys, for the alarm history, and which
            # fans were really read: a fan that has stopped answering is not a fan
            # that is fine again.
            "alarm_items": items,
            "checked": checked,
            "notes": notes,
        }
        _hwmon_cache.update(at=now, data=data)
        return data


@router.get("/api/4/sensors")
async def hw_sensors() -> Response:
    """Temperatures, fans, power and voltage in Glances' sensors shape (it used to
    be Glances' plugin; the Lua backend serves the same shape). Power rows carry
    ``total``: true only for a reading of the whole machine."""
    try:
        data: dict[str, Any] = await asyncio.to_thread(get_hw_sensors)
    except TimeoutError as error:
        # Not logged: every open tab polls this, and the hwmon/read alarm
        # already reports the stuck driver.
        return core.json_response({"error": str(error)}, status_code=503)
    return core.json_response(
        [
            {
                **row,
                "measurement": measurements.hwmon(
                    row, core._BOOT_ID or core._MEASUREMENT_SCOPE
                ),
            }
            for row in data["rows"]
        ]
    )


HOST_CHECK_CACHE_SEC: Final[float] = 30.0  # the tracker's pass; modinfo on a mismatch
_host_lock: _thread.LockType = threading.Lock()
_host_cache: dict[str, Any] = {"at": -math.inf, "data": None}


def _host_findings() -> hostcheck.Findings:
    """hostcheck.host_findings, cached (sync)."""
    with _host_lock:
        now: float = time.monotonic()
        if now - _host_cache["at"] < HOST_CHECK_CACHE_SEC and _host_cache["data"]:
            return _host_cache["data"]
        data: hostcheck.Findings = hostcheck.host_findings()
        _host_cache.update(at=now, data=data)
        return data


def _cached_host_checks() -> tuple[hostcheck.Findings, dict[str, Any], str]:
    """Read the tracker's latest checks without making HTTP requests wait on tools."""
    now: float = time.monotonic()
    host_cache: dict[str, Any] = _host_cache.copy()
    zfs_cache: dict[str, Any] = system._zfs_cache.copy()
    host: hostcheck.Findings = host_cache["data"] or hostcheck.Findings(
        notes=["host checks pending"]
    )
    pools, summary = zfs_cache["data"] or (
        hostcheck.Findings(notes=["ZFS check pending"]),
        {"status": "pending", "pools": []},
    )
    found: hostcheck.Findings = host.merge(pools)
    status: str = "ok" if host_cache["data"] and zfs_cache["data"] else "pending"
    if host_cache["data"] and now - host_cache["at"] > 3 * HOST_CHECK_CACHE_SEC:
        found.notes.append("host checks stale: waiting for the alarm tracker")
        status = "stale"
    if zfs_cache["data"] and now - zfs_cache["at"] > 3 * system.ZFS_CACHE_SEC:
        found.notes.append("ZFS check stale: waiting for the alarm tracker")
        summary = {**summary, "status": "stale"}
        status = "stale"
    return found, summary, status


def _unit_age(unit: str) -> float:
    """Seconds since the collector's unit files were installed; infinite when
    they cannot be found (expected only from memory: treat as long overdue)."""
    for directory in COLLECTOR_UNIT_DIRS:
        for suffix in (".timer", ".service"):
            try:
                return time.time() - (directory / (unit + suffix)).stat().st_mtime
            except OSError:
                continue
    return math.inf


def server_findings(refresh: bool = True) -> dict[str, Any]:
    """Everything the server decides itself, as one alarm source ("dashboard"):
    the hwmon fan rules and setup hints (get_hw_sensors) plus the host checks
    (hostcheck: a pending reboot, an NVIDIA driver/library mismatch; zfs: pool
    health and scrubs). The same
    shape as get_hw_sensors without ``rows`` (sync)."""
    hw: dict[str, Any]
    try:
        hw = get_hw_sensors()
        hw_checked = [*hw["checked"], HWMON_READ_KEY]
    except TimeoutError as error:
        # Nothing checked: remembered fan alarms stay held, none clear.
        hw = {
            "alarm_items": [
                {"key": HWMON_READ_KEY, "text": str(error), "severity": "critical"}
            ],
        }
        hw_checked = []
    host: hostcheck.Findings
    if refresh:
        host = _host_findings()
        pools, summary = system.get_zfs()
        host = host.merge(pools)
        status = "ok"
    else:
        host, summary, status = _cached_host_checks()
    host = host.merge(system.filesystem_capacity_findings())
    items: list[dict[str, Any]] = [*hw["alarm_items"], *host.alarms]
    checked: list[str] = [*hw_checked, *host.checked]
    if glances_stuck is None:
        checked.append("glances/stuck")
    else:
        items.append(
            {"key": "glances/stuck", "text": glances_stuck, "severity": "critical"}
        )
    if log_rollover_error is None:
        checked.append("log/rollover")
    else:
        items.append(
            {"key": "log/rollover", "text": log_rollover_error, "severity": "warning"}
        )
    # A stopped or broken root collector means SMART, RAID, failed units and the
    # BMC log are no longer watched: an alarm, not just a yellow card.
    for source, path, stale_sec, unit in (
        ("state", system.STATE_PATH, system.STATE_STALE_SEC, "horatio-collect"),
        ("sensors", system.SENSORS_PATH, system.SENSORS_STALE_SEC, "horatio-sensors"),
    ):
        snapshot = system._get_storage_health(path, stale_sec)
        collected = snapshot.get("status")
        key = f"collector/{source}"
        if collected == "missing" and not _collector_expected(source, snapshot):
            # Never installed, or removed on purpose: nothing to watch, and an
            # alarm from before the removal clears.
            checked.append(key)
        elif collected == "missing" and _unit_age(unit) < stale_sec:
            # Just installed: its first run (SMART can take minutes) has not
            # written a snapshot yet. Neither good nor bad until it is stale.
            pass
        elif collected == "ok":
            checked.append(key)
        else:
            items.append(
                {
                    "key": key,
                    "text": f"Root collector {unit} is not reporting ({collected});"
                    f" is {unit}.timer running?",
                    "severity": "critical",
                }
            )
    drive_items, drive_checked = drive_presence.findings(
        _alarm_memory.get("dashboard", {}).get("drive_registry")
    )
    # The kernel has seen a return, but the alarm needs consecutive confirmed
    # observations before clearing. Keep that occurrence visible meanwhile.
    current_drive_keys = {item["key"] for item in drive_items}
    drive_items.extend(
        {field: entry[field] for field in ("key", "text", "severity") if field in entry}
        for key, entry in _alarm_memory.get("dashboard", {}).get("alarms", {}).items()
        if drive_presence.missing_key(key)
        and key not in current_drive_keys
        and entry.get("absent", 0) > 0
        and "cleared_at" not in entry
    )
    items.extend(drive_items)
    checked.extend(drive_checked)
    return {
        "status": status,
        "zfs": summary,
        "alarms": [item["text"] for item in items],
        "alarm_items": items,
        "checked": checked,
        "partial": host.partial,
        "notes": [*hw.get("notes", []), *host.notes],
    }


def collector_power_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Compatibility view of individual Watts readings; no inferred sums."""
    rows = measurements.collector(
        {**snapshot, "status": "ok"}, core._BOOT_ID or core._MEASUREMENT_SCOPE
    )
    return [
        {"label": r["label"], "value": r["value"], "total": r["role"] == "total"}
        for r in rows
        if r["metric"] == "power" and r["value"] is not None
    ]


# ---------------------------------------------------------------------------
# Alarm history: when each alarm started, changed and cleared.
#
# Three places decide that something is wrong: the two root collectors (each
# snapshot's ``alarms``, with a stable key per alarm in ``alarm_items``) and this
# server (hwmon fan rules). None of them remembers anything: a snapshot says
# what is wrong now. The remembering is done here, once, for all three, so every
# alarm has a start time whoever raised it and there is one log of what
# happened: logs/events.jsonl, one line per alarm raised, changed in value or
# cleared, plus boots and gaps. Nothing is written while an alarm just stays.
#
# Services are not in the log: logs/services.jsonl already has every check.
# ---------------------------------------------------------------------------

EVENTS_FILE: Final[Path] = core.LOGS_DIR / "events.jsonl"
# What the tracker knows between runs and across restarts: per source the last
# snapshot it saw and every alarm it holds, with ``since``. Rewritten in place.
ALARM_MEMORY_FILE: Final[Path] = core.LOGS_DIR / "alarms-state.json"
ALARM_TRACK_INTERVAL: Final[float] = 30.0
# Per source: seconds between its snapshots (three missed is a gap; None for the
# server's own rules, judged on every pass), and how many snapshots in a row an
# alarm must be absent before it counts as cleared. One for the 15-min run; three
# for the 60 s one and for the fan rules, so a value on its threshold does not
# write two lines a minute.
ALARM_SOURCES: Final[dict[str, tuple[float | None, int]]] = {
    "state": (900.0, 1),
    "sensors": (60.0, 3),
    "dashboard": (None, 3),
    "plugin_cards": (None, 1),
    "containers": (None, 2),
}


def latch_patterns(source: str) -> list[str]:
    raw = core._CONFIG.get("alarm_latch", [])
    if not isinstance(raw, list):
        return []
    return [
        p.split(":", 1)[1]
        for p in raw
        if isinstance(p, str) and p.startswith(source + ":") and p.split(":", 1)[1]
    ]


# An alarm that could not be re-checked (a failing drive that is asleep or gone)
# is held this long, then dropped with an ``expired`` line. It also takes this
# many unchecked snapshots in a row, so one snapshot stamped by a clock that was
# far ahead (an RTC before NTP) cannot expire a held alarm.
ALARM_HELD_EXPIRE_SEC: Final[float | None] = (
    core.ALARM_HELD_EXPIRE_DAYS * 86400
    if core.ALARM_HELD_EXPIRE_DAYS is not None
    else None
)
ALARM_HELD_EXPIRE_SNAPSHOTS: Final[int] = 3
# No pass for this long means the tracker itself was not running.
ALARM_TRACKER_GAP_SEC: Final[float] = 10 * ALARM_TRACK_INTERVAL
EVENTS_RECENT: Final[int] = 50
# Read from the end of the log: 50 events are a few KiB, so this is generous.
EVENTS_TAIL_BYTES: Final[int] = 256 * 1024
ALARM_HISTORY_MAX_BYTES: Final[int] = 4 * 1024 * 1024
ALARM_ACTIONS_DIR: Final[Path] = core.LOGS_DIR / "alarm-actions"
ALARM_NOTE_LIMIT: Final[int] = 2000
ALARM_ACTION_MAX_BYTES: Final[int] = 64 * 1024
_ALARM_FIELDS: Final[tuple[str, ...]] = (
    "key",
    "text",
    "value",
    "since",
    "initial",
    "severity",
    "initial_severity",
    "cleared_at",
)

# Source -> {"ts": its newest snapshot seen, "boot_id", "alarms": {key: entry}}.
# An entry is {key, text, value?, since, initial?, boot?}; one that is absent but
# not known to be gone also has ``absent`` (a count of snapshots) and/or
# ``unchecked_since``. Only the event loop replaces this.
_alarm_memory: dict[str, Any] = {}


def _number(value: Any) -> bool:
    """A finite number (not a bool, not an int too large for a float)."""
    return measurements.number(value) is not None


def _epoch(value: Any) -> bool:
    """A number that can be a time: after 1970 and before 2100, so it can always
    be printed as a date and compared."""
    return _number(value) and 0 < value < 4102444800


_SUFFIX: Final[re.Pattern[str]] = re.compile(r"#\d+$")


def _covered(key: str, checked: Sequence[str] | None) -> bool:
    """True when a snapshot says it really evaluated this key (collector/README.md,
    ``checked``). None means the source evaluates everything every time. A ``#2``
    suffix (the collector's mark on a repeated key, e.g. two drives reporting one
    serial) is covered by whatever covers the key without it."""
    key = _SUFFIX.sub("", key)
    return checked is None or any(
        key == prefix or key.startswith(prefix + "/") for prefix in checked
    )


def _alarm_evidence(value: Any) -> list[str] | None:
    """Bounded collector identities of the underlying journal/SEL records."""
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 256
        or not all(isinstance(token, str) and 1 <= len(token) <= 128 for token in value)
    ):
        return None
    return sorted({token for token in value if isinstance(token, str)})


def _reviewable_alarm(source: str, key: str) -> bool:
    return source == "state" and (
        key.startswith("journal/") or key in {"sel/memory", "sel/hardware"}
    )


def _review_still_applies(entry: dict[str, Any], evidence: list[str] | None) -> bool:
    review = entry.get("reviewed")
    return bool(
        evidence
        and isinstance(review, dict)
        and _alarm_evidence(review.get("evidence"))
        and _epoch(review.get("timestamp"))
        and isinstance(review.get("note", ""), str)
        and len(review.get("note", "")) <= ALARM_NOTE_LIMIT
        and set(evidence).issubset(review["evidence"])
    )


def track_alarms(
    known: dict[str, dict[str, Any]] | None,
    items: Sequence[Any],
    checked: Sequence[str] | None,
    now: float,
    clear_after: int,
    boot_id: str | None = None,
    hidden: Collection[str] = (),
    unchanged: Collection[str] = (),
    latch: Collection[str] = (),
    held_expire_sec: float | None = ALARM_HELD_EXPIRE_SEC,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """One source's alarms as of ``now`` against what was known of them: the new
    knowledge and the events between the two. Pure; ``known`` is not changed.

    ``known`` is None the first time a source is seen: its alarms were already
    there, so they are ``initial`` (the real start is unknown). An alarm that is
    gone is ``cleared`` only if the snapshot ``checked`` it, and only after
    ``clear_after`` checked snapshots in a row without it. An unchecked snapshot
    resets that count and keeps the alarm known. ``hidden`` are keys the source
    says still exist though it does not list them (journal messages past the ones it
    prints): they remain active. Each entry remembers the boot it was last
    seen on, so a clear that follows a reboot says so: counters that reset at
    boot (ECC, failed units) take their alarms with them."""
    before: dict[str, dict[str, Any]] = dict(known or {})
    after: dict[str, dict[str, Any]] = {
        k: before.pop(k)
        for k in list(before)
        if any(k.startswith(p) for p in unchanged)
    }
    items = [
        item
        for item in items
        if not isinstance(item, dict)
        or not any(str(item.get("key", "")).startswith(p) for p in unchanged)
    ]
    events: list[dict[str, Any]] = []

    def event(kind: str, entry: dict[str, Any], **more: Any) -> None:
        events.append(
            {
                "event": kind,
                **{k: entry[k] for k in _ALARM_FIELDS if k in entry},
                **(
                    {"evidence": entry["evidence"]}
                    if "evidence" in entry and kind != "changed"
                    else {}
                ),
                **more,
            }
        )

    item: Any
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("key"), str)
            or item["key"] in after  # the same key twice: the first one counts
        ):
            continue
        entry: dict[str, Any] = {"key": item["key"], "text": str(item.get("text", ""))}
        if item.get("severity") in ("warning", "critical"):
            entry["severity"] = item["severity"]
        # A value is a count or a short word; anything else (NaN, a list) is dropped.
        if _number(item.get("value")) or isinstance(item.get("value"), str):
            entry["value"] = item["value"]
        evidence = _alarm_evidence(item.get("evidence"))
        if evidence:
            entry["evidence"] = evidence
        old: dict[str, Any] | None = before.pop(entry["key"], None)
        requires: Any = item.get("requires")
        if (
            isinstance(requires, list)
            and requires
            and all(isinstance(k, str) and k for k in requires)
        ):
            # An aggregate that remains faulty cannot forget a missing member.
            entry["requires"] = sorted(
                set(requires) | set((old or {}).get("requires", []))
            )
        elif old and "requires" in old:
            entry["requires"] = old["requires"]
        if old is None:
            entry["since"] = now
            if "severity" in entry:
                entry["initial_severity"] = entry["severity"]
            if known is None:
                entry["initial"] = True
            event("raised", entry)
        else:
            entry["since"] = old["since"]
            if old.get("initial_severity") or old.get("severity"):
                entry["initial_severity"] = old.get(
                    "initial_severity", old.get("severity")
                )
            old_evidence = _alarm_evidence(old.get("evidence"))
            if old.get("initial"):
                entry["initial"] = True
            if "cleared_at" in old:
                event("reopened", entry, reason="fault_returned")
            elif _review_still_applies(old, evidence):
                entry["reviewed"] = old["reviewed"]
            elif "reviewed" in old:
                event(
                    "reopened",
                    entry,
                    reason="new_evidence" if evidence else "evidence_unavailable",
                )
            # Missing metadata (an upgrade or incomplete capture) is an unknown
            # baseline, not proof that every returning log entry is new.
            elif evidence and old_evidence and set(evidence) - set(old_evidence):
                event("changed", entry, reason="new_evidence")
            # Severity before value: filesystem and ZFS capacity alarms carry their
            # severity as their value, and a warning that became critical must
            # say so (it is what notifications and the history label go by).
            elif entry.get("severity") != old.get("severity"):
                event("changed", entry, reason="severity", was=old.get("severity"))
            elif "value" in entry and "value" in old and entry["value"] != old["value"]:
                event("changed", entry, was=old["value"])
        if boot_id:
            entry["boot"] = boot_id
        after[entry["key"]] = entry

    key: str
    for key, old in before.items():
        gone: dict[str, Any] = {
            k: old[k] for k in (*_ALARM_FIELDS, "boot", "requires") if k in old
        }
        # Retaining an occurrence must retain its investigation and comparison
        # baseline, even while it is held or awaiting enough clear checks.
        retained = gone | {k: old[k] for k in ("evidence", "reviewed") if k in old}
        if "cleared_at" in old and key not in hidden:
            after[key] = retained
            continue
        if key in hidden:
            if "cleared_at" in retained:
                retained.pop("cleared_at")
                event("reopened", retained, reason="fault_returned")
            # Hidden means positively present, so earlier failed checks and
            # absences no longer apply to this occurrence. Keep the evidence
            # and review while the collector's display limit hides its details.
            after[key] = retained
            continue
        absent: int = int(old.get("absent", 0))
        if _covered(key, checked) or (
            old.get("requires") and all(_covered(k, checked) for k in old["requires"])
        ):
            absent += 1
            if absent < clear_after:
                after[key] = {**retained, "absent": absent}
                continue
            # A clock that stepped back must not give a negative duration.
            more: dict[str, Any] = {"active_for_s": max(0, int(now - gone["since"]))}
            if boot_id and gone.get("boot") and gone["boot"] != boot_id:
                more["after_boot"] = True
            event("cleared", gone, **more)
            if any(fnmatch.fnmatchcase(key, pattern) for pattern in latch):
                after[key] = {**retained, "cleared_at": now}
        else:
            unchecked_since: float = old.get("unchecked_since", now)
            unchecked: int = int(old.get("unchecked", 0)) + 1
            if (
                held_expire_sec is not None
                and not drive_presence.missing_key(key)
                and now - unchecked_since > held_expire_sec
                and unchecked >= ALARM_HELD_EXPIRE_SNAPSHOTS
            ):
                event("expired", gone, unchecked_since=unchecked_since)
            else:
                # Unknown observations break the consecutive healthy streak.
                after[key] = {
                    **retained,
                    "unchecked_since": unchecked_since,
                    "unchecked": unchecked,
                }
    return after, events


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def observe_alarms(
    memory: dict[str, Any],
    source: str,
    items: Sequence[Any],
    checked: Sequence[str] | None,
    ts: float,
    boot_id: str | None = None,
    boot: Any = None,
    hidden: Collection[str] = (),
    log_gap: bool = True,
    unchanged: Collection[str] = (),
    held_since: float | None = None,
    retained_checked: Sequence[str] | None = None,
    retained_observations: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Take in one new snapshot of one source (``ts`` is when it was taken):
    update ``memory[source]`` and return the log lines for what changed.
    ``log_gap`` is False when the tracker itself was away: that a collector's
    snapshots were not seen then says nothing about the collector."""
    cadence: float | None
    clear_after: int
    cadence, clear_after = ALARM_SOURCES[source]
    seen: dict[str, Any] | None = memory.get(source)
    events: list[dict[str, Any]] = []
    rebooted: bool = False
    if seen is not None:
        gap: float = ts - seen["ts"]
        if log_gap and gap > (3 * cadence if cadence else ALARM_TRACKER_GAP_SEC):
            # Nothing looked for this long: the box was off or a timer stopped; on
            # the server's own source, this tracker was not running.
            events.append({"event": "gap", "from": _iso(seen["ts"]), "to": _iso(ts)})
        rebooted = bool(seen.get("boot_id") and boot_id and seen["boot_id"] != boot_id)
        if rebooted and isinstance(boot, dict):
            events.append({"event": "boot", **boot})
    alarms: dict[str, dict[str, Any]]
    changes: list[dict[str, Any]]
    alarms, changes = track_alarms(
        seen["alarms"] if seen is not None else None,
        items,
        checked,
        ts,
        clear_after,
        boot_id,
        hidden,
        unchanged,
        latch=latch_patterns(source),
    )
    retained_events: list[dict[str, Any]] = []
    current = {item.get("key") for item in items if isinstance(item, dict)}
    observations = list(retained_observations)
    if held_since is not None:
        observations.append(
            {
                "ts": held_since,
                "prefixes": unchanged,
                "items": items,
                "checked": retained_checked,
            }
        )
    for observation in observations:
        held_since = observation["ts"]
        prefixes = observation["prefixes"]
        retained_checked = observation["checked"]
        # The server may have been away when this table was read. The caller
        # supplies retained findings and coverage once per observation timestamp.
        # A missed failed/absent channel must break its recovery streak. Even
        # an identical returning fault breaks recovery or reopens a latched
        # occurrence; use its original observation time for that evidence.
        retained = [
            item
            for item in observation["items"]
            if isinstance(item, dict)
            and isinstance(item.get("key"), str)
            and any(item["key"].startswith(prefix) for prefix in prefixes)
        ]
        if retained or retained_checked is not None:
            previous = {
                key: entry
                for key, entry in alarms.items()
                if any(key.startswith(prefix) for prefix in prefixes)
            }
            caught_up, caught_up_events = track_alarms(
                previous if seen is not None else None,
                retained,
                retained_checked or [],
                held_since,
                clear_after,
                boot_id,
                latch=latch_patterns(source),
            )
            alarms = {
                key: entry for key, entry in alarms.items() if key not in previous
            }
            alarms.update(caught_up)
            retained_events += [
                {"timestamp": _iso(held_since), "source": source, **event}
                for event in caught_up_events
            ]
        # A deliberately slower table is neither new evidence nor a failed
        # check. Preserve its healthy-read streak. Faults its last read still
        # reports are current (the collector lists them); one that read clean
        # (`absent`) is clearing, hidden like any source's; any other open
        # entry is shown as unchecked instead of dropped from the alarm view.
        for key, entry in list(alarms.items()):
            if (
                "cleared_at" not in entry
                and "absent" not in entry
                and key not in current
                and any(key.startswith(prefix) for prefix in prefixes)
            ):
                alarms[key] = {
                    **entry,
                    "unchecked_since": entry.get("unchecked_since", held_since),
                }
    memory[source] = {"ts": ts, "boot_id": boot_id, "alarms": alarms}
    if source == "dashboard" and seen and "drive_registry" in seen:
        memory[source]["drive_registry"] = seen["drive_registry"]
    stamp: str = _iso(ts)
    return [
        {"timestamp": stamp, "source": source, **e} for e in events + changes
    ] + retained_events


# Read-loss stays visible for this process; a later save cannot recover lost evidence.
_alarm_io_errors: dict[str, str] = {}
_unreadable_memory_paths: set[Path] = set()


def _load_alarm_memory(path: Path | None = None) -> dict[str, Any]:
    """Load observations; unreadable state blocks drive re-baselining.

    First-install absence is empty memory. Invalid evidence is retained in the
    blocked registry while independently valid alarm sources keep working.
    """
    path = path or ALARM_MEMORY_FILE
    e: OSError | ValueError
    raw: str | None = None
    try:
        raw = path.read_text()
        memory: Any = json.loads(raw)
        _unreadable_memory_paths.discard(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _alarm_io_errors["memory_read"] = (
            f"Alarm memory could not be read; previous evidence may be lost: {e}"
        )
        core.logger.error(
            "Alarm history: cannot read %s (%s); drive monitoring blocked", path, e
        )
        if raw is None:
            _unreadable_memory_paths.add(path)
        return {
            "dashboard": {
                "ts": time.time(),
                "boot_id": core._BOOT_ID,
                "alarms": {},
                "drive_registry": drive_presence.blocked(
                    raw,
                    "Alarm memory could not be read; repair saved state before monitoring drives",
                ),
            }
        }

    # Only what the tracker itself could have written is taken back, entry by
    # entry: one bad value must not stop every later pass.
    def sound(key: Any, entry: Any) -> bool:
        return (
            isinstance(entry, dict)
            and entry.get("key") == key
            and isinstance(entry.get("text"), str)
            and _epoch(entry.get("since"))
            and ("absent" not in entry or isinstance(entry["absent"], int))
            and ("unchecked_since" not in entry or _epoch(entry["unchecked_since"]))
            and ("unchecked" not in entry or isinstance(entry["unchecked"], int))
            and ("cleared_at" not in entry or _epoch(entry["cleared_at"]))
            and (
                "requires" not in entry
                or isinstance(entry["requires"], list)
                and bool(entry["requires"])
                and all(isinstance(k, str) and k for k in entry["requires"])
            )
        )

    out: dict[str, Any] = {}
    source: Any
    seen: Any
    for source, seen in (memory if isinstance(memory, dict) else {}).items():
        if (
            source in ALARM_SOURCES
            and isinstance(seen, dict)
            and _epoch(seen.get("ts"))
            and isinstance(seen.get("alarms"), dict)
        ):
            out[source] = {
                "ts": seen["ts"],
                "boot_id": seen["boot_id"]
                if isinstance(seen.get("boot_id"), str)
                else None,
                "alarms": {k: a for k, a in seen["alarms"].items() if sound(k, a)},
                **(
                    {"zfs_observed_at": seen["zfs_observed_at"]}
                    if _epoch(seen.get("zfs_observed_at"))
                    else {}
                ),
                **(
                    {
                        f"{table}_observed_at": seen[f"{table}_observed_at"]
                        for table in ("fan", "temperature", "current", "voltage")
                        if _epoch(seen.get(f"{table}_observed_at"))
                    }
                    if source == "sensors"
                    else {}
                ),
            }
            if source == "dashboard" and "drive_registry" in seen:
                out[source]["drive_registry"] = drive_presence.load(
                    seen["drive_registry"]
                )
            if source == "containers":
                if seen.get("source_mode") in ("docker", "collector"):
                    out[source]["source_mode"] = seen["source_mode"]
                # Require new observations after restart, never replay a partial
                # recovery streak or a runtime sequence from the previous process.
                for entry in out[source]["alarms"].values():
                    entry.pop("absent", None)
                if isinstance(seen.get("matchers"), dict):
                    out[source]["matchers"] = seen["matchers"]
                cursor = seen.get("source_cursor")
                if (
                    isinstance(cursor, dict)
                    and all(
                        isinstance(cursor.get(k), str)
                        and re.fullmatch(r"[a-zA-Z0-9-]{1,80}", cursor[k])
                        for k in ("boot_id", "run_id")
                    )
                    and type(cursor.get("sequence")) is int
                    and cursor["sequence"] >= 1
                ):
                    out[source]["source_cursor"] = cursor
                interval = seen.get("every_s")
                if type(interval) is int and 10 <= interval <= 300:
                    out[source]["every_s"] = interval
                looping = seen.get("looping_ids")
                if isinstance(looping, list):
                    out[source]["looping_ids"] = [
                        identity
                        for identity in looping
                        if isinstance(identity, str)
                        and re.fullmatch(r"[a-f0-9]{64}", identity)
                    ][:512]
    if (
        not isinstance(memory, dict)
        or len(out) != len(memory)
        or any(
            len(out[source]["alarms"]) != len(memory[source]["alarms"])
            for source in out
        )
    ):
        _alarm_io_errors["memory_read"] = (
            "Invalid alarm memory entries were skipped; previous evidence may be lost"
        )
    if not isinstance(memory, dict) or (
        "dashboard" in memory and "dashboard" not in out
    ):
        out["dashboard"] = {
            "ts": time.time(),
            "boot_id": core._BOOT_ID,
            "alarms": {},
            "drive_registry": drive_presence.blocked(
                memory, "Saved drive state is invalid; repair saved state"
            ),
        }
    return out


def _save_alarm_memory(memory: dict[str, Any], path: Path | None = None) -> None:
    """Replace the memory file (sync). It is synced before the rename: an empty
    file after a power cut would forget every alarm's start."""
    path = path or ALARM_MEMORY_FILE
    try:
        if path in _unreadable_memory_paths:
            raise OSError(
                "Refusing to overwrite unreadable alarm memory; repair its readability first"
            )
        path.parent.mkdir(exist_ok=True)
        core._atomic_write(path, json.dumps(memory).encode())
    except OSError as error:
        _alarm_io_errors["memory_write"] = str(error)
        raise
    _alarm_io_errors.pop("memory_write", None)


def _collector_alarms(snapshot: dict[str, Any]) -> tuple[list[Any], list[str]] | None:
    """A collector snapshot's (alarm_items, checked), or None when it cannot be
    tracked: no snapshot, an unreadable one, or one from a collector that gives
    its alarms no keys."""
    items: Any = snapshot.get("alarm_items")
    checked: Any = snapshot.get("checked")
    if (
        snapshot.get("schema") != 1
        or snapshot.get("status") in ("error", "missing")
        or not isinstance(items, list)
        or not _epoch(snapshot.get("ts"))
    ):
        return None
    return items, [p for p in checked if isinstance(p, str)] if isinstance(
        checked, list
    ) else []


def _append_events(events: list[dict[str, Any]], path: Path | None = None) -> None:
    """Append the lines of one pass in a single write (sync), so a pass is in the
    log whole or not at all. A failure is kept for /api/alarms to report."""
    try:
        core._append_jsonl(path or EVENTS_FILE, events)
    except OSError as error:
        _alarm_io_errors["events_write"] = str(error)
        raise
    _alarm_io_errors.pop("events_write", None)


def _read_events(
    path: Path = EVENTS_FILE,
    limit: int = EVENTS_RECENT,
    max_bytes: int = EVENTS_TAIL_BYTES,
) -> list[dict[str, Any]]:
    """The newest ``limit`` lines of the event log, oldest first (sync). Never
    raises: no file, an unreadable one or a torn line is fewer events, not an
    error."""
    try:
        f: BinaryIO
        with open(path, "rb") as f:
            size: int = f.seek(0, os.SEEK_END)
            start: int = max(0, size - max_bytes)
            f.seek(start)
            lines: list[bytes] = f.read().split(b"\n")
    except FileNotFoundError:
        return []
    except OSError as error:
        _alarm_io_errors["events_read"] = str(error)
        return []
    _alarm_io_errors.pop("events_read", None)
    if start > 0:
        lines = lines[1:]  # the read began mid-line
    events: list[dict[str, Any]] = []
    line: bytes
    for line in lines:
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("event"), str):
            events.append(event)
    return events[-limit:]


def _read_alarm_history(
    cutoff: float,
    now: float,
    path: Path = EVENTS_FILE,
    max_bytes: int = ALARM_HISTORY_MAX_BYTES,
) -> dict[str, Any]:
    """Read a bounded, complete-line snapshot; source clocks need not be ordered."""
    result: dict[str, Any] = {
        "cutoff": cutoff,
        "now": now,
        "events": [],
        "truncated": False,
        "skipped": 0,
    }
    try:
        with path.open("rb") as log:
            size = os.fstat(log.fileno()).st_size
            start = max(0, size - max_bytes)
            log.seek(start)
            data = log.read(size - start)
    except FileNotFoundError:
        return result
    result["truncated"] = start > 0
    if start:
        # The first bytes may be the tail of a line, never a complete event.
        _, _, data = data.partition(b"\n")
    lines = data.split(b"\n")
    if lines[-1]:
        result["skipped"] += 1  # interrupted or currently appending last line
    parsed: list[tuple[float, dict[str, Any]]] = []
    kinds = {
        "raised",
        "changed",
        "cleared",
        "retired",
        "expired",
        "reviewed",
        "reopened",
        "boot",
        "gap",
    }
    for line in lines[:-1]:
        if not line:
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("event") not in kinds:
                raise ValueError("not an alarm event")
            stamp = event.get("timestamp")
            timestamp = core._parse_since(stamp) if isinstance(stamp, str) else None
            if (
                not isinstance(timestamp, (int, float))
                or not _epoch(timestamp)
                or event.get("source") not in ALARM_SOURCES
            ):
                raise ValueError("invalid event timestamp or source")
            if event["event"] not in {"boot", "gap"} and not (
                isinstance(event.get("key"), str)
                and event["key"]
                and isinstance(event.get("text"), str)
            ):
                raise ValueError("invalid alarm identity")
            if cutoff <= timestamp <= now:
                parsed.append((timestamp, event))
        except (ValueError, TypeError, UnicodeError):
            result["skipped"] += 1
    # Python's stable sort keeps file order for equal observation times.
    parsed.sort(key=lambda pair: pair[0])
    result["events"] = [event for _, event in parsed]
    return result


def alarm_rows(
    source: str, items: Any, memory: dict[str, Any], texts: Any = None
) -> list[dict[str, Any]]:
    """A source's current alarms as ``{source, key, text, value, since, initial}``
    rows: what it says now, with since when from the tracker's memory. ``texts``
    is the plain ``alarms`` list of a collector that gives no keys: the text is
    then all there is. Whatever is not what it should be is left out."""
    if not isinstance(items, list):
        items = [
            {"text": t}
            for t in (texts if isinstance(texts, list) else [])
            if isinstance(t, str)
        ]
    known: dict[str, Any] = memory.get(source, {}).get("alarms", {})
    rows: list[dict[str, Any]] = []
    item: Any
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        key: str | None = item["key"] if isinstance(item.get("key"), str) else None
        entry: dict[str, Any] = known.get(key, {}) if key is not None else {}
        value: Any = item.get("value")
        evidence = (
            _alarm_evidence(item.get("evidence"))
            if key and _reviewable_alarm(source, key)
            else None
        )
        rows.append(
            {
                "source": source,
                "key": key,
                "text": item["text"],
                **(
                    {"severity": item["severity"]}
                    if item.get("severity") in ("warning", "critical")
                    else {}
                ),
                "value": value if _number(value) or isinstance(value, str) else None,
                "since": entry.get("since"),
                "initial": entry.get("initial"),
                **(
                    {"initial_severity": entry["initial_severity"]}
                    if "initial_severity" in entry
                    else {}
                ),
                **({"evidence": evidence} if evidence else {}),
                **(
                    {"reviewed": entry["reviewed"]}
                    if _review_still_applies(entry, evidence)
                    else {}
                ),
            }
        )
    return rows


def held_rows(
    source: str, snapshot: dict[str, Any] | None, memory: dict[str, Any]
) -> list[dict[str, Any]]:
    """The alarms of a source that are absent from its newest snapshot only
    because it could not check them: still alarms as far as anyone knows. None
    when the snapshot is one the tracker does not follow (missing, or from a
    collector whose alarms it cannot read): what it remembers is then old.
    ``snapshot`` None is the server's own source, which is always followed."""
    tracked = _collector_alarms(snapshot) if snapshot is not None else None
    if snapshot is not None and tracked is None:
        return []
    # A key the newest snapshot lists is active, even before the tracker sees it.
    current = (
        {i.get("key") for i in tracked[0] if isinstance(i, dict)} if tracked else set()
    )
    return [
        {
            "source": source,
            **{
                k: entry.get(k)
                for k in _ALARM_FIELDS
                if k not in {"severity", "initial_severity", "cleared_at"} or k in entry
            },
        }
        | {"unchecked_since": entry["unchecked_since"]}
        | (
            {"reviewed": entry["reviewed"]}
            if _reviewable_alarm(source, entry.get("key", ""))
            and _review_still_applies(entry, _alarm_evidence(entry.get("evidence")))
            else {}
        )
        for entry in memory.get(source, {}).get("alarms", {}).values()
        if "unchecked_since" in entry and entry.get("key") not in current
    ]


def with_alarm_history(
    source: str, snapshot: dict[str, Any], memory: dict[str, Any]
) -> dict[str, Any]:
    """A collector snapshot as the API serves it: each ``alarm_items`` entry gains
    ``since`` and ``initial``, and ``alarm_held`` lists what could not be
    re-checked. A snapshot the tracker does not follow is returned as it is."""
    if _collector_alarms(snapshot) is None:
        return snapshot
    rows = alarm_rows(source, snapshot["alarm_items"], memory)
    reviewed = [row for row in rows if "reviewed" in row]
    active = [row for row in rows if "reviewed" not in row]
    return {
        **snapshot,
        **({"alarms": [row["text"] for row in active]} if reviewed else {}),
        "alarm_reviewed": reviewed,
        "alarm_items": [
            {k: v for k, v in row.items() if k != "source" and v is not None}
            for row in active
        ],
        "alarm_held": [
            {k: v for k, v in row.items() if k != "source" and v is not None}
            for row in held_rows(source, snapshot, memory)
        ],
    }


def alarms_snapshot(
    now: float,
    state: dict[str, Any],
    sensors: dict[str, Any],
    dashboard: list[dict[str, Any]],
    services: dict[str, Any],
    memory: dict[str, Any],
    events: list[dict[str, Any]],
    dashboard_status: str = "ok",
) -> dict[str, Any]:
    """One presentation of current, held, reviewed and last-known evidence.

    Source loss changes presentation, not stored occurrences or action eligibility.
    """
    active: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    last_known: list[dict[str, Any]] = []
    sources = {}
    snapshots = {
        "state": state,
        "sensors": sensors,
        "dashboard": {"status": dashboard_status, "alarm_items": dashboard},
    }
    for source, snapshot in snapshots.items():
        sources[source] = {
            k: snapshot[k]
            for k in ("status", "age_sec", "expected", "detail", "path", "ts")
            if k in snapshot
        }
        rows = alarm_rows(
            source, snapshot.get("alarm_items"), memory, snapshot.get("alarms")
        )
        if snapshot.get("status") == "ok":
            active.extend(rows)
            held.extend(
                held_rows(source, None if source == "dashboard" else snapshot, memory)
            )
        else:
            # Retained evidence is useful even when the snapshot cannot be read.
            remembered = memory.get(source, {})
            known = {
                key: {"source": source, **entry}
                for key, entry in remembered.get("alarms", {}).items()
                if "cleared_at" not in entry
            }
            if snapshot.get("status") == "stale" or source == "dashboard":
                known.update({row.get("key") or row["text"]: row for row in rows})
            last_known.extend(
                {
                    **row,
                    "last_observed": snapshot.get("ts", remembered.get("ts"))
                    if snapshot.get("status") == "stale"
                    else remembered.get("ts"),
                }
                for row in known.values()
            )
    # The host's richer diagnosis supersedes the same collector finding.
    if any(
        row.get("source") == "dashboard" and row.get("key") == "gpu/driver-mismatch"
        for row in active
    ):
        active = [
            row
            for row in active
            if row.get("key") != "gpu/driver-mismatch" or row["source"] == "dashboard"
        ]
        held = [row for row in held if row.get("key") != "gpu/driver-mismatch"]
        last_known = [
            row for row in last_known if row.get("key") != "gpu/driver-mismatch"
        ]
    # A down service is an alarm unless its target opts out ("alarm": false);
    # the Services card shows every target either way.
    for target in services["targets"]:
        if target.get("alarm") is True and target["ok"] is False:
            row = {
                "source": "services",
                "key": f"service/{target['name']}",
                "text": f"{target['name']}: down ({target['error']})",
                "value": None,
                "since": target["down_since"],
                "initial": None,
            }
            if services["stale"]:
                last_known.append({**row, "last_observed": target.get("checked")})
            else:
                active.append(row)
    sources["services"] = {
        "status": "stale" if services["stale"] else "ok",
        "targets": len(services["targets"]),
        "alarms": sum(1 for t in services["targets"] if t.get("alarm") is True),
    }
    return {
        "schema": 1,
        "now": now,
        "sources": sources,
        "active": [row for row in active if "reviewed" not in row],
        "reviewed": [row for row in active if "reviewed" in row],
        "held": held,
        "latched": [
            {"source": source, **{k: entry[k] for k in _ALARM_FIELDS if k in entry}}
            for source, seen in memory.items()
            for entry in seen.get("alarms", {}).values()
            if "cleared_at" in entry
            and not any(
                row.get("source") == source and row.get("key") == entry["key"]
                for row in active
            )
        ],
        "last_known": last_known,
        "recent": events,
    }
