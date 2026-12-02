"""Persistent plugin alarms, opt-in latching, and filesystem capacity policies.

The unit fixture imports a disposable application; no live logs/config are read.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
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
    asyncio.run(alarms.observe_plugin_alarms(state.alarm_observation))
    since = a._load_alarm_memory()["plugin_cards"]["alarms"]["card/nas.jobs"]["since"]
    set_level(state, "ok", STAMP + 1)
    asyncio.run(alarms.observe_plugin_alarms(state.alarm_observation))
    assert not a._load_alarm_memory()["plugin_cards"]["alarms"]
    events = a._read_events()
    assert [e["event"] for e in events] == ["raised", "cleared"]
    assert all(e["since"] == since for e in events)


def test_slow_filesystem_refresh_does_not_hold_plugin_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Glances and the filesystem read run before the alarm lock, so a plugin
    run that finishes meanwhile is recorded at once, not left looking stalled."""
    from horatio import alarm_state as a
    from horatio import alarms, system
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})

    async def run() -> None:
        release = asyncio.Event()

        async def slow(*args: Any) -> None:
            await release.wait()

        async def nothing() -> None:
            pass

        monkeypatch.setattr(system, "refresh_filesystem_capacity", slow)
        monkeypatch.setattr(alarms, "_track_alarms_once", nothing)
        tracker = asyncio.create_task(alarms.track_alarms_once())
        await asyncio.sleep(0)
        await asyncio.wait_for(alarms.observe_plugin_alarms(state.alarm_observation), 1)
        assert "card/nas.jobs" in a._load_alarm_memory()["plugin_cards"]["alarms"]
        assert not tracker.done()
        release.set()
        await tracker

    asyncio.run(run())


def test_failed_memory_save_does_not_repeat_plugin_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})

    def fail(*args: Any) -> None:
        raise OSError("disk full")

    save = a._save_alarm_memory
    monkeypatch.setattr(a, "_save_alarm_memory", fail)
    asyncio.run(alarms.observe_plugin_alarms(state.alarm_observation))
    assert alarms._alarm_save_failed, "reported once, not raised"
    monkeypatch.setattr(a, "_save_alarm_memory", save)
    asyncio.run(alarms.observe_plugin_alarms(state.alarm_observation))
    assert [e["event"] for e in a._read_events()] == ["raised"]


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


def test_boot_scoped_filesystem_alarm_key_survives_reboot() -> None:
    """A filesystem without a by-uuid alias gets a new id each boot; its alarm
    is keyed by mount point so a reboot neither strands nor duplicates it."""
    from horatio import hostcheck as h

    limits = h.filesystem_alarm_settings({})
    row = {
        "id": "fs:boot:aaaa:ext4:/dev/mapper/data",
        "identity_scope": "boot",
        "mnt_point": "/data",
        "percent": 96,
        "fs_type": "ext4",
    }
    before = h.filesystem_capacity([row], limits)
    after = h.filesystem_capacity(
        [{**row, "id": "fs:boot:bbbb:ext4:/dev/mapper/data"}], limits
    )
    assert [a["key"] for a in before.alarms] == ["filesystem/mount:/data/capacity"]
    assert [a["key"] for a in after.alarms] == [a["key"] for a in before.alarms]
    assert before.checked == after.checked
    # Hardware-scoped ids keep their existing keys, so current alarms do not move.
    hardware = {**row, "id": "fs:uuid:1234", "identity_scope": "hardware"}
    assert [a["key"] for a in h.filesystem_capacity([hardware], limits).alarms] == [
        "filesystem/fs:uuid:1234/capacity"
    ]


