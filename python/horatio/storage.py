"""Device I/O accounting, independent of filesystems and mount paths.

No commands or hardware tests: inventory comes from sysfs metadata. The same
normalizer supplies live measurements and recorded samples. Unknown topology
never falls back to adding every Glances row.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASIS = "whole_devices_v1"
_PROCESS_SCOPE = secrets.token_hex(8)
UUID_ROOT = Path("/dev/disk/by-uuid")
BOOT_PATH = Path("/proc/sys/kernel/random/boot_id")
MOUNTINFO_PATH = Path("/proc/self/mountinfo")
# udev's per-device records (world-readable), b<major>:<minor> each.
UDEV_DATA = Path("/run/udev/data")


@dataclass
class Inventory:
    devices: dict[str, dict[str, Any]]
    known: set[str]
    errors: list[str]


def settings(value: Any, section: str = "disk_io") -> dict[str, Any]:
    """Reject ambiguous configuration rather than silently change accounting."""
    if not isinstance(value, dict):
        raise ValueError(f"{section} must be an object")
    if set(value) - {"include", "exclude", "labels"}:
        raise ValueError(f"{section} accepts include, exclude, and labels only")
    result: dict[str, Any] = {}
    for key, default in (("include", ["*"]), ("exclude", [])):
        selectors = value.get(key, default)
        if not isinstance(selectors, list) or any(
            not isinstance(s, str) or not s for s in selectors
        ):
            raise ValueError(f"{section}.{key} must be a list of nonempty patterns")
        result[key] = list(selectors)
    labels = value.get("labels", {})
    if not isinstance(labels, dict) or any(
        not isinstance(k, str) or not k or not isinstance(v, str) or not v.strip()
        for k, v in labels.items()
    ):
        raise ValueError(f"{section}.labels must map device names or IDs to labels")
    result["labels"] = dict(labels)
    return result


def _read(path: Path, limit: int = 4096) -> str:
    try:
        with path.open() as stream:
            return stream.read(limit).strip()
    except (OSError, UnicodeError):
        return ""


def _identity_read(path: Path, errors: list[str], limit: int = 4096) -> str:
    """Optional metadata may be absent; an existing unreadable field is unknown."""
    try:
        with path.open() as stream:
            value = stream.read(limit + 1)
        if len(value) > limit:
            raise ValueError("identity field exceeds limit")
        return value.strip()
    except FileNotFoundError:
        return ""
    except OSError as error:
        # sysfs answers EINVAL for an attribute the device does not have: a
        # SCSI disk without a usable VPD page 83 has no WWID, not an unknown one.
        if error.errno != errno.EINVAL:
            errors.append(f"Cannot read identity field {path.name}")
        return ""
    except (UnicodeError, ValueError):
        errors.append(f"Cannot read identity field {path.name}")
        return ""


# A placeholder some HBAs report instead of an identity: all zeros, after an
# optional designator type ("naa.", "0x", the NAA digit udev prepends). At least
# eight zeros, so a short real serial such as "A0" is not mistaken for one.
_ZERO_ID = re.compile(r"(?:[a-z0-9]{2,4}\.)?(?:0x)?[0-9a-f]?0{8,}", re.IGNORECASE)


def _real_id(value: str) -> str:
    return "" if _ZERO_ID.fullmatch(value) else value


def read_inventory(
    root: Path = Path("/sys/class/block"),
    boot_path: Path = Path("/proc/sys/kernel/random/boot_id"),
    udev_data: Path | None = None,
) -> Inventory:
    """Whole, non-stacked devices visible to this host, including unmounted ones.

    Partitions, software stacks, RAM/loop and optical devices are excluded.
    A guest's virtual hardware disk is still a host-visible device. Persistent
    IDs (WWID, then sysfs model/serial, then udev's model_serial) are used only
    when unique; otherwise identity is explicitly boot-scoped.
    """
    udev_data = UDEV_DATA if udev_data is None else udev_data
    devices: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    try:
        paths = sorted(root.iterdir())
    except OSError:
        return Inventory({}, set(), ["Block-device inventory unavailable"])
    if len(paths) > 4096:
        return Inventory({}, set(), ["Block-device inventory exceeds 4096 entries"])
    known = {p.name for p in paths}
    scope = _read(boot_path) or f"process-{_PROCESS_SCOPE}"
    for path in paths:
        name = path.name
        if name.startswith(("loop", "ram", "zram", "dm-", "md")):
            continue
        try:
            if (path / "partition").exists():
                continue
            # All whole block devices have slaves/. If unreadable, classification
            # is unknown, even when a matching rate happens to be available.
            if any((path / "slaves").iterdir()):
                continue
            if "/virtual/block/" in str(path.resolve(strict=True)):
                continue
        except (OSError, RuntimeError):
            errors.append(f"Cannot classify device {name}")
            continue
        if _read(path / "device/type") == "5" or name.startswith("sr"):
            continue
        identity_errors: list[str] = []
        wwid = _real_id(
            _identity_read(path / "wwid", identity_errors)
            or _identity_read(path / "device/wwid", identity_errors)
        )
        # virtio_blk keeps its serial on the disk itself, not under device/.
        serial = _identity_read(
            path / "device/serial", identity_errors
        ) or _identity_read(path / "serial", identity_errors)
        model = _identity_read(path / "device/model", identity_errors)
        number = _read(path / "dev")
        record = udev_data / f"b{number}"
        fields = dict(
            line[2:].split("=", 1)
            for line in (
                _identity_read(record, identity_errors, 1 << 20) if number else ""
            ).splitlines()
            if line.startswith("E:") and "=" in line
        )
        not_usb = fields.get("ID_BUS") != "usb"
        udev_serial = (
            fields.get("ID_SERIAL", "").strip()
            if not_usb and _real_id(fields.get("ID_SERIAL_SHORT", "").strip())
            else ""
        )
        udev_serial = _real_id(udev_serial)
        # The drive's own serial (VPD page 80) when a SAS HBA hides it from
        # sysfs and udev's ID_SERIAL is derived from a placeholder WWN.
        scsi_serial = (
            _real_id(fields.get("ID_SCSI_SERIAL", "").strip()) if not_usb else ""
        )
        candidates = [
            value
            for value in (
                f"wwid:{wwid}" if wwid else "",
                f"serial:{model}:{serial}" if serial else "",
                f"udev:{udev_serial}" if udev_serial else "",
                f"serial:{model}:{scsi_serial}" if scsi_serial else "",
            )
            if value
        ]
        # The first candidate; scsi_serial last, so drives already identified
        # by udev keep their history ID.
        persistent = candidates[0] if candidates else ""
        size = _read(path / "size")
        diskseq = _read(path / "diskseq")
        # Where it is plugged in, for drive_presence selectors. A USB enclosure that
        # passes the disk's identity through reports ID_BUS=ata; its path still
        # says usb. Unknown stays "" (watched: if unsure, opt in).
        port = fields.get("ID_PATH", "").strip()[:256]
        bus = fields.get("ID_BUS", "").strip()[:32]
        if "-usb-" in port:
            bus = "usb"
        devices[name] = {
            "device": name,
            "id": persistent,
            "identity_scope": "hardware",
            "model": model,
            "serial": serial,
            "size_bytes": int(size) * 512 if size.isdigit() else None,
            "path": port,
            "bus": bus,
            "removable": _read(path / "removable") == "1",
            "diskseq": int(diskseq) if diskseq.isdigit() else None,
            "identity_candidates": candidates,
            "identity_errors": identity_errors,
        }
    counts = Counter(d["id"] for d in devices.values() if d["id"])
    for name, device in devices.items():
        if not device["id"] or counts[device["id"]] != 1:
            device["id"] = f"boot:{scope}:{name}"
            device["identity_scope"] = "boot"
    return Inventory(devices, known, errors)


def sample(
    rows: Any,
    inventory: Inventory,
    config: dict[str, Any],
    rate: Callable[[object, str, str], float | None],
) -> dict[str, Any]:
    """Normalize one observation. Total is unknown if any selected rate is missing.

    The known subtotal is separate and explicitly named; per-device data remains
    useful during a partial observation. Exclusions cannot opt a partition or
    stacked device back into the physical accounting layer.
    """

    def matches(device: dict[str, str], pattern: str) -> bool:
        return any(fnmatch.fnmatchcase(device[k], pattern) for k in ("device", "id"))

    selected = {
        name: d
        for name, d in inventory.devices.items()
        if any(matches(d, p) for p in config["include"])
        and not any(matches(d, p) for p in config["exclude"])
    }
    issues = list(inventory.errors)
    for pattern in config["include"]:
        if pattern != "*" and not any(
            matches(d, pattern) for d in inventory.devices.values()
        ):
            issues.append(f"No whole device matches include pattern {pattern}")
    by_name: dict[str, dict[str, Any]] = {}
    duplicate: set[str] = set()
    if not isinstance(rows, list):
        issues.append("Disk I/O readings unavailable")
        rows = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("disk_name"), str):
            issues.append("Malformed disk I/O row")
            continue
        name = row["disk_name"]
        if name in by_name:
            duplicate.add(name)
        by_name[name] = row
    unknown = sorted(set(by_name) - inventory.known)
    if unknown:
        issues.append("Unclassified disk I/O devices: " + ", ".join(unknown))
    devices: list[dict[str, Any]] = []
    for name, descriptor in sorted(selected.items()):
        row = by_name.get(name, {}) if name not in duplicate else {}
        label = config["labels"].get(descriptor["id"], config["labels"].get(name, name))
        devices.append(
            {
                **descriptor,
                "name": label,
                "read_mbps": rate(
                    row.get("read_bytes_rate_per_sec"), name, "read_mbps"
                ),
                "write_mbps": rate(
                    row.get("write_bytes_rate_per_sec"), name, "write_mbps"
                ),
            }
        )
    result: dict[str, Any] = {
        "accounting_basis": BASIS,
        "drives": devices,
        "issues": issues,
    }
    for direction in ("read", "write"):
        values = [d[f"{direction}_mbps"] for d in devices]
        known = [v for v in values if v is not None]
        complete = bool(values) and len(known) == len(values) and not issues
        subtotal = sum(known) if known else None
        result[f"{direction}_complete"] = complete
        result[f"{direction}_mbps"] = subtotal if complete else None
        result[f"known_{direction}_mbps"] = subtotal
    result["status"] = (
        "ok"
        if result["read_complete"] and result["write_complete"]
        else "partial"
        if any(
            d["read_mbps"] is not None or d["write_mbps"] is not None for d in devices
        )
        else "unavailable"
        if issues or devices
        else "empty"
    )
    return result


def aggregate(
    samples: Sequence[dict[str, Any]],
    stats: Callable[[Sequence[object]], dict[str, float | None]],
) -> dict[str, Any]:
    """Aggregate per iteration, preserving device IDs and observation coverage."""
    descriptors = {d["id"]: d for s in samples for d in s["drives"]}
    selections = {tuple(sorted(d["id"] for d in s["drives"])) for s in samples}
    changed = len(selections) > 1
    result: dict[str, Any] = {
        "accounting_basis": BASIS,
        "samples": len(samples),
        "topology_changed": changed,
        "issues": sorted({issue for s in samples for issue in s["issues"]}),
        "drives": [],
    }
    for direction in ("read", "write"):
        key = f"{direction}_mbps"
        values = [s[key] for s in samples] if not changed else []
        result[key] = stats(values)
        result[f"{direction}_samples"] = sum(v is not None for v in values)
        result[f"{direction}_complete"] = (
            bool(samples)
            and all(s[f"{direction}_complete"] for s in samples)
            and not changed
        )
        result[f"known_{key}"] = stats([s[f"known_{key}"] for s in samples])
    for identity, descriptor in sorted(descriptors.items()):
        row = {k: descriptor[k] for k in ("id", "identity_scope", "device", "name")}
        observations = [
            next((d for d in s["drives"] if d["id"] == identity), {}) for s in samples
        ]
        for direction in ("read", "write"):
            values = [d.get(f"{direction}_mbps") for d in observations]
            row[f"{direction}_mbps"] = stats(values)
            row[f"{direction}_samples"] = sum(v is not None for v in values)
        result["drives"].append(row)
    return result


def filesystem_source(entry: dict[str, Any]) -> str:
    """Resolve device paths, never dataset names or other non-path sources."""
    source = entry.get("device_name") or ""
    return (
        os.path.realpath(source)
        if source.startswith("/") and entry.get("fs_type") != "zfs"
        else source
    )


def filesystem_rows(
    rows: list[dict[str, Any]],
    config: dict[str, Any],
    datasets: list[dict[str, Any]],
    mountinfo: str,
    uuid_root: Path | None = None,
    boot_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Filesystems have their own identity/space; block rates are never attributed.

    A UUID or dataset GUID survives a mount rename. Fallback identities are
    explicitly boot-scoped. Mounts sharing one identity are aliases, not extra
    capacity. Only the source targeted by a UUID symlink receives that UUID;
    other sources use their boot-scoped identity.
    """
    import re

    uuid_root = UUID_ROOT if uuid_root is None else uuid_root
    boot_path = BOOT_PATH if boot_path is None else boot_path
    roots = {}
    try:
        for line in mountinfo.splitlines():
            fields, rest = (p.split() for p in line.split(" - ", 1))
            if rest[0] == "btrfs":

                def decode(v: str) -> str:
                    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), v)

                roots[decode(fields[4])] = decode(fields[3])
    except (OSError, ValueError, IndexError):
        pass
    aliases: dict[str, str] = {}
    try:
        for path in uuid_root.iterdir():
            aliases[str(path.resolve())] = path.name
    except OSError:
        pass
    by_dataset = {d["name"]: d for d in datasets}
    scope = _read(boot_path) or f"process-{_PROCESS_SCOPE}"
    groups: dict[str, dict[str, Any]] = {}
    for original in rows:
        row = dict(original)
        source = str(row.get("device_name") or "")
        kind = str(row.get("fs_type") or "unknown")
        mount = str(row.get("mnt_point") or "")
        ds = by_dataset.get(source) if kind == "zfs" else None
        canonical = filesystem_source(row)
        uuid = aliases.get(canonical)
        identity = (
            ds["id"]
            if ds
            else f"fs:uuid:{uuid}"
            if uuid
            else f"fs:boot:{scope}:{kind}:{canonical or mount}"
        )
        # Btrfs subvolumes can have distinct quotas while sharing the same UUID.
        if kind == "btrfs":
            identity += ":subvolume:" + roots.get(mount, mount)
        row.update(
            id=identity,
            identity_scope="hardware" if ds or uuid else "boot",
            name=config["labels"].get(
                identity,
                config["labels"].get(
                    source,
                    config["labels"].get(
                        canonical, config["labels"].get(mount, mount or source)
                    ),
                ),
            ),
            mounts=[mount] if mount else [],
            read_mbps=None,
            write_mbps=None,
            io_status="unsupported",
        )
        if kind == "zfs":
            row.update(
                pool=source.split("/")[0],
                size=None,
                percent=None,
                used=ds.get("referenced_bytes", row.get("used"))
                if ds
                else row.get("used"),
                free=ds.get("available_bytes", row.get("free"))
                if ds
                else row.get("free"),
                dataset_used_bytes=ds.get("used_bytes") if ds else None,
                usedbysnapshots_bytes=ds.get("usedbysnapshots_bytes") if ds else None,
                quota_bytes=ds.get("quota_bytes") if ds else None,
                refquota_bytes=ds.get("refquota_bytes") if ds else None,
            )

        def match(pattern: str) -> bool:
            return any(
                fnmatch.fnmatchcase(v, pattern)
                for v in (identity, source, canonical, mount)
            )

        if not any(match(p) for p in config["include"]) or any(
            match(p) for p in config["exclude"]
        ):
            continue
        if identity in groups:
            old = groups[identity]
            mounts = sorted(
                set(old["mounts"] + row["mounts"]), key=lambda m: (len(m), m)
            )
            if mount and (
                not old.get("mnt_point") or len(mount) < len(old["mnt_point"])
            ):
                groups[identity] = row
            groups[identity]["mounts"] = mounts
        else:
            groups[identity] = row
    return list(groups.values())


