"""Hardware sensors (temperatures, fans, power, voltage) from Linux hwmon sysfs.

Every file read here is world-readable, so the unprivileged dashboard does this itself;
the root collectors keep only what needs root (IPMI, RAPL energy counters, SMART).
This replaces Glances' sensors plugin. Glances is psutil underneath, and psutil:

- drops a chip's fans when its attributes live under ``hwmonN/device/`` (old drivers
  such as f71882fg) as soon as any other chip has a fan in ``hwmonN/``;
- has no power readings at all;
- has no fault or enable checks, so a disconnected input shows as -128 °C.

Rows keep Glances' JSON shape (``type``, ``label``, ``value``, ``unit``, ``warning``,
``critical``), so the frontend's existing ``/api/4/sensors`` path, the Lua
backend (which emits the same shape) and the history recorder all read one format.

Temperature labels reproduce Glances' naming exactly (``f71889ed 0``, ``Core 0``,
``Package id 0``, a duplicate label gets `` 1``, `` 2``...), because older history
records use them. Fans also carry an ``id`` from their physical device and channel:
readable labels may move when a device disappears, but rules and alarms must not.
Power from drivers whose meaning is known gets a readable name (e.g.
``fam15h_power`` is ``CPU (est.)``).

Pass a fake tree as ``root`` / ``thermal_root`` in tests.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

HWMON_ROOT: Final[str] = "/sys/class/hwmon"
THERMAL_ROOT: Final[str] = "/sys/class/thermal"

TEMP: Final[str] = "temperature_core"  # Glances' type names, kept for the frontend
FAN: Final[str] = "fan_speed"
POWER: Final[str] = "power"
VOLTAGE: Final[str] = "voltage"

# A reading outside this range is a disconnected or faulty input (nct6775 AUXTIN pins
# read -128 or 127.5, some chips 255), never a real component temperature.
TEMP_PLAUSIBLE: Final[tuple[float, float]] = (-40.0, 200.0)

# Power drivers whose meaning is known. `total` = the whole machine's draw (the power
# bar shows the parts against it); everything else is one part of the machine.
POWER_DRIVERS: Final[dict[str, dict[str, Any]]] = {
    # AMD family 15h/16h: the CPU's own estimate of processor power (APM), not a
    # measurement. Its power1_crit is the TDP.
    "fam15h_power": {"label": "CPU (est.)", "total": False},
    # The ACPI power meter on servers measures what the box draws from the wall.
    "acpi_power_meter": {"label": "System (ACPI)", "total": True},
    # amdgpu board power; NVIDIA cards come from nvidia-smi instead (no hwmon).
    "amdgpu": {"label": "GPU (amdgpu)", "total": False},
}

_NUMBERED: Final[re.Pattern[str]] = re.compile(r"^(temp|fan|power|in)(\d+)_")


def _read(path: Path) -> str | None:
    """A sysfs attribute, stripped, or None when it cannot be read. Reads fail per
    attribute for ordinary reasons (-ENODATA on a sleeping GPU, -EIO on an absent
    input, -EPERM), and one bad file must never cost the rest of the scan."""
    try:
        return path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _number(path: Path, scale: float) -> float | None:
    """A numeric attribute divided by `scale`, or None when missing or not a number."""
    text: str | None = _read(path)
    if text is None:
        return None
    try:
        return float(text) / scale
    except ValueError:
        return None


def _round1(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def _chip_name(hwmon_dir: Path) -> str | None:
    """The chip's ``name``: in the hwmon directory, or for old drivers under device/."""
    return _read(hwmon_dir / "name") or _read(hwmon_dir / "device" / "name")


def _is_power_supply(hwmon_dir: Path) -> bool:
    """Batteries, chargers, USB-C ports and wireless-mouse batteries register hwmons
    too. Their "power" is a charge rate and they come and go, so fans and power skip
    them (temperatures keep them, as Glances did, for unchanged names)."""
    subsystem: Path = hwmon_dir / "device" / "subsystem"
    try:
        return os.path.basename(os.readlink(subsystem)) == "power_supply"
    except OSError:
        return False


