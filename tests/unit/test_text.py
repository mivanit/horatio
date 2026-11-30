from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any


def test_text_view_unit() -> None:
    """text.render_text: ascii stays 7-bit, unicode draws bars, empty and gappy input."""
    from horatio import text

    now: datetime = datetime.now(timezone.utc)
    recs: list[dict[str, Any]] = [
        {
            "timestamp": (now - timedelta(minutes=10 * (3 - k))).isoformat(),
            "cpu": {"avg": 10.0 * k, "max": 50.0},
            "memory": {"used_gb": 4.0, "total_gb": 16.0, "percent": 25.0},
            "gpus": [{"index": 0, "util_percent": 80.0, "mem_used_gb": None}],
            "temps": {"GPU 0": 60.0, "Tctl": 45.0},
            "ping": {"8.8.8.8": {"avg": None, "loss": 1.0}},
        }
        for k in range(4)
    ]
    recs[1] = {"timestamp": recs[1]["timestamp"]}  # a record missing every metric
    ascii_out: str = text.render_text(recs, style="ascii", title="box")
    assert ascii_out.isascii(), "ascii output is 7-bit"
    assert "GPU 0" in ascii_out and "  memory" in ascii_out and ("DOWN" in ascii_out), (
        "latest shows GPU util + memory and down ping"
    )
    assert ascii_out.count("\n") > 10 and "History" in ascii_out, (
        "history table rendered"
    )
    uni: str = text.render_text(recs, style="unicode", view="latest", title="box")
    assert "█" in uni and "History" not in uni, (
        "unicode latest-only has bars, no history"
    )
    hist: str = text.render_text(
        recs, style="ascii", view="history", rows=2, table=True
    )
    assert "Snapshot" not in hist and hist.count(" | ") == 3, (
        f"history-only, rows capped: {repr(hist.count(' | '))}"
    )
    newest_time: datetime | None = text._record_time(recs[-1])
    assert newest_time is not None
    newest_stamp: str = newest_time.strftime("%m-%d %H:%M:%S")
    one: str = text.render_text(recs, style="ascii", view="history", rows=1, table=True)
    one_rows: list[str] = [line for line in one.splitlines() if " | " in line][1:]
    assert len(one_rows) == 1 and one_rows[0].startswith(newest_stamp), (
        "a one-row history table shows the newest record"
    )
    roomy: str = text.render_text(
        recs, style="ascii", view="history", rows=24, table=True
    )
    roomy_rows: list[str] = [line for line in roomy.splitlines() if " | " in line][1:]
    assert len(roomy_rows) == len(recs) and roomy_rows[-1].startswith(newest_stamp), (
        "a history table with spare rows includes every record"
    )
    assert "No history records" in text.render_text([]), "empty history"
    colored: str = text.render_text(recs, style="unicode", color=True)
    assert "\x1b[38;2;59;130;246m" in colored, "colour mode uses the frontend CPU blue"
    assert "\x1b[" not in uni, "no escapes unless colour is on"
    assert " | " not in text.render_text(recs, style="ascii"), "no table unless table=1"
    wide: str = text.render_text(recs, width=180)
    assert max((len(text._strip_ansi(x)) for x in wide.splitlines())) <= 180 and any(
        ("Snapshot" in x and "History" in x for x in wide.splitlines())
    ), "width=180 puts snapshot and history side by side within the width"
    narrow: str = text.render_text(recs, width=80)
    assert max((len(x) for x in narrow.splitlines())) <= 80, (
        "width=80 stays within 80 columns"
    )
    assert text._sparkline([72.2, 74.0], lo=0, hi=100) == "▆▆", (
        "percent rows use a fixed 0-100 scale"
    )
    assert text._sparkline([0.0, 0.0], lo=0, hi=100) != text._sparkline(
        [100.0, 100.0], lo=0, hi=100
    ), "flat 0% and flat 100% look different"
    assert (
        text.auto_history_hours(80, "both", True, 600) == 3.0
        and text.auto_history_hours(80, "both", True, 60) == 1.0
        and (1.0 < text.auto_history_hours(80, "both", True, 120) < 3.0)
    ), "auto history window stays in 1-3 h and scales with the record interval"
    # Use the host's local timezone just as the real /text route does. The
    # timezone attached by astimezone() has only the offset at that instant.
    old_tz: str | None = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        utc_end: datetime
        expected_start: str
        for utc_end, expected_start in [
            (datetime(2026, 3, 8, 16, tzinfo=timezone.utc), "23:00"),
            (datetime(2026, 11, 1, 17, tzinfo=timezone.utc), "01:00"),
        ]:
            foot: list[str]
            _, _, foot, _ = text._render_history(
                recs,
                False,
                12,
                24,
                False,
                now=utc_end.astimezone(),
            )
            ticks: str = foot[1].strip()
            assert ticks.startswith(expected_start) and ticks.endswith("12:00"), (
                f"history time axis crosses DST correctly ({utc_end:%Y-%m-%d}): {ticks}"
            )
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


