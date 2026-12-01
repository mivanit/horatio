"""The plain-text views: /text and its renderers, /help, and /tui.py.

May import: core, services, plugincards, history.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import socket
import statistics
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Final, Literal, NamedTuple, TypeAlias

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from horatio import core, history, measurements, plugincards, services

router: APIRouter = APIRouter()


# ── Console text view (/text) ────────────────────────────────────────────────
# A curl-able rendering of the history file: the latest record as a snapshot
# and/or a downsampled table of recent records. "ascii" is plain 7-bit text;
# "unicode" adds block bars and sparklines.

TEXT_BAR_WIDTH: Final[int] = 20
# Default report width. The server can't see the client's terminal, so callers
# pass ?width=$COLUMNS; at TEXT_TWO_COLUMN_WIDTH or wider the default view puts
# the snapshot and the history side by side.
TEXT_WIDTH: Final[int] = 80
TEXT_MIN_WIDTH: Final[int] = 60
TEXT_TWO_COLUMN_WIDTH: Final[int] = 160
_SPARK_CHARS: Final[str] = "▁▂▃▄▅▆▇█"
_SPARK_ASCII: Final[str] = "_-#"
# The frontend's metric colours (static/style.css variables, as mapped in
# static/config.js), drawn with 24-bit ANSI escapes when colour is on.
TEXT_COLORS: Final[dict[str, str]] = {
    "cpu": "#3b82f6",  # --color-accent
    "cpu_cores": "#14b8a6",  # --color-cpu-cores
    "memory": "#059669",  # darker than the dashboard's --color-success, for contrast with ok
    "swap": "#a855f7",  # --color-swap
    "gpu": "#8b5cf6",  # --color-gpu
    "drive": "#84cc16",  # --color-read (drive usage card)
    "load": "#f59e0b",  # --color-warning (1-minute load)
    "net_in": "#06b6d4",  # --color-download
    "net_out": "#f97316",  # --color-upload
    "read": "#84cc16",  # --color-read
    "write": "#ef4444",  # --color-write
    "temp": "#f59e0b",  # --color-warning
    "ping": "#f59e0b",  # --color-ping-0
    "error": "#ef4444",  # --color-error
    "warning": "#f59e0b",  # --color-warning (the orange-card threshold)
    "ok": "#10b981",  # --color-success
    "temp_mid": "#eab308",  # --color-temp-mid
    "gpu_mem": "#ec4899",  # --color-gpu-mem
    "load_5m": "#eab308",  # --color-load-5m
    "load_15m": "#ca8a04",  # --color-load-15m
    "ping_0": "#f59e0b",  # --color-ping-0
    "ping_1": "#8b5cf6",  # --color-ping-1
    "ping_2": "#06b6d4",  # --color-ping-2
    "title": "#f0f0f0",  # --text-primary
    "muted": "#808080",
    "stat_min": "#6b7280",  # min / mean / max columns, darker for the smaller
    "stat_mean": "#a3a3a3",
}


def _ansi_256(r: int, g: int, b: int) -> int:
    """Nearest xterm-256 colour: the grey ramp for near-greys, else the 6x6x6 cube."""
    if max(r, g, b) - min(r, g, b) < 16:
        return 232 + min(23, round((r + g + b) / 3 / 255 * 23))
    return 16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5)


_ANSI_16: Final[list[tuple[int, int, int]]] = [
    (0, 0, 0),
    (205, 49, 49),
    (13, 188, 121),
    (229, 229, 16),
    (36, 114, 200),
    (188, 63, 188),
    (17, 168, 205),
    (229, 229, 229),
]


def _ansi_16(r: int, g: int, b: int) -> int:
    """Nearest of the 8 base colours (30-37), bright (90-97) when it's light."""
    i: int = min(
        range(8),
        key=lambda k: sum((a - c) ** 2 for a, c in zip((r, g, b), _ANSI_16[k])),
    )
    return (90 if max(r, g, b) > 191 else 30) + i


ColorDepth: TypeAlias = bool | Literal["24", "256", "16"]


def _paint(text: str, key: str, on: ColorDepth) -> str:
    """Colour `text` with TEXT_COLORS[key]. `on` is the colour depth: False for
    none, True or "24" for 24-bit, "256" or "16" for older terminals."""
    if not on or not text:
        return text
    h: str = TEXT_COLORS[key].lstrip("#")
    r: int
    g: int
    b: int
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    bold: str = "1;" if key == "title" else ""
    if on == "256":
        return f"\033[{bold}38;5;{_ansi_256(r, g, b)}m{text}\033[0m"
    if on == "16":
        return f"\033[{bold}{_ansi_16(r, g, b)}m{text}\033[0m"
    return f"\033[{bold}38;2;{r};{g};{b}m{text}\033[0m"


def _fmt(value: object, spec: str = ".1f", none: str = "-") -> str:
    v: float | None = core._num(value)
    return none if v is None else format(v, spec)


def _bar(
    percent: object,
    unicode: bool,
    key: str = "cpu",
    color: ColorDepth = False,
    width: int = TEXT_BAR_WIDTH,
) -> str:
    p: float | None = core._num(percent)
    filled: int = 0 if p is None else round(max(0.0, min(p, 100.0)) / 100 * width)
    if unicode:
        return _paint("█" * filled, key, color) + _paint(
            "░" * (width - filled), "muted", color
        )
    return "[" + _paint("#" * filled, key, color) + " " * (width - filled) + "]"


def _range_bar(
    lo: object,
    mid: object,
    hi: object,
    unicode: bool,
    key: str,
    color: ColorDepth,
    width: int = TEXT_BAR_WIDTH,
) -> str:
    """A 0-100 track with min..max filled and the median marked."""
    vals: list[float] = [
        v for v in (core._num(lo), core._num(mid), core._num(hi)) if v is not None
    ]
    if len(vals) < 3:
        return _bar(None, unicode, key, color, width)
    a: int
    m: int
    b: int
    a, m, b = (round(max(0.0, min(v, 100.0)) / 100 * (width - 1)) for v in vals)
    track: str
    span: str
    mark: str
    track, span, mark = ("░", "▬", "◆") if unicode else (" ", "-", "|")
    cells: list[str] = []
    i: int
    for i in range(width):
        if i == m:
            cells.append(_paint(mark, key, color))
        elif a <= i <= b:
            cells.append(_paint(span, key, color))
        else:
            cells.append(_paint(track, "muted", color))
    body: str = "".join(cells)
    return body if unicode else f"[{body}]"


def _sparkline(
    values: list[float | None],
    chars: str = _SPARK_CHARS,
    lo: float | None = None,
    hi: float | None = None,
) -> str:
    """One character per value on the scale lo..hi (default: the data's own
    min..max); values outside it are clamped."""
    nums: list[float] = [v for v in values if v is not None]
    if not nums:
        return ""
    lo = min(nums) if lo is None else lo
    hi = max(nums) if hi is None else hi
    span: float = (hi - lo) or 1.0
    top: int = len(chars) - 1
    return "".join(
        " " if v is None else chars[round(max(0.0, min(1.0, (v - lo) / span)) * top)]
        for v in values
    )