def physical_rows(
    inventory: Inventory,
    config: dict[str, Any],
    health: dict[str, Any],
    *,
    boot: str = "",
) -> list[dict[str, Any]]:
    """Associate collector evidence once, independently of I/O selection.

    Matching serials establish identity; otherwise same-boot device names are a
    weaker association that cannot detect an unobserved same-boot replacement.
    Conflicting serials or boots reject the association. Unassociated reports
    remain visible as collector evidence, never attached to current device rates
    or temperature readings.
    """
    by_device = {
        d["device"]: d
        for d in (health.get("drives") or [])
        if isinstance(d, dict) and d.get("device")
    }
    snapshot_boot = health.get("boot_id")
    wrong_boot = bool(boot and snapshot_boot and snapshot_boot != boot)
    status = "stale" if wrong_boot else health.get("status", "missing")
    fresh = status == "ok"
    pairs = []
    for name, descriptor in sorted(inventory.devices.items()):
        d = {
            **descriptor,
            "name": config["labels"].get(
                descriptor["id"], config["labels"].get(name, name)
            ),
        }
        report = by_device.get(d["device"], {})
        serials = bool(d.get("serial") and report.get("serial"))
        if (
            wrong_boot
            or (serials and d["serial"] != report["serial"])
            or not (serials or (boot and snapshot_boot == boot))
            or (
                report.get("smart_retained")
                and (not d.get("diskseq") or d["diskseq"] != report.get("diskseq"))
            )
        ):
            report = {}
        elif report:
            by_device.pop(d["device"])
        pairs.append((d, report))
    for report in by_device.values():
        serial = report.get("serial")
        pairs.append(
            (
                {
                    "device": report["device"],
                    "id": f"collector:serial:{serial}"
                    if serial
                    else f"collector:boot:{snapshot_boot or 'unknown'}:{report['device']}",
                    "identity_scope": "hardware" if serial else "boot",
                    "name": "Collector report",
                    "collector_only": True,
                },
                report,
            )
        )
    return [
        {
            **d,
            "model": d.get("model") or report.get("model"),
            "serial": d.get("serial") or report.get("serial"),
            "size_bytes": d.get("size_bytes") or report.get("size_bytes"),
            "health_status": status if report else "missing",
            "passed": report.get("passed"),
            "temperature_c": report.get("temperature_c")
            if fresh
            and not d.get("collector_only")
            and not report.get("standby")
            and not report.get("smart_retained")
            else None,
            "drive_trip_c": report.get("drive_trip_c"),
            "power_on_hours": report.get("power_on_hours"),
            "standby": report.get("standby", False),
            "smart_retained": report.get("smart_retained", False),
            "smart_observed_at": report.get("smart_observed_at"),
            "power_mode": report.get("power_mode"),
            "start_stop_count": report.get("start_stop_count"),
            "power_cycle_count": report.get("power_cycle_count"),
            "load_cycle_count": report.get("load_cycle_count"),
            "error": report.get("error"),
            "holds": report.get("holds", []),
            "zfs_pools": report.get("zfs_pools", []),
            "self_tests": report.get("self_tests"),
            "observed_at": health.get("ts"),
            "kind": report.get("kind"),
            "grown_defect_list": report.get("grown_defect_list"),
            "grown_defect_baseline": report.get("grown_defect_baseline"),
        }
        for d, report in pairs
    ]