def _attr_dirs(root: Path) -> list[Path]:
    """Every hwmon directory and its device/ subdirectory, in sorted order."""
    dirs: list[Path] = []
    hwmon: Path
    for hwmon in sorted(root.glob("hwmon*"), key=lambda p: str(p)):
        dirs.append(hwmon)
        if (hwmon / "device").is_dir():
            dirs.append(hwmon / "device")
    return dirs


def _numbered(attr_dir: Path, kind: str) -> list[int]:
    """The sensor numbers N with any ``<kind>N_*`` file in `attr_dir`, ascending."""
    found: set[int] = set()
    entry: str
    try:
        entries: list[str] = os.listdir(attr_dir)
    except OSError:
        return []
    for entry in entries:
        m: re.Match[str] | None = _NUMBERED.match(entry)
        if m and m.group(1) == kind:
            found.add(int(m.group(2)))
    return sorted(found)


# ---- temperatures ----------------------------------------------------------------


def _glances_label(
    chip: str, index: int, label: str, taken: list[str], counter: list[int]
) -> str:
    """Glances' naming rule (glances/plugins/sensors, update()): no kernel label is
    ``"<chip> <index within the chip>"``; a label already used anywhere earlier is
    ``"<label> <n>"`` with n counting from 1 per chip; otherwise the label itself."""
    if label == "":
        return f"{chip} {index}"
    if label in taken:
        name: str = f"{label} {counter[0]}"
        counter[0] += 1
        return name
    return label


def _temperatures(root: Path, thermal_root: Path) -> list[dict[str, Any]]:
    """Temperatures in psutil's order and Glances' names, then without junk inputs.

    psutil walks every ``temp*_*`` base under hwmonN/ and hwmonN/device/, sorted as
    path strings (so hwmon10 sorts before hwmon2 and temp10 before temp2), skips a
    base whose ``_input`` or chip ``name`` cannot be read, and groups by chip name in
    order of first appearance (two chips with the same name become one list). The
    names are assigned on that full list; junk inputs are dropped only afterwards,
    so dropping one never renames the sensors after it."""
    bases: list[tuple[str, Path, int]] = []
    attr_dir: Path
    for attr_dir in _attr_dirs(root):
        n: int
        for n in _numbered(attr_dir, "temp"):
            bases.append((f"{attr_dir}/temp{n}", attr_dir, n))
    bases.sort(key=lambda b: b[0])

    chips: dict[str, list[dict[str, Any]]] = {}
    for _, attr_dir, n in bases:
        value: float | None = _number(attr_dir / f"temp{n}_input", 1000)
        chip: str | None = _read(attr_dir / "name")
        if value is None or chip is None:
            continue
        chips.setdefault(chip, []).append(
            {
                "kernel_label": _read(attr_dir / f"temp{n}_label") or "",
                "id": _channel_id(
                    attr_dir.parent if attr_dir.name == "device" else attr_dir,
                    chip,
                    f"temp{n}",
                ),
                "value": value,
                "warning": _number(attr_dir / f"temp{n}_max", 1000),
                "critical": _number(attr_dir / f"temp{n}_crit", 1000),
                "junk": _read(attr_dir / f"temp{n}_fault") == "1"
                or _read(attr_dir / f"temp{n}_enable") == "0",
            }
        )
    if not bases:
        # psutil's fallback for boxes with no hwmon temperatures at all (older ARM
        # kernels, some VMs): thermal zones, named by their type.
        chips = _thermal_zones(thermal_root)

    rows: list[dict[str, Any]] = []
    taken: list[str] = []
    readings: list[dict[str, Any]]
    for chip, readings in chips.items():
        counter: list[int] = [1]
        index: int
        reading: dict[str, Any]
        for index, reading in enumerate(readings):
            label: str = _glances_label(
                chip, index, reading["kernel_label"], taken, counter
            )
            taken.append(label)
            low, high = TEMP_PLAUSIBLE
            if reading["junk"] or not low <= reading["value"] <= high:
                continue
            warning: float | None = reading["warning"]
            critical: float | None = reading["critical"]
            # BIOS-set limits can be backwards (Fintek: max 85, crit 80).
            if warning is not None and critical is not None and warning > critical:
                warning, critical = critical, warning
            rows.append(
                {
                    "type": TEMP,
                    "label": label,
                    "id": reading.get("id"),
                    "value": round(reading["value"], 1),
                    "unit": "C",
                    "warning": warning,
                    "critical": critical,
                    "chip": chip,
                }
            )
    # Glances sorted its output by natural_keys(label); keep its order too.
    rows.sort(key=lambda r: _natural_keys(r["label"]))
    return rows


