"""Device I/O accounting, independent of filesystems and mount paths.

No commands or hardware tests: inventory comes from sysfs metadata. The same
normalizer supplies live measurements and recorded samples. Unknown topology
never falls back to adding every Glances row.
"""

from __future__ import annotations

import fnmatch
import secrets
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASIS = "whole_devices_v1"
_PROCESS_SCOPE = secrets.token_hex(8)


@dataclass
class Inventory:
    devices: dict[str, dict[str, str]]
    known: set[str]
    errors: list[str]


def settings(value: Any) -> dict[str, Any]:
    """Reject ambiguous configuration rather than silently change accounting."""
    if not isinstance(value, dict):
        raise ValueError("disk_io must be an object")
    if set(value) - {"include", "exclude", "labels"}:
        raise ValueError("disk_io accepts include, exclude, and labels only")
    result: dict[str, Any] = {}
    for key, default in (("include", ["*"]), ("exclude", [])):
        selectors = value.get(key, default)
        if not isinstance(selectors, list) or any(
            not isinstance(s, str) or not s for s in selectors
        ):
            raise ValueError(f"disk_io.{key} must be a list of nonempty patterns")
        result[key] = list(selectors)
    labels = value.get("labels", {})
    if not isinstance(labels, dict) or any(
        not isinstance(k, str) or not k or not isinstance(v, str) or not v.strip()
        for k, v in labels.items()
    ):
        raise ValueError("disk_io.labels must map device names or IDs to labels")
    result["labels"] = dict(labels)
    return result


def _read(path: Path) -> str:
    try:
        with path.open() as stream:
            return stream.read(4096).strip()
    except (OSError, UnicodeError):
        return ""


def read_inventory(
    root: Path = Path("/sys/class/block"),
    boot_path: Path = Path("/proc/sys/kernel/random/boot_id"),
) -> Inventory:
    """Whole, non-stacked devices visible to this host, including unmounted ones.

    Partitions, software stacks, RAM/loop and optical devices are excluded.
    A guest's virtual hardware disk is still a host-visible device. Persistent
    IDs are used only when unique; otherwise identity is explicitly boot-scoped.
    """
    devices: dict[str, dict[str, str]] = {}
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
        wwid = _read(path / "wwid") or _read(path / "device/wwid")
        serial = _read(path / "device/serial")
        model = _read(path / "device/model")
        persistent = (
            f"wwid:{wwid}" if wwid else (f"serial:{model}:{serial}" if serial else "")
        )
        devices[name] = {
            "device": name,
            "id": persistent,
            "identity_scope": "hardware",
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
