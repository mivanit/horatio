"""Source-qualified sensor readings shared by APIs, recording and presentation.

Labels never identify a reading. Power meters are observations, not additive
components: neither a component sum nor a residual is a measured machine total.
This module does no I/O and never changes retained history.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any

TOTAL_NAME = re.compile(
    r"^(?:(?:Pwr|Power)[ _]?Consumption|Sys(?:tem)?[ _]?Power|Total[ _]?Power|Power[ _]?Meter|System \(ACPI\))$",
    re.I,
)
PSU_INPUT = re.compile(r"^(?:ps|psu|pws)[ _]?\d+.*\binput[ _]+power\b", re.I)


def number(value: Any) -> float | None:
    """Finite metric value, or None for unavailable, bool, and nonnumeric input.
    Never raises: an int too large for a float (JSON allows any length) is None."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def reading(
    source: str,
    metric: str,
    locator: Any,
    label: str,
    value: Any,
    unit: str,
    *,
    scope: str = "source",
    boot: str = "",
    channel: str = "",
    **details: Any,
) -> dict[str, Any]:
    identity = ["sensor-v1", source, metric, locator, channel, unit]
    if scope == "boot":
        identity.append(boot)
    value = number(value)
    if value is not None and metric in ("fans", "power") and value < 0:
        value = None
    return {
        "id": json.dumps(identity, separators=(",", ":")),
        "source": source,
        "metric": metric,
        "label": label,
        "value": value,
        "unit": unit,
        "identity_scope": scope,
        **details,
    }


def hwmon(row: dict[str, Any], boot: str) -> dict[str, Any] | None:
    kind = row.get("type")
    if kind not in ("temperature_core", "fan_speed", "power", "voltage"):
        return None
    metric, unit = {
        "temperature_core": ("temps", "C"),
        "fan_speed": ("fans", "RPM"),
        "power": ("power", "W"),
        "voltage": ("voltage", "V"),
    }[kind]
    label = str(row.get("label", "Unknown"))
    identity = row.get("id")
    return reading(
        "hwmon",
        metric,
        identity or label,
        label,
        row.get("value"),
        unit,
        scope="source"
        if identity
        else "observation"
        if metric == "voltage"
        else "boot",
        boot=boot,
        selector=identity or label,
        warning=row.get("warning"),
        critical=row.get("critical"),
        kind="cpu_core"
        if metric == "temps" and re.fullmatch(r"Core \d+( \d+)?", label)
        else "sensor",
        role="total" if metric == "power" and row.get("total") is True else "reading",
    )


def collector(snapshot: dict[str, Any], boot: str) -> list[dict[str, Any]]:
    if snapshot.get("status") != "ok":
        return []
    rows = []
    for metric, unit, table in (
        ("temps", "C", "temperature"),
        ("fans", "RPM", "fan"),
        ("power", "W", "current"),
        ("voltage", "V", "voltage"),
    ):
        for row in snapshot.get(metric) or []:
            if not isinstance(row, dict):
                continue
            label = str(row.get("label") or row.get("name") or "Unknown")
            source = "rapl" if row.get("entity") == "rapl" else "bmc"
            if source == "bmc" and snapshot.get(f"{table}_status") in (
                "disabled",
                "unavailable",
            ):
                continue
            if metric == "power" and not (
                row.get("unit") == "W"
                or ("unit" not in row and str(row.get("reading", "")).endswith("Watts"))
            ):
                continue
            identity = row.get("id") or [row.get("name") or label, row.get("entity")]
            role = "reading"
            if metric == "power":
                if row.get("psu_input") or PSU_INPUT.search(label):
                    role = "psu_input"
                elif row.get("total") is True or (
                    "total" not in row
                    and source == "bmc"
                    and TOTAL_NAME.fullmatch(str(row.get("name") or label))
                ):
                    role = "total"
            rows.append(
                reading(
                    source,
                    metric,
                    identity,
                    label,
                    # A failed voltage capture's values are partial; one odd
                    # line in a fan/temp/current table costs only that line.
                    None
                    if metric == "voltage"
                    and source == "bmc"
                    and snapshot.get("voltage_status") == "error"
                    else row.get("value"),
                    unit,
                    scope="observation"
                    if metric == "voltage" and not row.get("id")
                    else (
                        "boot"
                        if source == "rapl" or not row.get("entity")
                        else "source"
                    ),
                    boot=boot,
                    role=role,
                    **(
                        {"selector": row.get("id") or label}
                        if metric == "voltage"
                        else {}
                    ),
                    kind="discrete"
                    if metric == "voltage" and row.get("kind") == "discrete"
                    else "sensor",
                    observed_at=snapshot.get(f"{table}_observed_at", snapshot.get("ts"))
                    if source == "bmc"
                    else snapshot.get("ts"),
                    **(
                        {"retained": snapshot.get(f"{table}_polled") is False}
                        if source == "bmc"
                        else {}
                    ),
                )
            )
    return rows