def _natural_keys(text: str) -> list[Any]:
    """glances.globals.natural_keys: "Core 10" after "Core 9"."""
    return [int(c) if c.isdigit() else c for c in re.split(r"(\d+)", text)]


def _thermal_zones(thermal_root: Path) -> dict[str, list[dict[str, Any]]]:
    """psutil's thermal-zone fallback: one reading per zone, chip = the zone's type,
    limits from its ``hot`` / ``critical`` trip points."""
    chips: dict[str, list[dict[str, Any]]] = {}
    zone: Path
    for zone in sorted(thermal_root.glob("thermal_zone*"), key=lambda p: str(p)):
        value: float | None = _number(zone / "temp", 1000)
        chip: str | None = _read(zone / "type")
        if value is None or chip is None:
            continue
        trips: dict[str, float | None] = {}
        trip: Path
        for trip in sorted(zone.glob("trip_point_*_type")):
            kind: str | None = _read(trip)
            if kind in ("hot", "critical") and kind not in trips:
                trips[kind] = _number(
                    trip.with_name(trip.name.replace("_type", "_temp")), 1000
                )
        chips.setdefault(chip, []).append(
            {
                "kernel_label": "",
                "value": value,
                "warning": trips.get("hot"),
                "critical": trips.get("critical"),
                "junk": False,
            }
        )
    return chips


# ---- fans and power ------------------------------------------------------------


def _unique(label: str, taken: set[str]) -> str:
    """`label`, or `label 2`, `label 3`... when two chips would give the same name."""
    name: str = label
    n: int = 2
    while name in taken:
        name = f"{label} {n}"
        n += 1
    taken.add(name)
    return name


def _device_key(hwmon: Path) -> tuple[str, str]:
    try:
        device: str = os.path.realpath(hwmon / "device", strict=True)
    except OSError:
        device = ""
    return (device, str(hwmon))


