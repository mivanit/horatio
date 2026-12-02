"""Synthetic sensor evidence only: no host tools, config or retained logs."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest


def test_sources_units_and_names_cannot_overwrite_each_other() -> None:
    from horatio import measurements as m

    rows = [
        m.reading(source, metric, "channel", "GPU 0 fan", value, unit)
        for source, metric, value, unit in (
            ("hwmon", "temps", 45, "C"),
            ("bmc", "temps", 55, "C"),
            ("hwmon", "fans", 1200, "RPM"),
            ("nvidia", "fans", 25, "%"),
            ("hwmon", "power", 110, "W"),
            ("rapl", "power", 120, "W"),
        )
    ]
    record = m.record(rows, "capture")
    assert sorted(record["temps"].values()) == [45, 55]
    assert sorted(record["fans"].values()) == [25, 1200]
    assert sorted(record["power"].values()) == [110, 120]
    assert {r["unit"] for r in record["sensor_meta"]["fans"].values()} == {"%", "RPM"}
    assert "power_total" not in record


def test_renames_and_gpu_index_changes_preserve_evidenced_identity() -> None:
    from horatio import measurements as m

    raw = {
        "id": "@pci/device/chip/temp1",
        "type": "temperature_core",
        "label": "Old",
        "value": 40,
    }
    before = m.hwmon(raw, "boot-a")
    after = m.hwmon({**raw, "label": "New"}, "boot-b")
    assert before and after and before["id"] == after["id"]
    gpu = {"index": 0, "uuid": "GPU-one", "temperature": 45}
    assert m.gpu([gpu], "a")[0]["id"] == m.gpu([{**gpu, "index": 2}], "b")[0]["id"]
    assert (
        m.gpu([gpu], "a")[0]["id"] != m.gpu([{**gpu, "uuid": "GPU-two"}], "a")[0]["id"]
    )
    fallback = {"index": 0, "temperature": 45}
    assert m.gpu([fallback], "a")[0]["id"] != m.gpu([fallback], "b")[0]["id"]
    assert m.gpu([fallback], "a")[0]["identity_scope"] == "boot"


def test_bmc_label_disambiguation_does_not_change_identity() -> None:
    from horatio import measurements as m

    raw = {"name": "Fan", "label": "Fan", "entity": "7.1", "value": 1000}
    before = m.collector({"status": "ok", "fans": [raw]}, "a")[0]
    after = m.collector({"status": "ok", "fans": [{**raw, "label": "Fan (7.1)"}]}, "b")[
        0
    ]
    assert before["id"] == after["id"]
    assert not m.collector({"status": "stale", "fans": [raw]}, "b")


def test_absent_collector_gpu_section_keeps_independent_gpu_readings() -> None:
    from horatio import measurements as m

    rows = m.gpu(
        [{"index": 0, "temperature": 45}],
        "boot",
        snapshot={"status": "ok", "gpus": None},
    )
    assert rows[0]["value"] == 45
    assert rows[0]["warning"] == 80


def test_power_total_is_measured_never_sum_max_or_residual() -> None:
    from horatio import measurements as m

    rows = [
        m.reading("bmc", "power", "meter", "System Power", 200, "W", role="total"),
        m.reading("hwmon", "power", "meter", "System Power", 210, "W", role="total"),
        m.reading("rapl", "power", "package", "CPU", 180, "W", role="reading"),
        m.reading("hwmon", "power", "package", "CPU", 190, "W", role="reading"),
        m.reading(
            "bmc", "power", "psu1", "PS1 Input Power", 200, "W", role="psu_input"
        ),
    ]
    record = m.record(rows, "capture")
    assert len(record["power"]) == 5
    assert record["power"][record["power_total"]] == 200
    assert not any(
        meta["label"] == "other" for meta in record["sensor_meta"]["power"].values()
    )
    assert "power_total" not in m.record(rows[2:], "capture")


def test_duplicate_unknown_channels_are_observation_scoped_not_overwritten() -> None:
    from horatio import measurements as m

    rows = [m.reading("bmc", "temps", "unknown", "Same", v, "C") for v in (40, 50)]
    first, second = m.record(rows, "first"), m.record(rows, "second")
    assert sorted(first["temps"].values()) == [40, 50]
    assert not set(first["temps"]) & set(second["temps"])
    assert all(
        r["identity_scope"] == "observation"
        for r in first["sensor_meta"]["temps"].values()
    )


def test_invalid_values_remain_gaps_and_zero_is_a_reading() -> None:
    from horatio import measurements as m

    for value in (None, float("nan"), float("inf"), -1, True):
        assert m.reading("hwmon", "power", "x", "Power", value, "W")["value"] is None
    assert m.reading("hwmon", "power", "x", "Power", 0, "W")["value"] == 0
    assert m.reading("hwmon", "temps", "x", "Cold", -10, "C")["value"] == -10


def test_smart_temperatures_use_only_current_associated_rows() -> None:
    from horatio import measurements as m

    current = {
        "device": "sda",
        "id": "wwid:current",
        "identity_scope": "hardware",
        "serial": "current",
        "health_status": "ok",
        "temperature_c": 40,
        "observed_at": 123,
    }
    rows = [
        current,
        {**current, "serial": "old", "collector_only": True},
        {**current, "serial": "stale", "health_status": "stale"},
    ]
    reading = m.drives(rows, "boot")
    assert len(reading) == 1
    assert reading[0]["value"] == 40
    assert reading[0]["observed_at"] == 123
    assert (reading[0]["warning"], reading[0]["critical"]) == (50, 60)


def test_smart_history_preserves_inventory_identity_with_duplicate_serials() -> None:
    from horatio import measurements as m
    from horatio import storage

    inventory = storage.Inventory(
        {
            device: {
                "device": device,
                "id": f"boot:one:{device}",
                "identity_scope": "boot",
                "serial": "DUP",
            }
            for device in ("sda", "sdb")
        },
        {"sda", "sdb"},
        [],
    )

    def temperatures(awake: set[str]) -> dict[str, Any]:
        health = {
            "status": "ok",
            "boot_id": "one",
            "drives": [
                {"device": device, "serial": "DUP", "temperature_c": value}
                for device, value in (("sda", 30), ("sdb", 40))
                if device in awake
            ],
        }
        rows = storage.physical_rows(
            inventory, storage.settings({}), health, boot="one"
        )
        return m.record(m.drives(rows, "one"), "capture")

    both = temperatures({"sda", "sdb"})
    first, second = temperatures({"sda"}), temperatures({"sdb"})
    assert sorted(both["temps"].values()) == [30, 40]
    assert list(first["temps"].values()) == [30]
    assert list(second["temps"].values()) == [40]
    assert first["temps"].keys().isdisjoint(second["temps"])
    assert both["temps"] == first["temps"] | second["temps"]
    assert all(
        r["identity_scope"] == "boot" for r in both["sensor_meta"]["temps"].values()
    )

    persistent = {
        "id": "wwid:unique",
        "identity_scope": "hardware",
        "device": "sda",
        "serial": "DUP",
        "health_status": "ok",
        "temperature_c": 30,
    }
    assert (
        m.drives([persistent], "one")[0]["id"]
        == m.drives([{**persistent, "device": "sdc"}], "two")[0]["id"]
    )


def test_history_projection_and_text_preserve_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, history, text
    from horatio import measurements as m

    temp = m.reading("bmc", "temps", "probe", "Board", 45, "C", warning=40)
    power = m.reading("bmc", "power", "meter", "System Power", 200, "W", role="total")
    record: dict[str, Any] = {
        "timestamp": "2026-11-27T12:00:00+00:00",
        **m.record([temp, power], "capture"),
    }
    before = json.dumps(record, sort_keys=True)

    async def recorded(*args: Any) -> Any:
        return [record], 0, False, 1.0

    monkeypatch.setattr(history, "_history_result", recorded)
    main = json.loads(bytes(asyncio.run(history.get_history()).body))["records"][0]
    side = json.loads(bytes(asyncio.run(history.get_history_field("temps")).body))[
        "records"
    ][0]
    assert "temps" not in main and "temps" not in main["sensor_meta"]
    assert (
        side["temps"] == record["temps"]
        and side["sensor_meta"]["temps"] == record["sensor_meta"]["temps"]
    )
    assert side["sensor_schema"] == 1
    assert json.dumps(record, sort_keys=True) == before
    assert text._worst_temp(record, 60) == 65
    monkeypatch.setitem(core.TEMP_THRESHOLDS, temp["id"], 50)
    assert text._worst_temp(record, 60) == 55
    lines = text._render_latest(record, False, datetime.now(timezone.utc))
    rendered = "\n".join(line for _, line in lines)
    assert (
        "Measured total: 200 W" in rendered and "System Power (bmc): 200 W" in rendered
    )


def test_recorder_uses_same_normalization_as_api() -> None:
    from tests.unit.test_sensor_fixes import _record

    hw = [
        {
            "id": "@board/chip/temp1",
            "type": "temperature_core",
            "label": "Board",
            "value": 40,
        }
    ]
    root = {
        "status": "ok",
        "temps": [{"name": "Board", "label": "Board", "entity": "7.1", "value": 50}],
    }
    record = _record(hw, root)
    assert sorted(record["temps"].values()) == [40, 50]
    assert {r["source"] for r in record["sensor_meta"]["temps"].values()} == {
        "hwmon",
        "bmc",
    }


def test_voltage_api_descriptors_and_history_keep_sources_and_signed_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import history, measurements
    from tests.unit.test_sensor_fixes import _record

    hw = [
        {"id": "@board/in0", "type": "voltage", "label": "Rail", "value": -12},
        {"id": "@board/in1", "type": "voltage", "label": "Off", "value": 0},
        {"id": "@board/in2", "type": "voltage", "label": "Unavailable", "value": None},
    ]
    root = {
        "status": "ok",
        "voltage": [
            {
                "name": "Rail",
                "label": "Rail",
                "id": "ipmi:7.1:60h",
                "entity": "7.1",
                "value": 12.1,
                "unit": "V",
            },
            # A status flag never has a number; it stays out of history.
            {
                "name": "VCORE PG",
                "label": "VCORE PG",
                "id": "ipmi:3.1:61h",
                "entity": "3.1",
                "value": None,
                "unit": "V",
                "kind": "discrete",
            },
        ],
    }
    record = _record(hw, root)
    assert not any("61h" in key for key in record["voltage"])
    assert sorted(
        value for value in record["voltage"].values() if value is not None
    ) == [-12, 0, 12.1]
    assert len(record["voltage"]) == 4
    expected = [measurements.hwmon(row, "boot") for row in hw] + measurements.collector(
        root, "boot"
    )
    assert all(
        row and row["id"] in record["voltage"] and row["unit"] == "V"
        for row in expected
        if row and row.get("kind") != "discrete"
    )
    assert {row["source"] for row in record["sensor_meta"]["voltage"].values()} == {
        "hwmon",
        "bmc",
    }

    async def recorded(*args: Any) -> Any:
        return [record], 0, False, 1.0

    monkeypatch.setattr(history, "_history_result", recorded)
    projected = json.loads(bytes(asyncio.run(history.get_history()).body))["records"][0]
    assert projected["voltage"] == record["voltage"]
    assert projected["sensor_meta"]["voltage"] == record["sensor_meta"]["voltage"]


def test_bmc_voltage_history_preserves_channel_identity_and_capture_failures() -> None:
    from horatio import measurements

    rows = [
        {
            "id": "ipmi:7.1:60h",
            "name": "Rail",
            "label": "Rail",
            "entity": "7.1",
            "value": 12.1,
            "unit": "V",
        },
        {
            "id": "ipmi:7.1:61h",
            "name": "Rail",
            "label": "Rail",
            "entity": "7.1",
            "value": 5.0,
            "unit": "V",
        },
    ]

    def capture(
        readings: list[dict[str, Any]], at: str, state: str = "ok"
    ) -> dict[str, Any]:
        return measurements.record(
            measurements.collector(
                {"status": "ok", "voltage_status": state, "voltage": readings}, "boot"
            ),
            at,
        )

    before = capture(rows, "before")
    after = capture(
        [
            {**rows[1], "name": "New", "label": "New", "value": 5.1},
            {**rows[0], "value": 12.2},
        ],
        "after",
    )
    assert len(before["voltage"]) == 2
    assert before["voltage"].keys() == after["voltage"].keys()
    first = next(key for key, value in before["voltage"].items() if value == 12.1)
    assert after["voltage"][first] == 12.2
    failed = capture(rows, "failed", "error")
    assert before["voltage"].keys() == failed["voltage"].keys()
    assert all(value is None for value in failed["voltage"].values())


def test_unparsed_line_in_a_fan_table_keeps_the_parsed_fans() -> None:
    """Only a failed voltage capture is partial; a fan table marked error by one
    odd line keeps the rows it did parse."""
    from horatio import measurements

    rows = measurements.collector(
        {
            "status": "ok",
            "fan_status": "error",
            "fans": [{"name": "Fan1", "entity": "7.1", "value": 4200.0}],
        },
        "boot",
    )
    assert [row["value"] for row in rows] == [4200.0]


def test_unknown_voltage_identity_is_live_only_across_inventory_changes(
    tmp_path: Path,
) -> None:
    import shutil

    from horatio import hwmon, measurements
    from tests.unit.test_hwmon import tree

    root = tree(
        tmp_path,
        {
            "hwmon/hwmon0/name": "board",
            "hwmon/hwmon0/in0_input": "1200",
            "hwmon/hwmon1/name": "board",
            "hwmon/hwmon1/in0_input": "5000",
        },
    )
    before = hwmon.read_sensors(root / "hwmon", root / "thermal")
    shutil.rmtree(root / "hwmon/hwmon0")
    after = hwmon.read_sensors(root / "hwmon", root / "thermal")
    assert (
        before[0]["label"] == after[0]["label"]
        and before[0]["value"] != after[0]["value"]
    )
    for raw in (before, after):
        rows = [
            row for item in raw if (row := measurements.hwmon(item, "boot")) is not None
        ]
        assert len(rows) == len(raw)
        assert all(row["identity_scope"] == "observation" for row in rows)
        assert "voltage" not in measurements.record(rows, "capture")
    # A partial read with no evidenced sensor number is also not a durable BMC channel.
    unknown = measurements.collector(
        {
            "status": "ok",
            "voltage": [{"name": "Rail", "entity": "7.1", "value": 12, "unit": "V"}],
        },
        "boot",
    )
    assert unknown[0]["identity_scope"] == "observation"
    assert "voltage" not in measurements.record(unknown, "capture")


def test_gpu_proxy_descriptors_and_response_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import app, core

    raw = [
        {"gpu_id": "nvidia0", "name": "Tesla P40", "temperature": 45},
        {"gpu_id": "amd0", "temperature": 50},
        {"gpu_id": "amd1", "temperature": 60},
        {"gpu_id": "intel0", "temperature": 55},
    ]

    async def request() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=raw))
        ) as upstream:
            monkeypatch.setattr(core, "_glances_client_shared", upstream)
            monkeypatch.setattr(
                app.APP.state, "glances_url", "http://fixture", raising=False
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app.APP),
                base_url="http://dashboard",
            ) as client:
                response = await client.get(
                    "/api/4/gpu", headers={"accept-encoding": "identity"}
                )
        assert response.status_code == 200
        assert int(response.headers["content-length"]) == len(response.content)
        row = response.json()[0]
        assert row["temperature"] == 45
        assert row["measurements"][0]["source"] == "glances"
        assert row["measurements"][0]["warning"] == 85
        descriptors = [g["measurements"][0] for g in response.json()]
        assert [g["gpu_index"] for g in descriptors] == [0, "amd0", "amd1", "intel0"]
        assert len({g["id"] for g in descriptors}) == 4

    asyncio.run(request())


def test_history_endpoints_survive_malformed_sensor_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-edited history line with a null or non-object sensor_meta used
    to make /api/history and /api/history/field/temps fail outright."""
    from horatio import history

    records: list[dict[str, Any]] = [
        {
            "timestamp": "2026-11-27T12:00:00+00:00",
            "sensor_schema": 1,
            "temps": {"a": 40},
            "sensor_meta": meta,
        }
        for meta in (None, [], {"temps": None})
    ]

    async def recorded(*args: Any) -> Any:
        return records, 0, False, 1.0

    monkeypatch.setattr(history, "_history_result", recorded)
    main = json.loads(bytes(asyncio.run(history.get_history()).body))
    side = json.loads(bytes(asyncio.run(history.get_history_field("temps")).body))
    assert main["count"] == side["count"] == 3
    assert [r.get("sensor_meta") for r in main["records"]] == [None, None, {}]
    assert [r["sensor_meta"] for r in side["records"]] == [
        {"temps": {}},
        {"temps": {}},
        {"temps": None},
    ]


