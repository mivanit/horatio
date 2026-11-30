"""Network I/O accounting: traffic that enters or leaves this machine.

Bridges, veths and tunnels carry bytes a hardware interface has already counted,
so the totals cover hardware interfaces only, or the configured ones. The same
normalizer supplies live measurements and recorded samples. No selected
interface means an unavailable total, never a sum of every row.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from horatio import storage

BASIS = "physical_interfaces_v1"
MALFORMED = "Malformed network row"
_DIRECTIONS = (("in", "bytes_recv_rate_per_sec"), ("out", "bytes_sent_rate_per_sec"))


def settings(value: Any) -> dict[str, Any]:
    """``network_io``: include/exclude/labels, as ``disk_io``. A given ``include``
    replaces the hardware-only default and may name any interface. ``hide`` is
    the page's (which interfaces it draws) and changes no accounting."""
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if k != "hide"}
    config = storage.settings(value, "network_io")
    config["automatic"] = "include" not in value
    return config


def read_hardware(root: Path = Path("/sys/class/net")) -> set[str]:
    """Interfaces backed by a device. Virtual ones (bridge, veth, tunnel, bond,
    VLAN) resolve under devices/virtual/net; the ``device`` link is not consulted
    (admin-guide/sysfs-rules). An unreadable tree yields none."""
    hardware: set[str] = set()
    try:
        paths = list(root.iterdir())
    except OSError:
        return hardware
    for path in paths:
        try:
            if "/virtual/net/" not in str(path.resolve(strict=True)):
                hardware.add(path.name)
        except (OSError, RuntimeError):
            continue
    return hardware


def sample(
    rows: Any,
    hardware: set[str],
    config: dict[str, Any],
    rate: Callable[[object, str, str], float | None],
) -> dict[str, Any]:
    """Normalize one observation. Every interface but ``lo`` keeps its own rates;
    a total is unknown if any counted rate is missing or a row was unreadable."""
    issues: list[str] = []
    if not isinstance(rows, list) or not rows:
        issues.append("Network readings unavailable")
        rows = []
    interfaces: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("interface_name") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name:
            issues.append(MALFORMED)
            continue
        if name == "lo":
            continue
        chosen = (
            name in hardware
            if config["automatic"]
            else any(fnmatch.fnmatchcase(name, p) for p in config["include"])
        )
        interfaces.append(
            {
                "interface": name,
                "name": config["labels"].get(name, name),
                "counted": chosen
                and not any(fnmatch.fnmatchcase(name, p) for p in config["exclude"]),
                **{
                    f"{direction}_mbps": rate(row.get(key), name, f"{direction}_mbps")
                    for direction, key in _DIRECTIONS
                },
            }
        )
    if rows and not any(i["counted"] for i in interfaces):
        issues.append(
            "No hardware network interface; set network_io.include"
            if config["automatic"]
            else "No interface matches network_io.include"
        )
    result: dict[str, Any] = {
        "accounting_basis": BASIS,
        "interfaces": interfaces,
        "issues": issues,
    }
    for direction, _ in _DIRECTIONS:
        values = [i[f"{direction}_mbps"] for i in interfaces if i["counted"]]
        complete = bool(values) and None not in values and not issues
        result[f"{direction}_complete"] = complete
        result[f"{direction}_mbps"] = sum(values) if complete else None
    return result


def aggregate(
    samples: Sequence[dict[str, Any]],
    stats: Callable[[Sequence[object]], dict[str, float | None]],
) -> dict[str, Any]:
    """One record's network block: totals per observation, then statistics.

    Counted interfaces are always listed; others only if they carried traffic,
    so idle veths do not pad every record. A counted set that changes within
    the burst leaves the totals unavailable.
    """
    # A failed read lists nothing; it is a missing observation, not a change.
    counted = {
        tuple(sorted(i["interface"] for i in s["interfaces"] if i["counted"]))
        for s in samples
        if s["interfaces"]
    }
    issues = {issue for s in samples for issue in s["issues"]}
    if len(counted) > 1:
        issues.add("Counted interfaces changed during the sample")
    result: dict[str, Any] = {"accounting_basis": BASIS}
    for direction, _ in _DIRECTIONS:
        key = f"{direction}_mbps"
        result[key] = stats([s[key] for s in samples] if len(counted) <= 1 else [])
    first = {i["interface"]: i for s in reversed(samples) for i in s["interfaces"]}
    result["interfaces"] = []
    for name, descriptor in sorted(first.items()):
        row = {k: descriptor[k] for k in ("interface", "name", "counted")}
        for direction, _ in _DIRECTIONS:
            key = f"{direction}_mbps"
            row[key] = stats(
                [
                    i[key]
                    for s in samples
                    for i in s["interfaces"]
                    if i["interface"] == name
                ]
            )
        if row["counted"] or row["in_mbps"]["max"] or row["out_mbps"]["max"]:
            result["interfaces"].append(row)
    if issues:
        result["issues"] = sorted(issues)
    return result
