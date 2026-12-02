"""Persistent drive expectations from kernel metadata; no commands or SMART reads.

This module is pure. The alarm tracker owns mutations and persistence, so an API
request cannot learn a drive, recover an alarm, or retire an expectation.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from horatio.storage import Inventory

MAX_DRIVES = 4096
CHECK_KEY = "drive/presence-check"
MISSING_KEY = re.compile(r"drive/(?:bay/)?[0-9a-f]{64}/missing")


def identity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(("wwid:", "serial:", "udev:"))
        and 5 < len(value) <= 1024
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


# Selectors: an exact hardware ID (wwid:/serial:/udev:), or a glob on where and
# what the drive is: path: (udev ID_PATH, the port or bay), bus:, model:.
FACTS = ("path", "bus", "model")


def selector(value: Any) -> bool:
    if identity(value):
        return True
    kind, _, pattern = value.partition(":") if isinstance(value, str) else ("", "", "")
    return (
        kind in FACTS
        and 0 < len(pattern) <= 1024
        and not any(ord(c) < 32 or ord(c) == 127 for c in pattern)
    )


def settings(value: Any) -> dict[str, Any]:
    keys = {"enabled", "include", "exclude", "critical", "bays"}
    if not isinstance(value, dict) or set(value) - keys:
        raise ValueError(f"drive_presence accepts {', '.join(sorted(keys))} only")
    if not isinstance(value.get("enabled", True), bool):
        raise ValueError("drive_presence.enabled must be boolean")
    result: dict[str, Any] = {"enabled": value.get("enabled", True)}
    for key in ("include", "exclude", "critical", "bays"):
        items = value.get(key, [])
        valid = selector if key != "bays" else lambda v: selector(f"path:{v}")
        if (
            not isinstance(items, list)
            or len(items) > MAX_DRIVES
            or not all(isinstance(item, str) and valid(item) for item in items)
        ):
            raise ValueError(
                f"drive_presence.{key} must list "
                + (
                    "udev ID_PATH values"
                    if key == "bays"
                    else "hardware IDs or path:/bus:/model: globs"
                )
            )
        result[key] = list(dict.fromkeys(items))
    return result


def selected(selectors: list[str], ids: Any, facts: dict[str, Any]) -> bool:
    for item in selectors:
        kind, _, pattern = item.partition(":")
        if kind in FACTS:
            if facts.get(kind) and fnmatch.fnmatchcase(str(facts[kind]), pattern):
                return True
        elif item in ids:
            return True
    return False


def watched(config: dict[str, Any], ids: Any, facts: dict[str, Any]) -> bool:
    """include wins; otherwise exclude, then USB and removable media are ignored
    by default (unplugged on purpose). Unknown bus is watched."""
    if selected(config["include"], ids, facts):
        return True
    removable = facts.get("bus") == "usb" or facts.get("removable") is True
    return not removable and not selected(config["exclude"], ids, facts)


def alarm_key(key: str) -> str:
    return f"drive/{hashlib.sha256(key.encode()).hexdigest()}/missing"


def missing_key(key: str) -> bool:
    return MISSING_KEY.fullmatch(key) is not None


def _epoch(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 < value < 253402300800
        and math.isfinite(value)
    )


def empty() -> dict[str, Any]:
    return {"version": 1, "drives": {}, "ambiguous": [], "issues": [], "enabled": True}


def blocked(evidence: Any, reason: str) -> dict[str, Any]:
    return {**empty(), "blocked": reason, "evidence": copy.deepcopy(evidence)}


def load(value: Any) -> dict[str, Any]:
    """Keep invalid evidence in the state file; never silently re-baseline."""
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
    ):
        return blocked(value, "Saved drive registry is invalid; repair saved state")
    if isinstance(value.get("blocked"), str) and value["blocked"]:
        return copy.deepcopy(value)
    drives, ambiguous = value.get("drives"), value.get("ambiguous")
    valid = (
        isinstance(drives, dict)
        and len(drives) <= MAX_DRIVES
        and isinstance(ambiguous, list)
        and len(ambiguous) <= MAX_DRIVES * 3
        and all(identity(key) for key in ambiguous)
        and isinstance(value.get("enabled"), bool)
        and isinstance(value.get("issues"), list)
        and all(isinstance(issue, str) for issue in value["issues"])
        and ("observed_at" not in value or _epoch(value["observed_at"]))
        and isinstance(value.get("bays", {}), dict)
        and all(
            isinstance(bay, dict)
            and bay.get("status") in {"present", "missing", "unknown"}
            and isinstance(bay.get("critical"), bool)
            for bay in value.get("bays", {}).values()
        )
    )
    if valid:
        for key, row in drives.items():
            if not (
                identity(key)
                and isinstance(row, dict)
                and isinstance(row.get("model"), str)
                and len(row["model"]) <= 256
                and isinstance(row.get("serial", ""), str)
                and len(row.get("serial", "")) <= 1024
                and _epoch(row.get("first_seen"))
                and _epoch(row.get("last_seen"))
                and row["last_seen"] >= row["first_seen"]
                and isinstance(row.get("status"), str)
                and row["status"] in {"present", "missing", "unknown", "excluded"}
                and isinstance(row.get("aliases"), list)
                and len(row["aliases"]) <= 16
                and key in row["aliases"]
                and all(identity(alias) for alias in row["aliases"])
                and isinstance(row.get("path", ""), str)
                and isinstance(row.get("bus", ""), str)
                and isinstance(row.get("removable", False), bool)
                and isinstance(row.get("critical", False), bool)
            ):
                valid = False
                break
    return (
        copy.deepcopy(value)
        if valid
        else blocked(value, "Saved drive registry is invalid; repair saved state")
    )


def bay_key(path: str) -> str:
    """Bays are config, not learned: their alarms are not retirable."""
    return f"drive/bay/{hashlib.sha256(path.encode()).hexdigest()}/missing"


def findings(registry: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[str]]:
    """Read the last tracker observation without advancing it."""
    if registry is None:
        return [], []
    items: list[dict[str, Any]] = []
    checked = [CHECK_KEY]
    problem = registry.get("blocked") or "; ".join(registry.get("issues", []))
    if problem:
        items.append(
            {
                "key": CHECK_KEY,
                "text": "Drive presence cannot be fully verified: "
                + str(problem)[:1000],
                "severity": "warning",
            }
        )
    if registry.get("blocked"):
        return items, checked
    for key, row in registry.get("drives", {}).items():
        if row["status"] in {"missing", "present"}:
            checked.append(alarm_key(key))
        if row["status"] == "missing":
            last = datetime.fromtimestamp(row["last_seen"], timezone.utc).isoformat(
                timespec="seconds"
            )
            items.append(
                {
                    "key": alarm_key(key),
                    "text": f"Drive {key} ({row['model'] or 'unknown model'}) not seen since {last}",
                    "severity": "critical" if row.get("critical") else "warning",
                }
            )
    for path, bay in registry.get("bays", {}).items():
        if bay["status"] in {"missing", "present"}:
            checked.append(bay_key(path))
        if bay["status"] == "missing":
            items.append(
                {
                    "key": bay_key(path),
                    "text": f"Drive bay {path} is empty",
                    "severity": "critical" if bay["critical"] else "warning",
                }
            )
    return items, checked


def _facts(device: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": str(device.get("path") or "")[:256],
        "bus": str(device.get("bus") or "")[:32],
        "removable": device.get("removable") is True,
    }


def _remember_facts(row: dict[str, Any], device: dict[str, Any]) -> None:
    # A scan without the udev record reports no path/bus; keep the known ones so
    # critical and path:/bus: selectors still apply when the drive goes.
    row.update({k: v for k, v in _facts(device).items() if v != ""})


def observe(
    previous: dict[str, Any] | None,
    inventory: Inventory,
    config: dict[str, Any],
    now: float,
) -> tuple[dict[str, Any], dict[str, str], bool]:
    """New registry, policy retirements, and whether new expectations need saving.

    Alarms are cheap and config can silence them, so doubt is local: a device
    that cannot be identified is reported, and only a drive whose own identity is
    duplicated or conflicting is held unknown. An incomplete inventory (any
    inventory error) holds every drive it did not see, and every bay.
    """
    registry = empty() if previous is None else load(previous)
    if registry.get("blocked"):
        return registry, {}, False
    registry["enabled"] = config["enabled"]
    registry["observed_at"] = now
    registry["issues"] = []
    drives = registry["drives"]
    old_bays = registry.get("bays", {})
    if not config["enabled"]:
        for row in drives.values():
            row["status"] = "excluded"
        registry["bays"] = {}
        retired = {alarm_key(key): "monitoring_disabled" for key in drives} | {
            bay_key(path): "monitoring_disabled" for path in old_bays
        }
        return registry, retired, False

    for row in drives.values():
        watching = watched(config, row["aliases"], row)
        row["status"] = "unknown" if watching else "excluded"

    # Size 0: an empty card-reader slot or virtual media drive, not a drive.
    devices = [d for d in inventory.devices.values() if d.get("size_bytes") != 0]
    # Keep all candidates, including duplicate values that display IDs replaced
    # with a boot-scoped fallback. Never match an enclosure's USB serial.
    candidates = [
        list(
            dict.fromkeys(
                key
                for key in device.get("identity_candidates", [device.get("id")])
                if identity(key)
            )
        )
        for device in devices
    ]
    counts = Counter(key for keys in candidates for key in keys)
    serial_counts = Counter(d.get("serial") for d in devices if d.get("serial"))
    known_serial_counts = Counter(
        row.get("serial") for row in drives.values() if row.get("serial")
    )
    # Remembered across restarts: one remaining copy of a duplicated ID must not
    # silently stand in for the original drive. Only that drive is held.
    ambiguous = set(registry["ambiguous"]) | {
        key for key, count in counts.items() if count > 1
    }
    if len(ambiguous) > MAX_DRIVES * 3:
        return blocked(registry, "Drive identity ambiguity limit exceeded"), {}, False
    registry["ambiguous"] = sorted(ambiguous)
    issues = list(inventory.errors[:10])
    held: set[str] = set()
    assigned: set[str] = set()
    learned = False
    for device, keys in zip(devices, candidates):
        name = (
            f"{device.get('device') or '?'} ({device.get('model') or 'unknown model'})"
        )
        facts = {**_facts(device), "model": str(device.get("model") or "")}
        if not watched(config, keys, facts):
            # An ignored device's remembered expectation is excluded, not missing,
            # but only when it carries that drive's own ID: a weak alias it shares
            # (a fake enclosure serial) must not close another drive's alarm.
            for key in keys:
                if key in drives and key not in ambiguous:
                    drives[key]["status"] = "excluded"
                    _remember_facts(drives[key], device)
            continue
        safe = [key for key in keys if key not in ambiguous]
        matches = [
            key for key, row in drives.items() if set(safe) & set(row["aliases"])
        ]
        serial = device.get("serial")
        if (
            not matches
            and any(alias.startswith("serial:") for alias in safe)
            and serial
            and serial_counts[serial] == 1
            and known_serial_counts[serial] == 1
        ):
            matches = [
                key
                for key, row in drives.items()
                if row.get("serial") == serial
                and (not row["model"] or not device.get("model"))
            ]
        if len(matches) == 1 and matches[0] not in assigned:
            key = matches[0]
            row = drives[key]
            old_wwids = {alias for alias in row["aliases"] if alias.startswith("wwid:")}
            new_wwids = {alias for alias in safe if alias.startswith("wwid:")}
            if (
                key in ambiguous
                or old_wwids
                and new_wwids
                and old_wwids.isdisjoint(new_wwids)
                or row.get("serial")
                and serial
                and row["serial"] != serial
            ):
                held.add(key)
                issues.append(
                    f"Drive {key} matches {name} only by an ambiguous or"
                    " conflicting identity; exclude it if it was replaced"
                )
                continue
            assigned.add(key)
            if row["status"] != "excluded":
                row["status"] = "present"
            row["last_seen"] = max(row["last_seen"], now)
            row["aliases"] = list(dict.fromkeys([*row["aliases"], *safe]))[:16]
            _remember_facts(row, device)
            # A strong identity may arrive before serial metadata. Remember the
            # serial once corroborated so a later loss of WWID/model can still
            # match this expectation without inventing another drive.
            if (
                not row.get("serial")
                and isinstance(serial, str)
                and serial
                and f"serial:{device.get('model') or ''}:{serial}" in safe
            ):
                row["serial"] = serial
                known_serial_counts[serial] += 1
            if not row["model"]:
                row["model"] = str(device.get("model") or "")[:256]
            continue
        if matches:
            held.update(matches)
            issues.append(f"{name} matches more than one remembered drive")
            continue
        if not safe or device.get("identity_errors"):
            issues.append(
                f"{name} has no unique hardware identity and is not tracked;"
                " exclude it by path:, bus: or model: to silence this"
            )
            continue
        # A candidate with a stronger ID but the same aliases matched above, so
        # the original expectation and history identity remain unchanged.
        key = safe[0]
        if len(drives) >= MAX_DRIVES:
            issues.append(
                "Drive expectation limit reached; new drives are not remembered"
            )
            continue
        drives[key] = {
            "model": str(device.get("model") or "")[:256],
            "serial": str(device.get("serial") or "")[:1024],
            "aliases": safe[:16],
            "first_seen": now,
            "last_seen": now,
            "status": "present",
            **_facts(device),
        }
        assigned.add(key)
        learned = True
    for key, row in drives.items():
        row["critical"] = selected(config["critical"], row["aliases"], row)
        if row["status"] != "unknown":
            continue
        # Its own key only: a weak alias another device shares cannot stand in
        # for it, and a unique WWID still proves its absence.
        if key in ambiguous:
            held.add(key)
            issues.append(f"Drive {key} has an identity another device shares")
        if key not in held and not inventory.errors:
            row["status"] = "missing"
    # A matched drive whose udev record was unreadable is still in its port.
    paths = {d.get("path") for d in devices if d.get("path")} | {
        drives[key]["path"] for key in assigned if drives[key].get("path")
    }
    registry["bays"] = {
        path: {
            "status": "unknown"
            if inventory.errors
            else "present"
            if path in paths
            else "missing",
            "critical": selected(config["critical"], [], {"path": path}),
        }
        for path in config["bays"]
    }
    retired = {
        alarm_key(key): "expectation_excluded"
        for key, row in drives.items()
        if row["status"] == "excluded"
    } | {
        bay_key(path): "expectation_excluded"
        for path in old_bays
        if path not in registry["bays"]
    }
    registry["issues"] = list(dict.fromkeys(issues))[:10]
    return registry, retired, learned


def retirement_id(registry: dict[str, Any], key: str) -> str | None:
    return next(
        (
            identity
            for identity in registry.get("drives", {})
            if alarm_key(identity) == key
        ),
        None,
    )


def summary(registry: dict[str, Any] | None) -> dict[str, Any]:
    """Public inventory without quarantined corrupt-state evidence."""
    if registry is None:
        return {"status": "pending", "drives": []}
    if registry.get("blocked"):
        return {"status": "error", "error": registry["blocked"], "drives": []}
    return {
        "status": "disabled"
        if not registry.get("enabled")
        else "partial"
        if registry.get("issues")
        else "ok",
        "observed_at": registry.get("observed_at"),
        "issues": registry.get("issues", []),
        "drives": [
            {"id": key, **row} for key, row in registry.get("drives", {}).items()
        ],
        "bays": [
            {"path": path, **bay} for path, bay in registry.get("bays", {}).items()
        ],
    }