def test_a_sensor_with_its_own_limit_is_judged_against_it() -> None:
    """temp_thresholds, under the sensor's name or its temp_labels name."""
    from unittest.mock import patch

    from horatio import core, text

    record: dict[str, Any] = {"temps": {"loc1": 52.0, "Tctl": 45.0, "junk": None}}
    assert text._worst_temp(record, 65) == 52.0
    assert text._temp_key(text._worst_temp(record, 55), 55) == "temp_mid"
    with (
        patch.dict(core.TEMP_LABELS, {"loc1": "I350 NIC"}),
        patch.dict(core.TEMP_THRESHOLDS, {"I350 NIC": 95}),
    ):
        assert text._record_temp_limit({}, "loc1", 65) == 95
        assert text._record_temp_limit({}, "Tctl", 65) == 65
        # loc1 is 43 under its own limit, Tctl 20 under the global one.
        assert text._worst_temp(record, 65) == 45.0
        assert text._temp_key(text._worst_temp(record, 55), 55) == "temp_mid", (
            "Tctl at 45 is within 10 of 55; loc1 no longer decides"
        )
        hot: dict[str, Any] = {"temps": {"loc1": 96.0, "Tctl": 30.0}}
        assert text._temp_key(text._worst_temp(hot, 65), 65) == "error"
    with patch.dict(core.TEMP_THRESHOLDS, {"loc1": 95}):
        assert text._record_temp_limit({}, "loc1", 65) == 95, (
            "the sensor's own name works too"
        )
    assert text._worst_temp({}, 65) is None


def test_legacy_sensor_names_use_the_limit_of_their_plain_name() -> None:
    """As on the page (static/charts.js measurementTempLimit): a legacy reading
    keyed "Tctl [k10temp/temp1]" is judged by temp_thresholds["Tctl"]. A
    normalized reading is matched only by its own names."""
    from unittest.mock import patch

    from horatio import core, text

    legacy: dict[str, Any] = {"temps": {"Tctl [k10temp/temp1]": 70.0}}
    normalized: dict[str, Any] = {
        "sensor_schema": 1,
        "temps": {"hwmon:k10temp:temp1": 70.0},
        "sensor_meta": {
            "temps": {"hwmon:k10temp:temp1": {"label": "Tctl [k10temp/temp1]"}}
        },
    }
    with patch.dict(core.TEMP_THRESHOLDS, {"Tctl": 80}):
        assert text._record_temp_limit(legacy, "Tctl [k10temp/temp1]", 60) == 80
        assert text._record_temp_limit(normalized, "hwmon:k10temp:temp1", 60) == 60
    assert text._sensor_original_label("@/sys/x/nct6798/fan2") == "nct6798 fan2"
    assert text._sensor_original_label("Tctl") == "Tctl"


def test_gpu_row_temperature_uses_the_gpus_own_limit() -> None:
    from unittest.mock import patch

    from horatio import core, text

    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "gpus": [{"index": 0, "util_percent": 10.0}],
        "temps": {"GPU 0": 70.0},
    }

    def gpu_row() -> str:
        out: str = text.render_text(
            [record], view="latest", color=True, thresholds={"temp_celsius": 60}
        )
        return next(line for line in out.splitlines() if "GPU 0" in line)

    hot: str = text._paint("70°C", "error", True)
    assert hot in gpu_row(), "over the global limit"
    with patch.dict(core.TEMP_THRESHOLDS, {"GPU 0": 95}):
        assert text._paint("70°C", "ok", True) in gpu_row(), "under its own limit"
    with (
        patch.dict(core.TEMP_LABELS, {"GPU 0": "P40"}),
        patch.dict(core.TEMP_THRESHOLDS, {"P40": 75}),
    ):
        assert text._paint("70°C", "temp_mid", True) in gpu_row()


def test_zero_global_temperature_limit_is_valid() -> None:
    from horatio import text

    assert text._default_temp_limit(0) == 0
    assert text._default_temp_limit(None) == 60
    assert text._default_temp_limit(float("nan")) == 60
    assert text._temp_key(1, 0) == "error"
    assert text._temp_key(-1, 0) == "temp_mid"
    assert text._worst_temp({"temps": {"Board": 1}}, 0) == 1
    row = text._HistRow("t", "Temperature", [1.0], ".0f", "temp", 0, "temp")
    low, high = row.bounds()
    assert low < high and low <= 0 <= high