def test_cached_voltage_history_keeps_evidence_and_its_original_read_time() -> None:
    from horatio import measurements

    snapshot = {
        "status": "ok",
        "ts": 1000,
        "voltage_status": "ok",
        "voltage_polled": False,
        "voltage_observed_at": 100,
        "voltage": [
            {"id": "ipmi:7.1:60h", "entity": "7.1", "label": "Rail", "value": 12.0}
        ],
    }
    rows = measurements.collector(snapshot, "boot")
    assert rows[0]["value"] == 12.0
    assert rows[0]["observed_at"] == 100
    record = measurements.record(rows, "now")
    assert list(record["voltage"].values()) == [12.0]
    meta = next(iter(record["sensor_meta"]["voltage"].values()))
    assert meta["retained"] is True
    assert meta["observed_at"] == 100
    snapshot["voltage_polled"] = True
    assert list(
        measurements.record(measurements.collector(snapshot, "boot"), "now")[
            "voltage"
        ].values()
    ) == [12.0]
    snapshot["voltage_status"] = "disabled"
    assert measurements.collector(snapshot, "boot") == []


def test_bmc_table_metadata_does_not_age_or_disable_rapl() -> None:
    from horatio import measurements

    snapshot = {
        "status": "ok",
        "ts": 1000,
        "current_status": "ok",
        "current_polled": False,
        "current_observed_at": 100,
        "power": [
            {"name": "Pwr Consumption", "entity": "7.1", "value": 300, "unit": "W"},
            {"name": "CPU 0", "entity": "rapl", "value": 10, "unit": "W"},
        ],
    }
    rows = measurements.collector(snapshot, "boot")
    assert [
        (r["source"], r["observed_at"], r.get("retained", False)) for r in rows
    ] == [("bmc", 100, True), ("rapl", 1000, False)]
    snapshot["current_status"] = "disabled"
    assert [r["source"] for r in measurements.collector(snapshot, "boot")] == ["rapl"]
