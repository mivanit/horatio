"""ZFS pool health for the server's own alarm source. Missing observations keep
previous alarms unresolved; unreadable expected pools raise an alarm.

Alarms (keys under ``zfs/``):
  zfs/unreadable            pools are expected but ``zpool`` is missing, fails, hangs
                            or prints what this cannot parse
  zfs/json-unsupported      zpool predates ``-j`` (OpenZFS < 2.3): health only
  zfs/<pool>/missing        an expected pool is not imported
  zfs/<pool>/state          the pool is not ONLINE
  zfs/<pool>/errors         read + write + checksum errors on any vdev, plus data errors
  zfs/<pool>/spare/<guid>/state  a spare is unavailable or unhealthy
  zfs/<pool>/never-scrubbed no scan on record
  zfs/<pool>/scrub-overdue  the last finished scrub ended more than ``scrub_max_days`` ago
Notes: a scrub or resilver in progress, a last scan that was a resilver or was
canceled, zpool installed with no pools.

Pools are *expected* from, strongest first: config ``zfs_pools``; pools this
server has seen before (``seen_file``, so a pool that vanishes alarms); disks
whose filesystem label says ``zfs_member`` (lsblk, unprivileged; the label is the
pool name). A box with none of these and no zpool gets no findings at all.

Read-only ``zpool status`` needs no root where /dev/zfs is 0666 (OpenZFS's udev
rule, shipped by Ubuntu's zfsutils-linux). It is run without ``-v`` (the error
log needs privilege), with LC_ALL=C, for every pool. A suspended pool can hang it
in uninterruptible sleep, where even a kill does not reap it: so it runs from a
daemon thread with a deadline, is killed and never waited for, and no second run
starts while it is still alive."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Final

from horatio.hostcheck import Findings

ZPOOL_TIMEOUT_SEC: Final[float] = 10.0
# Ubuntu's cron scrubs on the second Sunday of each month: gaps of 28 or 35 days,
# so 35 would alarm for hours in some months. Config: zfs_scrub_max_days.
SCRUB_MAX_DAYS: Final[float] = 38.0
VDEV_GROUPS: Final[tuple[str, ...]] = (
    "vdevs",
    "logs",
    "special",
    "dedup",
    "l2cache",
)

_lock: threading.Lock = threading.Lock()
_running: subprocess.Popen[str] | None = None


class Hung(Exception):
    """zpool did not answer in time (or an earlier run is still stuck)."""


def run_zpool(
    args: list[str], timeout: float = ZPOOL_TIMEOUT_SEC
) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of zpool, or Hung. See the module docstring."""
    global _running
    with _lock:
        if _running is not None and _running.poll() is None:
            raise Hung(f"an earlier zpool (pid {_running.pid}) is still stuck")
        proc: subprocess.Popen[str] = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        _running = proc
    out: dict[str, str] = {}

    def read() -> None:
        stdout, stderr = proc.communicate()
        out.update(stdout=stdout, stderr=stderr)

    reader: threading.Thread = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        proc.kill()  # never waited for: a process in D state would block us too
        reader.join(1.0)  # an ordinary hang dies and is reaped here at once
        raise Hung(f"zpool did not answer within {timeout:g} s (a suspended pool?)")
    return proc.returncode, out.get("stdout", ""), out.get("stderr", "")