def test_a_raised_filesystem_alarm_holds_until_below_the_margin() -> None:
    """Hovering at a threshold is one alarm: a raised level holds until the
    reading drops clear_margin_percent (default 5) below its threshold."""
    from horatio import hostcheck as h

    limits = h.filesystem_alarm_settings({})
    assert limits["capacity"]["clear_margin_percent"] == 5.0
    key = "filesystem/fs:uuid:r/capacity"

    def level(percent: float, raised: dict[str, str] | None = None) -> list[str]:
        row = {
            "id": "fs:uuid:r",
            "mnt_point": "/",
            "percent": percent,
            "fs_type": "ext4",
        }
        return [
            a["severity"] for a in h.filesystem_capacity([row], limits, raised).alarms
        ]

    assert level(84) == [], "below the threshold and nothing raised: no alarm"
    assert level(84, {key: "warning"}) == ["warning"], "raised: 84% still holds"
    assert level(80, {key: "warning"}) == ["warning"]
    assert level(79.9, {key: "warning"}) == [], "below 80%: clears"
    assert level(93, {key: "critical"}) == ["critical"], "critical holds to 90%"
    assert level(89, {key: "critical"}) == ["warning"], "then falls to warning"
    assert level(79, {key: "critical"}) == []
    assert level(93, {key: "warning"}) == ["warning"], (
        "a warning is not escalated early"
    )
    row = {"id": "fs:uuid:r", "mnt_point": "/", "percent": 83, "fs_type": "ext4"}
    text = h.filesystem_capacity([row], limits, {key: "warning"}).alarms[0]["text"]
    assert text == "/: capacity 83.0% (warning, clears below 80%)"
    text = h.filesystem_capacity(
        [{**row, "percent": 93}], limits, {key: "critical"}
    ).alarms[0]["text"]
    assert text == "/: capacity 93.0% (critical, drops to warning below 90%)"
    off = h.filesystem_alarm_settings(
        {
            "capacity": {
                "warning_percent": 85,
                "critical_percent": 95,
                "clear_margin_percent": 0,
            }
        }
    )
    assert not h.filesystem_capacity([row], off, {key: "warning"}).alarms


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"typo": 1},
        {"capacity": {"warning_percent": 95}},
        {"inodes": {"critical_percent": True}},
        {"capacity": {"clear_margin_percent": -1}},
        {"capacity": {"clear_margin_percent": 85}},
        {"capacity": {"clear_margin_percent": True}},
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
    monkeypatch.setattr(
        system,
        "_zfs_dataset_identities",
        {dataset["name"]: {"name": dataset["name"], "id": dataset["id"]}},
    )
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


def test_runner_records_completed_alarm_after_waiting_past_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms
    from horatio import plugincards as p

    state = p.EntryState(plugin_state().entry)
    monkeypatch.setattr(p, "STATES", {"nas": state})

    async def scenario() -> None:
        completed = asyncio.Event()
        levels = iter(["warning", "ok"])
        recorded = []
        sleep = asyncio.sleep

        async def quick_sleep(seconds: float) -> None:
            await sleep(0)

        async def run(st: Any, path: Any) -> None:
            set_level(st, next(levels), STAMP + st.run_seq)
            completed.set()

        async def observe(observation: Any) -> None:
            await alarms.observe_plugin_alarms(observation)
            recorded.append(observation)
            if len(recorded) == 2:
                raise asyncio.CancelledError

        monkeypatch.setattr(p, "run_entry", run)
        monkeypatch.setattr(p.asyncio, "sleep", quick_sleep)
        await alarms._alarm_update_lock.acquire()
        task = asyncio.create_task(p._entry_loop(state, p.PLUGINS_DIR, observe))
        await completed.wait()
        # Deterministically simulate the deadline elapsing during lock contention.
        state.deadline = -1
        assert state.status == "ok" and p.current(state)[0] == "error"
        alarms._alarm_update_lock.release()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert [e["event"] for e in a._read_events()] == ["raised", "cleared"]
        assert a._read_events()[0]["since"] == STAMP
        assert not a._alarm_memory["plugin_cards"]["alarms"]

    asyncio.run(scenario())


