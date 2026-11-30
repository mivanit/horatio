"""Persistent plugin alarms, opt-in latching, and filesystem capacity policies.

The unit fixture imports a disposable application; no live logs/config are read.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

STAMP = 1_790_000_000.0


def plugin_state(level: str = "warning") -> Any:
    from horatio import plugincards as p

    entry = p.read_plugin_entries(
        {"plugin_cards": [{"id": "nas", "plugin": "nas.py"}]}
    )[0]
    state = p.EntryState(entry)
    set_level(state, level, STAMP)
    return state


def set_level(state: Any, level: str, ts: float) -> None:
    from horatio import plugincards as p

    cards = p.parse_output(
        json.dumps({"schema": 1, "cards": [{"id": "jobs", "level": level}]}).encode(),
        "Jobs",
    )
    p.apply_outcome(state, p.Outcome(cards, None, None), ts, 1)


@pytest.mark.parametrize("failure", ["error", "bad_level", "timeout"])
def test_plugin_failures_hold_across_restart_and_allow_retirement(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})
    memory: dict[str, Any] = {}
    assert alarms._observe_plugins(memory, STAMP)[0]["event"] == "raised"
    set_level(state, "critical", STAMP + 1)
    changes = alarms._observe_plugins(memory, STAMP + 1)
    assert changes[0]["reason"] == "severity"
    entry = memory["plugin_cards"]["alarms"]["card/nas.jobs"]
    assert entry["since"] == STAMP
    assert entry["initial_severity"] == "warning"

    stdout = (
        b'{"error":"unreachable"}'
        if failure == "error"
        else b'{"schema":1,"cards":[{"id":"jobs","level":"invalid"}]}'
    )
    raw = p.RawRun(
        "timeout" if failure == "timeout" else None,
        None,
        0,
        stdout,
        len(stdout),
        b"",
        0,
    )
    outcome = p.judge(state.entry, raw, ["nas.py"])
    assert outcome.cards is None
    p.apply_outcome(state, outcome, STAMP + 2, 1)
    assert not alarms._observe_plugins(memory, STAMP + 2)
    assert (
        memory["plugin_cards"]["alarms"]["card/nas.jobs"]["unchecked_since"]
        == STAMP + 2
    )
    a._save_alarm_memory(memory)
    a._alarm_memory = a._load_alarm_memory()
    monkeypatch.setattr(p, "STATES", {"nas": p.EntryState(state.entry)})
    alarms._observe_plugins(a._alarm_memory, STAMP + 3)
    saved = a._alarm_memory["plugin_cards"]["alarms"]["card/nas.jobs"]
    assert saved["since"] == STAMP and saved["initial_severity"] == "warning"
    result = asyncio.run(
        alarms._apply_alarm_action(
            "retire",
            {
                "source": "plugin_cards",
                "key": "card/nas.jobs",
                "since": STAMP,
                "unchecked_since": STAMP + 2,
            },
        )
    )
    assert result.status_code == 200
    assert not a._load_alarm_memory()["plugin_cards"]["alarms"]
    assert a._read_events()[-1]["event"] == "retired"


def test_plugin_observations_are_persisted_without_waiting_for_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})
    asyncio.run(alarms.observe_plugin_alarms())
    since = a._load_alarm_memory()["plugin_cards"]["alarms"]["card/nas.jobs"]["since"]
    set_level(state, "ok", STAMP + 1)
    asyncio.run(alarms.observe_plugin_alarms())
    assert not a._load_alarm_memory()["plugin_cards"]["alarms"]
    events = a._read_events()
    assert [e["event"] for e in events] == ["raised", "cleared"]
    assert all(e["since"] == since for e in events)


def test_plugin_api_projects_held_and_latched_occurrences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms, core, services, system
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})
    monkeypatch.setattr(
        a, "server_findings", lambda *args: {"alarm_items": [], "notes": []}
    )
    monkeypatch.setattr(
        system,
        "_get_storage_health",
        lambda *args: {
            "status": "ok",
            "schema": 1,
            "ts": STAMP,
            "alarm_items": [],
            "checked": [],
        },
    )

    async def services_snapshot(now: float) -> dict[str, Any]:
        return {"targets": [], "stale": False}

    monkeypatch.setattr(services, "services_snapshot", services_snapshot)
    memory: dict[str, Any] = {}
    alarms._observe_plugins(memory, STAMP)
    state.status = "error"
    alarms._observe_plugins(memory, STAMP + 1)
    a._alarm_memory = memory
    body = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    assert not body["active"] and not body["last_known"]
    assert body["held"][0]["key"] == "card/nas.jobs"
    assert body["held"][0]["initial_severity"] == "warning"
    monkeypatch.setitem(core._CONFIG, "alarm_latch", ["plugin_cards:card/nas.*"])
    set_level(state, "ok", STAMP + 2)
    alarms._observe_plugins(memory, STAMP + 2)
    body = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    assert not body["active"] and not body["held"]
    assert body["latched"][0]["cleared_at"] == STAMP + 2


@pytest.mark.parametrize("source", ["state", "sensors", "dashboard", "plugin_cards"])
def test_latch_keeps_resolved_occurrence_until_explicit_closure(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms, core, plugincards, system

    monkeypatch.setitem(core._CONFIG, "alarm_latch", [f"{source}:test/*"])
    memory: dict[str, Any] = {}
    fault = {"key": "test/capacity", "text": "Full", "severity": "critical"}
    a.observe_alarms(memory, source, [fault], None, STAMP)
    for i in range(1, 4):
        a.observe_alarms(memory, source, [], None, STAMP + i)
    entry = memory[source]["alarms"][fault["key"]]
    cleared_at = entry["cleared_at"]
    assert not a.observe_alarms(
        memory, source, [], [], STAMP + 60 * 86400, log_gap=False
    )
    assert memory[source]["alarms"][fault["key"]]["cleared_at"] == cleared_at
    a._save_alarm_memory(memory)
    a._alarm_memory = a._load_alarm_memory()
    monkeypatch.setattr(a, "server_findings", lambda *args: {"alarm_items": []})
    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"alarm_items": []}
    )
    monkeypatch.setattr(plugincards, "STATES", {})
    result = asyncio.run(
        alarms._apply_alarm_action(
            "retire",
            {
                "source": source,
                "key": fault["key"],
                "since": STAMP,
                "cleared_at": cleared_at,
            },
        )
    )
    assert result.status_code == 200
    assert not a._alarm_memory[source]["alarms"]


def test_latch_reopens_on_recurrence_and_rejects_old_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms, core

    monkeypatch.setitem(core._CONFIG, "alarm_latch", ["state:disk/*"])
    memory: dict[str, Any] = {}
    fault = {"key": "disk/test", "text": "fault"}
    a.observe_alarms(memory, "state", [fault], None, STAMP)
    a.observe_alarms(memory, "state", [], None, STAMP + 1)
    events = a.observe_alarms(memory, "state", [fault], None, STAMP + 2)
    assert events[0]["reason"] == "fault_returned"
    assert "cleared_at" not in memory["state"]["alarms"][fault["key"]]
    a._alarm_memory = memory
    result = asyncio.run(
        alarms._apply_alarm_action(
            "retire",
            {
                "source": "state",
                "key": fault["key"],
                "since": STAMP,
                "cleared_at": STAMP + 1,
            },
        )
    )
    assert result.status_code == 409


def test_filesystem_limits_exclude_zfs_and_unknown_readings() -> None:
    from horatio import hostcheck as h

    limits = h.filesystem_alarm_settings({})
    root = {
        "id": "fs:uuid:root",
        "mnt_point": "/",
        "percent": 85,
        "inodes_percent": 95,
        "fs_type": "ext4",
    }
    found = h.filesystem_capacity(
        [root, {**root, "fs_type": "zfs", "id": "zfs:42"}], limits
    )
    assert [a["severity"] for a in found.alarms] == ["warning", "critical"]
    assert len(found.checked) == 2
    assert not h.filesystem_capacity(
        [{**root, "percent": None, "inodes_percent": float("nan")}], limits
    ).checked
    custom = h.filesystem_alarm_settings(
        {"capacity": {"warning_percent": 90, "critical_percent": 99}}
    )
    assert len(h.filesystem_capacity([root], custom).alarms) == 1


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"typo": 1},
        {"capacity": {"warning_percent": 95}},
        {"inodes": {"critical_percent": True}},
    ],
)
def test_invalid_filesystem_alarm_config(raw: Any) -> None:
    from horatio import hostcheck

    with pytest.raises(ValueError):
        hostcheck.filesystem_alarm_settings(raw)


def test_dataset_identity_survives_stale_and_failed_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import hostcheck, storage, system

    dataset = {
        "name": "tank/library",
        "id": "zfs:42",
        "used_bytes": 100,
        "referenced_bytes": 50,
        "available_bytes": 800,
        "usedbysnapshots_bytes": 20,
    }
    monkeypatch.setitem(
        system._zfs_cache,
        "data",
        (hostcheck.Findings(), {"datasets": [dataset], "datasets_status": "ok"}),
    )
    monkeypatch.setitem(system._zfs_cache, "at", system.time.monotonic())
    rows = [
        {
            "device_name": "tank/library",
            "fs_type": "zfs",
            "mnt_point": "/library",
            "used": 55,
            "free": 750,
        }
    ]
    rates = storage.DatasetRates()
    storage.MOUNTINFO_PATH.write_text("1 0 0:1 / /library rw - zfs tank/library rw\n")
    current = system._shape_fs(rows, rates)[0]
    assert current["id"] == "zfs:42" and current["dataset_used_bytes"] == 100
    assert current["usedbysnapshots_bytes"] == 20
    monkeypatch.setitem(system._zfs_cache, "at", -float("inf"))
    stale = system._shape_fs(rows, rates)[0]
    assert stale["id"] == current["id"] and stale["dataset_used_bytes"] is None
    monkeypatch.setitem(
        system._zfs_cache,
        "data",
        (hostcheck.Findings(), {"datasets": [], "datasets_status": "error"}),
    )
    assert system._shape_fs(rows, rates)[0]["id"] == current["id"]
