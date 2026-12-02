"""Persistent drive expectations from kernel metadata; no commands or SMART reads.

This module is pure. The alarm tracker owns mutations and persistence, so an API
request cannot learn a drive, recover an alarm, or retire an expectation.
"""

from __future__ import annotations

import copy
import hashlib
import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from horatio.storage import Inventory

MAX_DRIVES = 4096
CHECK_KEY = "drive/presence-check"
MISSING_KEY = re.compile(r"drive/[0-9a-f]{64}/missing")


def identity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(("wwid:", "serial:", "udev:"))
        and 5 < len(value) <= 1024
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - {"enabled", "exclude"}:
        raise ValueError("drive_presence accepts enabled and exclude only")
    enabled, exclude = value.get("enabled", True), value.get("exclude", [])
    if not isinstance(enabled, bool):
        raise ValueError("drive_presence.enabled must be boolean")
    if (
        not isinstance(exclude, list)
        or len(exclude) > MAX_DRIVES
        or any(not identity(key) for key in exclude)
    ):
        raise ValueError("drive_presence.exclude must list exact hardware IDs")
    return {"enabled": enabled, "exclude": list(dict.fromkeys(exclude))}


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
            ):
                valid = False
                break
    return (
        copy.deepcopy(value)
        if valid
        else blocked(value, "Saved drive registry is invalid; repair saved state")
    )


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
        status = row["status"]
        if status in {"missing", "present"}:
            checked.append(alarm_key(key))
        if status == "missing":
            last = datetime.fromtimestamp(row["last_seen"], timezone.utc).isoformat(
                timespec="seconds"
            )
            items.append(
                {
                    "key": alarm_key(key),
                    "text": f"Drive {key} ({row['model'] or 'unknown model'}) not seen since {last}",
                    "severity": "warning",
                }
            )
    return items, checked


def observe(
    previous: dict[str, Any] | None,
    inventory: Inventory,
    config: dict[str, Any],
    now: float,
) -> tuple[dict[str, Any], dict[str, str], bool]:
    """New registry, policy retirements, and whether new expectations need saving."""
    registry = empty() if previous is None else load(previous)
    if registry.get("blocked"):
        return registry, {}, False
    registry["enabled"] = config["enabled"]
    registry["observed_at"] = now
    registry["issues"] = []
    drives = registry["drives"]
    excluded = set(config["exclude"])
    retired = {
        alarm_key(key): "monitoring_disabled"
        if not config["enabled"]
        else "expectation_excluded"
        for key in drives
        if not config["enabled"] or key in excluded
    }
    for key, row in drives.items():
        row["status"] = "excluded" if alarm_key(key) in retired else "unknown"
    if not config["enabled"]:
        return registry, retired, False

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
        for device in inventory.devices.values()
    ]
    counts = Counter(key for keys in candidates for key in keys)
    serial_counts = Counter(
        device.get("serial")
        for device in inventory.devices.values()
        if device.get("serial")
    )
    known_serial_counts = Counter(
        row.get("serial") for row in drives.values() if row.get("serial")
    )
    ambiguous = set(registry["ambiguous"]) | {
        key for key, count in counts.items() if count > 1
    }
    if len(ambiguous) > MAX_DRIVES * 3:
        return blocked(registry, "Drive identity ambiguity limit exceeded"), {}, False
    registry["ambiguous"] = sorted(ambiguous)
    uncertain = bool(inventory.errors)
    issues = list(inventory.errors[:10])
    assigned: set[str] = set()
    learned = False
    for device, keys in zip(inventory.devices.values(), candidates):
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
                uncertain = True
                issues.append(
                    "Previously recorded drive identity is ambiguous or conflicting"
                )
                continue
            assigned.add(key)
            row["status"] = "excluded" if key in excluded else "present"
            row["last_seen"] = max(row["last_seen"], now)
            row["aliases"] = list(dict.fromkeys([*row["aliases"], *safe]))[:16]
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
        if matches or not safe or device.get("identity_errors"):
            uncertain = True
            issues.append("Some whole drives could not be identified uniquely")
            continue
        # A candidate with a stronger ID but the same aliases matched above, so
        # the original expectation and history identity remain unchanged.
        key = safe[0]
        if len(drives) >= MAX_DRIVES:
            uncertain = True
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
            "status": "excluded" if key in excluded else "present",
        }
        assigned.add(key)
        learned = True
    for key, row in drives.items():
        if row["status"] == "unknown":
            if not uncertain:
                row["status"] = "missing"
            elif key in ambiguous:
                issues.append("Previously recorded drive identity is ambiguous")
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
        "status": "error"
        if registry.get("blocked")
        else "disabled"
        if not registry.get("enabled")
        else "partial"
        if registry.get("issues")
        else "ok",
        "observed_at": registry.get("observed_at"),
        "error": registry.get("blocked"),
        "issues": registry.get("issues", []),
        "drives": [
            {"id": key, **row} for key, row in registry.get("drives", {}).items()
        ],
    }