def test_plugin_callback_does_not_replay_retired_run_or_other_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state as a
    from horatio import alarms
    from horatio import plugincards as p

    state = plugin_state()
    monkeypatch.setattr(p, "STATES", {"nas": state})
    memory: dict[str, Any] = {}
    original = state.alarm_observation
    assert original is not None
    assert len(alarms._observe_plugins(memory, STAMP)) == 1
    assert not alarms._apply_plugin_observation(memory, original)
    state.deadline = -1
    alarms._observe_plugins(memory, STAMP + 1)
    a._alarm_memory = memory
    response = asyncio.run(
        alarms._apply_alarm_action(
            "retire",
            {
                "source": "plugin_cards",
                "key": "card/nas.jobs",
                "since": STAMP,
                "unchecked_since": STAMP + 1,
            },
        )
    )
    assert response.status_code == 200
    asyncio.run(alarms.observe_plugin_alarms(original))
    assert not a._alarm_memory["plugin_cards"]["alarms"]
    # Extending the runner's deadline does not make its old completed fault new.
    state.deadline = None
    from horatio import services, system

    monkeypatch.setattr(
        a,
        "server_findings",
        lambda *args: {"status": "ok", "alarm_items": [], "notes": []},
    )
    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"status": "missing"}
    )

    async def no_services(now: float) -> dict[str, Any]:
        return {"targets": [], "stale": False}

    monkeypatch.setattr(services, "services_snapshot", no_services)
    body = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    assert not [row for row in body["active"] if row["source"] == "plugin_cards"]
    other = p.AlarmObservation(
        "other",
        1,
        STAMP + 10,
        True,
        ({"key": "card/other.job", "text": "critical", "severity": "critical"},),
    )
    first_other = alarms._apply_plugin_observation(a._alarm_memory, other)
    assert first_other[0]["initial"] is True
    delayed = p.AlarmObservation("nas", 2, STAMP + 2, True, original.items)
    alarms._apply_plugin_observation(a._alarm_memory, delayed)
    assert a._alarm_memory["plugin_cards"]["ts"] == STAMP + 10
    assert (
        a._alarm_memory["plugin_cards"]["alarms"]["card/other.job"]["severity"]
        == "critical"
    )


@pytest.mark.parametrize("expiry", [None, 60, 30 * 86400])
def test_held_expiry_only_expires_unchecked_occurrences(expiry: float | None) -> None:
    from horatio import alarm_state as a

    fault = {"key": "disk/x", "text": "fault"}
    known = a.track_alarms(None, [fault], [], 100, 1)[0]
    known = a.track_alarms(known, [], [], 200, 1, held_expire_sec=expiry)[0]
    far = 200 + (expiry or 1e8) + 1
    known, events = a.track_alarms(known, [], [], far, 1, held_expire_sec=expiry)
    assert not events and known  # At least three unchecked observations.
    known, events = a.track_alarms(known, [], [], far + 1, 1, held_expire_sec=expiry)
    assert [e["event"] for e in events] == ([] if expiry is None else ["expired"])
    assert bool(known) is (expiry is None)
    known = a.track_alarms(None, [fault], [], 100, 3)[0]
    known = a.track_alarms(known, [], [], 200, 3)[0]
    known = a.track_alarms(known, [], ["disk/x"], far, 3)[0]
    known = a.track_alarms(known, [], [], far + 1, 3, held_expire_sec=expiry)[0]
    assert known["disk/x"]["unchecked_since"] == far + 1
    known = a.track_alarms(known, [fault], [], far + 2, 3, held_expire_sec=expiry)[0]
    assert "unchecked_since" not in known["disk/x"]


def test_zfs_identity_census_replaces_renamed_and_deleted_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from horatio import hostcheck, storage, system, zfs

    importlib.reload(
        system
    )  # Restore get_zfs, normally stubbed to avoid host commands.
    monkeypatch.setattr(zfs, "zfs_findings", lambda *args: (hostcheck.Findings(), {}))
    summary: dict[str, Any] = {
        "datasets_status": "ok",
        "datasets": [{"name": "tank/old", "id": "zfs:42"}],
    }
    monkeypatch.setattr(
        zfs, "storage_details", lambda *args: (hostcheck.Findings(), summary)
    )

    def refresh() -> None:
        system._zfs_cache["at"] = -float("inf")
        system.get_zfs()

    refresh()
    assert "tank/old" in system._zfs_dataset_identities
    summary["datasets"] = [{"name": "tank/new", "id": "zfs:42"}]
    refresh()
    assert list(system._zfs_dataset_identities) == ["tank/new"]
    summary.update(datasets_status="error", datasets=[])
    refresh()
    rows = storage.filesystem_rows(
        [
            {"device_name": name, "fs_type": "zfs", "mnt_point": "/" + name}
            for name in ("tank/new", "tank/old")
        ],
        {"include": ["*"], "exclude": [], "labels": {}},
        list(system._zfs_dataset_identities.values()),
        "",
    )
    assert len(rows) == 2 and len({r["id"] for r in rows}) == 2
    summary.update(datasets_status="ok", datasets=[])
    refresh()
    assert system._zfs_dataset_identities == {}


