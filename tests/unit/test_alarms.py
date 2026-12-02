"""The alarm history: when each alarm started, changed and cleared, whoever raised
it; the event log; /api/alarms as one list; and when a service outage began."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest


def item(key: str, text: str = "", value: Any = None) -> dict[str, Any]:
    return {
        "key": key,
        "text": text or key,
        **({"value": value} if value is not None else {}),
    }


def kinds(events: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    return [(e["event"], e.get("key")) for e in events]


# ---- one source's alarms against what was known of them -------------------------


def test_first_sight_is_initial_then_since_is_carried_and_changes_are_events() -> None:
    from horatio import alarm_state

    known: dict[str, dict[str, Any]]
    events: list[dict[str, Any]]
    known, events = alarm_state.track_alarms(
        None, [item("disk", "sde: reallocated=8", 8)], [], 100, 1
    )
    assert known == {
        "disk": {
            "key": "disk",
            "text": "sde: reallocated=8",
            "value": 8,
            "since": 100,
            "initial": True,
        }
    }
    assert events == [{"event": "raised", **known["disk"]}]

    # Still there with another text and the same value: nothing happened.
    same: dict[str, dict[str, Any]]
    same, events = alarm_state.track_alarms(
        known, [item("disk", "sdf: reallocated=8", 8)], [], 200, 1
    )
    assert events == []
    assert (same["disk"]["since"], same["disk"]["text"], same["disk"]["initial"]) == (
        100,
        "sdf: reallocated=8",
        True,
    )
    assert known["disk"]["text"] == "sde: reallocated=8", "the input is not changed"

    # The counter moved, and a second alarm appeared: that one has a real start.
    moved: dict[str, dict[str, Any]]
    moved, events = alarm_state.track_alarms(
        same,
        [item("disk", "sdf: reallocated=9", 9), item("md", "md0: DEGRADED")],
        [],
        300,
        1,
    )
    assert events == [
        {
            "event": "changed",
            "key": "disk",
            "text": "sdf: reallocated=9",
            "value": 9,
            "since": 100,
            "initial": True,
            "was": 8,
        },
        {"event": "raised", "key": "md", "text": "md0: DEGRADED", "since": 300},
    ]
    # Junk in a snapshot is skipped, not tracked.
    assert alarm_state.track_alarms(
        {}, ["x", {"text": "no key"}, item("ok")], [], 1, 1
    )[0].keys() == {"ok"}


def test_a_severity_carried_as_the_value_changes_as_a_severity() -> None:
    """Filesystem and ZFS capacity alarms give their severity as their value too:
    warning to critical must be a severity change, the one a phone hears about."""
    from horatio import alarm_state

    fs = {"key": "filesystem/fs:uuid:a/capacity", "text": "/: 86% full"}
    known, _ = alarm_state.track_alarms(
        {}, [{**fs, "severity": "warning", "value": "warning"}], [], 100, 1
    )
    _, events = alarm_state.track_alarms(
        known,
        [{**fs, "text": "/: 96% full", "severity": "critical", "value": "critical"}],
        [],
        200,
        1,
    )
    assert [(e["event"], e.get("reason"), e.get("was")) for e in events] == [
        ("changed", "severity", "warning")
    ]


def test_gone_is_cleared_only_when_checked() -> None:
    from horatio import alarm_state

    known: dict[str, dict[str, Any]] = alarm_state.track_alarms(
        {}, [item("smart/S1/health"), item("unit/x.service")], [], 100, 1
    )[0]
    # The drive is asleep (not in `checked`); the unit list was read.
    after: dict[str, dict[str, Any]]
    events: list[dict[str, Any]]
    after, events = alarm_state.track_alarms(known, [], ["unit"], 1000, 1)
    assert events == [
        {
            "event": "cleared",
            "key": "unit/x.service",
            "text": "unit/x.service",
            "since": 100,
            "active_for_s": 900,
        }
    ]
    assert after == {
        "smart/S1/health": {
            "key": "smart/S1/health",
            "text": "smart/S1/health",
            "since": 100,
            "unchecked_since": 1000,
            "unchecked": 1,
        }
    }
    # Still asleep: the first unchecked time stays. Awake and failing: the same alarm.
    after, events = alarm_state.track_alarms(after, [], ["unit"], 2000, 1)
    assert (after["smart/S1/health"]["unchecked_since"], events) == (1000, [])
    back: dict[str, dict[str, Any]]
    back, events = alarm_state.track_alarms(
        after, [item("smart/S1/health")], ["smart/S1"], 3000, 1
    )
    assert (back["smart/S1/health"], events) == (
        {"key": "smart/S1/health", "text": "smart/S1/health", "since": 100},
        [],
    )
    # A prefix covers a key only at a "/" boundary.
    assert alarm_state.track_alarms(known, [], ["smart/S", "uni"], 1000, 1)[1] == []
    # Asleep for more than 30 days: dropped, and the log says so.
    assert alarm_state.ALARM_HELD_EXPIRE_SEC is not None
    late: float = 1000 + alarm_state.ALARM_HELD_EXPIRE_SEC + 1
    after, events = alarm_state.track_alarms(after, [], [], late, 1)
    assert after == {} and kinds(events) == [("expired", "smart/S1/health")]
    assert events[0]["unchecked_since"] == 1000
    # `checked` None: a source that judges everything every time.
    assert kinds(alarm_state.track_alarms(known, [], None, 500, 1)[1]) == [
        ("cleared", "smart/S1/health"),
        ("cleared", "unit/x.service"),
    ]


def test_a_flapping_alarm_must_be_absent_three_times_to_clear() -> None:
    from horatio import alarm_state

    known: dict[str, dict[str, Any]] = alarm_state.track_alarms(
        {}, [item("gpu/0/temp/core")], [], 100, 3
    )[0]
    events: list[dict[str, Any]]
    now: int
    for now, absent in ((160, 1), (220, 2)):
        known, events = alarm_state.track_alarms(known, [], ["gpu"], now, 3)
        assert (known["gpu/0/temp/core"]["absent"], events) == (absent, [])
    # Back before the third: the same alarm, the same start, no line written.
    known, events = alarm_state.track_alarms(
        known, [item("gpu/0/temp/core")], ["gpu"], 280, 3
    )
    assert (known["gpu/0/temp/core"], events) == (
        {"key": "gpu/0/temp/core", "text": "gpu/0/temp/core", "since": 100},
        [],
    )
    for now in (340, 400):
        known, events = alarm_state.track_alarms(known, [], ["gpu"], now, 3)
    known, events = alarm_state.track_alarms(known, [], ["gpu"], 460, 3)
    assert known == {} and kinds(events) == [("cleared", "gpu/0/temp/core")]


def test_a_clear_after_a_reboot_says_so_however_late_it_comes() -> None:
    from horatio import alarm_state

    # The 60 s source clears on the third absence, long after the first snapshot
    # of the new boot: the alarm remembers the boot it was last seen on.
    known: dict[str, dict[str, Any]] = alarm_state.track_alarms(
        {}, [item("gpu/0/ecc")], [], 100, 3, "boot-a"
    )[0]
    assert known["gpu/0/ecc"]["boot"] == "boot-a"
    events: list[dict[str, Any]] = []
    now: int
    for now in (160, 220, 280):
        known, events = alarm_state.track_alarms(known, [], ["gpu"], now, 3, "boot-b")
    assert [(e["event"], e.get("after_boot")) for e in events] == [("cleared", True)]
    # The same boot throughout, or a boot nobody named: not said.
    for boots in (("boot-a", "boot-a"), ("boot-a", None), (None, "boot-b")):
        known = alarm_state.track_alarms({}, [item("x")], [], 100, 1, boots[0])[0]
        assert (
            "after_boot"
            not in alarm_state.track_alarms(known, [], ["x"], 200, 1, boots[1])[1][0]
        )
    # Still there on the new boot: it belongs to that boot from now on.
    known = alarm_state.track_alarms({}, [item("x")], [], 100, 1, "boot-a")[0]
    known = alarm_state.track_alarms(known, [item("x")], [], 200, 1, "boot-b")[0]
    assert (
        "after_boot"
        not in alarm_state.track_alarms(known, [], ["x"], 300, 1, "boot-b")[1][0]
    )


def test_hidden_keys_stay_and_everything_else_under_a_checked_prefix_goes() -> None:
    from horatio import alarm_state

    # A journal storm: ten messages known, the collector prints eight and says
    # the other two still exist. Next run, five of the ten are no longer there.
    known: dict[str, dict[str, Any]] = alarm_state.track_alarms(
        {}, [item(f"journal/{n}") for n in range(10)], ["journal"], 100, 1
    )[0]
    after: dict[str, dict[str, Any]]
    events: list[dict[str, Any]]
    after, events = alarm_state.track_alarms(
        known,
        [item(f"journal/{n}") for n in range(3)],
        ["journal"],
        1000,
        1,
        hidden=["journal/3", "journal/4"],
    )
    assert sorted(after) == [f"journal/{n}" for n in range(5)]
    assert after["journal/4"] == known["journal/4"], "a hidden alarm is left as it was"
    assert sorted(e["key"] for e in events) == [f"journal/{n}" for n in range(5, 10)]
    assert {e["event"] for e in events} == {"cleared"}


def test_odd_input_is_dropped_not_tracked_wrongly() -> None:
    from horatio import alarm_state

    known: dict[str, dict[str, Any]]
    events: list[dict[str, Any]]
    # The same key twice in one snapshot: the first one counts, and the next
    # snapshot does not raise it again.
    twice: list[dict[str, Any]] = [item("k", "first", 1), item("k", "second", 2)]
    known, events = alarm_state.track_alarms({}, twice, [], 100, 1)
    assert (known["k"]["text"], kinds(events)) == ("first", [("raised", "k")])
    assert alarm_state.track_alarms(known, twice, [], 200, 1)[1] == []
    # A value that is not a count or a word is not kept (NaN would also make the
    # API's JSON unreadable, and never equal itself).
    nan: dict[str, Any] = {"key": "n", "text": "t", "value": float("nan")}
    known, events = alarm_state.track_alarms(
        {}, [nan, {"key": "l", "text": "t", "value": [1]}], [], 100, 1
    )
    assert "value" not in known["n"] and "value" not in known["l"]
    assert (
        alarm_state.track_alarms(known, [nan], ["l"], 200, 1)[1][0]["event"]
        == "cleared"
    )
    assert alarm_state.alarm_rows("state", [nan, {"key": ["x"], "text": "T"}], {})[
        1
    ] == {
        "source": "state",
        "key": None,
        "text": "T",
        "value": None,
        "since": None,
        "initial": None,
    }
    assert alarm_state.alarm_rows("state", None, {}, texts="not a list") == []
    # The clock stepped back between raise and clear: no negative duration.
    known = alarm_state.track_alarms({}, [item("c")], [], 5000, 1)[0]
    assert (
        alarm_state.track_alarms(known, [], ["c"], 4000, 1)[1][0]["active_for_s"] == 0
    )


def test_unchecked_observations_reset_the_clear_count() -> None:
    from horatio import alarm_state

    known: dict[str, dict[str, Any]] = alarm_state.track_alarms(
        {}, [item("x")], [], 0, 3
    )[0]
    events: list[dict[str, Any]] = []
    # Even two healthy readings are discarded when the next snapshot is unknown.
    for start in (0, 180):
        for offset, absent in ((60, 1), (120, 2)):
            known, events = alarm_state.track_alarms(
                known, [], ["x"], start + offset, 3
            )
            assert (known["x"]["absent"], events) == (absent, [])
        known, events = alarm_state.track_alarms(known, [], [], start + 180, 3)
        assert events == [] and "absent" not in known["x"]
        assert known["x"]["since"] == 0

    # Three consecutive checked, healthy observations still clear it normally.
    for now, absent in ((420, 1), (480, 2)):
        known, events = alarm_state.track_alarms(known, [], ["x"], now, 3)
        assert (known["x"]["absent"], events) == (absent, [])
    known, events = alarm_state.track_alarms(known, [], ["x"], 540, 3)
    assert kinds(events) == [("cleared", "x")] and known == {}


# ---- snapshots of a source over time ---------------------------------------------


def test_observe_stamps_events_and_logs_gaps_and_boots() -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    boot: dict[str, Any] = {
        "id": "b2",
        "kernel": "6.8.0-149",
        "previous": {"clean": False},
    }
    first: list[dict[str, Any]] = alarm_state.observe_alarms(
        memory,
        "state",
        [item("ecc/uncorrectable", "ECC: 1", 1)],
        ["ecc"],
        1000,
        "b1",
        {"id": "b1"},
    )
    assert first == [
        {
            "timestamp": "1970-01-01T00:16:40+00:00",
            "source": "state",
            "event": "raised",
            "key": "ecc/uncorrectable",
            "text": "ECC: 1",
            "value": 1,
            "since": 1000,
            "initial": True,
        }
    ]
    assert memory["state"]["ts"] == 1000 and memory["state"]["boot_id"] == "b1"
    # 15 minutes later, nothing new: no lines.
    assert (
        alarm_state.observe_alarms(
            memory,
            "state",
            [item("ecc/uncorrectable", "ECC: 1", 1)],
            ["ecc"],
            1900,
            "b1",
        )
        == []
    )
    # Three hours later, on a new boot whose counters start from zero.
    later: list[dict[str, Any]] = alarm_state.observe_alarms(
        memory, "state", [], ["ecc"], 1900 + 3 * 3600, "b2", boot
    )
    assert [(e["event"], e["source"]) for e in later] == [
        ("gap", "state"),
        ("boot", "state"),
        ("cleared", "state"),
    ]
    assert (later[0]["from"], later[0]["to"]) == (
        "1970-01-01T00:31:40+00:00",
        "1970-01-01T03:31:40+00:00",
    )
    assert (later[1]["id"], later[1]["previous"]) == ("b2", {"clean": False})
    assert later[2]["after_boot"] is True
    assert "boot" not in later[2], "which boot an alarm was seen on is not for the log"
    # The 60 s source calls three missed minutes a gap; two are not.
    alarm_state.observe_alarms(memory, "sensors", [], [], 1000)
    assert alarm_state.observe_alarms(memory, "sensors", [], [], 1120) == []
    assert kinds(alarm_state.observe_alarms(memory, "sensors", [], [], 1400)) == [
        ("gap", None)
    ]


def test_a_failed_save_keeps_the_old_file_and_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """core._atomic_write, which the alarm memory, action receipts and the
    password use: a failure leaves the previous content and no stray file. The
    memory helpers also follow a patched ALARM_MEMORY_FILE (they once bound it
    when defined)."""
    from horatio import alarm_state, core

    path: Path = tmp_path / "memory" / "alarms-state.json"
    monkeypatch.setattr(alarm_state, "ALARM_MEMORY_FILE", path)
    alarm_state._save_alarm_memory({"state": {"ts": 1, "alarms": {}}})
    assert alarm_state._load_alarm_memory()["state"]["ts"] == 1

    def no_disk(descriptor: int) -> None:
        raise OSError("disk went away")

    monkeypatch.setattr(core.os, "fsync", no_disk)
    with pytest.raises(OSError):
        alarm_state._save_alarm_memory({"state": {"ts": 2, "alarms": {}}})
    assert alarm_state._alarm_io_errors["memory_write"] == "disk went away"
    assert json.loads(path.read_text())["state"]["ts"] == 1, "the old memory stays"
    assert [p.name for p in path.parent.iterdir()] == [path.name], "no temp file"


def test_memory_file_round_trips_and_a_bad_one_starts_over(tmp_path: Path) -> None:
    from horatio import alarm_state

    path: Path = tmp_path / "logs" / "alarms-state.json"
    assert alarm_state._load_alarm_memory(path) == {}, "no file yet"
    memory: dict[str, Any] = {}
    alarm_state.observe_alarms(memory, "state", [item("a")], [], 1000, "b1")
    alarm_state._save_alarm_memory(memory, path)
    assert alarm_state._load_alarm_memory(path) == memory
    assert [p.name for p in path.parent.iterdir()] == ["alarms-state.json"], (
        "no temp file left"
    )
    path.write_text("{not json")
    blocked = alarm_state._load_alarm_memory(path)["dashboard"]["drive_registry"]
    assert blocked["blocked"] and blocked["evidence"] == "{not json"
    # One entry that makes no sense costs only itself, not every later pass.
    good: dict[str, Any] = memory["state"]["alarms"]["a"]
    odd: dict[str, Any] = {
        "a": good,
        "b": {**good, "key": "b", "absent": "two"},
        "c": {**good, "key": "c", "unchecked_since": "yesterday"},
        "d": {**good, "key": "d", "since": 1e18},
        "e": {**good, "key": "not e"},
        "f": "x",
    }
    path.write_text(
        json.dumps({"state": {**memory["state"], "boot_id": 7, "alarms": odd}})
    )
    assert alarm_state._load_alarm_memory(path) == {
        "state": {"ts": 1000, "boot_id": None, "alarms": {"a": good}}
    }
    # Only what the tracker could have written is taken back.
    path.write_text(
        json.dumps(
            {
                "state": memory["state"],
                "elsewhere": memory["state"],
                "sensors": {"ts": "x", "alarms": {}},
            }
        )
    )
    assert alarm_state._load_alarm_memory(path).keys() == {"state"}


def snapshot(
    ts: float, items: list[dict[str, Any]], checked: list[str], **more: Any
) -> dict[str, Any]:
    return {
        "status": "ok",
        "age_sec": 1,
        "schema": 1,
        "ts": ts,
        "alarms": [i["text"] for i in items],
        "alarm_items": items,
        "checked": checked,
        **more,
    }


def test_voltage_schedule_holds_faults_and_counts_only_actual_healthy_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    keys = ["bmc/voltage/ipmi:10.1:60", "capture/voltage", "unparsed/voltage"]
    world = {"sensors": snapshot(1000, [item(k) for k in keys], keys)}
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            world["sensors"] if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms,
        "_server_findings_or_none",
        lambda: {"alarm_items": [], "checked": []},
    )

    def run(ts: int, *, polled: bool, status: str = "ok") -> None:
        observed = ts if polled else world["sensors"].get("voltage_observed_at", 1000)
        world["sensors"] = snapshot(
            ts,
            [],
            keys if polled and status == "ok" else [],
            voltage_polled=polled,
            voltage_status=status,
            voltage_observed_at=observed,
        )
        asyncio.run(alarms.track_alarms_once())

    asyncio.run(alarms.track_alarms_once())
    run(1060, polled=False)
    held = alarm_state.held_rows("sensors", world["sensors"], alarm_state._alarm_memory)
    assert {row["key"] for row in held} == set(keys)
    assert {row["unchecked_since"] for row in held} == {1000}
    # Three ordinary snapshots must not clear errors from a skipped table.
    for ts in (1120, 1180, 1240):
        run(ts, polled=False)
    assert set(alarm_state._alarm_memory["sensors"]["alarms"]) == set(keys)
    run(1900, polled=True)
    run(1960, polled=False)
    assert all(
        row["absent"] == 1
        for row in alarm_state._alarm_memory["sensors"]["alarms"].values()
    )
    # An actual failed read breaks the recovery streak. Its scheduled skips
    # remain held without inventing more attempts or repeating events.
    run(2800, polled=True, status="error")
    run(2860, polled=False, status="error")
    assert all(
        "absent" not in row
        for row in alarm_state._alarm_memory["sensors"]["alarms"].values()
    )
    for ts in (3700, 4600):
        run(ts, polled=True)
        run(ts + 60, polled=False)
        assert set(alarm_state._alarm_memory["sensors"]["alarms"]) == set(keys)
    run(5500, polled=True)
    assert alarm_state._alarm_memory["sensors"]["alarms"] == {}
    events = [e for e in alarm_state._read_events() if e["source"] == "sensors"]
    assert [e["event"] for e in events if e["event"] != "gap"] == [
        "raised",
        "raised",
        "raised",
        "cleared",
        "cleared",
        "cleared",
    ]


@pytest.mark.parametrize("status", ["disabled", "unavailable"])
def test_voltage_disabled_or_unavailable_breaks_recovery_streak(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    from horatio import alarm_state, alarms, system

    key = "bmc/voltage/ipmi:10.1:60"
    alarm_state.observe_alarms(
        alarm_state._alarm_memory, "sensors", [item(key)], [], 1000
    )
    alarm_state.observe_alarms(alarm_state._alarm_memory, "sensors", [], [key], 1900)
    current = snapshot(
        1960,
        [],
        [],
        voltage_polled=False,
        voltage_status=status,
        voltage_observed_at=1900,
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms,
        "_server_findings_or_none",
        lambda: {"alarm_items": [], "checked": []},
    )
    asyncio.run(alarms.track_alarms_once())
    held = alarm_state._alarm_memory["sensors"]["alarms"][key]
    assert "absent" not in held
    assert held["unchecked_since"] == 1960


def test_cached_voltage_fault_is_discovered_after_dashboard_was_away() -> None:
    from horatio import alarm_state

    key = "bmc/voltage/ipmi:10.1:60"
    memory: dict[str, Any] = {}
    fault = item(key, "Voltage: critical", 100)

    def cached(ts: int, observed: int) -> list[dict[str, Any]]:
        return alarm_state.observe_alarms(
            memory,
            "sensors",
            [fault],
            [],
            ts,
            unchanged=("bmc/voltage/",),
            held_since=observed,
        )

    events = cached(1060, 1000)
    assert kinds(events) == [("raised", key)]
    assert events[0]["timestamp"] == alarm_state._iso(1000)
    held = memory["sensors"]["alarms"][key]
    # The snapshot still lists the fault from its last read: active, not unchecked.
    assert held["since"] == 1000 and "unchecked_since" not in held
    assert cached(1120, 1000) == []
    # A later changed reading can also have happened while the server was away.
    fault = item(key, "Voltage: critical", 90)
    events = cached(1960, 1900)
    assert kinds(events) == [("gap", None), ("changed", key)]
    assert events[-1]["timestamp"] == alarm_state._iso(1900)
    assert memory["sensors"]["alarms"][key]["since"] == 1000
    assert cached(2020, 1900) == []


def test_cached_voltage_evidence_is_consumed_once_and_survives_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    key = "bmc/voltage/ipmi:10.1:60"
    current = snapshot(
        1060,
        [],
        [],
        voltage_polled=False,
        voltage_status="ok",
        voltage_observed_at=1000,
        voltage_alarm_items=[item(key, "Voltage critical", 100)],
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms,
        "_server_findings_or_none",
        lambda: {"alarm_items": [], "checked": []},
    )
    asyncio.run(alarms.track_alarms_once())
    projected = alarm_state.with_alarm_history(
        "sensors", current, alarm_state._alarm_memory
    )
    assert projected["alarm_items"] == []
    assert [row["key"] for row in projected["alarm_held"]] == [key]
    assert alarm_state._load_alarm_memory()["sensors"]["voltage_observed_at"] == 1000
    # A successful retirement removes the occurrence but retains the consumed
    # read boundary. A restart must not resurrect it from cached evidence.
    del alarm_state._alarm_memory["sensors"]["alarms"][key]
    alarm_state._save_alarm_memory(alarm_state._alarm_memory)
    alarm_state._alarm_memory = alarm_state._load_alarm_memory()
    current["ts"] = 1120
    asyncio.run(alarms.track_alarms_once())
    assert alarm_state._alarm_memory["sensors"]["alarms"] == {}
    current.update(ts=1960, voltage_observed_at=1900)
    asyncio.run(alarms.track_alarms_once())
    assert alarm_state._alarm_memory["sensors"]["alarms"][key]["since"] == 1900


@pytest.mark.parametrize("latched", [False, True])
def test_missed_identical_voltage_fault_breaks_recovery_or_reopens_latch(
    monkeypatch: pytest.MonkeyPatch,
    latched: bool,
) -> None:
    from horatio import alarm_state, alarms, core, system

    key = "bmc/voltage/ipmi:10.1:60"
    fault = item(key, "Voltage critical", 100)
    monkeypatch.setitem(
        core._CONFIG, "alarm_latch", [f"sensors:{key}"] if latched else []
    )
    current = snapshot(
        1000,
        [fault],
        [key],
        voltage_polled=True,
        voltage_status="ok",
        voltage_observed_at=1000,
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms,
        "_server_findings_or_none",
        lambda: {"alarm_items": [], "checked": []},
    )
    asyncio.run(alarms.track_alarms_once())
    for ts in (1900, 2800, 3700) if latched else (1900, 2800):
        current.update(ts=ts, alarm_items=[], alarms=[], voltage_observed_at=ts)
        asyncio.run(alarms.track_alarms_once())
    before = alarm_state._alarm_memory["sensors"]["alarms"][key]
    if latched:
        assert before["cleared_at"] == 3700
    else:
        assert before["absent"] == 2
    # The same fault returned while the dashboard was away. A later scheduled
    # skip carries that new observation even though its text/value are identical.
    current.update(
        ts=4660,
        voltage_polled=False,
        voltage_observed_at=4600,
        checked=[],
        voltage_alarm_items=[fault],
    )
    asyncio.run(alarms.track_alarms_once())
    caught_up = alarm_state._alarm_memory["sensors"]["alarms"][key]
    assert "absent" not in caught_up and "cleared_at" not in caught_up
    assert caught_up["unchecked_since"] == 4600
    reopened = [e for e in alarm_state._read_events() if e["event"] == "reopened"]
    assert len(reopened) == int(latched)
    if latched:
        assert reopened[0]["timestamp"] == alarm_state._iso(4600)
    current["ts"] = 4720
    asyncio.run(alarms.track_alarms_once())
    assert alarm_state._alarm_memory["sensors"]["alarms"][key] == caught_up


def test_the_tracker_follows_all_three_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import alarm_state, alarms, system

    disk: dict[str, Any] = item("smart/S1/reallocated", "sde: reallocated=8", 8)
    world: dict[str, Any] = {
        "state": snapshot(1000, [disk], ["smart/S1"], boot_id="b1"),
        # A collector from before alarm keys: nothing to go by, so not tracked.
        "sensors": {"status": "ok", "age_sec": 1, "ts": 1000, "alarms": ["GPU 0: hot"]},
        "fans": [],
    }
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: world[
            "sensors" if path == system.SENSORS_PATH else "state"
        ],
    )
    monkeypatch.setattr(
        alarm_state,
        "get_hw_sensors",
        lambda: {
            "alarm_items": world["fans"],
            "checked": world.get("readable", ["fan/cpu"]),
        },
    )

    def log() -> list[tuple[str, str, str | None]]:
        return [
            (e["source"], e["event"], e.get("key")) for e in alarm_state._read_events()
        ]

    def run() -> None:
        asyncio.run(alarms.track_alarms_once())

    run()
    assert log() == [("state", "raised", "smart/S1/reallocated")]
    assert alarm_state._alarm_memory.keys() == {"state", "dashboard"}
    run()  # the same snapshots again: nothing to say
    assert len(log()) == 1
    # The collector ran again and the count grew; a fan fell below its minimum.
    world["state"] = snapshot(
        1900,
        [{**disk, "text": "sde: reallocated=9", "value": 9}],
        ["smart/S1"],
        boot_id="b1",
    )
    world["fans"] = [item("fan/cpu", "fan cpu: 0 RPM, below its 300 RPM minimum")]
    run()
    assert log()[1:] == [
        ("state", "changed", "smart/S1/reallocated"),
        ("dashboard", "raised", "fan/cpu"),
    ]
    fan: dict[str, Any] = alarm_state._alarm_memory["dashboard"]["alarms"]["fan/cpu"]
    assert "initial" not in fan and abs(fan["since"] - time.time()) < 60
    # What the tracker knows survives a restart of the server.
    assert alarm_state._load_alarm_memory() == alarm_state._alarm_memory

    # The log cannot be written: the memory does not move on, so nothing is lost.
    world["state"] = snapshot(2800, [], ["smart/S1"], boot_id="b1")
    before: dict[str, Any] = alarm_state._alarm_memory
    real_append: Any = alarm_state._append_events

    def full_disk(events: list[dict[str, Any]]) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(alarm_state, "_append_events", full_disk)
    run()
    assert alarm_state._alarm_memory is not before and len(log()) == 3
    assert alarms._pending_events, "observations advance while their events wait"
    monkeypatch.setattr(alarm_state, "_append_events", real_append)
    run()
    assert log()[3] == ("state", "cleared", "smart/S1/reallocated")
    # The log was written but the memory could not be saved: the lines are not
    # written a second time while the server keeps running.
    world["state"] = snapshot(3700, [disk], ["smart/S1"], boot_id="b1")
    real_save: Any = alarm_state._save_alarm_memory

    def cannot_save(memory: dict[str, Any]) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", cannot_save)
    run()  # logged and notified once, not raised: actions still run this pass
    assert alarms._alarm_save_failed
    monkeypatch.setattr(alarm_state, "_save_alarm_memory", real_save)
    run()
    assert not alarms._alarm_save_failed
    assert log()[4:] == [("state", "raised", "smart/S1/reallocated")]
    world["state"] = snapshot(4600, [], ["smart/S1"], boot_id="b1")
    run()
    assert log()[5] == ("state", "cleared", "smart/S1/reallocated")

    # The fan stopped answering: its alarm is not listed, and not known to be gone.
    world["fans"], world["readable"] = [], []
    lines: int = len(log())
    for _ in range(4):
        run()
    assert len(log()) == lines
    assert (
        "unchecked_since" in alarm_state._alarm_memory["dashboard"]["alarms"]["fan/cpu"]
    )
    # It answers again and is fine, three passes in a row.
    world["readable"] = ["fan/cpu"]
    run()
    run()
    assert len(log()) == lines
    run()
    assert log()[lines] == ("dashboard", "cleared", "fan/cpu")

    # One source that makes no sense costs only itself: the others are followed.
    world["state"] = snapshot(5500, [disk], ["smart/S1"], boot_id="b1")
    world["sensors"] = snapshot(5500, [item("gpu/0/slowdown")], ["gpu"])
    monkeypatch.setattr(
        alarm_state, "observe_alarms", flaky(alarm_state.observe_alarms)
    )
    run()
    assert log()[lines + 1 :] == [("sensors", "raised", "gpu/0/slowdown")]


def flaky(real: Any) -> Any:
    """observe_alarms that fails for the 15-min source only."""

    def observe(memory: dict[str, Any], source: str, *args: Any, **kwargs: Any) -> Any:
        if source == "state":
            raise ValueError("a snapshot nobody expected")
        return real(memory, source, *args, **kwargs)

    return observe


def test_a_gap_is_the_trackers_own_when_the_tracker_was_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    now: float = time.time()
    world: dict[str, Any] = {
        "state": snapshot(now - 4000, [], []),
        "sensors": snapshot(now - 4000, [], []),
    }
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: world[
            "sensors" if path == system.SENSORS_PATH else "state"
        ],
    )
    monkeypatch.setattr(
        alarm_state, "get_hw_sensors", lambda: {"alarm_items": [], "checked": []}
    )

    def gaps() -> list[str]:
        return [e["source"] for e in alarm_state._read_events() if e["event"] == "gap"]

    asyncio.run(alarms.track_alarms_once())
    # The server was down for an hour; both collectors kept running meanwhile.
    alarm_state._alarm_memory["dashboard"]["ts"] = now - 3600
    world["state"] = snapshot(now - 10, [], [])
    world["sensors"] = snapshot(now - 10, [], [])
    asyncio.run(alarms.track_alarms_once())
    assert gaps() == ["dashboard"], "not blamed on the collectors"
    # The server runs; the 60 s collector stops for ten minutes and comes back.
    world["sensors"] = snapshot(now + 600, [], [])
    asyncio.run(alarms.track_alarms_once())
    assert gaps() == ["dashboard", "sensors"]


# ---- what the API serves -----------------------------------------------------------


def test_read_events_takes_the_tail_and_skips_what_is_not_an_event(
    tmp_path: Path,
) -> None:
    from horatio import alarm_state

    log: Path = tmp_path / "events.jsonl"
    assert alarm_state._read_events(log) == [], "no log yet"
    lines: list[str] = [
        json.dumps({"timestamp": f"t{n}", "event": "raised", "key": f"k{n}"})
        for n in range(6)
    ]
    # A torn line, a line that is not an object, one without an event, and no
    # final newline (a line is being appended right now).
    log.write_text(
        "\n".join([*lines[:3], '{"timestamp": "t', "[1]", '{"key": "x"}', *lines[3:]])
    )
    assert [e["key"] for e in alarm_state._read_events(log)] == [
        f"k{n}" for n in range(6)
    ]
    assert [e["key"] for e in alarm_state._read_events(log, limit=2)] == ["k4", "k5"]
    # Reading only the end of a long log drops the line the read began inside.
    assert [
        e["key"] for e in alarm_state._read_events(log, max_bytes=len(lines[5]) + 10)
    ] == ["k5"]
    assert alarm_state._read_events(tmp_path) == [], "unreadable: no events"


def services(*targets: dict[str, Any], stale: bool = False) -> dict[str, Any]:
    return {"stale": stale, "targets": list(targets)}


def test_snapshots_are_served_with_since_and_what_could_not_be_rechecked() -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    alarm_state.observe_alarms(
        memory, "state", [item("a", "A", 1), item("b", "B")], [], 1000
    )
    live: dict[str, Any] = snapshot(1900, [item("a", "A now", 2), item("new", "N")], [])
    alarm_state.observe_alarms(memory, "state", live["alarm_items"][:1], [], 1900)
    served: dict[str, Any] = alarm_state.with_alarm_history("state", live, memory)
    assert served["alarm_items"] == [
        {"key": "a", "text": "A now", "value": 2, "since": 1000, "initial": True},
        # Not seen by the tracker yet (it runs every 30 s): no start to give.
        {"key": "new", "text": "N"},
    ]
    assert served["alarm_held"] == [
        {
            "key": "b",
            "text": "B",
            "since": 1000,
            "initial": True,
            "unchecked_since": 1900,
        }
    ]
    assert served["alarms"] == live["alarms"] and "alarm_held" not in live
    # A collector without alarm keys, or one newer than this server understands,
    # is served as it is: what the tracker remembers of it is old.
    old: dict[str, Any] = {"status": "ok", "ts": 1, "alarms": ["x"]}
    assert alarm_state.with_alarm_history("state", old, memory) is old
    newer: dict[str, Any] = {**live, "schema": 2}
    assert alarm_state.with_alarm_history("state", newer, memory) is newer
    assert alarm_state.held_rows("state", {"status": "missing"}, memory) == []


def test_alarms_snapshot_merges_the_four_sources() -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    disk: dict[str, Any] = item("smart/WFG16T45/reallocated", "sde: reallocated=8", 8)
    gpu: dict[str, Any] = item("gpu/1/slowdown", "GPU 1: thermal slowdown active (sw)")
    fan: dict[str, Any] = item("fan/cpu", "fan cpu: 0 RPM, below its 300 RPM minimum")
    alarm_state.observe_alarms(
        memory,
        "state",
        [disk, item("smart/S2/health", "sdb: SMART health FAILED")],
        [],
        1000,
    )
    alarm_state.observe_alarms(memory, "state", [disk], [], 1900)
    alarm_state.observe_alarms(memory, "sensors", [], [], 1000)
    alarm_state.observe_alarms(memory, "sensors", [gpu], [], 1060)
    alarm_state.observe_alarms(memory, "dashboard", [], None, 1000)
    alarm_state.observe_alarms(memory, "dashboard", [fan], None, 1030)
    checks: dict[str, Any] = services(
        {
            "name": "Immich",
            "ok": False,
            "error": "timeout",
            "down_since": 1200.5,
            "alarm": True,
        },
        {"name": "LuCI", "ok": True, "error": None, "down_since": None, "alarm": True},
        {"name": "new", "ok": None, "error": None, "down_since": None},
        # Explicitly opted out: the Services card shows it, alarms do not.
        {
            "name": "quiet",
            "ok": False,
            "error": "timeout",
            "down_since": 5.0,
            "alarm": False,
        },
    )
    events: list[dict[str, Any]] = [{"event": "raised", "key": "gpu/1/slowdown"}]
    out: dict[str, Any] = alarm_state.alarms_snapshot(
        2000,
        snapshot(1900, [disk], []),
        snapshot(1960, [gpu], []),
        [fan],
        checks,
        memory,
        events,
    )
    assert out["now"] == 2000 and out["recent"] == events
    assert out["sources"] == {
        "state": {"status": "ok", "age_sec": 1, "ts": 1900},
        "sensors": {"status": "ok", "age_sec": 1, "ts": 1960},
        "dashboard": {"status": "ok"},
        "services": {"status": "ok", "targets": 4, "alarms": 2},
    }
    assert [
        (a["source"], a["key"], a["since"], a["initial"]) for a in out["active"]
    ] == [
        ("state", "smart/WFG16T45/reallocated", 1000, True),
        ("sensors", "gpu/1/slowdown", 1060, None),
        ("dashboard", "fan/cpu", 1030, None),
        ("services", "service/Immich", 1200.5, None),
    ]
    assert out["active"][0] == {
        "source": "state",
        "key": "smart/WFG16T45/reallocated",
        "text": "sde: reallocated=8",
        "value": 8,
        "since": 1000,
        "initial": True,
    }
    assert out["active"][3]["text"] == "Immich: down (timeout)"
    assert out["held"] == [
        {
            "source": "state",
            "key": "smart/S2/health",
            "text": "sdb: SMART health FAILED",
            "value": None,
            "since": 1000,
            "initial": True,
            "unchecked_since": 1900,
        }
    ]


def test_alarms_snapshot_never_reads_an_unknown_source_as_clear() -> None:
    from horatio import alarm_state

    state: dict[str, Any] = {
        "status": "ok",
        "age_sec": 1,
        "alarms": ["md0: DEGRADED (1 missing)"],
    }
    hot: dict[str, Any] = {
        "status": "ok",
        "age_sec": 1,
        "alarms": ["GPU 0: retired pages pending"],
    }
    down: dict[str, Any] = services(
        {
            "name": "Immich",
            "ok": False,
            "error": "timeout",
            "down_since": 1.0,
            "alarm": True,
        }
    )

    def merged(
        a: dict[str, Any], b: dict[str, Any], c: dict[str, Any]
    ) -> dict[str, Any]:
        return alarm_state.alarms_snapshot(0, a, b, [], c, {}, [])

    def texts(a: dict[str, Any], b: dict[str, Any], c: dict[str, Any]) -> list[str]:
        return [row["text"] for row in merged(a, b, c)["active"]]

    # Collectors from before alarm keys: the text is all there is.
    assert [(a["key"], a["since"]) for a in merged(state, hot, down)["active"]] == [
        (None, None),
        (None, None),
        ("service/Immich", 1.0),
    ]
    # Old faults remain visible as last-known evidence, never current confirmation.
    assert texts({**state, "status": "stale"}, hot, down) == [
        "GPU 0: retired pages pending",
        "Immich: down (timeout)",
    ]
    stale: dict[str, Any] = merged(
        state, {**hot, "status": "stale"}, {**down, "stale": True}
    )
    assert [a["text"] for a in stale["active"]] == ["md0: DEGRADED (1 missing)"]
    assert [a["text"] for a in stale["last_known"]] == [
        "GPU 0: retired pages pending",
        "Immich: down (timeout)",
    ]
    assert stale["sources"]["sensors"]["status"] == "stale"
    assert stale["sources"]["services"]["status"] == "stale"
    # No collector installed at all.
    missing: dict[str, Any] = {"status": "missing", "age_sec": None}
    assert texts(missing, missing, services()) == []


# ---- when a service outage began ------------------------------------------------------


def test_services_down_since_is_the_start_of_the_current_run_of_failures() -> None:
    from horatio import services

    rounds: list[tuple[float, dict[str, bool]]] = [
        (10, {"a": False, "b": True, "c": False}),
        (20, {"a": True, "b": True, "c": False}),
        (30, {"a": False, "b": True, "c": False}),
        (40, {"b": False}),  # a and c were not checked in this round
        (50, {"a": False, "b": False, "c": False}),
    ]
    assert services.services_down_since(rounds, ["a", "b", "c", "new"]) == {
        "a": 30,  # the earlier outage at 10 ended at 20
        "b": 40,
        "c": 10,  # down for as long as the rounds reach back
        "new": None,
    }
    rounds.append((60, {"a": True, "b": False, "c": False}))
    assert services.services_down_since(rounds, ["a", "b"]) == {"a": None, "b": 40}
    assert services.services_down_since([], ["a"]) == {"a": None}


# ---- review fixes (2026-11-24) ------------------------------------------------------


def test_a_repeated_key_is_covered_like_the_first() -> None:
    from horatio import alarm_state

    first: str = "smart/0000/reallocated"
    # Two drives behind one bridge report the same serial: the collector marks the
    # second key "#2". Checking the rule covers both, so both can clear.
    assert alarm_state._covered(first + "#2", [first])
    assert not alarm_state._covered(first + "x#2", [first])
    memory: dict[str, Any] = {}
    alarm_state.observe_alarms(
        memory,
        "state",
        [item(first, "sdb", 8), item(first + "#2", "sdc", 3)],
        [first],
        1000,
    )
    events: list[dict[str, Any]] = alarm_state.observe_alarms(
        memory, "state", [], [first], 1900
    )
    assert sorted(kinds(events)) == [("cleared", first), ("cleared", first + "#2")]
    assert memory["state"]["alarms"] == {}


def test_one_snapshot_from_a_clock_far_ahead_does_not_expire_a_held_alarm() -> None:
    from horatio import alarm_state

    t: float = 1_790_000_000
    failed: dict[str, Any] = item("smart/S1/health", "sdb: SMART health FAILED")
    memory: dict[str, Any] = {}
    alarm_state.observe_alarms(memory, "state", [failed], ["smart/S1"], t)
    alarm_state.observe_alarms(memory, "state", [], [], t + 900)  # the drive is asleep
    # One snapshot stamped 40 days ahead (an RTC before NTP set the clock).
    ahead: list[dict[str, Any]] = alarm_state.observe_alarms(
        memory, "state", [], [], t + 40 * 86400
    )
    assert "expired" not in [e["event"] for e in ahead]
    # The clock is right again and the drive wakes: the same alarm, the same since.
    alarm_state.observe_alarms(memory, "state", [failed], ["smart/S1"], t + 2700)
    assert memory["state"]["alarms"]["smart/S1/health"]["since"] == t
    # Really unchecked for 30 days, over several snapshots: it does expire.
    events: list[dict[str, Any]] = []
    assert alarm_state.ALARM_HELD_EXPIRE_SEC is not None
    for n in range(1, 5):
        events += alarm_state.observe_alarms(
            memory,
            "state",
            [],
            [],
            t + 2700 + n * (alarm_state.ALARM_HELD_EXPIRE_SEC // 2),
        )
    assert ("expired", "smart/S1/health") in kinds(events)


def test_the_servers_own_alarm_it_cannot_recheck_is_held_and_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    fan: dict[str, Any] = item("fan/cpu", "fan cpu: 0 RPM, below its 300 RPM minimum")
    world: dict[str, Any] = {"hw": {"alarm_items": [fan], "checked": ["fan/cpu"]}}
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: {"status": "missing"},
    )
    monkeypatch.setattr(alarm_state, "get_hw_sensors", lambda: world["hw"])
    asyncio.run(alarms.track_alarms_once())
    # The fan's chip stops answering and nothing says it was looked at.
    world["hw"] = {"alarm_items": [], "checked": []}
    asyncio.run(alarms.track_alarms_once())
    body: dict[str, Any] = alarm_state.alarms_snapshot(
        time.time(),
        {"status": "missing"},
        {"status": "missing"},
        [],
        services(stale=True),
        alarm_state._alarm_memory,
        [],
    )
    assert body["active"] == []
    assert [(r["source"], r["key"]) for r in body["held"]] == [("dashboard", "fan/cpu")]
    assert body["held"][0]["unchecked_since"] is not None


def test_the_servers_own_findings_failing_cost_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    unit: dict[str, Any] = item("unit/x.service")
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            {"status": "missing"}
            if path == system.SENSORS_PATH
            else snapshot(time.time() - 5, [unit], ["unit"])
        ),
    )

    def broken() -> dict[str, Any]:
        raise TypeError("a sensor nobody expected")

    monkeypatch.setattr(alarm_state, "get_hw_sensors", broken)
    asyncio.run(alarms.track_alarms_once())
    assert "unit/x.service" in alarm_state._alarm_memory["state"]["alarms"]
    assert alarm_state._alarm_memory["dashboard"]["alarms"] == {}
    assert alarm_state._alarm_memory["dashboard"]["drive_registry"]["drives"] == {}


def test_api_alarms_carries_the_servers_own_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: {"status": "missing"},
    )
    monkeypatch.setattr(
        alarm_state,
        "server_findings",
        lambda refresh=True: {
            "alarms": [],
            "alarm_items": [],
            "checked": [],
            "notes": ["reboot required"],
        },
    )
    monkeypatch.setattr(alarm_state, "_read_events", lambda: [])
    body: dict[str, Any] = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    assert body["notes"] == ["reboot required"] and body["active"] == []


@pytest.mark.parametrize("missing", ["standby", "error", "removed"])
@pytest.mark.parametrize("prior_success", [False, True])
def test_duplicate_smart_identity_stays_ambiguous_across_polls(
    tmp_path: Path, missing: str, prior_success: bool
) -> None:
    from horatio import alarm_state
    from tests.collector.test_collect import collect, smart

    def report(passed: bool, success: int | None = None) -> dict[str, Any]:
        return {
            "serial_number": "DUP",
            "model_name": "drive",
            "device": {"protocol": "ATA"},
            "smart_status": {"passed": passed},
            "power_on_time": {"hours": 500},
            "ata_smart_self_test_log": {
                "standard": {
                    "count": int(success is not None),
                    "table": []
                    if success is None
                    else [
                        {
                            "type": {"value": 2},
                            "status": {"value": 0},
                            "lifetime_hours": success,
                        }
                    ],
                }
            },
        }

    previous: dict[str, Any] = {}
    memory: dict[str, Any] = {}
    tick = 0

    def poll(
        drives: dict[str, tuple[int, dict[str, Any]]], boot: str = "boot-1"
    ) -> list[dict[str, Any]]:
        nonlocal previous, tick
        # Fresh capture directory each time: a removed disk leaves no old inputs.
        stage = tmp_path / f"capture-{tick}"
        files: dict[str, str | None] = {
            "out/state.json": json.dumps(previous),
            "boot_id": boot,
        }
        for name, (rc, data) in drives.items():
            files.update(smart(stage, name, rc, data))
        previous, rc, stderr = collect(stage, files)
        assert rc == 0, stderr
        events = alarm_state.observe_alarms(
            memory,
            "state",
            previous["alarm_items"],
            previous["checked"],
            1000 + tick * 900,
            boot,
        )
        tick += 1
        return events

    if prior_success:
        poll({"sda": (0, report(False, 100))})
    retained = previous.get("smart_long_tests", {})
    poll({"sda": (0, report(False)), "sdb": (0, report(True))})
    assert previous["smart_ambiguous_serials"] == ["DUP"]
    failed_key = "smart/boot:boot-1/dev:sda/health"
    assert failed_key in memory["state"]["alarms"]
    # Even a newly observed success cannot re-enable shared retention once the
    # duplicate sleeps. Direct test results remain available for this disk.
    poll({"sda": (0, report(False, 490)), "sdb": (3, {})})
    assert previous["drives"][0]["self_tests"]["age_powered_hours"] == 10
    assert previous["smart_long_tests"] == retained
    drives: dict[str, tuple[int, dict[str, Any]]] = {"sdb": (0, report(True))}
    if missing != "removed":
        drives["sda"] = (3 if missing == "standby" else 2, {})
    events = poll(drives)
    assert not any(e["event"] == "cleared" for e in events)
    assert memory["state"]["alarms"][failed_key]["unchecked_since"]
    tests = next(d for d in previous["drives"] if d["device"] == "sdb")["self_tests"]
    assert tests["last_successful_long"] is None
    assert tests["age_powered_hours"] is None and tests["overdue"] is None
    assert previous["smart_ambiguous_serials"] == ["DUP"]
    # The actual disk returning healthy can clear its own scoped occurrence.
    events = poll({"sda": (0, report(True)), "sdb": (3, {})})
    assert any(e["event"] == "cleared" and e["key"] == failed_key for e in events)
    if prior_success:
        assert "unchecked_since" in memory["state"]["alarms"]["smart/DUP/health"]
    # Reboot and device-letter reuse must not claim recovery of the old disk.
    poll({"sda": (0, report(False))})
    events = poll({"sda": (0, report(True))}, boot="boot-2")
    assert not any(e["event"] == "cleared" for e in events)
    assert "unchecked_since" in memory["state"]["alarms"][failed_key]
    assert previous["smart_ambiguous_serials"] == ["DUP"]


def test_sleeping_retained_failure_holds_but_does_not_undo_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, alarms, system
    from tests.collector.test_collect import collect, smart

    snapshot: dict[str, Any] = {}
    tick = 0

    def poll(standby: bool, passed: bool = False) -> list[dict[str, Any]]:
        nonlocal snapshot, tick
        stage = tmp_path / f"capture-{tick}"
        report = {"serial_number": "S1", "smart_status": {"passed": passed}}
        snapshot, rc, stderr = collect(
            stage,
            {
                "out/state.json": json.dumps(snapshot),
                "tmp/smart_sda.diskseq-before": "42",
                "tmp/smart_sda.diskseq-after": "42",
                "tmp/smart_sda.read-at": str(1000 + tick * 900),
                **smart(stage, "sda", 3 if standby else 0, {} if standby else report),
            },
        )
        assert rc == 0, stderr
        events = alarm_state.observe_alarms(
            alarm_state._alarm_memory,
            "state",
            snapshot["alarm_items"],
            snapshot["checked"],
            1000 + tick * 900,
            snapshot["boot_id"],
        )
        tick += 1
        return events

    poll(False)
    key = "smart/S1/health"
    assert key in alarm_state._alarm_memory["state"]["alarms"]
    poll(True)
    entry = alarm_state._alarm_memory["state"]["alarms"][key]
    assert entry["unchecked_since"] and snapshot["drives"][0]["passed"] is False
    monkeypatch.setattr(system, "_get_storage_health", lambda *args: snapshot)
    result = asyncio.run(
        alarms._retire_held_alarm(
            "state", key, entry["since"], entry["unchecked_since"]
        )
    )
    assert result.status_code == 200
    poll(True)
    assert key not in alarm_state._alarm_memory["state"]["alarms"]
    poll(False)
    assert key in alarm_state._alarm_memory["state"]["alarms"]
    events = poll(False, passed=True)
    assert any(e["event"] == "cleared" and e["key"] == key for e in events)


@pytest.mark.parametrize(
    "error", [OSError("No space left on device"), RuntimeError("write failed")]
)
def test_failed_log_preserves_transitions_and_quiet_retry(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    from horatio import alarm_state, alarms, core, notify, system

    clock = [1000.0]
    severity: list[str | None] = ["warning"]
    full = [True]
    sent: list[dict[str, Any]] = []
    warned: list[str] = []
    saved: list[dict[str, Any]] = []
    key = "fan/cpu"
    memory = {"dashboard": {"ts": 999, "boot_id": core._BOOT_ID, "alarms": {}}}
    monkeypatch.setattr(alarm_state, "_alarm_memory", memory)
    monkeypatch.setattr(alarms.time, "time", lambda: clock[0])
    monkeypatch.setattr(system, "_get_storage_health", lambda *a: {"status": "missing"})
    monkeypatch.setattr(alarms, "_observe_plugins", lambda *a: [])
    monkeypatch.setattr(notify, "alarm_events", sent.extend)
    monkeypatch.setattr(notify, "warn", warned.append)
    monkeypatch.setattr(alarm_state, "_save_alarm_memory", saved.append)
    real_append = alarm_state._append_events

    def append(events: list[dict[str, Any]]) -> None:
        if full[0]:
            raise error
        real_append(events)

    def findings() -> dict[str, Any]:
        return {
            "alarm_items": [{"key": key, "text": "Fan fault", "severity": severity[0]}]
            if severity[0]
            else [],
            "checked": [key],
            "zfs": {},
        }

    monkeypatch.setattr(alarm_state, "_append_events", append)
    monkeypatch.setattr(alarms, "_server_findings_or_none", findings)

    async def run() -> None:
        # Include an unchanged observation, escalation, full recovery, and a
        # separate recurrence while every append is failing.
        for level in ["warning", "warning", "critical", None, None, None, "warning"]:
            severity[0] = level
            await alarms.track_alarms_once()
            clock[0] += 1
        expected = [
            ("raised", "warning"),
            ("changed", "critical"),
            ("cleared", "critical"),
            ("raised", "warning"),
        ]
        assert [(e["event"], e.get("severity")) for e in sent] == expected
        assert len(warned) == 1 and not saved
        assert alarm_state._read_events() == []
        pending = json.loads(json.dumps(alarms._pending_events))
        assert pending == sent
        assert pending[0]["since"] != pending[-1]["since"]
        full[0] = False
        # No new transition: a quiet tracker pass must still flush the queue.
        await alarms.track_alarms_once()
        assert alarm_state._read_events() == pending
        assert sent == pending, "flushing does not send transitions again"
        assert not alarms._pending_events and not alarms._alarm_log_failed
        assert len(saved) == 1
        await alarms.track_alarms_once()
        assert alarm_state._read_events() == pending
        assert sent == pending

    asyncio.run(run())


@pytest.mark.parametrize("missed_status", ["ok", "error"])
def test_missed_voltage_check_consumes_coverage_once(
    monkeypatch: pytest.MonkeyPatch, missed_status: str
) -> None:
    from horatio import alarm_state, alarms, system

    key = "bmc/voltage/ipmi:10.1:60"
    capture = "capture/voltage"
    current = snapshot(
        1000,
        [item(key)],
        [key],
        voltage_polled=True,
        voltage_status="ok",
        voltage_observed_at=1000,
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )

    def track() -> dict[str, Any]:
        asyncio.run(alarms.track_alarms_once())
        return alarm_state._alarm_memory["sensors"]["alarms"]

    track()
    for ts in (1900, 2800):
        current.update(ts=ts, alarm_items=[], alarms=[], voltage_observed_at=ts)
        track()
    assert track()[key]["absent"] == 2
    # A read the dashboard missed failed, or succeeded without checking this
    # channel (removed/disabled/no reading). Both must break its recovery streak.
    current.update(
        ts=3760,
        checked=[],
        voltage_polled=False,
        voltage_observed_at=3700,
        voltage_status=missed_status,
        voltage_alarm_items=[item(capture)] if missed_status == "error" else [],
        voltage_checked=[capture, "unparsed/voltage"],
    )
    assert "absent" not in track()[key]
    current.update(
        ts=4600,
        checked=[key, capture],
        voltage_polled=True,
        voltage_observed_at=4600,
        voltage_status="ok",
        voltage_alarm_items=[],
    )
    assert track()[key]["absent"] == 1
    # A later healthy read was also missed: consume its actual checks once,
    # then scheduled skips hold that count instead of adding further successes.
    current.update(
        ts=5560,
        checked=[],
        voltage_polled=False,
        voltage_observed_at=5500,
        voltage_checked=[key, capture],
    )
    assert track()[key]["absent"] == 2
    current["ts"] = 5620
    assert track()[key]["absent"] == 2
    current.update(
        ts=6400, checked=[key, capture], voltage_polled=True, voltage_observed_at=6400
    )
    assert key not in track()


def test_cached_table_fault_the_collector_still_lists_stays_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The collector lists a cached table's last-read faults with the current
    alarms: shown active between reads, never as held (orange, retirable)."""
    from horatio import alarm_state, alarms, system

    key = "bmc/voltage/ipmi:10.1:60h"
    fault = item(key, "PSU input: status cr")
    current = snapshot(
        1000,
        [fault],
        [key],
        voltage_status="ok",
        voltage_polled=True,
        voltage_observed_at=1000,
        voltage_alarm_items=[fault],
        voltage_checked=[key],
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )
    asyncio.run(alarms.track_alarms_once())
    for ts in (1060, 1120):
        current.update(ts=ts, voltage_polled=False, checked=[])
        asyncio.run(alarms.track_alarms_once())
        memory = alarm_state._alarm_memory
        assert "unchecked_since" not in memory["sensors"]["alarms"][key]
        view = alarm_state.with_alarm_history("sensors", current, memory)
        assert [row["key"] for row in view["alarm_items"]] == [key]
        assert view["alarm_held"] == []
    # A clean read starts clearing it. Between reads it is neither active nor
    # "not re-checked": clearing alarms are hidden, as on every other source.
    current.update(
        ts=1180,
        alarm_items=[],
        alarms=[],
        checked=[key],
        voltage_polled=True,
        voltage_observed_at=1180,
        voltage_alarm_items=[],
    )
    asyncio.run(alarms.track_alarms_once())
    current.update(ts=1240, voltage_polled=False, checked=[])
    asyncio.run(alarms.track_alarms_once())
    entry = alarm_state._alarm_memory["sensors"]["alarms"][key]
    assert entry["absent"] == 1 and "unchecked_since" not in entry
    view = alarm_state.with_alarm_history("sensors", current, alarm_state._alarm_memory)
    assert view["alarm_items"] == [] and view["alarm_held"] == []