class _HistRow(NamedTuple):
    """One history metric: its sparkline row, table column and stats."""

    slot: str  # the _render_latest line it sits beside in two-column mode
    name: str
    values: list[float | None]  # per record (the record's average)
    spec: str  # number format
    key: str  # TEXT_COLORS key
    threshold: object  # orange-card threshold, or None
    scale: Literal["pct", "zero", "load", "temp"]
    lows: list[float | None] | None = None  # per-record burst minimum, when kept
    peaks: list[float | None] | None = None  # per-record burst maximum, when kept

    def bounds(self: _HistRow) -> tuple[float, float]:
        """The sparkline scale: fixed for percentages, from 0 for rates, so a
        72-74% memory wobble doesn't fill the whole height."""
        # Scale to the averages actually drawn, not burst peaks: one 60 MB/s
        # spike would otherwise flatten every other column.
        top: float = max([v for v in self.values if v is not None], default=0.0)
        if self.scale == "pct":
            return 0.0, 100.0
        if self.scale == "load":
            return 0.0, max(float(os.cpu_count() or 1), top)
        if self.scale == "temp":
            thr: float = _default_temp_limit(self.threshold)
            return min(20.0, thr - 10), max(thr + 10, top)
        return 0.0, max(top, 1.0)


def _time_buckets(
    times: list[float | None],
    values: list[float | None],
    start: float,
    end: float,
    width: int,
    hold: float,
) -> list[float | None]:
    """Values on a real time axis: `width` equal slices of [start, end], each the
    mean of the records inside it. An empty slice repeats the last earlier record
    when that record is at most `hold` seconds old (records are sparser than
    columns), and stays blank across real gaps (box off, recorder down)."""
    span: float = (end - start) / width or 1.0
    sums: list[float] = [0.0] * width
    counts: list[int] = [0] * width
    t: float | None
    v: float | None
    for t, v in zip(times, values):
        if t is None or v is None or not start <= t <= end:
            continue
        b: int = min(width - 1, int((t - start) / span))
        sums[b] += v
        counts[b] += 1
    out: list[float | None] = []
    last_v: float | None = None
    last_t: float = -math.inf
    for b in range(width):
        if counts[b]:
            last_v = sums[b] / counts[b]
            last_t = start + (b + 1) * span
            out.append(last_v)
        elif last_v is not None and start + b * span - last_t <= hold:
            out.append(last_v)
        else:
            out.append(None)
    return out


def _temps_of(record: dict[str, Any]) -> list[float]:
    return [
        v
        for v in (core._num(t) for t in (record.get("temps") or {}).values())
        if v is not None
    ]


def _record_time(record: dict[str, Any]) -> datetime | None:
    try:
        ts: str = str(record.get("timestamp", "")).replace("Z", "+00:00")
        return datetime.fromisoformat(ts).astimezone()
    except ValueError:
        return None


