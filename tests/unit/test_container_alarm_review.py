"""Confirmed-container faults retain their confirmation policy when latched."""

from __future__ import annotations

import asyncio
import copy
import time
from pathlib import Path
from typing import Any

import pytest


def configure(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import alarm_state, containers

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
    monkeypatch.setattr(alarm_state, "latch_patterns", lambda source: ["*"])


def observation(key: str, outcome: str, at: float) -> dict[str, Any]:
    collection = key == "collection"
    return {
        "status": "pending"
        if outcome == "unknown"
        else "error"
        if collection and outcome == "violated"
        else "ok",
        "fetched_at": at,
        "expected": [
            {
                "id": "app",
                "name": "app",
                "outcome": "unknown"
                if collection and outcome != "satisfied"
                else "satisfied"
                if collection
                else outcome,
                "reason": "paused" if outcome == "violated" else "running",
            }
        ],
    }


def raise_then_clear(key: str) -> dict[str, Any]:
    from horatio import alarms

    memory: dict[str, Any] = {}
    for sequence, outcome in enumerate(
        ["violated", "violated", "satisfied", "satisfied"], 1
    ):
        alarms._apply_container_observation(
            memory, observation(key, outcome, 1000 + sequence * 15), sequence, False
        )
    assert "cleared_at" in memory["containers"]["alarms"][key]
    return memory


@pytest.mark.parametrize("key", ["expected/app", "collection"])
def test_latched_fault_needs_two_new_bad_observations(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from horatio import alarms, notify

    configure(monkeypatch)
    memory = raise_then_clear(key)
    original = dict(memory["containers"]["alarms"][key])
    events = alarms._apply_container_observation(
        memory, observation(key, "violated", 1075), 5, False
    )
    assert events == []
    assert memory["containers"]["failures"][key] == 1
    assert memory["containers"]["alarms"][key]["cleared_at"] == original["cleared_at"]
    events = alarms._apply_container_observation(
        memory, observation(key, "violated", 1090), 6, False
    )
    assert [(event["event"], event["key"]) for event in events] == [("reopened", key)]
    assert events[0]["reason"] == "fault_returned"
    assert events[0]["since"] == original["since"]
    assert "cleared_at" not in memory["containers"]["alarms"][key]
    line = notify._event_line(events[0])
    assert line is not None and line[1] == (3 if key == "collection" else 4)


@pytest.mark.parametrize("key", ["expected/app", "collection"])
def test_restarted_latch_requires_fresh_streak_and_unknown_does_not_reset_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    from horatio import alarm_state, alarms

    configure(monkeypatch)
    memory = raise_then_clear(key)
    # An unconfirmed recurrence before shutdown cannot become the first half of
    # the post-restart streak.
    alarms._apply_container_observation(
        memory, observation(key, "violated", 1075), 5, False
    )
    path = tmp_path / "alarm-memory.json"
    alarm_state._save_alarm_memory(memory, path)
    memory = alarm_state._load_alarm_memory(path)
    for sequence, outcome in enumerate(["violated", "unknown"], 1):
        assert (
            alarms._apply_container_observation(
                memory, observation(key, outcome, 1075 + sequence * 15), sequence, False
            )
            == []
        )
        assert "cleared_at" in memory["containers"]["alarms"][key]
    # Two violations with only an unknown round between them confirm it.
    events = alarms._apply_container_observation(
        memory, observation(key, "violated", 1120), 3, False
    )
    assert [(event["event"], event["key"]) for event in events] == [("reopened", key)]


def test_startup_grace_suppresses_recurrence_but_preserves_unresolved_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    configure(monkeypatch)
    key = "expected/app"
    memory = raise_then_clear(key)
    for sequence in (5, 6):
        assert (
            alarms._apply_container_observation(
                memory,
                observation(key, "violated", 1000 + sequence * 15),
                sequence,
                True,
            )
            == []
        )
        assert "cleared_at" in memory["containers"]["alarms"][key]
    events = alarms._apply_container_observation(
        memory, observation(key, "violated", 1105), 7, False
    )
    assert events[0]["event"] == "reopened"
    since = memory["containers"]["alarms"][key]["since"]
    assert (
        alarms._apply_container_observation(
            memory, observation(key, "violated", 1120), 8, True
        )
        == []
    )
    assert memory["containers"]["alarms"][key]["since"] == since
    assert "cleared_at" not in memory["containers"]["alarms"][key]
    assert "unchecked_since" not in memory["containers"]["alarms"][key]


@pytest.mark.parametrize("failed_retirement", [False, True])
def test_retirement_supersedes_pending_observation_for_only_its_key(
    monkeypatch: pytest.MonkeyPatch, failed_retirement: bool
) -> None:
    from horatio import alarm_state, alarms, containers, notify

    configure(monkeypatch)
    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings(
            {
                "containers": {
                    "enabled": True,
                    "expected": [
                        {"id": "app", "name": "app"},
                        {"id": "other", "name": "other"},
                    ],
                }
            }
        ),
    )
    key = "expected/app"
    monkeypatch.setattr(alarm_state, "_alarm_memory", raise_then_clear(key))
    alarms._alarm_ready.set()
    notifications: list[dict[str, Any]] = []
    monkeypatch.setattr(notify, "alarm_events", notifications.extend)

    def both_bad(at: float) -> dict[str, Any]:
        snapshot = observation(key, "violated", at)
        snapshot["expected"].append(
            {
                "id": "other",
                "name": "other",
                "outcome": "violated",
                "reason": "paused",
            }
        )
        return snapshot

    def fail(*args: Any) -> None:
        raise OSError("injected persistence failure")

    async def run() -> None:
        await alarms.observe_container_alarms(both_bad(1075), 5, False)
        remembered = dict(alarm_state._alarm_memory["containers"]["alarms"][key])
        pending = both_bad(1090)
        # The scheduled observer has captured sequence 6, but its first append
        # failed. Memory still holds sequence 5 and both one-bad streaks.
        monkeypatch.setattr(containers, "_sequence", 6)
        with monkeypatch.context() as patch:
            patch.setattr(alarm_state, "_append_events", fail)
            with pytest.raises(OSError):
                await alarms.observe_container_alarms(pending, 6, False)
        assert alarm_state._alarm_memory["containers"]["sequence"] == 5

        # The observer retries this result while the last published snapshot
        # becomes stale, so closing the cleared latch is permitted.
        monkeypatch.setattr(
            containers,
            "_latest",
            {
                "enabled": True,
                "status": "ok",
                "metrics_status": "ok",
                "fetched_at": 1075,
                "rows": [],
            },
        )
        monkeypatch.setattr(containers, "_completed_mono", time.monotonic() - 46)
        monkeypatch.setattr(alarms.time, "time", lambda: 1121)
        action = {
            "source": "containers",
            "key": key,
            "since": remembered["since"],
            "cleared_at": remembered["cleared_at"],
        }
        if failed_retirement:
            before = copy.deepcopy(alarm_state._alarm_memory)
            with monkeypatch.context() as patch:
                patch.setattr(alarms, "_persist_alarm_action", fail)
                result = await alarms._apply_alarm_action("retire", action)
            assert result.status_code == 500
            assert alarm_state._alarm_memory == before

        result = await alarms._apply_alarm_action("retire", action)
        assert result.status_code == 200
        seen = alarm_state._alarm_memory["containers"]
        assert seen["retired_through"] == {key: 6}
        assert key not in seen["failures"]
        assert seen["failures"]["expected/other"] == 1

        # Pending callbacks do not survive restart. Neither should their
        # sequence cutoffs or confirmation counters suppress fresh observations.
        loaded = alarm_state._load_alarm_memory()
        assert (
            not {"sequence", "failures", "retired_through"}
            & loaded["containers"].keys()
        )
        assert (
            alarms._apply_container_observation(loaded, both_bad(1122), 1, False) == []
        )
        restarted_events = alarms._apply_container_observation(
            loaded, both_bad(1137), 2, False
        )
        assert {(e["event"], e["key"]) for e in restarted_events} == {
            ("raised", key),
            ("raised", "expected/other"),
        }

        await alarms.observe_container_alarms(pending, 6, False)
        seen = alarm_state._alarm_memory["containers"]
        assert key not in seen["alarms"] and key not in seen["failures"]
        assert "expected/other" in seen["alarms"], (
            "other keys in the same round still apply"
        )
        assert [(e["event"], e["key"]) for e in notifications] == [
            ("raised", "expected/other")
        ]

        # Two genuinely newer samples can raise the retired expectation again;
        # replayed evidence contributes nothing to that confirmation streak.
        await alarms.observe_container_alarms(both_bad(1122), 7, False)
        assert key not in alarm_state._alarm_memory["containers"]["alarms"]
        assert alarm_state._alarm_memory["containers"]["retired_through"] == {}
        await alarms.observe_container_alarms(both_bad(1137), 8, False)
        assert alarm_state._alarm_memory["containers"]["alarms"][key]["since"] == 1137
        assert [(e["event"], e["key"]) for e in alarm_state._read_events()] == [
            ("retired", key),
            ("raised", "expected/other"),
            ("raised", key),
        ]

    asyncio.run(run())