def gpu(
    stats: list[dict[str, Any]],
    boot: str,
    source: str = "nvidia",
    snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    rows = []
    limits = (
        {
            g.get("index"): g.get("limits", {})
            for g in (snapshot or {}).get("gpus") or []
            if isinstance(g, dict)
        }
        if (snapshot or {}).get("status") == "ok"
        else {}
    )
    for row in stats:
        index = row.get("index")
        if index is None:
            continue
        identity = row.get("uuid")
        for field, metric, channel, label, unit in (
            ("temperature", "temps", "core", f"GPU {index}", "C"),
            ("temperature_memory", "temps", "memory", f"GPU {index} mem", "C"),
            ("fan_percent", "fans", "fan", f"GPU {index} fan", "%"),
            ("power_draw", "power", "board", f"GPU {index}", "W"),
        ):
            if field not in row or (row[field] is None and channel != "core"):
                continue
            limit = limits.get(index, {})
            default_warning, default_critical = (
                (85, 95)
                if "P40" in str(row.get("name", "")) and channel == "core"
                else (80, 90)
            )
            warning = number(
                limit.get("mem_max_op" if channel == "memory" else "max_op")
            )
            critical = number(
                limit.get("mem_max_op" if channel == "memory" else "slowdown")
            )
            if channel == "memory" and warning is not None:
                warning -= 3
            rows.append(
                reading(
                    source,
                    metric,
                    identity or index,
                    label,
                    row[field],
                    unit,
                    scope="hardware" if identity else "boot",
                    boot=boot,
                    channel=channel,
                    gpu_index=index,
                    role="reading",
                    kind="gpu_" + channel,
                    warning=(default_warning if warning is None else warning)
                    if metric == "temps"
                    else None,
                    critical=(default_critical if critical is None else critical)
                    if metric == "temps"
                    else None,
                )
            )
    return rows


def drives(rows: list[dict[str, Any]], boot: str) -> list[dict[str, Any]]:
    """Current SMART temperatures from storage.physical_rows' accepted joins."""
    return [
        reading(
            "smart",
            "temps",
            d["id"],
            d["device"],
            d.get("temperature_c"),
            "C",
            scope=d["identity_scope"],
            boot=boot,
            warning=d.get("drive_trip_c", 55) - 5
            if number(d.get("drive_trip_c", 55)) is not None
            else 50,
            critical=d.get("drive_trip_c") or 60,
            observed_at=d.get("smart_observed_at") or d.get("observed_at"),
            kind="drive",
        )
        for d in rows
        if d.get("health_status") == "ok"
        and not d.get("standby")
        and not d.get("smart_retained")
        and not d.get("collector_only")
        and d.get("device")
        and d.get("temperature_c") is not None
    ]


def power_total(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    totals = [
        r
        for r in rows
        if r.get("role") == "total" and number(r.get("value")) is not None
    ]
    return (
        min(totals, key=lambda r: (r.get("source") != "bmc", r["id"]))
        if totals
        else None
    )


def record(rows: list[dict[str, Any]], capture: str) -> dict[str, Any]:
    """One value per ID plus descriptors. Ambiguous duplicate IDs never overwrite.

    Unknown duplicate channels are observation-scoped rather than assigned a
    fictional persistent order. Source-qualified maps coexist with legacy files.
    """
    result: dict[str, Any] = {"sensor_schema": 1, "sensor_meta": {}}
    counts = Counter(r["id"] for r in rows)
    normalized = []
    for index, original in enumerate(rows):
        row = dict(original)
        # Unknown voltage channels stay visible live, but a display-name/index
        # fallback cannot safely connect them across inventory changes. Status
        # flags never carry a number: in history they would only cost space.
        if row["metric"] == "voltage" and (
            row.get("identity_scope") == "observation"
            or counts[row["id"]] > 1
            or row.get("kind") == "discrete"
        ):
            continue
        if counts[row["id"]] > 1:
            row.update(
                id=json.dumps([row["id"], capture, index]), identity_scope="observation"
            )
        key, metric = row["id"], row["metric"]
        result.setdefault(metric, {})[key] = row["value"]
        result["sensor_meta"].setdefault(metric, {})[key] = {
            k: v for k, v in row.items() if k not in ("id", "metric", "value")
        }
        normalized.append(row)
    power = [r for r in normalized if r["metric"] == "power"]
    total = power_total(power)
    result["power_totals"] = [r["id"] for r in power if r.get("role") == "total"]
    if total:
        result["power_total"] = total["id"]
    return result