def zfs_member_labels(run: Any = subprocess.run, *, strict: bool = False) -> set[str]:
    """Pool labels; action validation uses strict mode so failed discovery is unknown."""
    try:
        result: subprocess.CompletedProcess[str] = run(
            ["lsblk", "-J", "-o", "NAME,FSTYPE,LABEL"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        devices: Any = json.loads(result.stdout).get("blockdevices")
        if result.returncode or not isinstance(devices, list):
            raise ValueError("Cannot read ZFS member inventory")
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError) as error:
        if strict:
            raise OSError("Cannot verify ZFS member labels") from error
        return set()
    names: set[str] = set()

    def walk(nodes: Any) -> None:
        if strict and (
            not isinstance(nodes, list) or any(not isinstance(n, dict) for n in nodes)
        ):
            raise OSError("Malformed ZFS member inventory")
        node: Any
        for node in nodes if isinstance(nodes, list) else []:
            if isinstance(node, dict):
                if node.get("fstype") == "zfs_member" and isinstance(
                    node.get("label"), str
                ):
                    names.add(node["label"])
                walk(node.get("children", []))

    walk(devices)
    return names


# Persistence loss is visible to the server even if the file cannot be written.
persistence_errors: dict[str, str] = {}


def _read_seen(path: Path | None, *, strict: bool = False) -> set[str]:
    if path is None:
        return set()
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, list) or any(not isinstance(p, str) for p in data):
            raise ValueError("Invalid remembered-pool list")
        return {p for p in data if isinstance(p, str)}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as error:
        persistence_errors["pools_read"] = (
            f"Remembered pools could not be read; expectations may be lost: {error}"
        )
        if strict:
            raise OSError("Cannot read remembered pools") from error
        return set()