def _physical_device_path(device: Path, depth: int = 0) -> str | None:
    """A sysfs topology path without probe counters, or None if it is ambiguous.

    I2C mux channel links carry physical topology; logical bus numbers do not.
    USB root hub versions distinguish the USB2/USB3 buses of one controller,
    while ports and interfaces distinguish their children. HID's final suffix
    is an allocation counter, not a device identity.
    """
    if device.name == "devices":
        return ""
    if device.parent == device or depth > 64:
        return None
    name: str = device.name
    parent: Path = device.parent
    if re.fullmatch(r"i2c-\d+", name):
        mux_link: Path = device / "mux_device"
        if mux_link.is_symlink():
            try:
                parent = mux_link.resolve(strict=True)
                channels: list[str] = [
                    link.name
                    for link in parent.glob("channel-*")
                    if re.fullmatch(r"channel-\d+", link.name)
                    and link.resolve(strict=True) == device
                ]
            except (OSError, RuntimeError):
                return None
            if len(channels) != 1:
                return None
            name = channels[0]
        else:
            adapter: str | None = _read(device / "name")
            if (
                not adapter
                or re.search(r"\bi2c-\d+\b", adapter)
                or any(
                    sibling != device and _read(sibling / "name") == adapter
                    for sibling in parent.glob("i2c-*")
                )
            ):
                return None
            name = "i2c-" + quote(adapter, safe="-_.")
    elif re.fullmatch(r"\d+-[0-9a-fA-F]{4}", name) and re.fullmatch(
        r"i2c-\d+", parent.name
    ):
        name = "address-" + name.split("-", 1)[1].lower()
    elif re.fullmatch(r"usb\d+", name):
        version: str | None = _read(device / "version")
        if not version:
            return None
        name = "usb" + quote(version, safe=".")
    elif re.fullmatch(r"\d+-\d+(?:\.\d+)*(?::\d+\.\d+)?", name) and any(
        re.fullmatch(r"usb\d+", ancestor.name) for ancestor in device.parents
    ):
        name = "port-" + name.split("-", 1)[1]
    elif re.fullmatch(
        r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\.[0-9a-fA-F]+", name
    ):
        name = name.rsplit(".", 1)[0].lower()
    prefix: str | None = _physical_device_path(parent, depth + 1)
    return f"{prefix}/{name}".lstrip("/") if prefix is not None else None


def _channel_id(hwmon: Path, chip: str, channel: str) -> str | None:
    """A physical device and channel, independent of the hwmon probe number.

    Most drivers expose device/; others put the class symlink directly below
    the physical device. Without either path, do not invent a stable identity.
    """
    try:
        device: Path = (hwmon / "device").resolve(strict=True)
    except (OSError, RuntimeError):
        try:
            device = hwmon.resolve()
        except (OSError, RuntimeError):
            return None
    path: str = re.sub(r"/hwmon/hwmon\d+(?:/device)?$", "", str(device))
    if re.search(r"/hwmon\d+(?:/device)?$", path):
        return None
    physical: str | None = _physical_device_path(Path(path))
    return f"@{physical}/{chip}/{channel}" if physical else None


def _fan_id(hwmon: Path, chip: str, channel: int) -> str | None:
    return _channel_id(hwmon, chip, f"fan{channel}")


# amdgpu on an APU reports the whole package (CPU + GPU) as slowPPT / fastPPT: the
# same power twice over two windows, and not the GPU's.
APU_PPT: Final[dict[str, str | None]] = {
    "slowPPT": "CPU (APU package)",
    "fastPPT": None,
}


def _fans_and_power(root: Path) -> list[dict[str, Any]]:
    """Every fan and power reading of every chip that is not a power supply.

    For each hwmon directory the attributes are read from the directory itself, or
    from device/ when the driver puts them there; a chip is read once either way."""
    rows: list[dict[str, Any]] = []
    taken: set[str] = set()
    hwmon: Path
    # By the device each hwmon belongs to, not hwmonN: N is probe order and can
    # change between boots, which would swap "CPU Fan" and "CPU Fan 2".
    for hwmon in sorted(root.glob("hwmon*"), key=_device_key):
        chip: str | None = _chip_name(hwmon)
        if chip is None or _is_power_supply(hwmon):
            continue
        attr_dir: Path
        for attr_dir in (hwmon, hwmon / "device"):
            fans: list[int] = _numbered(attr_dir, "fan")
            powers: list[int] = _numbered(attr_dir, "power")
            if not fans and not powers:
                continue
            n: int
            for n in fans:
                rpm: float | None = _number(attr_dir / f"fan{n}_input", 1)
                own: str | None = _read(attr_dir / f"fan{n}_label")
                # Take the name even when the fan cannot be read now, so a twin
                # fan never inherits it (and with it the rule, alarm key and since).
                fan_label: str = _unique(own or f"{chip} fan{n}", taken)
                if rpm is None:
                    continue
                rows.append(
                    {
                        "type": FAN,
                        "label": fan_label,
                        "id": _fan_id(hwmon, chip, n),
                        "value": rpm,
                        "unit": "R",
                        "warning": None,
                        "critical": None,
                        "chip": chip,
                    }
                )
            for n in powers:
                # µW. Some drivers (older amdgpu, acpi_power_meter) only average.
                watts: float | None = _number(attr_dir / f"power{n}_input", 1e6)
                if watts is None:
                    watts = _number(attr_dir / f"power{n}_average", 1e6)
                if watts is None:
                    continue
                known: dict[str, Any] = POWER_DRIVERS.get(chip, {})
                own = _read(attr_dir / f"power{n}_label")
                if chip == "amdgpu" and own in APU_PPT:
                    if APU_PPT[own] is None:
                        continue
                    known = {"label": APU_PPT[own], "total": False}
                label: str = known.get("label") or own or f"{chip} power{n}"
                rows.append(
                    {
                        "type": POWER,
                        "label": _unique(label, taken),
                        "id": _channel_id(hwmon, chip, f"power{n}"),
                        "value": round(watts, 1),
                        "unit": "W",
                        "warning": None,
                        "critical": _round1(_number(attr_dir / f"power{n}_crit", 1e6)),
                        "total": bool(known.get("total", False)),
                        "chip": chip,
                    }
                )
            break  # read from the first directory that has them
    return rows