def _age(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "?"
    sec: int = max(0, int((now - then).total_seconds()))
    if sec < 120:
        return f"{sec}s ago"
    if sec < 7200:
        return f"{sec // 60}m ago"
    return f"{sec / 3600:.1f}h ago"


def _get(record: dict[str, Any], *path: str) -> Any:
    cur: Any = record
    key: str
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _sensor_meta(record: dict[str, Any], metric: str) -> dict[str, dict[str, Any]]:
    """A record's sensor_meta for one metric ("temps", "power"), keyed like the
    metric's readings. Absent, null or malformed metadata is empty, so a
    hand-edited history line cannot fail the whole report."""
    meta: Any = _get(record, "sensor_meta", metric)
    if not isinstance(meta, dict):
        return {}
    return {key: value for key, value in meta.items() if isinstance(value, dict)}


def _gpu_field(record: dict[str, Any], i: int, field: str) -> Any:
    gpus: list[dict[str, Any]] = record.get("gpus") or []
    return gpus[i].get(field) if i < len(gpus) and isinstance(gpus[i], dict) else None


def _section(
    name: str,
    unicode: bool,
    color: ColorDepth,
    extra: str = "",
    width: int = TEXT_WIDTH,
) -> str:
    dash: str = "─" if unicode else "-"
    head: str = f"{dash * 2} {_paint(name, 'title', color)} "
    tail: str = f" {extra}" if extra else ""
    pad: int = max(2, width - len(name) - 4 - len(_strip_ansi(tail)))
    return head + _paint(dash * pad, "muted", color) + tail


def _strip_ansi(text: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", text)


def _ascii(text: str, unicode: bool) -> str:
    """User-supplied text as printed: unchanged in unicode style, else with each
    non-ASCII character replaced by "?" (style=ascii promises 7-bit output)."""
    return text if unicode else text.encode("ascii", "replace").decode()


def _wrap_cells(
    head: str,
    cells: Sequence[str],
    width: int,
    lead: str = " ",
    sep: str = "   ",
    indent: int = 11,
) -> list[str]:
    """`head`, then `cells` joined by `sep` and wrapped to `width`.

    `lead` goes between the head and its first cell; continuation lines start
    at column `indent`. A cell that doesn't fit moves to the next line unless
    that wouldn't move it left (a cell wider than the width still prints).
    No cells, no lines."""
    lines: list[str] = []
    line: str = head
    gap: str = lead
    cell: str
    for cell in cells:
        used: int = len(_strip_ansi(line + gap))
        if used > indent and used + len(_strip_ansi(cell)) > width:
            lines.append(line)
            line, gap = " " * indent, ""
        line += gap + cell
        gap = sep
    if cells:
        lines.append(line)
    return lines


def _level(value: object, threshold: object, key: str) -> str:
    """The value's own colour, or the warning colour at/over the card threshold."""
    v: float | None
    t: float | None
    v, t = core._num(value), core._num(threshold)
    return "warning" if v is not None and t is not None and v >= t else key


def _default_temp_limit(value: object) -> float:
    limit = core._num(value)
    return 60.0 if limit is None else limit


_FAN_SELECTOR: Final[re.Pattern[str]] = re.compile(r"^@(.+)/([^/]+)/(fan\d+)$")


def _sensor_original_label(label: str) -> str:
    """The label a legacy reading had before its " [chip/channel]" suffix (or
    "chip fanN" for an "@path/chip/fanN" selector); static/charts.js's
    sensorOriginalLabel, so /text and the page pick the same limit."""
    fan = _FAN_SELECTOR.match(label)
    return f"{fan[2]} {fan[3]}" if fan else re.sub(r" \[[^\]]+\]$", "", label)


def _record_temp_limit(record: dict[str, Any], key: str, default: float) -> float:
    meta = _sensor_meta(record, "temps").get(key, {})
    # Like the page: a reading without normalized metadata may still be keyed
    # by its name with a source suffix; its limit is set by the plain name.
    legacy = record.get("sensor_schema") != 1 or not meta
    original = _sensor_original_label(meta.get("label") or key) if legacy else None
    for name in (key, meta.get("selector"), meta.get("label"), original):
        if not name:
            continue
        for candidate in (name, core.TEMP_LABELS.get(name)):
            if candidate in core.TEMP_THRESHOLDS:
                return float(core.TEMP_THRESHOLDS[candidate])
    warning = core._num(meta.get("warning"))
    return default if warning is None else warning


def _worst_temp(record: dict[str, Any], threshold: object) -> float | None:
    """Most severe reading against its own identity/label limit, on global scale."""
    base = _default_temp_limit(threshold)
    shifted = [
        v - (_record_temp_limit(record, key, base) - base)
        for key, value in (record.get("temps") or {}).items()
        if (v := core._num(value)) is not None
    ]
    return max(shifted) if shifted else None


def _temp_key(value: object, threshold: object) -> str:
    v: float | None
    t: float
    v, t = core._num(value), _default_temp_limit(threshold)
    if v is None:
        return "muted"
    return "ok" if v < t - 10 else "temp_mid" if v < t else "error"


def _render_latest(
    record: dict[str, Any],
    unicode: bool,
    now: datetime,
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    width: int = TEXT_WIDTH,
    services: Sequence[dict[str, Any]] | None = None,
    cards: Sequence[dict[str, Any]] | None = None,
) -> list[tuple[str, str]]:
    """Snapshot lines as (slot, line). The slot names the history sparkline that
    belongs beside the line in two-column mode ("" for none). ``services`` is
    services_snapshot()'s targets list and ``cards`` plugincards.snapshot()'s
    cards: live state, not part of a record."""
    th: dict[str, Any] = thresholds or {}
    lines: list[tuple[str, str]] = []

    def add(line: str, slot: str = "") -> None:
        lines.append((slot, line))

    def sec(name: str, extra: str = "") -> str:
        return _section(name, unicode, color, extra, width)

    then: datetime | None = _record_time(record)
    when: str = then.strftime("%Y-%m-%d %H:%M:%S %Z") if then else "?"
    deg: str = "°C" if unicode else " C"
    add(
        sec("Snapshot", f"{when} " + _paint(f"({_age(then, now)})", "muted", color)),
        "@header",
    )

    def wrapped(head: str, cells: Sequence[str], slot: str, **kw: Any) -> None:
        # Continuation lines have no slot: their history row is beside the first.
        for n, line in enumerate(_wrap_cells(head, cells, width, **kw)):
            add(line, "" if n else slot)

    def row(
        label: str,
        percent: object,
        detail: str | Sequence[str],
        key: str,
        thr: object = None,
        slot: str = "",
    ) -> None:
        """A label, bar and percentage, then the detail (one cell, or several
        that wrap separately) on the same line when it fits, else below."""
        pct: str = _paint(f"{_fmt(percent):>5}%", _level(percent, thr, key), color)
        wrapped(
            _paint(f"{label:<10}", key, color)
            + f" {_bar(percent, unicode, key, color)} {pct}",
            [detail] if isinstance(detail, str) else detail,
            slot,
            lead="  ",
            sep="  ",
        )

    def gb(m: dict[str, Any], used: str = "used_gb", total: str = "total_gb") -> str:
        return _paint(f"{_fmt(m.get(used))} / {_fmt(m.get(total))} GiB", "muted", color)

    cpu: Any = record.get("cpu") or {}
    burst: float = core._num(record.get("duration_sec")) or 0
    row(
        "CPU",
        cpu.get("avg"),
        _paint(f"max {_fmt(cpu.get('max'))}%", "muted", color) if burst else "",
        "cpu",
        th.get("cpu_percent"),
        "cpu",
    )
    spread: Any = record.get("cpu_cores") or {}
    if spread:
        lo: Any
        med: Any
        hi: Any
        lo, med, hi = (spread.get(k) for k in ("min", "median", "max"))
        wrapped(
            _paint(f"{'  cores':<10}", "cpu_cores", color)
            + f" {_range_bar(lo, med, hi, unicode, 'cpu_cores', color)} "
            + _paint(f"{_fmt(med):>5}%", "cpu_cores", color),
            [_paint(f"median, range {_fmt(lo)}-{_fmt(hi)}%", "muted", color)],
            "cpu_cores",
            lead="  ",
        )

    load: Any = record.get("load") or {}
    cores: int = os.cpu_count() or 1
    load1: float | None = core._num(load.get("min1"))
    load_pct: None | float = None if load1 is None else 100 * load1 / cores
    row(
        "Load",
        load_pct,
        [
            _paint(f"{label} {_fmt(load.get(k), '.2f')}", key, color)
            for label, k, key in (
                ("1m", "min1", "load"),
                ("5m", "min5", "load_5m"),
                ("15m", "min15", "load_15m"),
            )
        ]
        + [_paint(f"/ {cores} cores", "muted", color)],
        "load",
        slot="load",
    )
    key: str
    label: str
    for key, label in (("memory", "Memory"), ("swap", "Swap")):
        m: Any = record.get(key) or {}
        row(label, m.get("percent"), gb(m), key, th.get(f"{key}_percent"), key)

    temps: Any = record.get("temps") or {}
    gpus: list[dict[str, Any]] = record.get("gpus") or []
    if gpus:
        add(sec("GPUs"))
    i: int
    gpu: dict[str, Any]
    for i, gpu in enumerate(gpus):
        idx: Any = gpu.get("index")
        temp_key = next(
            (
                key
                for key, meta in _sensor_meta(record, "temps").items()
                if meta.get("kind") == "gpu_core" and meta.get("gpu_index") == idx
            ),
            f"GPU {idx}",
        )
        t: Any = temps.get(temp_key)
        temp: str = (
            ""
            if t is None
            else _paint(
                f"{_fmt(t, '.0f')}{deg}",
                _temp_key(
                    t,
                    _record_temp_limit(
                        record, temp_key, _default_temp_limit(th.get("temp_celsius"))
                    ),
                ),
                color,
            )
        )
        row(
            f"GPU {idx}",
            gpu.get("util_percent"),
            temp,
            "gpu",
            th.get("gpu_util_percent"),
            f"gpu{i}",
        )
        row(
            "  memory",
            gpu.get("mem_percent"),
            gb(gpu, "mem_used_gb", "mem_total_gb"),
            "gpu_mem",
            th.get("gpu_memory_percent"),
            f"gmem{i}",
        )

    if record.get("power"):
        power = record["power"]
        meta = _sensor_meta(record, "power")
        total_key = record.get("power_total")
        if record.get("sensor_schema") != 1 and not total_key:
            total_key = next(
                (k for k in power if measurements.TOTAL_NAME.fullmatch(k)), None
            )
        total = core._num(power.get(total_key))
        add(sec("Power"))
        add(
            f"{'Measured' if record.get('sensor_schema') == 1 else 'Legacy'} total: {_fmt(total, '.0f') + ' W' if total is not None else 'unavailable'}; readings may overlap"
        )
        for identity, watts in power.items():
            descriptor = meta.get(identity, {})
            label = descriptor.get("label", identity)
            display = next(
                (
                    core.TEMP_LABELS[name]
                    for name in (identity, descriptor.get("selector"), label)
                    if name in core.TEMP_LABELS
                ),
                label,
            )
            source = descriptor.get("source", "legacy")
            # A long sensor name is shortened, not run past the width.
            tail = f" ({source}): {_fmt(watts, '.0f')} W"
            room = width - 2 - len(tail)
            if room >= 4 and len(display) > room:
                display = display[: room - 1] + ("…" if unicode else "~")
            line = _ascii(f"  {display}{tail}", unicode)
            if len(line) > width:  # a long source too
                line = line[: width - 1] + ("…" if unicode else "~")
            add(line)

    add(sec("I/O"))
    up: str
    down: str
    up, down = ("↑", "↓") if unicode else ("^", "v")
    net_thr: Any
    io_thr: Any
    net_thr, io_thr = th.get("network_mbps"), th.get("disk_io_mbps")
    io: list[tuple[str, str, str, Any, str, Any]] = [
        (
            "Network",
            down,
            "in",
            _get(record, "network", "in_mbps", "avg"),
            "net_in",
            net_thr,
        ),
        (
            "Network",
            up,
            "out",
            _get(record, "network", "out_mbps", "avg"),
            "net_out",
            net_thr,
        ),
        (
            "Disk I/O",
            up,
            "read",
            _get(record, "disk_io", "read_mbps", "avg"),
            "read",
            io_thr,
        ),
        (
            "Disk I/O",
            down,
            "write",
            _get(record, "disk_io", "write_mbps", "avg"),
            "write",
            io_thr,
        ),
    ]

    def io_cell(arrow: str, name: str, v: object, k: str, thr: object) -> str:
        return _paint(f"{arrow} {name:<5}", k, color) + _paint(
            f"{_fmt(v, '.2f'):>8}", _level(v, thr, k), color
        )

    pair: list[tuple[str, str, str, Any, str, Any]]
    for pair in (io[:2], io[2:]):
        add(
            _paint(f"{pair[0][0]:<10}", pair[0][4], color)
            + " "
            + "    ".join(io_cell(*c[1:]) for c in pair)
            + _paint("  MB/s", "muted", color),
            pair[0][4],
        )

    pings: list[tuple[str, dict[str, Any]]] = [
        (t, p) for t, p in (record.get("ping") or {}).items() if isinstance(p, dict)
    ]
    cells: list[str] = []
    target: Any
    p: dict[str, Any]
    for i, (target, p) in enumerate(pings):
        key = f"ping_{i % 3}"
        avg: float | None
        loss: float
        avg, loss = core._num(p.get("avg")), core._num(p.get("loss")) or 0.0
        # Target's colour on the marker, the address muted, the measurement in
        # the target's colour (orange over the threshold), so they read apart.
        dot: str = (
            _paint("●" if unicode else "*", key, color)
            + " "
            + _paint(_ascii(str(target), unicode), "muted", color)
            + " "
        )
        if avg is None:
            cells.append(dot + _paint("DOWN", "error", color))
            continue
        cell: str = dot + _paint(
            f"{avg:.1f} ms", _level(avg, th.get("ping_ms"), key), color
        )
        if loss > 0:
            cell += _paint(f" {loss * 100:.0f}% loss", "warning", color)
        cells.append(cell)
    if cells:
        wrapped(_paint(f"{'Ping':<10}", "ping", color), cells, f"ping:{pings[0][0]}")

    # Services: up or down at the last check and the 24 h uptime, wrapped to
    # the width (names are free text and there may be many).
    service_cells: list[str] = []
    service: dict[str, Any]
    for service in services or []:
        ok: Any = service.get("ok")
        day: dict[str, Any] = (service.get("uptime") or {}).get("24") or {}
        state: str = (
            _paint("?", "muted", color)
            if ok is None
            else _paint("UP", "ok", color)
            if ok
            else _paint("DOWN", "error", color)
        )
        share: str = (
            f" {100 * day['up'] / day['checks']:.1f}%" if day.get("checks") else ""
        )
        service_cells.append(
            _paint(
                "●" if unicode else "*",
                # Not checked yet or stale is unknown, not down.
                "muted" if ok is None else "ok" if ok else "error",
                color,
            )
            + " "
            + _paint(_ascii(str(service.get("name")), unicode), "muted", color)
            + " "
            + state
            + _paint(share, "muted", color)
        )
    wrapped(_paint(f"{'Services':<10}", "ok", color), service_cells, "")

    # Plugin cards: one line each, a dot by level and the summary; "?" and the
    # reason when the script failed or has not run yet.
    card: dict[str, Any]
    for i, card in enumerate(cards or []):
        level: Any = card.get("level")
        good: bool = card.get("status") == "ok"
        tone: str = (
            {"ok": "ok", "warning": "warning", "critical": "error"}.get(level, "muted")
            if good
            else "muted"
        )
        what: str = (
            str(card.get("summary") or level)
            if good
            else "? " + str(card.get("detail") or "waiting for first run")
        )
        title: str = _ascii(str(card.get("title") or card.get("id")), unicode)
        what = _ascii(what, unicode)
        # The line is "Plugins", a space, the dot, a space, the title and a space.
        room: int = max(0, width - 14 - len(title))
        if len(what) > room:
            what = what[: max(0, room - 1)] + ("…" if unicode else "~")
        add(
            _paint(f"{'Plugins' if i == 0 else '':<10}", "ok", color)
            + " "
            + _paint("●" if unicode else "*", tone, color)
            + " "
            + _paint(title, "muted", color)
            + " "
            + _paint(what, tone if good else "muted", color)
        )

    readings: list[float] = _temps_of(record)
    if readings:
        add(sec(f"Temperatures ({deg.strip()})", f"{len(readings)} sensors"))
        thr: Any = th.get("temp_celsius")
        # "max" takes its colour from the sensor nearest its own limit
        # (temp_thresholds), which need not be the hottest one.
        add(
            "   ".join(
                _paint(f"{label} ", "muted", color)
                + _paint(
                    f"{value:>3.0f}",
                    _temp_key(
                        _worst_temp(record, thr) if label == "max" else value, thr
                    ),
                    color,
                )
                for label, value in (
                    ("min", min(readings)),
                    ("median", statistics.median(readings)),
                    ("mean", statistics.fmean(readings)),
                    ("max", max(readings)),
                )
            ),
            "maxt",
        )

    drives: list[dict[str, Any]] = history._history_view(record).get("drives") or []
    if drives:
        add(sec("Drives"))
    d: Any
    for d in drives:
        mount: str = _ascii(str(d.get("mount", "?")), unicode)
        row(
            mount
            if len(mount) <= 10
            else "…" + mount[-9:]
            if unicode
            else ".." + mount[-8:],
            d.get("percent"),
            gb(d),
            "drive",
            th.get("disk_percent"),
        )
    return lines


TEXT_STATS_WIDTH: Final[int] = 23  # "    min    mean     max"
TEXT_AUTO_HOURS: Final[tuple[float, float]] = (1.0, 3.0)


def _text_layout(width: int, view: str, unicode: bool) -> tuple[int, bool, int]:
    """(width, two-column?, column width) for a requested report width."""
    width = max(TEXT_MIN_WIDTH, width)
    two_col: bool = view == "both" and unicode and width >= TEXT_TWO_COLUMN_WIDTH
    return width, two_col, (width - 3) // 2 if two_col else width


def _spark_field_width(col_w: int) -> int:
    return max(10, col_w - 8 - 2 - TEXT_STATS_WIDTH)


def auto_history_hours(
    width: int, view: str, unicode: bool, record_interval: float
) -> float:
    """Default window: as many records as the sparklines have columns, so each
    column is about one record, kept between 1 and 3 hours."""
    col_w: int
    _, _, col_w = _text_layout(width, view, unicode)
    span: float = _spark_field_width(col_w) * max(1.0, record_interval) / 3600
    lo: float
    hi: float
    lo, hi = TEXT_AUTO_HOURS
    return round(min(hi, max(lo, span)), 2)


def _render_history(
    records: list[dict[str, Any]],
    unicode: bool,
    hours: float,
    rows: int,
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    table: bool = False,
    width: int = TEXT_WIDTH,
    now: datetime | None = None,
    sparks: bool = True,
    table_width: int | None = None,
) -> tuple[str, list[tuple[str, str]], list[str], list[str]]:
    """(section header, sparkline rows as (slot, line), footer, table lines).

    Rows follow the snapshot's order; slots match _render_latest's so two-column
    mode can pair each row with its snapshot line. The footer is the time axis
    and legend. sparks=False leaves out the sparklines and axis (a requested
    table that wouldn't fit otherwise takes their place). The table gets
    `table_width` (default `width`): in two-column mode it spans both columns.
    """
    th: dict[str, Any] = thresholds or {}
    labels: str = f"{'min':>7} {'mean':>7} {'max':>7}"
    header: str = _section(
        f"History, last {hours:g}h ({len(records)} records)",
        unicode,
        color,
        _paint(labels, "muted", color),
        width,
    )
    if not records:
        return header, [], [_paint("No history records yet.", "muted", color)], []
    n_gpus: int = max((len(r.get("gpus") or []) for r in records), default=0)

    def series(fn: Callable[[dict[str, Any]], object]) -> list[float | None]:
        return [core._num(fn(r)) for r in records]

    def avg_min_max(*path: str) -> dict[str, list[float | None]]:
        return {
            "values": series(lambda r: _get(r, *path, "avg")),
            "lows": series(lambda r: _get(r, *path, "min")),
            "peaks": series(lambda r: _get(r, *path, "max")),
        }

    columns: list[_HistRow] = [
        _HistRow(
            "cpu",
            "CPU%",
            spec=".1f",
            key="cpu",
            threshold=th.get("cpu_percent"),
            scale="pct",
            **avg_min_max("cpu"),
        ),
        _HistRow(
            "cpu_cores",
            "Cores",
            series(lambda r: _get(r, "cpu_cores", "median")),
            ".1f",
            "cpu_cores",
            None,
            "pct",
        ),
        _HistRow(
            "load",
            "Load1",
            series(lambda r: _get(r, "load", "min1")),
            ".2f",
            "load",
            None,
            "load",
        ),
        _HistRow(
            "memory",
            "Mem%",
            series(lambda r: _get(r, "memory", "percent")),
            ".1f",
            "memory",
            th.get("memory_percent"),
            "pct",
        ),
        _HistRow(
            "swap",
            "Swap%",
            series(lambda r: _get(r, "swap", "percent")),
            ".1f",
            "swap",
            th.get("swap_percent"),
            "pct",
        ),
    ]
    i: int
    for i in range(n_gpus):
        columns.append(
            _HistRow(
                f"gpu{i}",
                f"GPU{i}%",
                series(lambda r, i=i: _gpu_field(r, i, "util_percent")),
                ".0f",
                "gpu",
                th.get("gpu_util_percent"),
                "pct",
            )
        )
        columns.append(
            _HistRow(
                f"gmem{i}",
                f"GMem{i}",
                series(lambda r, i=i: _gpu_field(r, i, "mem_percent")),
                ".0f",
                "gpu_mem",
                th.get("gpu_memory_percent"),
                "pct",
            )
        )
    slot: str
    name: str
    path: tuple[str, str]
    key: str
    thr: Any
    for slot, name, path, key, thr in (
        ("net_in", "NetIn", ("network", "in_mbps"), "net_in", th.get("network_mbps")),
        (
            "net_out",
            "NetOut",
            ("network", "out_mbps"),
            "net_out",
            th.get("network_mbps"),
        ),
        ("read", "DiskR", ("disk_io", "read_mbps"), "read", th.get("disk_io_mbps")),
        ("write", "DiskW", ("disk_io", "write_mbps"), "write", th.get("disk_io_mbps")),
    ):
        columns.append(
            _HistRow(
                slot,
                name,
                spec=".2f",
                key=key,
                threshold=thr,
                scale="zero",
                **avg_min_max(*path),
            )
        )
    # The hottest sensor in each record.
    columns.append(
        _HistRow(
            "maxt",
            "MaxT",
            [max(t) if t else None for t in map(_temps_of, records)],
            ".0f",
            "temp",
            th.get("temp_celsius"),
            "temp",
        )
    )

    # Sparkline field fills the width so the stats line up under the header labels.
    field_w: int = _spark_field_width(width)
    spark_w: int = field_w
    # Real time axis: the window ends now and spans `hours`.
    end_dt: datetime = now or datetime.now(timezone.utc).astimezone()
    end: float = end_dt.timestamp()
    start: float = end - hours * 3600
    rec_times: list[float | None] = [
        t.timestamp() if t else None for t in map(_record_time, records)
    ]
    # Hold a value across empty columns for up to 1.5 record intervals.
    interval: float = getattr(
        core.state, "history_record_interval", core.HISTORY_DEFAULTS["record_interval"]
    )
    hold: float = 1.5 * max(float(interval), (end - start) / spark_w)
    chars: str = _SPARK_CHARS if unicode else _SPARK_ASCII
    spark_rows: list[tuple[str, str]] = []
    row: _HistRow
    for row in columns:
        vals: list[float | None]
        spec: str
        slot, name, vals, spec, key, thr = row[:6]
        nums: list[float] = [v for v in vals if v is not None]
        # min / max come from the bursts' own extremes when records keep them,
        # so a short spike shows in "max" even though the average hides it.
        lows: list[float] = [v for v in (row.lows or []) if v is not None] or nums
        peaks: list[float] = [v for v in (row.peaks or []) if v is not None] or nums

        def cell(v: float, shade: str) -> str:
            return _paint(f"{format(v, spec):>7}", _level(v, thr, shade), color)

        stats: str = (
            " ".join(
                cell(v, shade)
                for v, shade in (
                    (min(lows), "stat_min"),
                    (sum(nums) / len(nums), "stat_mean"),
                    (max(peaks), "title"),
                )
            )
            if nums
            else _paint(f"{'no data':>{TEXT_STATS_WIDTH}}", "muted", color)
        )
        spark: str = _paint(
            f"{_sparkline(_time_buckets(rec_times, vals, start, end, spark_w, hold), chars, *row.bounds()):<{field_w}}",
            key,
            color,
        )
        spark_rows.append(
            (slot, f"{_paint(f'{name:<7}', key, color)} {spark}  {stats}")
        )

    # Time axis under the sparklines: window start, middle and end (now).
    fmt: str = "%m-%d %H:%M" if hours > 20 else "%H:%M"

    def label(ts: float) -> str:
        # Resolve local time at each tick: end_dt's fixed offset may be on the
        # other side of a DST transition, unlike the record timestamps below.
        return datetime.fromtimestamp(ts).strftime(fmt)

    if spark_w >= 3:
        rule: str = (
            ("└" + "─" * (spark_w - 2) + "┘")
            if unicode
            else ("+" + "-" * (spark_w - 2) + "+")
        )
    else:
        rule = ("─" if unicode else "-") * spark_w
    first: str
    last: str
    first, last = label(start), label(end)
    ticks: str = first + last.rjust(max(0, spark_w - len(first)))
    mid: str = label((start + end) / 2)
    if spark_w >= len(first) + len(mid) + len(last) + 4:
        at: int = spark_w // 2 - len(mid) // 2
        ticks = ticks[:at] + mid + ticks[at + len(mid) :]
        # A tick on the rule over the middle label's centre.
        centre: int = at + len(mid) // 2
        rule = rule[:centre] + ("┬" if unicode else "+") + rule[centre + 1 :]
    deg: str = "°C" if unicode else "C"
    legend: str = _paint(
        f"Blank = no records. Net/Disk MB/s, MaxT = hottest sensor {deg}.",
        "muted",
        color,
    )
    foot: list[str] = [
        " " * 8 + _paint(rule, "muted", color),
        " " * 8 + _paint(ticks, "muted", color),
        legend,
    ]
    if not sparks:
        spark_rows, foot = [], [legend]
    if not table:
        return header, spark_rows, foot, []

    # Evenly sample at most `rows` records, always including the newest.
    count: int = len(records)
    shown: int = min(rows, count)
    picks: list[int] = (
        [count - 1]
        if shown == 1
        else [round(k * (count - 1) / (shown - 1)) for k in range(shown)]
    )
    sep: str = " │ " if unicode else " | "
    # Time, separator, then 7 columns per metric (6 wide and a space); keep the
    # metrics that fit, in snapshot order, and say how many were left out.
    fit: int = max(1, ((table_width or width) - 14 - len(sep) + 1) // 7)
    left_out: int = max(0, len(columns) - fit)
    columns = columns[:fit]
    table_w: int = 14 + len(sep) + 7 * len(columns) - 1
    tail: list[str] = [""] if sparks else []
    tail.append(
        f"{'Time':<14}"
        + sep
        + " ".join(_paint(f"{c.name[:6]:>6}", c.key, color) for c in columns)
    )
    tail.append(("─" if unicode else "-") * table_w)
    idx: int
    for idx in picks:
        t: datetime | None = _record_time(records[idx])
        stamp: str = t.strftime("%m-%d %H:%M:%S") if t else "?"
        cells: str = " ".join(
            _paint(f"{_fmt(c.values[idx], c.spec):>6}", "warning", color)
            if _level(c.values[idx], c.threshold, "") == "warning"
            else f"{_fmt(c.values[idx], c.spec):>6}"
            for c in columns
        )
        tail.append(
            _paint(f"{stamp:<14}", "muted", color) + _paint(sep, "muted", color) + cells
        )
    if left_out:
        tail.append(_paint(f"{left_out} more columns at a wider width", "muted", color))
    return header, spark_rows, foot, tail


def render_text(
    records: list[dict[str, Any]],
    *,
    style: str = "unicode",
    view: str = "both",
    hours: float = 1,
    rows: int = 24,
    title: str = "",
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    table: bool = False,
    live: dict[str, Any] | None = None,
    width: int = TEXT_WIDTH,
    now: datetime | None = None,
    sparks: bool = True,
    services: Sequence[dict[str, Any]] | None = None,
    cards: Sequence[dict[str, Any]] | None = None,
) -> str:
    """Render history records as a console report (pure; unit-tested).

    The snapshot is `live` (a fresh sample) when given, else the newest record.
    """
    unicode: bool = style == "unicode"
    now = now or datetime.now(timezone.utc).astimezone()
    heading: str = _ascii(title or socket.gethostname(), unicode)
    host: str = _ascii(socket.gethostname(), unicode)
    sub: str = "" if heading == host else (f"· {host}" if unicode else f"- {host}")
    # The header must fit the actual terminal even when metric layouts need
    # their minimum width. Reserve the help link before shortening the title.
    header_width: int = max(10, width)
    two_col: bool
    col_w: int
    width, two_col, col_w = _text_layout(width, view, unicode)
    span: int = header_width - 2 if unicode else header_width
    hint: str = "options and API: /help " if span >= 40 else "/help "
    title_budget: int = span - len(hint) - 2
    if len(heading) + 1 + len(sub) > title_budget:
        sub = ""
    inner: str = _paint(" " + heading[:title_budget], "title", color)
    if sub:
        inner += _paint(" " + sub, "muted", color)
    fill: int = span - len(_strip_ansi(inner)) - len(hint)
    if unicode:
        out: list[str] = [
            _paint("╭" + "─" * span + "╮", "cpu", color),
            _paint("│", "cpu", color)
            + inner
            + " " * fill
            + _paint(hint, "muted", color)
            + _paint("│", "cpu", color),
            _paint("╰" + "─" * span + "╯", "cpu", color),
        ]
    else:
        out = [
            "=" * header_width,
            inner + " " * fill + _paint(hint, "muted", color),
            "=" * header_width,
        ]
    left: list[tuple[str, str]] = []
    if view in ("latest", "both"):
        if live or records:
            left = _render_latest(
                live or records[-1],
                unicode,
                now,
                color,
                thresholds,
                col_w,
                services,
                cards,
            )
        else:
            left = [("", "No data yet.")]
    hist: tuple[str, list[tuple[str, str]], list[str], list[str]] | None = None
    if view in ("history", "both"):
        hist = _render_history(
            records,
            unicode,
            hours,
            rows,
            color,
            thresholds,
            table,
            col_w,
            now,
            sparks,
            table_width=width,
        )

    if two_col and hist:
        # Snapshot on the left, history on the right. Each history row goes
        # beside the snapshot line with its slot when that line is still ahead,
        # else on the next free line; the axis and legend follow.
        header: str
        spark_rows: list[tuple[str, str]]
        foot: list[str]
        table_lines: list[str]
        header, spark_rows, foot, table_lines = hist
        index: dict[str, int] = {slot: i for i, (slot, _) in enumerate(left) if slot}
        right: list[str] = [header] + [""] * (len(left) - 1)
        pos: int = 1
        slot: str
        line: str
        for slot, line in spark_rows + [("", t) for t in foot]:
            at: int = index.get(slot, -1)
            at = at if at >= pos else pos
            while at < len(right) and right[at]:
                at += 1
            if at >= len(right):
                right += [""] * (at - len(right) + 1)
            right[at] = line
            pos = at + 1
        extra: list[str] = right[len(left) :]
        rows_left: list[str] = [line for _, line in left] + [""] * len(extra)
        a: str
        b: str
        for a, b in zip(rows_left, right):
            out.append(a + " " * max(0, col_w - len(_strip_ansi(a))) + "   " + b)
        out += table_lines  # the optional table, full width below
    else:
        out += [line for _, line in left]
        if left and hist:
            out.append("")
        if hist:
            header, spark_rows, foot, table_lines = hist
            out += [header] + [line for _, line in spark_rows] + foot + table_lines
    return "\n".join(out) + "\n"


TEXT_USAGE: Final[str] = (
    "usage: /text?view=latest|history|both&style=unicode|ascii|simple&color=auto|on|off"
    "&hours=N&width=80&height=N&live=0|1&table=0|1&rows=24  (see /help)\n"
)

HELP_TEXT: Final[str] = """\
Horatio <version>: system monitor for this machine. Plain-text help, for people and agents.

QUICK START
  curl "http://<host>:8080/text?width=$COLUMNS"   # colour report: live snapshot + history
  curl http://<host>:8080/text?style=simple      # plain ASCII, no colour (best for agents/logs)
  curl -fsS http://<host>:8080/tui.py | python3 -   # live, auto-updating view
  python3 python/tui.py                          # the same, from a horatio checkout on the box

LIVE VIEW (tui.py)
  Standard library only (Python 3.8+, Linux/macOS). Detects terminal size,
  colour depth (NO_COLOR, FORCE_COLOR, COLORTERM, TERM) and UTF-8, and redraws
  every 2 s (--interval). Keys, listed at the bottom: q quit, r refresh,
  v cycle view, t table, +/- history window. --color on|256|16|off and --style override the
  detection; --once prints a single frame. Piping from curl runs whatever the
  server sends: fine on your own network. Otherwise download, read, then run:
    curl -fsS -o tui.py http://<host>:8080/tui.py && python3 tui.py
  From a horatio checkout: python3 python/tui.py on the box itself (finds the local
  server), or python3 python/tui.py http://<host>:8080 (or set HORATIO_URL).

/text  console report built from the history file
  view   both (default) | latest | history
         latest  = a live snapshot, sampled when you request it
         history = per-metric sparklines (incl. max temperature) over the window
  style  unicode (default: bars, sparklines, box drawing)
         | ascii (7-bit characters)
         | simple (ascii with no colour)
  color  auto (default: on for unicode, off for ascii/simple) | on | 256 | 16 | off
         on is 24-bit ANSI; 256/16 for older terminals; turn it off when parsing
  hours  history window (0.1 to the config's history.max_hours, 8760 unless set).
         Default: 1 to 3 hours, picked so the sparklines have about one record
         per column (wider terminals and slower recording intervals get the
         longer window)
  width  terminal width in columns, default 80 (10 to 400). The header fits narrow
         terminals; metric layouts still need at least 60 columns. The server can't see
         your terminal, so pass it:  curl "http://<host>:8080/text?width=$COLUMNS"
         At 160 or wider, the unicode report shows snapshot and history side by side.
  height trim to N lines: a requested table shrinks to fit, and if it still
         doesn't fit it replaces the sparklines; anything still over is cut,
         with a note saying how much
  live   0 to use the newest history record instead of sampling now
  table  1 to add a table of evenly sampled records (default off)
  rows   max table rows, default 24 (1 to 500)
  Bad parameters return 400 with a usage line.

  Reading the report:
  - The snapshot is sampled live (one instant reading; rates are Glances'
    latest values). History records are written every history.record_interval
    seconds (600 by default), and each one averages several samples.
  - Temperatures: min / median / mean / max over every sensor (CPU, drives,
    GPUs, ...). The MaxT history row is the hottest sensor in each record.
  - Percentages are 0-100. Network and disk I/O are MB/s (megabytes). Each
    network interface and each drive is capped at config.json's
    limits.network_mbps / limits.disk_io_mbps (defaults 1250 and 15000, read at
    startup); the totals are their sums and are not capped. A record that hit a
    cap lists it under rate_capped. The network total covers traffic entering
    or leaving the machine: hardware interfaces only, not bridges, veths or
    tunnels (config.json network_io changes the selection). Temperatures are
    Celsius. Ping is round-trip ms; DOWN means every probe was lost.
  - Load: the bar is the 1-minute load divided by the CPU core count.
  - Sparklines are on a real time axis, window start (left) to now (right);
    a blank stretch means no records then (box off, recorder down). Each sparkline
    has a fixed scale: percentages 0-100, rates and disk from 0 to the peak, load
    from 0 to the core count (or the peak), MaxT from 20 C. Beside it: min, mean
    and max; for CPU, network and disk, min/max are the extremes within each
    record's sampling burst, so short spikes show even when averaged away.
  - "-" means no data (a metric that is missing from that record).
  - Values at or over the thresholds in /config.json are drawn orange.

JSON API (machine-readable; prefer these for exact values)
  GET /api/history?hours=24      records (no temps/processes/ip): cpu, memory, swap,
                                 gpus, drives, network, disk_io, load, ping, cpu_freq;
                                 &since=<timestamp, URL-encoded> returns only
                                 records newer than it. Every response has cutoff
                                 (window start) and now (epoch s). Records may carry
                                 rate_capped: [{metric, interface | device, drive,
                                 samples, of, raw_max, cap}] and rate_caps
  GET /api/history/field/temps   [{timestamp, temps}] for the same range (?hours=, &since=)
  GET /api/history/field/processes   per-process rows, when process logging is on
  GET /api/history/settings      recording interval and sampling settings
  GET /api/processlist           live process list (arguments stripped)
  GET /api/disk-io               normalized whole-device I/O, with completeness
  GET /api/network-io            traffic entering or leaving the machine (hardware
                                 interfaces, or config.json network_io), plus every
                                 interface's own rates
  GET /api/gpu-info              live NVIDIA GPU details
  GET /api/gpu-processes         live processes holding GPU memory, with per-GPU
                                 gpu_util_percent / gpu_mem_util_percent (null: no sample)
  GET /api/cpu-info              CPU model and core counts
  GET /api/version               {version, build}: the running release and, on a
                                 git checkout, the commit it was installed from
  GET /api/ping                  ping the configured targets now
  GET /api/services              each http_targets URL: up or down at the last check,
                                 uptime {up, checks} over the last 1 / 24 / 168 h
  GET /api/services/history?hours=24   [passed, failed] checks per target per time bucket
  GET /api/containers            scheduled Docker state/health and Glances resource readings
  GET /api/history/field/containers?hours=24   resource history by full container ID
  GET /api/plugin-cards          plugin_cards: each card's values and level, and each
                                 script's latest run with a failure report (plugins/README.md)
  GET /api/sensors               fans/temps/power snapshot (root collector, when installed)
  GET /api/alarms/history?hours=24 recorded hardware/host alarm events in a time range
  POST /api/alarms/retire        close an unchecked alarm, password and optional note
  POST /api/alarms/review        review exact journal/SEL evidence, password and optional note
  GET /api/alarms                current concerns, reviewed evidence and recent changes:
                                 {now, sources, active, held, reviewed, recent, notes,
                                 retirement, review}; source status reports stale data
  GET /api/storage-health        drive SMART/RAID/ECC snapshot (root collector)
  GET /api/4/sensors             temperatures, fans, power from hwmon (the server's own)
  GET /api/4/<plugin>            live Glances metrics, raw (rates not capped): cpu,
                                 mem, memswap, load, network, diskio, fs, gpu
  GET /config.json               the config file as written: title, ping targets,
                                 http targets, thresholds, limits if set
  GET /themes/index.json         names of the themes in themes/ (see themes/README.md)

Dashboard: http://<host>:8080/   This page: /help
"""


@router.get("/text")
async def text_view(
    view: str = "both",
    style: str = "unicode",
    color: str = "auto",
    hours_arg: str | None = Query(None, alias="hours"),
    rows_arg: str | None = Query(None, alias="rows"),
    table: bool = False,
    width_arg: str | None = Query(None, alias="width"),
    height_arg: str | None = Query(None, alias="height"),
    live: bool = True,
) -> Response:
    """Plain-text report for terminals: `curl http://<host>:8080/text`.

    style=simple is ascii without colour. Colour defaults on (24-bit) for
    unicode and off otherwise; color=on|256|16|off overrides. height=N trims the
    report to N lines (the TUI passes its terminal size). live=0 uses the newest
    record instead of a fresh sample. Documented at /help.
    """
    # Parsed here, not by FastAPI: a bad number gets the usage line like every
    # other bad option, and an empty one (width=$COLUMNS with COLUMNS unset) the
    # default.
    try:
        hours: float | None = float(hours_arg) if hours_arg else None
        # int(float()): width=80.0 was accepted before and still is.
        rows: int = int(float(rows_arg)) if rows_arg else 24
        width: int = int(float(width_arg)) if width_arg else TEXT_WIDTH
        height: int | None = int(float(height_arg)) if height_arg else None
    except (ValueError, OverflowError):
        return Response(content=TEXT_USAGE, status_code=400, media_type="text/plain")
    if (
        view not in ("latest", "history", "both")
        or style not in ("ascii", "unicode", "simple")
        or color not in ("auto", "on", "256", "16", "off")
    ):
        return Response(content=TEXT_USAGE, status_code=400, media_type="text/plain")
    if hours is None:
        hours = auto_history_hours(
            width,
            view,
            style == "unicode",
            getattr(
                core.state,
                "history_record_interval",
                core.HISTORY_DEFAULTS["record_interval"],
            ),
        )
    hours = core._clamp_hours(hours)
    rows = max(1, min(rows, 500))
    requested_rows: int = rows
    result: (
        tuple[list[dict[str, Any]], int, bool, float] | str
    ) = await history._history_result(hours, None)
    if isinstance(result, str):
        return Response(
            content=f"Failed to read history: {result}\n",
            status_code=500,
            media_type="text/plain",
        )
    records: list[dict[str, Any]]
    _skipped: int
    _truncated: bool
    _cutoff: float
    records, _skipped, _truncated, _cutoff = result
    sample: dict[str, Any] | None = None
    if live and view in ("latest", "both"):
        e: Exception
        try:
            sample = await history._live_sample()
        except Exception as e:
            core.logger.warning(
                "/text: live sample failed, using the newest record: %s", e
            )
    if style == "simple":
        style, color = "ascii", "off"
    # Capture service state before rendering; uptime counting runs in a worker.
    services_now: list[dict[str, Any]] = []
    if view != "history":
        snapshot: dict[str, Any] = await services.services_snapshot(time.time())
        # Stale results draw as "?", not as the last UP or DOWN.
        services_now = [
            {**t, "ok": None} if snapshot["stale"] else t for t in snapshot["targets"]
        ]
    cards_now: list[dict[str, Any]] = (
        plugincards.snapshot(time.time())["cards"] if view != "history" else []
    )
    depths: dict[str, ColorDepth] = {"on": "24", "256": "256", "16": "16", "off": False}
    depth: ColorDepth = depths.get(color, "24" if style == "unicode" else False)

    def render(with_table: bool, sparks: bool = True) -> str:
        return render_text(
            records,
            style=style,
            view=view,
            hours=hours,
            rows=rows,
            title=str(core._CONFIG.get("title") or ""),
            color=depth,
            thresholds=core._CONFIG.get("thresholds") or {},
            table=with_table,
            live=sample,
            width=max(10, min(width, 400)),
            sparks=sparks,
            services=services_now,
            cards=cards_now,
        )

    def layout() -> str:
        nonlocal rows, height
        body: str = render(table)
        if height is not None:
            height = max(5, height)
            if table and body.count("\n") > height:
                # Asked for the table: shrink it to the rows that fit (at least 3)
                # before cutting. It shows min(rows, records) rows, so shrink that.
                shown: int = min(rows, len(records))
                rows = max(3, shown - (body.count("\n") - height))
                body = render(True)
                if body.count("\n") > height:
                    # Still too tall: the table replaces the sparklines, then fills
                    # whatever room that frees.
                    body = render(True, sparks=False)
                    over: int = body.count("\n") - height  # negative = spare lines
                    rows = max(3, min(requested_rows, min(rows, len(records)) - over))
                    body = render(True, sparks=False)
            body = _fit_height(body, height, depth)
        return body

    # A long window takes a second or more to render: keep it off the event loop.
    body: str = await asyncio.to_thread(layout)
    return Response(content=body, media_type="text/plain; charset=utf-8")


def _fit_height(body: str, height: int, color: ColorDepth) -> str:
    """Trim a report to `height` lines, noting how many were cut."""
    lines: list[str] = body.rstrip("\n").split("\n")
    if len(lines) <= height:
        return body
    cut: int = len(lines) - (height - 1)
    return (
        "\n".join(
            lines[: height - 1]
            + [
                _paint(
                    f"... {cut} more lines (taller terminal, or another view)",
                    "muted",
                    color,
                )
            ]
        )
        + "\n"
    )


@router.get("/tui.py")
async def tui_script(request: Request) -> Response:
    """The live terminal client, so it runs without a checkout:
    curl -fsS http://<host>:8080/tui.py | python3 -
    The copy served has SERVED_URL set to the address it was fetched from, so
    it connects back here with no argument."""
    source: str = (core.SOURCE_DIR / "tui.py").read_text()
    base: str = _base_url(request)
    source = source.replace('SERVED_URL: str = ""', f"SERVED_URL: str = {base!r}", 1)
    # The usage comments too, so someone who just curls it sees commands that work.
    source = source.replace("http://<host>:8080", base)
    return Response(content=source, media_type="text/x-python; charset=utf-8")


def _base_url(request: Request) -> str:
    """This server as the client reached it (its Host header), e.g. http://box:8080."""
    return str(request.base_url).rstrip("/")


@router.get("/help")
async def help_page(request: Request) -> Response:
    """Plain-text guide to /text and the JSON API, with this server's real
    address in the examples so they can be pasted as-is."""
    body: str = HELP_TEXT.replace("http://<host>:8080", _base_url(request)).replace(
        "<version>", f"v{core.VERSION}", 1
    )
    return Response(content=body, media_type="text/plain; charset=utf-8")