class DatasetRates:
    """Rates from OpenZFS objset byte counters, never from pool/device counters.

    First observations, counter resets and missing kstats are unknown. Each
    consumer owns its baseline and short cache: live requests must not advance
    the recorder's measurement interval. No dependency on a dataset's mount path.
    """

    def __init__(self) -> None:
        import threading

        self.lock = threading.Lock()
        self.previous: dict[str, tuple[float, int, int]] = {}
        self.at = float("-inf")
        self.cached: dict[str, dict[str, Any]] = {}

    def read(self, root: Path) -> dict[str, dict[str, Any]]:
        with self.lock:
            now = time.monotonic()
            if 0 <= now - self.at < 2:
                return self.cached
            result = {}
            previous = {}
            try:
                paths = sorted(root.glob("*/objset-*"))
            except OSError:
                paths = []
            for path in paths[:4096]:
                fields = {}
                try:
                    for line in path.read_text().splitlines():
                        parts = line.split(None, 2)
                        if len(parts) == 3:
                            fields[parts[0]] = parts[2]
                    name = fields["dataset_name"]
                    read, written = int(fields["nread"]), int(fields["nwritten"])
                    if read < 0 or written < 0:
                        continue
                except (OSError, ValueError, KeyError):
                    continue
                key = str(path) + ":" + name
                old = self.previous.get(key)
                rd = wr = None
                if old and now > old[0] and read >= old[1] and written >= old[2]:
                    rd, wr = (
                        (read - old[1]) / (now - old[0]) / 1e6,
                        (written - old[2]) / (now - old[0]) / 1e6,
                    )
                previous[key] = (now, read, written)
                result[name] = {
                    "read_mbps": rd,
                    "write_mbps": wr,
                    "io_status": "ok" if rd is not None else "warming",
                    "io_basis": "zfs_objset_bytes",
                }
            self.previous, self.cached, self.at = previous, result, now
            return result