def _snapshot_lines(record: dict[str, Any], width: int, **kw: Any) -> list[str]:
    from horatio import text

    now: datetime = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    return [
        text._strip_ansi(line)
        for _, line in text._render_latest(
            record, True, now, color=True, width=width, **kw
        )
    ]


def test_plugin_card_lines_fill_the_width_exactly() -> None:
    record: dict[str, Any] = {"timestamp": "2026-01-01T12:00:00+00:00"}
    cards: list[dict[str, Any]] = [
        {"status": "ok", "level": "ok", "title": "T", "summary": "x" * 200}
    ]
    for width in (60, 80, 120):
        line: str = next(
            ln for ln in _snapshot_lines(record, width, cards=cards) if "x" * 10 in ln
        )
        assert len(line) == width, (width, line)
        assert line.endswith("x…")


def test_ping_line_wraps_to_the_width() -> None:
    record: dict[str, Any] = {
        "timestamp": "2026-01-01T12:00:00+00:00",
        "ping": {f"10.0.0.{i}": {"avg": 1.234, "loss": 0.5} for i in range(6)},
    }
    for width in (60, 80, 180):
        lines: list[str] = _snapshot_lines(record, width)
        start: int = next(i for i, ln in enumerate(lines) if ln.startswith("Ping "))
        ping: list[str] = [lines[start]] + [
            ln for ln in lines[start + 1 :] if ln.startswith(" " * 11 + "●")
        ]
        assert all(len(ln) <= width for ln in ping), (width, ping)
        assert sum(ln.count("●") for ln in ping) == 6, "every target still shown"
        if width < 180:
            assert len(ping) > 1


def test_snapshot_rows_fit_the_minimum_width() -> None:
    from unittest.mock import patch

    from horatio import text

    record: dict[str, Any] = {
        "timestamp": "2026-01-01T12:00:00+00:00",
        "cpu": {"avg": 10.0, "max": 20.0},
        "duration_sec": 5,
        "cpu_cores": {"min": 2.0, "median": 9.0, "max": 100.0},
        "load": {"min1": 12.5, "min5": 11.25, "min15": 10.75},
        "memory": {"percent": 50.0, "used_gb": 16.0, "total_gb": 32.0},
        "swap": {"percent": 1.0, "used_gb": 0.1, "total_gb": 8.0},
        "gpus": [{"index": 0, "util_percent": 30.0, "mem_percent": 20.0}],
        "drives": [
            {
                "mount": "/srv/data",
                "percent": 90.0,
                "used_gb": 12000.0,
                "total_gb": 16000.0,
            }
        ],
    }
    with patch.object(text.os, "cpu_count", return_value=128):
        lines: list[str] = _snapshot_lines(record, text.TEXT_MIN_WIDTH)
        assert all(len(ln) <= text.TEXT_MIN_WIDTH for ln in lines), [
            ln for ln in lines if len(ln) > text.TEXT_MIN_WIDTH
        ]
        # Nothing is lost: the wrapped details are on the following lines.
        joined: str = "\n".join(lines)
        for part in ("15m 10.75", "/ 128 cores", "range 2.0-100.0%", "16000.0 GiB"):
            assert part in joined
    with patch.object(text.os, "cpu_count", return_value=16):
        # Where it fits, the Load row is still one line.
        light: dict[str, Any] = {
            **record,
            "load": {"min1": 1.5, "min5": 1.25, "min15": 0.75},
        }
        wide: list[str] = _snapshot_lines(light, 80)
        load: str = next(ln for ln in wide if ln.startswith("Load "))
        assert load.endswith("%  1m 1.50  5m 1.25  15m 0.75  / 16 cores")


def test_ascii_style_prints_only_ascii() -> None:
    from horatio import text

    now: datetime = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    record: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "cpu": {"avg": 10.0},
        "power": {"x": 100.0},
        "sensor_meta": {"power": {"x": {"label": "Système", "source": "rapl·1"}}},
        "ping": {"routeur-café": {"avg": 1.0}},
        "drives": [{"mount": "/données", "percent": 10.0}],
        "temps": {"Température": 40.0},
    }
    kw: dict[str, Any] = {
        "live": record,
        "now": now,
        "title": "Ünïcode box",
        "table": True,
        "services": [{"name": "sérvice", "ok": True}],
        "cards": [{"status": "ok", "level": "ok", "title": "Tést", "summary": "ü"}],
    }
    for view in ("latest", "history", "both"):
        out: str = text.render_text([record], style="ascii", view=view, **kw)
        assert out.isascii(), [ln for ln in out.splitlines() if not ln.isascii()]
    out = text.render_text([record], style="ascii", **kw)
    for shown in ("Syst?me (rapl?1)", "routeur-caf?", "s?rvice", "/donn?es"):
        assert shown in out
    unicode: str = text.render_text([record], style="unicode", **kw)
    for shown in ("Système", "routeur-café", "sérvice", "Ünïcode box"):
        assert shown in unicode, "unicode style keeps the text as given"