@pytest.mark.parametrize(
    "setting,value,valid",
    [
        ("alarm_held_expire_days", None, True),
        ("alarm_held_expire_days", 0.5, True),
        ("alarm_held_expire_days", 0, False),
        ("alarm_held_expire_days", True, False),
        ("alarm_held_expire_days", "never", False),
        (
            "power_components",
            {"include": ["hwmon:Peripheral Power"], "exclude": ["rapl:DRAM 0"]},
            True,
        ),
        ("power_components", {"include": "CPU"}, False),
        ("power_components", {"exclude": [False]}, False),
        ("power_components", {"exlude": ["rapl:DRAM 0"]}, False),
        (
            "voltage",
            {"include": ["ipmi:*"], "labels": {"ipmi:10.1:60h": "PSU input"}},
            True,
        ),
        ("voltage", {"include": []}, True),
        ("voltage", {"include": "ipmi:*"}, False),
        ("voltage", {"exlude": ["Aux"]}, False),
    ],
)
def test_alarm_expiry_and_power_configuration(
    app_dir: Path, setting: str, value: Any, valid: bool
) -> None:
    import os
    import subprocess
    import sys

    config = json.loads((app_dir / "config.json").read_text())
    config[setting] = value
    (app_dir / "config.json").write_text(json.dumps(config))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from horatio.alarm_state import ALARM_HELD_EXPIRE_SEC; print(ALARM_HELD_EXPIRE_SEC)",
        ],
        env={**os.environ, "PYTHONPATH": str(app_dir / "python")},
        cwd=app_dir,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is valid, result.stderr
    if valid and setting == "alarm_held_expire_days":
        assert result.stdout.strip() == (
            "None" if value is None else str(value * 86400)
        )


def test_failing_filesystem_checks_alarm_loudly_and_never_stop_the_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data nothing expected (a disk or mount in an odd state) raises a critical
    alarm at once instead of escaping into the tracker; an unreachable Glances
    gets a grace of a few passes; a good check clears the alarm's key."""
    import importlib

    import httpx

    from horatio import core, system

    importlib.reload(system)  # The fixture stubs refresh_filesystem_capacity.
    reachable = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if not reachable[0]:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=[])

    def findings() -> Any:
        return system._filesystem_alarm_cache["data"]

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(core, "_glances_client_shared", client)
            monkeypatch.setattr(
                core.state, "glances_url", "http://glances.invalid", raising=False
            )

            def broken(*args: Any) -> Any:
                raise KeyError("mnt_point")

            monkeypatch.setattr(system, "_shape_fs", broken)
            await system.refresh_filesystem_capacity()
            alarm = findings().alarms
            assert [a["key"] for a in alarm] == [system.FILESYSTEM_CHECK_KEY]
            assert alarm[0]["severity"] == "critical" and findings().partial

            monkeypatch.setattr(system, "_shape_fs", lambda *args: [])
            await system.refresh_filesystem_capacity()
            assert not findings().alarms
            assert system.FILESYSTEM_CHECK_KEY in findings().checked

            reachable[0] = False
            for _ in range(system.FILESYSTEM_CHECK_GRACE - 1):
                await system.refresh_filesystem_capacity()
                assert not findings().alarms and findings().partial
            await system.refresh_filesystem_capacity()
            assert [a["key"] for a in findings().alarms] == [
                system.FILESYSTEM_CHECK_KEY
            ]

    asyncio.run(run())


