"""Alarm presentation reuses retained evidence without changing its lifecycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def test_storage_health_uses_one_alarm_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracker can replace the alarm memory while /api/storage-health waits
    on its reads; every part of one response must still come from one version."""
    from horatio import alarm_state, system

    old: dict[str, Any] = {"marker": "old"}
    new: dict[str, Any] = {"marker": "new"}
    monkeypatch.setattr(alarm_state, "_alarm_memory", old)
    monkeypatch.setattr(system, "_get_storage_health", lambda: {"status": "missing"})

    def findings(refresh: bool) -> dict[str, Any]:
        alarm_state._alarm_memory = new  # a tracker pass finishing meanwhile
        return {"alarms": [], "alarm_items": [], "notes": [], "zfs": {}}

    seen: list[str] = []

    def spy(real: Any) -> Any:
        def wrapper(*args: Any) -> Any:
            seen.append(args[-1]["marker"])
            return real(*args[:-1], {})

        return wrapper

    monkeypatch.setattr(alarm_state, "server_findings", findings)
    for name in ("with_alarm_history", "alarm_rows", "held_rows"):
        monkeypatch.setattr(alarm_state, name, spy(getattr(alarm_state, name)))
    asyncio.run(alarm_state.storage_health())
    assert len(seen) == 3 and len(set(seen)) == 1, seen


def test_source_loss_retains_evidence_without_granting_actions() -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    item = {"key": "journal/x", "text": "I/O failure", "evidence": ["one"]}
    alarm_state.observe_alarms(memory, "state", [item], ["journal"], 1000)
    memory["state"]["alarms"]["journal/x"]["reviewed"] = {
        "timestamp": 1010,
        "note": "Checked",
        "evidence": ["one"],
    }
    before = json.dumps(memory, sort_keys=True)
    result = alarm_state.alarms_snapshot(
        1100,
        {"status": "error", "expected": True, "detail": "bad JSON"},
        {"status": "missing", "expected": False},
        [],
        {"targets": [], "stale": False},
        memory,
        [],
    )
    assert result["active"] == [] and result["held"] == []
    last = result["last_known"][0]
    assert last["text"] == "I/O failure" and last["last_observed"] == 1000
    assert last["reviewed"]["note"] == "Checked"
    assert "unchecked_since" not in last and "retirement" not in last
    assert result["sources"]["state"]["expected"] is True
    assert result["sources"]["sensors"]["expected"] is False
    assert json.dumps(memory, sort_keys=True) == before


@pytest.mark.parametrize("observed", [1000, None])
def test_stale_dashboard_keeps_known_observation_time(
    monkeypatch: pytest.MonkeyPatch, observed: int | None
) -> None:
    from horatio import alarm_state, hostcheck, system

    monkeypatch.setattr(alarm_state, "time", SimpleNamespace(monotonic=lambda: 2000))
    monkeypatch.setattr(
        alarm_state, "_host_cache", {"at": 0, "data": hostcheck.Findings()}
    )
    monkeypatch.setattr(
        system,
        "_zfs_cache",
        {"at": 0, "data": (hostcheck.Findings(), {"status": "ok", "pools": []})},
    )
    monkeypatch.setattr(
        alarm_state, "get_hw_sensors", lambda: {"alarm_items": [], "checked": []}
    )
    item = {"key": "fans/cpu", "text": "CPU fan stopped", "since": 900}
    memory = {"dashboard": {"ts": observed, "alarms": {item["key"]: item}}}
    before = json.dumps(memory, sort_keys=True)
    hw = alarm_state.server_findings(False)
    assert hw["status"] == "stale"
    result = alarm_state.alarms_snapshot(
        2000,
        {"status": "missing"},
        {"status": "missing"},
        hw["alarm_items"],
        {"targets": [], "stale": False},
        memory,
        [],
        hw["status"],
    )
    assert result["last_known"][0]["last_observed"] == observed
    assert result["active"] == result["held"] == []
    assert json.dumps(memory, sort_keys=True) == before


def test_returning_source_uses_current_evidence() -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    alarm_state.observe_alarms(
        memory, "sensors", [{"key": "fan/a", "text": "Old fault"}], [], 1000
    )
    result = alarm_state.alarms_snapshot(
        1200,
        {"status": "missing"},
        {"status": "ok", "alarm_items": [{"key": "fan/a", "text": "Current fault"}]},
        [],
        {"targets": [], "stale": False},
        memory,
        [],
    )
    assert result["last_known"] == []
    assert result["active"][0]["text"] == "Current fault"
    assert result["active"][0]["since"] == 1000


@pytest.mark.parametrize("status", ["pending", "error", "stale"])
def test_partial_dashboard_keeps_supplied_faults(status: str) -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {}
    result = alarm_state.alarms_snapshot(
        1200,
        {"status": "missing"},
        {"status": "missing"},
        [{"key": "fans/cpu", "text": "CPU fan stopped"}],
        {"targets": [], "stale": False},
        memory,
        [],
        dashboard_status=status,
    )
    assert result["active"] == []
    assert result["held"] == []
    assert result["last_known"][0]["text"] == "CPU fan stopped"
    assert "retirement" not in result["last_known"][0]
    assert memory == {}


def test_persistence_errors_remain_visible_without_event_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, alarms, system, zfs

    broken = tmp_path / "memory.json"
    broken.write_text('{"broken":')
    memory = alarm_state._load_alarm_memory(broken)
    registry = memory["dashboard"]["drive_registry"]
    assert registry["blocked"] and registry["evidence"] == '{"broken":'
    alarm_state._save_alarm_memory(memory, broken)
    assert (
        alarm_state._load_alarm_memory(broken)["dashboard"]["drive_registry"]
        == registry
    )
    assert (
        "memory_read" in alarm_state._alarm_io_errors
    )  # a later save cannot restore lost evidence
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("file")
    with pytest.raises(OSError):
        alarm_state._save_alarm_memory({}, blocked / "state.json")
    assert "memory_write" in alarm_state._alarm_io_errors
    with pytest.raises(OSError):
        alarm_state._append_events([{"event": "raised"}], blocked / "events.jsonl")
    assert "events_write" in alarm_state._alarm_io_errors
    zfs._write_seen(blocked / "pools.json", {"tank"})
    assert "pools_write" in zfs.persistence_errors
    monkeypatch.setattr(system, "_get_storage_health", lambda *a: {"status": "missing"})
    monkeypatch.setattr(alarm_state, "_collector_expected", lambda *a: False)
    monkeypatch.setattr(
        alarm_state, "server_findings", lambda *a: {"alarm_items": [], "notes": []}
    )
    monkeypatch.setattr(alarm_state, "_read_events", lambda: [])
    result = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    assert set(result["persistence"]) >= {
        "memory_read",
        "memory_write",
        "events_write",
        "pools_write",
    }
    alarm_state._save_alarm_memory(memory, broken)
    assert "memory_write" not in alarm_state._alarm_io_errors
    assert "memory_read" in alarm_state._alarm_io_errors