def _voltages(root: Path) -> list[dict[str, Any]]:
    """Read millivolt inputs, including battery and USB-C power-supply hwmons.

    A motherboard input can be a raw divider-pin voltage. Preserve the driver's
    label or chip/channel name; never infer a rail or apply invented scaling.
    """
    rows: list[dict[str, Any]] = []
    taken: set[str] = set()
    for hwmon in sorted(root.glob("hwmon*"), key=_device_key):
        chip = _chip_name(hwmon)
        if chip is None:
            continue
        seen: set[int] = set()
        for attr_dir in (hwmon, hwmon / "device"):
            for n in _numbered(attr_dir, "in"):
                if n in seen or not (attr_dir / f"in{n}_input").exists():
                    continue
                seen.add(n)
                value = _number(attr_dir / f"in{n}_input", 1000)
                if (
                    value is not None
                    and not math.isfinite(value)
                    or _read(attr_dir / f"in{n}_fault") == "1"
                    or _read(attr_dir / f"in{n}_enable") == "0"
                ):
                    value = None
                label = _read(attr_dir / f"in{n}_label") or f"{chip} in{n}"
                rows.append(
                    {
                        "type": VOLTAGE,
                        "label": _unique(label, taken),
                        "id": _channel_id(hwmon, chip, f"in{n}"),
                        "value": value,
                        "unit": "V",
                        "warning": None,
                        "critical": None,
                        "chip": chip,
                    }
                )
    return rows


def read_sensors(
    root: str | Path = HWMON_ROOT, thermal_root: str | Path = THERMAL_ROOT
) -> list[dict[str, Any]]:
    """All temperature, fan, power and voltage rows. Never raises for a bad sensor; an
    unreadable root gives an empty list."""
    return (
        _temperatures(Path(root), Path(thermal_root))
        + _fans_and_power(Path(root))
        + _voltages(Path(root))
    )


# ---- fan rules -------------------------------------------------------------------

FAN_DEFAULT: Final[dict[str, Any]] = {
    "min_rpm": None,  # alarm (or note) when the fan reads below this
    "on_low": "alarm",  # "alarm" or "note"
    "hide_if_zero": True,  # unused headers read 0 RPM; a fan with a min_rpm is never hidden
}