@pytest.mark.parametrize("previously_healthy", [False, True])
def test_first_plugin_fault_notifies_after_startup(previously_healthy: bool) -> None:
    from horatio import alarm_state as a
    from horatio import alarms, notify
    from horatio import plugincards as p

    memory: dict[str, Any] = {}
    if previously_healthy:
        alarms._apply_plugin_observation(
            memory, p.AlarmObservation("nas", 1, STAMP, True, ())
        )
        a._save_alarm_memory(memory)
        memory = a._load_alarm_memory()
    fault = ({"key": "card/nas.jobs", "text": "Jobs failed", "severity": "critical"},)
    events = alarms._apply_plugin_observation(
        memory, p.AlarmObservation("nas", 1, STAMP + 1, True, fault)
    )
    assert events[0]["initial"], "preserve the unknown-start annotation in history"
    message = notify.alarm_message("box", events)
    assert message is not None and message.priority == 4
    assert "Jobs failed" in message.body
    assert not alarms._apply_plugin_observation(
        memory, p.AlarmObservation("nas", 2, STAMP + 2, True, fault)
    ), "an unchanged fault does not page every run"


def test_waiting_behind_a_slow_filesystem_read_is_not_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each read gets the whole deadline; time queued behind another read does
    not count, so two slow-but-healthy reads in a row raise no alarm."""
    import importlib
    import time

    from horatio import system

    importlib.reload(system)
    monkeypatch.setattr(system, "FILESYSTEM_READ_TIMEOUT", 0.5)

    def slow(*args: Any) -> list[dict[str, Any]]:
        time.sleep(0.3)
        return [{"mnt_point": "/"}]

    monkeypatch.setattr(system, "_shape_fs", slow)

    async def run() -> None:
        rates = system._live_dataset_rates
        first, second = await asyncio.gather(
            system.filesystem_rows([], rates), system.filesystem_rows([], rates)
        )
        assert first == second == [{"mnt_point": "/"}]

    asyncio.run(run())


def test_stuck_filesystem_alarms_without_stalling_other_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import threading

    import httpx

    from horatio import alarm_state as a
    from horatio import alarms, core, notify, system
    from horatio import plugincards as p

    importlib.reload(system)
    monkeypatch.setattr(system, "FILESYSTEM_READ_TIMEOUT", 0.05)
    monkeypatch.setattr(
        core.state, "glances_url", "http://glances.invalid", raising=False
    )
    release = threading.Event()
    calls: list[int] = []

    def stuck(*args: Any) -> list[dict[str, Any]]:
        calls.append(1)
        assert release.wait(5), "test must release its worker"
        return []

    monkeypatch.setattr(system, "_shape_fs", stuck)
    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"status": "missing"}
    )

    def findings() -> dict[str, Any]:
        found = system.filesystem_capacity_findings()
        return {"alarm_items": found.alarms, "checked": found.checked}

    monkeypatch.setattr(alarms, "_server_findings_or_none", findings)

    async def run() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(core, "_glances_client_shared", client)
            try:
                await asyncio.wait_for(alarms.track_alarms_once(), 1)
                event = next(
                    e
                    for e in a._read_events()
                    if e.get("key") == system.FILESYSTEM_CHECK_KEY
                )
                assert event["severity"] == "critical"
                assert "filesystem may be stuck" in event["text"]
                message = notify.alarm_message("box", [event])
                assert message is not None and message.priority == 4, "even on startup"

                # Repeated reads fail promptly without spawning more stuck workers.
                for _ in range(2):
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(
                            system.filesystem_rows([], system._live_dataset_rates), 1
                        )
                await asyncio.wait_for(alarms.track_alarms_once(), 1)
                assert len(calls) == 1

                await asyncio.wait_for(
                    alarms.observe_plugin_alarms(
                        p.AlarmObservation(
                            "nas",
                            1,
                            STAMP,
                            True,
                            (
                                {
                                    "key": "card/nas.jobs",
                                    "text": "Jobs failed",
                                    "severity": "critical",
                                },
                            ),
                        )
                    ),
                    1,
                )
                assert (
                    "card/nas.jobs" in a._load_alarm_memory()["plugin_cards"]["alarms"]
                )
            finally:
                release.set()
                if system._filesystem_work is not None:
                    await asyncio.wait_for(
                        asyncio.wrap_future(system._filesystem_work), 1
                    )

            monkeypatch.setattr(system, "_shape_fs", lambda *args: [])
            await system.refresh_filesystem_capacity()
            recovered = system.filesystem_capacity_findings()
            assert not recovered.alarms
            assert system.FILESYSTEM_CHECK_KEY in recovered.checked

    asyncio.run(run())