def _write_seen(path: Path | None, pools: set[str], *, strict: bool = False) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with tmp.open("w") as stream:
            json.dump(sorted(pools), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except OSError as error:
        persistence_errors["pools_write"] = str(error)
        if strict:
            raise
    else:
        persistence_errors.pop("pools_write", None)


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _counter(value: Any) -> int | None:
    """An available nonnegative integer; missing or malformed is not zero."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def vdev_errors(pool: dict[str, Any]) -> tuple[int, bool]:
    """(Known error sum, all active counters available).

    The top-level spares inventory includes idle devices without I/O counters.
    A spare in use is also in the active vdev tree, where its counters do count.
    """
    total: int = 0
    complete: bool = isinstance(pool.get("vdevs"), dict) and bool(pool["vdevs"])

    def walk(vdevs: Any) -> None:
        nonlocal total, complete
        if not isinstance(vdevs, dict):
            complete = False
            return
        vdev: Any
        for vdev in vdevs.values():
            if not isinstance(vdev, dict):
                complete = False
                continue
            key: str
            for key in ("read_errors", "write_errors", "checksum_errors"):
                value: int | None = _counter(vdev.get(key))
                if value is None:
                    complete = False
                else:
                    total += value
            if "vdevs" in vdev:
                walk(vdev["vdevs"])

    group: str
    for group in VDEV_GROUPS:
        if group in pool:
            walk(pool[group])
    return total, complete


def pool_findings(
    name: str, pool: dict[str, Any], now: float, scrub_max_days: float
) -> Findings:
    """The alarms and notes of one parsed pool."""
    found: Findings = Findings(checked=[f"zfs/{name}/state"])
    state: str = str(pool.get("state", "UNKNOWN"))
    if state != "ONLINE":
        found.alarms.append(
            {
                "key": f"zfs/{name}/state",
                "text": f"zfs {name}: pool is {state}",
                "value": state,
            }
        )
    errors, errors_complete = vdev_errors(pool)
    data: int | None = _counter(pool.get("error_count"))
    if errors_complete and data is not None:
        found.checked.append(f"zfs/{name}/errors")
    else:
        found.partial = True
        found.notes.append(f"zfs {name}: error counters incomplete")
    if errors or data:
        found.alarms.append(
            {
                "key": f"zfs/{name}/errors",
                "text": f"zfs {name}: {errors} device errors, {data if data is not None else 'unknown'} data errors",
                "value": errors + (data or 0),
            }
        )
    # Idle spares have state but no I/O counters. Check them separately, using
    # their GUID so renamed paths cannot inherit or resolve another disk's alarm.
    spares: Any = pool.get("spares", {})
    if not isinstance(spares, dict):
        found.partial = True
        found.notes.append(f"zfs {name}: spare inventory unreadable")
        spares = {}
    for label, spare in spares.items():
        if not isinstance(spare, dict):
            found.partial = True
            found.notes.append(f"zfs {name}: spare {label} unreadable")
            continue
        guid: int | None = _counter(spare.get("guid"))
        spare_state: Any = spare.get("state")
        if not guid:
            found.partial = True
            found.notes.append(f"zfs {name}: spare {label} identity unreadable")
            continue
        key: str = f"zfs/{name}/spare/{guid}/state"
        if spare_state in ("AVAIL", "INUSE"):
            found.checked.append(key)
        elif spare_state in (
            "DEGRADED",
            "FAULTED",
            "OFFLINE",
            "UNAVAIL",
            "REMOVED",
            "CANT_OPEN",
        ):
            found.checked.append(key)
            found.alarms.append(
                {
                    "key": key,
                    "text": f"zfs {name}: spare {label} is {spare_state}",
                    "value": spare_state,
                }
            )
        else:
            found.partial = True
            found.notes.append(f"zfs {name}: spare {label} state unreadable")
    scan: Any = pool.get("scan_stats")
    if scan is None:
        found.checked.append(f"zfs/{name}/never-scrubbed")
        found.alarms.append(
            {"key": f"zfs/{name}/never-scrubbed", "text": f"zfs {name}: never scrubbed"}
        )
        return found
    if not isinstance(scan, dict):
        found.partial = True
        found.notes.append(f"zfs {name}: scan state unreadable; scrub age unknown")
        return found
    function: str = str(scan.get("function", ""))
    scan_state: str = str(scan.get("state", ""))
    if scan_state in ("SCANNING", "ERRORSCRUBBING"):
        todo: int = _int(scan.get("to_examine"))
        pct: str = f" {100 * _int(scan.get('issued')) / todo:.0f}%" if todo else ""
        paused: str = ", paused" if _int(scan.get("scrub_pause")) else ""
        found.notes.append(f"zfs {name}: {function.lower()} in progress{pct}{paused}")
    elif function == "SCRUB" and scan_state == "FINISHED":
        ended: int | None = _counter(scan.get("end_time"))
        if ended is None or not 0 < ended <= now:
            found.partial = True
            found.notes.append(f"zfs {name}: last scrub completion time unknown")
            return found
        found.checked.extend(
            [f"zfs/{name}/never-scrubbed", f"zfs/{name}/scrub-overdue"]
        )
        days: float = (now - ended) / 86400
        if days > scrub_max_days:
            found.alarms.append(
                {
                    "key": f"zfs/{name}/scrub-overdue",
                    "text": f"zfs {name}: last scrub {days:.0f} days ago"
                    f" (limit {scrub_max_days:g})",
                }
            )
    else:
        found.partial = True
        found.notes.append(
            f"zfs {name}: last scan was a {function.lower() or 'scan'}"
            f" ({scan_state.lower() or 'unknown'}); scrub age unknown"
        )
    return found


def zfs_findings(
    expected_config: Any = None,
    scrub_max_days: Any = None,
    seen_file: Path | None = None,
    now: float | None = None,
    run: Any = run_zpool,
    labels: Any = zfs_member_labels,
    zpool: str | None = None,
    module_loaded: bool | None = None,
) -> tuple[Findings, dict[str, Any]]:
    """(findings, a summary for the API: {status, error?, pools}). See the module
    docstring for what counts as expected and what alarms."""
    capture_start = time.time() if now is None else now
    max_days: float = (
        float(scrub_max_days)
        if isinstance(scrub_max_days, (int, float))
        and not isinstance(scrub_max_days, bool)
        and 0 < scrub_max_days < float("inf")
        else SCRUB_MAX_DAYS
    )
    configured: set[str] = (
        {p for p in expected_config if isinstance(p, str)}
        if isinstance(expected_config, list)
        else set()
    )
    seen: set[str] = _read_seen(seen_file)
    zpool = zpool if zpool is not None else shutil.which("zpool")
    module_loaded = (
        Path("/sys/module/zfs").exists() if module_loaded is None else module_loaded
    )
    expected: set[str] = configured | seen
    if zpool is None and not expected and not module_loaded:
        expected |= labels()
        if not expected:
            return Findings(), {
                "status": "absent",
                "pools": [],
                "expected": False,
                "observed_at": capture_start,
            }
    else:
        expected |= labels()
    found: Findings = Findings(checked=["zfs/unreadable", "zfs/json-unsupported"])

    def unreadable(why: str) -> tuple[Findings, dict[str, Any]]:
        found.partial = True
        if expected:
            found.alarms.append(
                {
                    "key": "zfs/unreadable",
                    "text": f"zfs: cannot read pool state ({why});"
                    f" expected pools: {', '.join(sorted(expected))}",
                }
            )
        else:
            found.notes.append(f"zfs: cannot read pool state ({why})")
        # The pools' own alarms are held, not cleared: nothing was looked at.
        return found, {
            "status": "error",
            "error": why,
            "pools": [],
            "expected": bool(expected),
            "observed_at": capture_start,
        }

    if zpool is None:
        return unreadable("zpool is not installed")
    try:
        rc, stdout, stderr = run([zpool, "status", "-j", "--json-int"])
    except Hung as e:
        return unreadable(str(e))
    except OSError as e:
        return unreadable(f"cannot run zpool: {e}")
    why: str = (stderr.strip() or stdout.strip() or f"exit {rc}").splitlines()[0]
    if rc != 0 and ("invalid option" in stderr or "unrecognized option" in stderr):
        found, summary = _health_only(zpool, run, found, why)
        if summary["status"] == "ok":
            _remember_pools(found, summary["pools"], expected, seen, seen_file)
        summary.update(
            expected=bool(expected or summary["pools"]), observed_at=capture_start
        )
        return found, summary
    if rc != 0:
        return unreadable(why)
    try:
        pools: Any = json.loads(stdout).get("pools")
        if not isinstance(pools, dict):
            raise ValueError("no pools object")
        if any(
            not name
            or not isinstance(pool, dict)
            or not isinstance(pool.get("state"), str)
            or not pool["state"]
            for name, pool in pools.items()
        ):
            raise ValueError("invalid pool entry")
    except (ValueError, AttributeError) as e:
        return unreadable(f"unparseable zpool output: {e}")
    summary: list[dict[str, Any]] = []
    # Events can complete while the command runs. A supplied `now` is a fixed
    # observation time for callers replaying evidence; live reads use their end.
    observed_now = time.time() if now is None else now
    name: str
    for name, pool in pools.items():
        found = found.merge(pool_findings(name, pool, observed_now, max_days))
        scan: Any = pool.get("scan_stats")
        errors, errors_complete = vdev_errors(pool)
        summary.append(
            {
                "name": name,
                "state": pool.get("state"),
                "errors": errors if errors_complete else None,
                "data_errors": _counter(pool.get("error_count")),
                "scan": {
                    k: scan.get(k)
                    for k in ("function", "state", "start_time", "end_time")
                }
                if isinstance(scan, dict)
                else None,
            }
        )
    _remember_pools(found, summary, expected, seen, seen_file)
    return found, {
        "status": "ok",
        "pools": summary,
        "partial": found.partial,
        "expected": bool(expected or summary),
        "observed_at": capture_start,
    }


def _remember_pools(
    found: Findings,
    pools: list[dict[str, Any]],
    expected: set[str],
    seen: set[str],
    seen_file: Path | None,
) -> None:
    """Shared bookkeeping after either JSON or legacy output was read."""
    names: set[str] = {pool["name"] for pool in pools}
    _missing(expected, names, found)
    if not names and not expected:
        found.notes.append("zfs: installed, no pools imported")
    if names - seen:
        _write_seen(seen_file, seen | names)


def _missing(expected: set[str], present: set[str], found: Findings) -> None:
    name: str
    for name in sorted(expected):
        found.checked.append(f"zfs/{name}/missing")
        if name not in present:
            found.alarms.append(
                {
                    "key": f"zfs/{name}/missing",
                    "text": f"zfs {name}: pool is not imported",
                }
            )


def _health_only(
    zpool: str, run: Any, found: Findings, why: str
) -> tuple[Findings, dict[str, Any]]:
    """OpenZFS before 2.3 has no ``-j``: pool health from ``zpool list``, and an
    alarm that the errors and scrub age are not being watched."""
    found.alarms.append(
        {
            "key": "zfs/json-unsupported",
            "text": f"zfs: zpool has no JSON output ({why}): only pool health is watched,"
            " not errors or scrubs",
        }
    )
    try:
        rc, stdout, stderr = run([zpool, "list", "-H", "-p", "-o", "name,health"])
    except (Hung, OSError) as e:
        rc, stdout, stderr = 1, "", str(e)
    if rc != 0:
        found.alarms.append({"key": "zfs/unreadable", "text": f"zfs: {stderr.strip()}"})
        return found, {"status": "error", "error": stderr.strip(), "pools": []}
    rows: list[list[str]] = [
        [str(part) for part in line.split("\t")] for line in stdout.splitlines()
    ]
    if any(len(row) != 2 or not all(row) for row in rows):
        why = "unparseable zpool list output"
        found.alarms.append({"key": "zfs/unreadable", "text": f"zfs: {why}"})
        return found, {"status": "error", "error": why, "pools": []}
    name: str
    health: str
    for name, health in rows:
        found.checked.append(f"zfs/{name}/state")
        if health != "ONLINE":
            found.alarms.append(
                {
                    "key": f"zfs/{name}/state",
                    "text": f"zfs {name}: pool is {health}",
                }
            )
    return found, {
        "status": "ok",
        "pools": [{"name": name, "state": health} for name, health in rows],
    }


def storage_settings(value: Any) -> dict[str, Any]:
    """Machine-specific capacity and snapshot policies; no implicit datasets."""
    if not isinstance(value, dict) or set(value) - {"capacity", "snapshots"}:
        raise ValueError("zfs_storage accepts capacity and snapshots objects")
    capacity = value.get("capacity", {})
    snapshots = value.get("snapshots", {})
    if not isinstance(capacity, dict) or set(capacity) - {
        "warning_percent",
        "critical_percent",
    }:
        raise ValueError(
            "zfs_storage.capacity accepts warning_percent and critical_percent"
        )

    def number(v: Any, name: str, minimum: float, maximum: float) -> float:
        if (
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not minimum <= v <= maximum
        ):
            raise ValueError(f"{name} must be between {minimum} and {maximum}")
        return float(v)

    warning = number(capacity.get("warning_percent", 80), "warning_percent", 0, 100)
    critical = number(
        capacity.get("critical_percent", 90), "critical_percent", warning, 100
    )
    if not isinstance(snapshots, dict):
        raise ValueError("zfs_storage.snapshots must map dataset names to policies")
    policies = {}
    for dataset, policy in snapshots.items():
        if (
            not isinstance(dataset, str)
            or not dataset
            or dataset.startswith("-")
            or any(c in dataset for c in "\t\r\n@#")
        ):
            raise ValueError("invalid snapshot dataset name")
        if not isinstance(policy, dict) or set(policy) - {
            "max_age_hours",
            "grace_minutes",
            "pattern",
        }:
            raise ValueError(f"invalid snapshot policy for {dataset}")
        pattern = policy.get("pattern", "*")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("snapshot pattern must be a nonempty shell pattern")
        policies[dataset] = {
            "max_age_hours": number(
                policy.get("max_age_hours", 2), "max_age_hours", 0.01, 876000
            ),
            "grace_minutes": number(
                policy.get("grace_minutes", 15), "grace_minutes", 0, 525600
            ),
            "pattern": pattern,
        }
    return {
        "capacity": {"warning_percent": warning, "critical_percent": critical},
        "snapshots": policies,
    }


def storage_details(
    summary: dict[str, Any],
    config: dict[str, Any],
    *,
    now: float | None = None,
    run: Any = run_zpool,
    zpool: str | None = None,
    zfs: str | None = None,
) -> tuple[Findings, dict[str, Any]]:
    """Read-only pool capacity, dataset identities/space, and selected snapshots.

    Separate commands have separate availability. A failed snapshot listing cannot
    clear a freshness alarm or masquerade as an empty list. Reuse the bounded,
    single-flight command runner used by pool health; never sudo or mutate ZFS.
    """
    import fnmatch

    capture_start = time.time() if now is None else now
    found = Findings()
    result = {
        **summary,
        "observed_at": summary.get("observed_at", capture_start),
        "pools": [dict(p) for p in summary.get("pools", [])],
        "datasets": [],
        "snapshots": [],
        "capacity_status": "unavailable",
        "datasets_status": "unavailable",
    }
    zpool = zpool if zpool is not None else shutil.which("zpool")
    zfs = zfs if zfs is not None else shutil.which("zfs")
    expected = bool(summary.get("expected") or result["pools"] or config["snapshots"])
    if not expected and summary.get("status") == "absent":
        result.update(capacity_status="absent", datasets_status="absent")
        return found, result

    def listing(command: str | None, args: list[str], columns: int) -> list[list[str]]:
        if not command:
            raise ValueError(f"{args[0]} command unavailable")
        rc, stdout, stderr = run([command, *args])
        if rc:
            raise ValueError((stderr.strip() or f"exit {rc}")[:300])
        rows = [line.split("\t") for line in stdout.splitlines() if line]
        if any(len(row) != columns for row in rows):
            raise ValueError("malformed tabular output")
        return rows

    try:
        pools = listing(
            zpool,
            ["list", "-H", "-p", "-o", "name,guid,size,allocated,free,capacity,health"],
            7,
        )
        by_name = {p["name"]: p for p in result["pools"]}
        parsed = []
        invalid = []
        for name, guid, size, used, free, percent, health in pools:
            guid, size, used, free, percent = [
                _counter(v) for v in (guid, size, used, free, percent)
            ]
            size = size or None
            percent = percent if percent is not None and percent <= 100 else None
            if not guid or any(v is None for v in (size, used, free, percent)):
                invalid.append(name)
            parsed.append(
                {
                    **by_name.get(name, {"name": name, "state": health}),
                    **({"id": f"zpool:{guid}"} if guid else {}),
                    "size_bytes": size,
                    "used_bytes": used,
                    "free_bytes": free,
                    "percent": percent,
                }
            )
        for pool in parsed:
            name, percent = pool["name"], pool["percent"]
            if percent is None:
                continue
            key = f"zfs/{name}/capacity"
            found.checked.append(key)
            severity = (
                "critical"
                if percent >= config["capacity"]["critical_percent"]
                else "warning"
                if percent >= config["capacity"]["warning_percent"]
                else "ok"
            )
            pool["capacity_severity"] = severity
            if severity != "ok":
                found.alarms.append(
                    {
                        "key": key,
                        "text": f"zfs {name}: capacity {percent}% ({severity})",
                        "severity": severity,
                        "value": severity,
                    }
                )
        result.update(
            pools=[
                *parsed,
                *(
                    p
                    for n, p in by_name.items()
                    if n not in {x["name"] for x in parsed}
                ),
            ],
            capacity_status="partial" if invalid else "ok",
        )
        if invalid:
            raise ValueError("invalid pool capacity: " + ", ".join(invalid))
        found.checked.append("zfs/capacity-unreadable")
    except (ValueError, OSError, Hung) as error:
        found.partial = True
        result["capacity_error"] = str(error)
        if expected:
            found.alarms.append(
                {
                    "key": "zfs/capacity-unreadable",
                    "text": f"zfs: capacity unavailable ({error})",
                    "severity": "warning",
                }
            )

    try:
        rows = listing(
            zfs,
            [
                "list",
                "-H",
                "-p",
                "-t",
                "filesystem",
                "-o",
                "name,guid,used,available,referenced,quota,refquota,usedbysnapshots",
            ],
            8,
        )
        datasets = []
        for (
            name,
            guid,
            used,
            available,
            referenced,
            quota,
            refquota,
            snapshots_used,
        ) in rows:
            quota = "0" if quota == "none" else quota
            refquota = "0" if refquota == "none" else refquota
            values = [
                _counter(v)
                for v in (
                    guid,
                    used,
                    available,
                    referenced,
                    quota,
                    refquota,
                    snapshots_used,
                )
            ]
            if any(v is None for v in values) or not values[0]:
                raise ValueError("invalid dataset space or identity")
            datasets.append(
                {
                    "name": name,
                    "id": f"zfs:{guid}",
                    "pool": name.split("/")[0],
                    "used_bytes": int(used),
                    "available_bytes": int(available),
                    "referenced_bytes": int(referenced),
                    "usedbysnapshots_bytes": int(snapshots_used),
                    "quota_bytes": int(quota),
                    "refquota_bytes": int(refquota),
                }
            )
        result.update(datasets=datasets, datasets_status="ok")
    except (ValueError, OSError, Hung) as error:
        found.partial = True
        result["datasets_error"] = str(error)
        found.notes.append(f"zfs: dataset space unavailable ({error})")

    policies = config["snapshots"]
    if not policies:
        return found, result
    snapshot_error = None
    known: set[str] | None = None
    newest: dict[str, tuple[str, int]] = {}
    invalid: set[str] = set()
    observed_now = capture_start
    try:
        # Snapshot policies apply to volumes too; filesystem space rows do not
        # establish whether a volume exists. Read names without quota properties.
        known = {
            name
            for (name,) in listing(
                zfs, ["list", "-H", "-t", "filesystem,volume", "-o", "name"], 1
            )
        }
        # Roots avoid listing the same descendant twice when policies overlap.
        available_policies = [n for n in policies if n in known]
        roots = [
            n
            for n in available_policies
            if not any(n.startswith(p + "/") for p in available_policies if p != n)
        ]
        rows = (
            listing(
                zfs,
                [
                    "list",
                    "-H",
                    "-p",
                    "-r",
                    "-t",
                    "snapshot",
                    "-o",
                    "name,creation",
                    *roots,
                ],
                2,
            )
            if roots
            else []
        )
        observed_now = time.time() if now is None else now
        for name, created in rows:
            dataset, sep, short = name.partition("@")
            if not sep:
                raise ValueError("invalid snapshot name")
            if dataset not in policies or not fnmatch.fnmatchcase(
                short, policies[dataset]["pattern"]
            ):
                continue
            timestamp = _counter(created)
            if timestamp is None or timestamp > observed_now:
                invalid.add(dataset)
            elif dataset not in newest or timestamp > newest[dataset][1]:
                newest[dataset] = (name, timestamp)
    except (ValueError, OSError, Hung) as error:
        snapshot_error = str(error)
    for dataset, policy in policies.items():
        name, created = newest.get(dataset, (None, None))
        age = observed_now - created if created is not None else None
        status = (
            "unavailable"
            if snapshot_error
            else "invalid"
            if dataset in invalid
            else "missing"
            if created is None
            else "overdue"
            if age > policy["max_age_hours"] * 3600 + policy["grace_minutes"] * 60
            else "ok"
        )
        # An independently successful dataset list establishes a missing dataset,
        # even if zfs list of its snapshots failed as a consequence.
        if known is not None and dataset not in known:
            status = "dataset-missing"
        key = f"zfs/snapshot/{dataset}"
        observation = {
            "dataset": dataset,
            "status": status,
            "latest": name,
            "created_at": created,
            "age_seconds": age,
            **policy,
        }
        if snapshot_error:
            observation["error"] = snapshot_error
        result["snapshots"].append(observation)
        if status in ("ok", "overdue", "missing", "dataset-missing"):
            found.checked.extend([key, key + "/unreadable"])
            if status != "ok":
                found.alarms.append(
                    {
                        "key": key,
                        "text": f"zfs {dataset}: snapshot {status}",
                        "severity": "warning",
                        "value": status,
                    }
                )
        else:
            found.alarms.append(
                {
                    "key": key + "/unreadable",
                    "text": f"zfs {dataset}: snapshot evidence {status}",
                    "severity": "warning",
                }
            )
    return found, result