def test_history_table_fits_the_width() -> None:
    """The table keeps the metrics that fit the report width, in snapshot
    order, and says how many it left out; in two-column mode it spans both."""
    from horatio import text

    now: datetime = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    records: list[dict[str, Any]] = [
        {
            "timestamp": (now - timedelta(minutes=10 * (5 - k))).isoformat(),
            "cpu": {"avg": 10.0 + k, "max": 50.0},
            "memory": {"used_gb": 4.0, "total_gb": 16.0, "percent": 25.0},
            "swap": {"used_gb": 1.0, "total_gb": 8.0, "percent": 12.5},
            "load": {"min1": 1.5, "min5": 1.2, "min15": 0.9},
            "gpus": [
                {"index": i, "util_percent": 80.0, "mem_percent": 40.0}
                for i in range(2)
            ],
            "network": {"rx_mbps": {"avg": 1.0}, "tx_mbps": {"avg": 2.0}},
            "disk_io": {"read_mbps": {"avg": 3.0}, "write_mbps": {"avg": 4.0}},
            "temps": {"GPU 0": 60.0, "Tctl": 45.0},
            "ping": {"8.8.8.8": {"avg": 12.0, "loss": 0.0}},
        }
        for k in range(6)
    ]
    widest: str = text.render_text(
        records, style="unicode", view="history", table=True, width=500, now=now
    )
    assert "more columns" not in widest
    for width in (60, 80, 180):
        for view in ("history", "both"):
            out: str = text.render_text(
                records, style="unicode", view=view, table=True, width=width, now=now
            )
            lines: list[str] = out.splitlines()
            start: int = next(i for i, ln in enumerate(lines) if ln.startswith("Time"))
            table: list[str] = lines[start:]
            assert all(len(ln) <= width for ln in table), (width, view, table[:2])
    narrow: str = text.render_text(
        records, style="unicode", view="history", table=True, width=60, now=now
    )
    assert "more columns at a wider width" in narrow


def test_long_power_sensor_names_are_shortened() -> None:
    from horatio import text

    now: datetime = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    name: str = "Very long power sensor name " * 5
    record: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "cpu": {"avg": 10.0},
        "power": {"a": 100.0, "b": 50.0, "short": 7.0},
        "sensor_meta": {
            "power": {
                "a": {"label": name, "source": "rapl"},
                "b": {"label": "x", "source": "s" * 200},
                "short": {"label": "CPU", "source": "rapl"},
            }
        },
    }
    for unicode in (True, False):
        for width in (60, 80):
            lines: list[str] = [
                line
                for _, line in text._render_latest(
                    record, unicode, now, color=False, width=width
                )
            ]
            power: list[str] = [
                ln for ln in lines if ln.startswith(("  Very", "  x (", "  CPU"))
            ]
            assert len(power) == 3 and all(len(ln) <= width for ln in power), power
            assert power[0].endswith(" (rapl): 100 W"), "the reading itself is kept"
            assert "  CPU (rapl): 7 W" in power, "a name that fits is unchanged"


def test_malformed_sensor_meta_does_not_fail_the_report() -> None:
    """Only a hand-edited history line can carry these; each used to raise and
    turn the whole /text response into a 500."""
    from horatio import text

    now: datetime = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    base: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "sensor_schema": 1,
        "cpu": {"avg": 10.0},
        "gpus": [{"index": 0, "util_percent": 50.0}],
        "temps": {"gpu:0": 60.0, "Tctl": 45.0},
        "power": {"rapl": 30.0},
    }
    for meta in (
        None,
        [],
        {"temps": None, "power": None},
        {"temps": {"gpu:0": None, "Tctl": "x"}, "power": {"rapl": None}},
    ):
        record: dict[str, Any] = {**base, "sensor_meta": meta}
        for view in ("latest", "history", "both"):
            out: str = text.render_text([record, record], view=view, now=now, width=120)
            assert "CPU" in out, (meta, view)
