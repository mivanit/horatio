"""Unwritable history must not stop observations, recovery, or ordered actions."""

from __future__ import annotations

import asyncio
import copy
import errno
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.mark.parametrize("event_log_unwritable", [False, True])
def test_container_collection_continues_when_first_state_save_fails(
    monkeypatch: pytest.MonkeyPatch, event_log_unwritable: bool
) -> None:
    from horatio import alarm_state, alarms, containers, core, notify

    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings(
            {
                "containers": {
                    "enabled": True,
                    "expected": [{"id": "app", "name": "app"}],
                }
            }
        ),
    )
    unwritable = [True]
    collected: list[dict[str, Any]] = []
    notified: list[dict[str, Any]] = []
    real_write = core._atomic_write
    real_append = alarm_state._append_events

    def write(path: Path, data: bytes, mode: int = 0o666) -> None:
        if path == alarm_state.ALARM_MEMORY_FILE and unwritable[0]:
            raise OSError(errno.ENOSPC, "state file cannot be replaced")
        real_write(path, data, mode)

    def append(events: list[dict[str, Any]]) -> None:
        if event_log_unwritable and unwritable[0]:
            raise OSError(errno.ENOSPC, "event log cannot be appended")
        real_append(events)

    async def collect(client: Any) -> dict[str, Any]:
        sequence = len(collected) + 1
        if sequence == 2:
            assert "memory_write" in alarm_state._alarm_io_errors
            assert containers._latest is collected[0]
        if sequence == 5:
            unwritable[0] = False
        result = {
            "status": "ok",
            "fetched_at": 1000 + sequence * 15,
            "expected": [
                {
                    "id": "app",
                    "name": "app",
                    "outcome": "violated" if sequence <= 2 else "satisfied",
                    "reason": "paused" if sequence <= 2 else "running",
                }
            ],
        }
        collected.append(result)
        return result

    async def observe(snapshot: dict[str, Any], sequence: int, grace: bool) -> None:
        # Exercise the runner after its startup grace, including the first
        # strike (which emits no event), confirmation and recovery.
        await alarms.observe_container_alarms(snapshot, sequence, False)

    sleeps = 0

    async def sleep(delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if len(collected) >= 5 or sleeps >= 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(core, "_atomic_write", write)
    monkeypatch.setattr(alarm_state, "_append_events", append)
    monkeypatch.setattr(containers, "collect", collect)
    # Dependencies may import asyncio.sleep lazily; keep the fake module-local.
    monkeypatch.setattr(
        containers, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
    )
    monkeypatch.setattr(notify, "alarm_events", notified.extend)
    monkeypatch.setattr(notify, "warn", lambda text: None)
    alarms._alarm_ready.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(containers.runner(observe))

    assert len(collected) == 5
    assert [event["event"] for event in notified] == ["raised", "cleared"]
    assert alarm_state._read_events() == notified
    assert alarm_state._load_alarm_memory()["containers"]["alarms"] == {}
    assert "memory_write" not in alarm_state._alarm_io_errors
    assert alarms._alarm_memory_saved == 1075 and not alarms._pending_events


@pytest.mark.parametrize("enabled", [False, True])
def test_failed_startup_state_save_does_not_block_periodic_tracking(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from horatio import alarm_state, alarms, containers, core

    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings({"containers": {"enabled": enabled}}),
    )
    # Reconcile previously enabled monitoring too, even when it is now off.
    if not enabled:
        alarm_state._save_alarm_memory(
            {"containers": {"ts": 1000, "alarms": {}, "matchers": {}}}
        )

    def write(path: Path, data: bytes, mode: int = 0o666) -> None:
        raise OSError(errno.ENOSPC, "state file cannot be replaced")

    tracked = False

    async def track() -> None:
        nonlocal tracked
        assert "memory_write" in alarm_state._alarm_io_errors
        tracked = True
        raise asyncio.CancelledError

    async def stop(delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(core, "_atomic_write", write)
    monkeypatch.setattr(alarms, "track_alarms_once", track)
    monkeypatch.setattr(
        alarms, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": stop})
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(alarms.alarm_tracker())
    assert tracked


def test_container_and_plugin_callbacks_share_pending_log_without_repeating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, containers, notify, plugincards

    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings(
            {
                "containers": {
                    "enabled": True,
                    "expected": [{"id": "app", "name": "app"}],
                }
            }
        ),
    )
    full = [True]
    notified: list[dict[str, Any]] = []
    warnings: list[str] = []
    saved: list[dict[str, Any]] = []
    real_append = alarm_state._append_events
    real_save = alarm_state._save_alarm_memory

    def append(events: list[dict[str, Any]]) -> None:
        if full[0]:
            raise OSError("disk full")
        real_append(events)

    def save(memory: dict[str, Any]) -> None:
        saved.append(copy.deepcopy(memory))
        real_save(memory)

    monkeypatch.setattr(alarm_state, "_append_events", append)
    monkeypatch.setattr(alarm_state, "_save_alarm_memory", save)
    monkeypatch.setattr(notify, "alarm_events", notified.extend)
    monkeypatch.setattr(notify, "warn", warnings.append)
    alarms._alarm_ready.set()

    async def observe(sequence: int, outcome: str) -> None:
        await alarms.observe_container_alarms(
            {
                "status": "ok",
                "fetched_at": 1000 + sequence * 15,
                "expected": [
                    {
                        "id": "app",
                        "name": "app",
                        "outcome": outcome,
                        "reason": "paused" if outcome == "violated" else "running",
                    }
                ],
            },
            sequence,
            False,
        )

    async def run() -> None:
        await observe(1, "violated")
        saved.clear()  # First bad observation has no event to write.
        await observe(2, "violated")
        plugin = plugincards.AlarmObservation(
            "nas",
            1,
            1031,
            True,
            ({"key": "card/nas.jobs", "text": "Job failed", "severity": "warning"},),
        )
        await alarms.observe_plugin_alarms(plugin)
        # Duplicate delivery owns the same sequence/run and is not a new event.
        await observe(2, "violated")
        await alarms.observe_plugin_alarms(plugin)
        await observe(3, "satisfied")
        await observe(4, "satisfied")
        await alarms.observe_plugin_alarms(
            plugin._replace(sequence=2, ts=1061, items=())
        )
        assert [(e["source"], e["event"]) for e in notified] == [
            ("containers", "raised"),
            ("plugin_cards", "raised"),
            ("containers", "cleared"),
            ("plugin_cards", "cleared"),
        ]
        assert len(warnings) == 1 and not saved
        assert not alarm_state._alarm_memory["containers"]["alarms"]
        assert not alarm_state._alarm_memory["plugin_cards"]["alarms"]
        pending = copy.deepcopy(alarms._pending_events)
        full[0] = False
        await observe(5, "satisfied")  # Quiet callback flushes both sources.
        assert alarm_state._read_events() == pending == notified
        assert not alarms._pending_events and len(saved) == 1
        assert alarm_state._load_alarm_memory()["containers"]["alarms"] == {}

    asyncio.run(run())


def test_operator_action_cannot_overtake_unwritten_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, notify, plugincards

    full = [True]
    real_append = alarm_state._append_events
    notified: list[dict[str, Any]] = []

    def append(events: list[dict[str, Any]]) -> None:
        if full[0]:
            raise OSError("disk full")
        real_append(events)

    monkeypatch.setattr(alarm_state, "_append_events", append)
    monkeypatch.setattr(notify, "alarm_events", notified.extend)
    monkeypatch.setattr(notify, "warn", lambda text: None)
    observation = plugincards.AlarmObservation(
        "nas",
        1,
        1000,
        True,
        ({"key": "card/nas.jobs", "text": "Job failed", "severity": "warning"},),
    )

    async def run() -> None:
        await alarms.observe_plugin_alarms(observation)
        pending = copy.deepcopy(alarms._pending_events)
        event = {"event": "reviewed", "source": "plugin_cards", "key": "card/nas.jobs"}
        async with alarms._alarm_update_lock:
            with pytest.raises(OSError):
                alarms._persist_alarm_action(alarm_state._alarm_memory, event)
            assert alarms._pending_events == pending
            assert alarm_state._read_events() == []
            assert not alarm_state.ALARM_MEMORY_FILE.exists()
            full[0] = False
            alarms._persist_alarm_action(alarm_state._alarm_memory, event)
        assert alarm_state._read_events() == pending + [event]
        assert notified == pending
        assert not alarms._pending_events

    asyncio.run(run())