def fan_status(
    rows: list[dict[str, Any]],
    config: Any,
    spun: set[str] | frozenset[str] = frozenset(),
    aliases: dict[str, str] | None = None,
    known: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str]]:
    """Evaluate each fan once: shown rows, alarm items, notes, checked keys.

    Real hwmon fans use their physical ``id`` as the rule selector and alarm
    identity. A display label can move when another device disappears, so old
    label rules must be updated to an id (or an alias naming that id). Rows from
    backends without an id retain their own label as their identity.

    Rules resolve default, then alias, then selector, for both present and
    missing fans. Missing observations without an explicit rule stay unchecked;
    the alarm tracker retains any earlier finding.
    """
    rules: dict[str, Any] = config if isinstance(config, dict) else {}
    names: dict[str, str] = aliases or {}
    # Old history labels may retain the same alias as the new physical id.
    # Count physical targets, not spelling variants. An alias alone must not
    # turn a legacy ordinal label into a new device binding.
    targets: dict[str, set[str]] = {}
    for raw, alias in names.items():
        if raw.startswith("@"):
            targets.setdefault(alias, set()).add(raw)
    stable_aliases: set[str] = set(targets)
    for raw, alias in names.items():
        if raw.startswith("@"):
            continue
        if alias in stable_aliases:
            targets[alias].update(
                r["id"]
                for r in rows
                if r.get("type") == FAN and r["label"] == raw and r.get("id")
            )
        else:
            targets.setdefault(alias, set()).add(raw)
    raw_of: dict[str, str] = {
        alias: next(iter(ids)) for alias, ids in targets.items() if len(ids) == 1
    }
    default: dict[str, Any] = {**FAN_DEFAULT, **_rule(rules.get("default"))}
    alarms: list[dict[str, Any]] = []
    notes: list[str] = [
        f"fans config {name!r}: min_rpm {_rule(rule)['min_rpm']!r} is not a number"
        for name, rule in rules.items()
        if _rule(rule).get("min_rpm") is not None and _minimum(_rule(rule)) is None
    ]
    checked: list[str] = []
    shown: list[dict[str, Any]] = list(rows)
    present: dict[str, dict[str, Any]] = {}
    legacy: set[str] = set()
    unidentified: set[str] = set()
    row: dict[str, Any]
    for row in rows:
        if row.get("type") != FAN:
            continue
        identity: str | None = row.get("id", row["label"])
        if "id" in row:
            legacy.add(row["label"])
        if identity is None:
            label: str = row["label"]
            unidentified.add(label)
            notes.append(
                f"fan {label}: no stable device identity; current readings are evaluated, but its alarm history cannot be tracked"
            )
            rule: dict[str, Any] = {
                **default,
                **_rule(rules.get(names.get(label))),
                **_rule(rules.get(label)),
            }
            minimum: float | None = _minimum(rule)
            if minimum is not None and row["value"] < minimum:
                text: str = f"fan {names.get(label, label)}: {row['value']:g} RPM, below its {minimum:g} RPM minimum"
                if rule.get("on_low") == "note":
                    notes.append(text)
                else:
                    alarms.append({"text": text})
        else:
            present[identity] = row

    # Canonicalize aliases before visiting missing rules: alias and raw selector
    # are two spellings of one fan, not two independently evaluated rules.
    selectors: dict[str, None] = dict.fromkeys(present)
    configured: set[str] = {raw_of.get(n, n) for n in rules if n != "default"}
    selectors.update(dict.fromkeys(sorted(configured | known)))
    selector: str
    for selector in selectors:
        if selector in unidentified:
            # No stable key can associate this observation with remembered
            # evidence. Report the current threshold above, without clearing it.
            continue
        alias: str | None = names.get(selector)
        rule: dict[str, Any] = {
            **default,
            **(_rule(rules.get(alias)) if raw_of.get(alias) == selector else {}),
            **_rule(rules.get(selector)),
        }
        minimum: float | None = _minimum(rule)
        evaluable: bool = rule.get("min_rpm") is None or minimum is not None
        key: str = f"fan/{selector}"
        row = present.get(selector, {})
        if row:
            if evaluable or rule.get("on_low") == "note":
                checked.append(key)
            value: float = row["value"]
            display: str = alias or names.get(row["label"], row["label"])
            if minimum is not None and value < minimum:
                text: str = (
                    f"fan {display}: {value:g} RPM, below its {minimum:g} RPM minimum"
                )
                if rule.get("on_low") == "note":
                    notes.append(text)
                else:
                    alarms.append({"key": key, "text": text})
            if (
                minimum is None
                and value == 0
                and rule.get("hide_if_zero")
                and selector not in spun
            ):
                shown.remove(row)
            continue

        if selector not in configured:
            # A previously observed default-only fan remains unknown, unless
            # configuration now deliberately disables its alarm.
            if (evaluable and minimum is None) or rule.get("on_low") == "note":
                checked.append(key)
            continue

        # Explicitly configured missing fans still have an evaluable rule. In
        # particular, min_rpm:null and on_low:note deliberately disable alarms.
        if evaluable or rule.get("on_low") == "note":
            checked.append(key)
        if selector in legacy:
            gone: str = f"fans config {selector!r} uses a display name; choose a stable id from /api/4/sensors"
        elif not selector.startswith("@") and any(
            "id" in r for r in rows if r.get("type") == FAN
        ):
            gone = f"fans config names {selector!r}, which cannot identify a physical fan; use a stable id from /api/4/sensors"
        else:
            gone = (
                f"fans config names {alias or selector!r}, which this box does not have"
            )
        if minimum is not None and rule.get("on_low") != "note":
            alarms.append({"key": key, "text": f"{gone} (min_rpm {minimum:g})"})
        else:
            notes.append(gone)
    return shown, alarms, notes, checked