def test_bmc_tables_track_independent_observations_and_hold_fan_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, system

    keys = {
        "fan": ["bmc/fan/Fan@7.1", "fans/ceiling/Fan@7.1"],
        "temperature": ["bmc/temp/Temp@3.1"],
        "current": ["bmc/power/Pwr@7.1"],
        "voltage": ["bmc/voltage/ipmi:7.1:60h"],
    }
    current = snapshot(1300, [], [])
    for index, (table, table_keys) in enumerate(keys.items()):
        current.update(
            {
                f"{table}_status": "ok",
                f"{table}_polled": False,
                f"{table}_observed_at": 1000 + index * 60,
                f"{table}_alarm_items": [item(k) for k in table_keys],
                f"{table}_checked": table_keys,
            }
        )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda path=system.STATE_PATH, stale=0: (
            current if path == system.SENSORS_PATH else {"status": "missing"}
        ),
    )
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )
    asyncio.run(alarms.track_alarms_once())
    for index, (table, table_keys) in enumerate(keys.items()):
        for key in table_keys:
            assert (
                alarm_state._alarm_memory["sensors"]["alarms"][key]["unchecked_since"]
                == 1000 + index * 60
            )
    saved = alarm_state._load_alarm_memory()["sensors"]
    assert all(
        saved[f"{table}_observed_at"] == current[f"{table}_observed_at"]
        for table in keys
    )
    # Fresh fan checks clear only fan alarms; all three other tables are held.
    for ts in (1400, 1460, 1520):
        current.update(ts=ts, checked=keys["fan"], fan_polled=True, fan_observed_at=ts)
        asyncio.run(alarms.track_alarms_once())
    held = alarm_state._alarm_memory["sensors"]["alarms"]
    assert set(held) == {
        key for table, group in keys.items() if table != "fan" for key in group
    }
    assert all(
        row["unchecked_since"] == current[f"{table}_observed_at"]
        for table, group in keys.items()
        if table != "fan"
        for key in group
        for row in [held[key]]
    )
