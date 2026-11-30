"""Regression boundaries for observation evidence; all files are disposable."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest


def test_future_snapshot_cannot_supply_fresh_alarms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, core, system

    monkeypatch.setattr(core.time, "time", lambda: 1000)
    path = tmp_path / "snapshot.json"
    path.write_text(
        json.dumps({"schema": 1, "ts": 1200, "alarm_items": [], "checked": ["smart"]})
    )
    snapshot = system._get_storage_health(str(path))
    assert snapshot["status"] == "error" and "future" in snapshot["detail"]
    assert alarm_state._collector_alarms(snapshot) is None


def test_snapshot_with_an_overlong_timestamp_is_an_error(tmp_path: Path) -> None:
    """JSON integers have no size limit; one too large for a float used to make
    the reader raise OverflowError instead of reporting a bad snapshot."""
    from horatio import core, system

    path = tmp_path / "snapshot.json"
    path.write_text('{"schema": 1, "ts": 1' + "0" * 400 + ', "alarm_items": []}')
    snapshot = system._get_storage_health(str(path))
    assert snapshot["status"] == "error"
    assert snapshot["detail"] == "ts is not a finite number"
    assert core._num(10**400) is None and core._round(10**400, 1) is None


def test_alarm_memory_round_trip_retains_valid_observation(tmp_path: Path) -> None:
    from horatio import alarm_state

    memory: dict[str, Any] = {
        "dashboard": {
            "ts": 1000,
            "boot_id": None,
            "alarms": {},
            "zfs_observed_at": 999.0,
        }
    }
    path = tmp_path / "alarms.json"
    alarm_state._save_alarm_memory(memory, path)
    assert alarm_state._load_alarm_memory(path) == memory
    memory["dashboard"]["zfs_observed_at"] = float("nan")
    alarm_state._save_alarm_memory(memory, path)
    assert "zfs_observed_at" not in alarm_state._load_alarm_memory(path)["dashboard"]


def test_gpu_identity_survives_index_change() -> None:
    from horatio import system

    first = system.build_gpu_records(
        [{"index": 0, "uuid": "GPU-a", "util_percent": 10}], []
    )
    moved = system.build_gpu_records(
        [{"index": 1, "uuid": "GPU-a", "util_percent": 20}], []
    )
    replaced = system.build_gpu_records(
        [{"index": 0, "uuid": "GPU-b", "util_percent": 30}], []
    )
    assert first[0]["id"] == moved[0]["id"] != replaced[0]["id"]


def test_history_storage_counts_archives_without_changing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import core, history

    files = {
        "history.jsonl": b"abc",
        "history-2026.jsonl.gz": b"archive",
        "events.jsonl": b"e",
        "config.json": b"unrelated",
        "zfs-pools.json": b"[]",
    }
    # A directory of its own: tmp_path also holds the disposable app copy.
    logs = tmp_path / "logs"
    logs.mkdir()
    for name, data in files.items():
        (logs / name).write_bytes(data)
    monkeypatch.setattr(core, "LOGS_DIR", logs)
    assert history._history_storage() == {"bytes": 11, "files": 3}
    assert {p.name: p.read_bytes() for p in logs.iterdir()} == files


def test_service_history_keeps_startup_uncertainty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, services

    monkeypatch.setattr(core.time, "time", lambda: 10000)
    monkeypatch.setattr(services, "_services_uncertain_before", 8000)
    wide = json.loads(bytes(asyncio.run(services.services_history(1)).body))
    recent = json.loads(bytes(asyncio.run(services.services_history(0.1)).body))
    assert wide["truncated"] and wide["cutoff"] == 6400
    assert not recent["truncated"] and recent["cutoff"] == 9640


@pytest.mark.parametrize("broken", ["vdevs", "scan_stats"])
def test_partial_pool_checks_are_explicit_without_old_faults(broken: str) -> None:
    from horatio import zfs
    from tests.support import ROOT

    pool = json.loads((ROOT / "tests/fixtures/zfs/healthy.json").read_text())["pools"][
        "tank"
    ]
    now = pool["scan_stats"]["end_time"] + 86400
    healthy = zfs.pool_findings("tank", pool, now, 38)
    assert not healthy.partial and not healthy.alarms
    pool[broken] = {} if broken == "vdevs" else "bad"
    found = zfs.pool_findings("tank", pool, now, 38)
    assert found.partial and not found.alarms
    assert ("zfs/tank/errors" in found.checked) == (broken != "vdevs")
    assert ("zfs/tank/scrub-overdue" in found.checked) == (broken != "scan_stats")


def test_service_startup_read_failure_reaches_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, services

    def fail_read(cutoff: float) -> tuple[list[Any], bool]:
        raise OSError("fixture read failure")

    async def stop_round(*args: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(core.time, "time", lambda: 10000)
    monkeypatch.setattr(services, "_read_service_rounds", fail_read)
    monkeypatch.setattr(services, "run_service_round", stop_round)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(services.services_checker())
    assert services._services_uncertain_before == 10000
    body = json.loads(bytes(asyncio.run(services.services_history(1)).body))
    assert body["truncated"] and body["cutoff"] == 6400