def fan_findings(
    rows: list[dict[str, Any]],
    config: Any,
    spun: set[str] | frozenset[str] = frozenset(),
    aliases: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """The fan status without tracker coverage, for display-only callers."""
    shown, alarms, notes, _ = fan_status(rows, config, spun, aliases)
    return shown, alarms, notes


def _minimum(rule: dict[str, Any]) -> float | None:
    """A rule's ``min_rpm`` when it is a number (not a bool), else None."""
    value: Any = rule.get("min_rpm")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number: float = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def apply_fan_rules(
    rows: list[dict[str, Any]], config: Any
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """``fan_findings`` with the alarms as their text alone."""
    shown: list[dict[str, Any]]
    items: list[dict[str, Any]]
    notes: list[str]
    shown, items, notes = fan_findings(rows, config)
    return shown, [item["text"] for item in items], notes


def _rule(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ---- setup hints -----------------------------------------------------------------

# A graphics card's own fan says nothing about the board's Super I/O driver.
GPU_FAN_CHIPS: Final[frozenset[str]] = frozenset({"nouveau", "amdgpu", "radeon"})

DESKTOP_CHASSIS: Final[frozenset[str]] = frozenset(
    {"3", "4", "5", "6", "7", "13", "15", "16"}  # SMBIOS desktop/tower/AIO/mini types
)


def setup_notes(
    rows: list[dict[str, Any]],
    dmi_root: str | Path = "/sys/class/dmi/id",
    cpuinfo: str | Path = "/proc/cpuinfo",
) -> list[str]:
    """Hints for a box whose sensors are missing for a fixable reason: a virtual
    machine (no hardware sensors, nothing to fix), or a desktop board with no fan
    readings, which almost always means its Super I/O driver is not loaded."""
    flags: str = _read(Path(cpuinfo)) or ""
    if re.search(r"^flags\s*:.*\bhypervisor\b", flags, re.MULTILINE):
        return [] if rows else ["virtual machine: no hardware sensors to read"]
    chassis: str | None = _read(Path(dmi_root) / "chassis_type")
    board_fan: bool = any(
        r.get("type") == FAN and r.get("chip") not in GPU_FAN_CHIPS for r in rows
    )
    if chassis in DESKTOP_CHASSIS and not board_fan:
        return [
            "no fan sensors: on a desktop board this usually means the Super I/O "
            "driver is not loaded; run `sudo sensors-detect`, then load the module it "
            "names and add it to /etc/modules-load.d/"
        ]
    return []
