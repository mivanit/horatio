"""Collector transport: actual observation identity, freshness and partial metrics."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

A = "a" * 64
BOOT = "host-boot"


def payload(sequence: int = 1, interval: int = 60, mono: float = 100) -> dict[str, Any]:
    return {
        "schema": 1,
        "boot_id": BOOT,
        "run_id": "collector-run",
        "sequence": sequence,
        "every_s": interval,
        "observed_at": 1000 + mono,
        "observed_mono": mono,
        "status": "ok",
        "metrics_status": "partial",
        "rows": [
            {
                "id": "docker:" + A,
                "container_id": A,
                "engine": "docker",
                "name": "app",
                "state": "running",
                "health": "healthy",
                "restart_count": 0,
                "started_at": "run1",
                "observed_at": 1000 + mono,
                "observed_mono": mono,
                "metrics_observed_at": 1000 + mono,
                "metrics_observed_mono": mono,
                "metrics_status": "partial",
                "memory_bytes": 100,
                "cpu_percent": None,
                "private": "secret",
                "Config": {"Env": ["PASSWORD=secret"]},
            }
        ],
    }


def configure(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import containers, core

    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings(
            {
                "containers": {
                    "enabled": True,
                    "source": "collector",
                    "expected": [{"id": "app", "name": "app"}],
                }
            }
        ),
    )
    monkeypatch.setattr(core, "_BOOT_ID", BOOT)


def test_allowlisted_partial_metrics_and_old_boot(tmp_path: Path) -> None:
    from horatio.container_snapshot import read_snapshot

    path = tmp_path / "containers.json"
    path.write_text(json.dumps(payload()))
    result = read_snapshot(path, boot_id=BOOT, now_mono=105)
    assert result["rows"][0]["memory_bytes"] == 100
    assert result["rows"][0]["cpu_percent"] is None
    assert "secret" not in json.dumps(result)
    with pytest.raises(ValueError, match="boot"):
        read_snapshot(path, boot_id="new-boot", now_mono=105)
    with pytest.raises(ValueError, match="metadata"):
        read_snapshot(path, boot_id=BOOT, now_mono=50)


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"every_s": 9},
        {"every_s": 301},
        {"sequence": True},
        {"run_id": "../bad"},
        {"observed_mono": float("nan")},
        {"status": "invented"},
        {"observed_at": 10**400},
        {"observed_at": 1e308},
    ],
)
def test_reject_invalid_snapshot_metadata(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    from horatio.container_snapshot import read_snapshot

    path = tmp_path / "containers.json"
    path.write_text(json.dumps(payload() | change))
    with pytest.raises(ValueError):
        read_snapshot(path, boot_id=BOOT, now_mono=105)


@pytest.mark.parametrize(
    "change",
    [
        {"cpu_percent": -1},
        {"memory_bytes": True},
        {"name": "../secret"},
        {"container_id": "short"},
        {"metrics_observed_at": None},
    ],
)
def test_reject_invalid_measurement_rows(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    from horatio.container_snapshot import read_snapshot

    value = payload()
    value["rows"][0].update(change)
    path = tmp_path / "containers.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        read_snapshot(path, boot_id=BOOT, now_mono=105)


@pytest.mark.parametrize("interval", [10, 60, 300])
def test_source_cadence_confirmation_and_cursor_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    interval: int,
) -> None:
    from horatio import alarm_state, alarms, containers
    from horatio.container_snapshot import read_snapshot

    configure(monkeypatch)
    memory: dict[str, Any] = {}
    path = tmp_path / "snapshot"
    for seq in (1, 2):
        path.write_text(json.dumps(payload(seq, interval, 100 + seq * interval)))
        sample = read_snapshot(path, boot_id=BOOT, now_mono=100 + seq * interval)
        sample["rows"][0]["state"] = "exited"
        sample["expected"] = containers.expectations(sample["rows"], "ok")
        alarms._apply_container_observation(memory, sample, seq, False)
    assert "expected/app" in memory["containers"]["alarms"]
    before = copy.deepcopy(memory)
    assert alarms._apply_container_observation(memory, sample, 100, False) == []
    assert memory == before, (
        "source duplicate cannot advance confirmation even with a new callback number"
    )
    state = tmp_path / "memory"
    alarm_state._save_alarm_memory(memory, state)
    loaded = alarm_state._load_alarm_memory(state)
    assert (
        loaded["containers"]["source_cursor"] == memory["containers"]["source_cursor"]
    )
    assert loaded["containers"]["every_s"] == interval
    assert alarms._apply_container_observation(loaded, sample, 1, False) == []


def test_collector_reconciliation_preserves_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    configure(monkeypatch)
    cursor = {"boot_id": BOOT, "run_id": "run", "sequence": 2}
    memory = {
        "containers": {
            "ts": 1000,
            "alarms": {},
            "source_cursor": cursor,
            "every_s": 300,
            "looping_ids": [A],
        }
    }
    alarms._apply_container_observation(
        memory, {"fetched_at": 1010, "status": "pending", "expected": []}, 0, True
    )
    assert memory["containers"]["source_cursor"] == cursor
    assert memory["containers"]["looping_ids"] == [A]
    assert memory["containers"]["every_s"] == 300


def test_collector_never_configures_glances_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers

    configure(monkeypatch)
    monkeypatch.setattr(
        containers,
        "SETTINGS",
        containers.read_settings(
            {
                "containers": {
                    "enabled": True,
                    "source": "collector",
                    "glances_config": "/does/not/exist",
                }
            }
        ),
    )
    assert containers.glances_options() == ([], None)


def test_lost_sequence_breaks_confirmation_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms, containers

    configure(monkeypatch)
    memory: dict[str, Any] = {}

    def apply(seq: int, outcome: str, gap: bool = False) -> None:
        alarms._apply_container_observation(
            memory,
            {
                "source": "collector",
                "status": "ok",
                "every_s": 60,
                "fetched_at": 1000 + seq * 60,
                "source_gap": gap,
                "source_cursor": {"boot_id": BOOT, "run_id": "run", "sequence": seq},
                "expected": [
                    {"id": "app", "name": "app", "outcome": outcome, "reason": "test"}
                ],
            },
            seq,
            False,
        )

    apply(1, "violated")
    apply(3, "violated", True)
    assert not memory["containers"]["alarms"]
    apply(4, "violated")
    assert "expected/app" in memory["containers"]["alarms"]
    apply(5, "satisfied")
    apply(7, "satisfied", True)
    assert "expected/app" in memory["containers"]["alarms"]
    apply(8, "satisfied")
    assert not memory["containers"]["alarms"]
    assert containers.SETTINGS.check_interval == 15


def test_switching_from_direct_keeps_known_crash_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from horatio import alarm_state, alarms, container_snapshot

    configure(monkeypatch)
    path = tmp_path / "containers.json"
    path.write_text(json.dumps(payload()))
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)
    at = [100.0]
    monkeypatch.setattr(
        container_snapshot,
        "time",
        SimpleNamespace(monotonic=lambda: at[0], time=lambda: at[0] + 1000),
    )
    alarm_state._alarm_memory = {
        "containers": {
            "matchers": {"app": ["docker", "app"]},
            "alarms": {"expected/app": {"value": "restarting repeatedly (crash loop)"}},
        }
    }
    seen = []

    async def callback(value: dict[str, Any], seq: int, grace: bool) -> None:
        seen.append(value["expected"][0])

    async def sleep(delay: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(
        container_snapshot,
        "asyncio",
        SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep),
    )
    alarms._alarm_ready.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            container_snapshot.run_collector_reader(
                callback, saved=alarm_state._alarm_memory.get("containers", {})
            )
        )
    assert seen[0]["outcome"] == "violated"
    assert seen[0]["reason"] == "restarting repeatedly (crash loop)"


def test_repeated_snapshot_stops_advancing_and_stale_file_alarms(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from horatio import alarm_state, alarms, container_snapshot, containers

    configure(monkeypatch)
    path = tmp_path / "containers.json"
    path.write_text(json.dumps(payload()))
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)
    at = [100.0]
    clock = SimpleNamespace(monotonic=lambda: at[0], time=lambda: 1000 + at[0])
    monkeypatch.setattr(container_snapshot, "time", clock)
    monkeypatch.setattr(containers, "time", clock)
    calls: list[dict[str, Any]] = []
    memory: dict[str, Any] = {}

    async def callback(value: dict[str, Any], seq: int, grace: bool) -> None:
        calls.append(copy.deepcopy(value))
        alarms._apply_container_observation(memory, value, seq, grace)

    async def sleep(delay: float) -> None:
        assert delay == 1
        at[0] += 10
        if at[0] > 400:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        container_snapshot,
        "asyncio",
        SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep),
    )
    alarm_state._alarm_memory = {}
    alarms._alarm_ready.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            container_snapshot.run_collector_reader(
                callback, saved=alarm_state._alarm_memory.get("containers", {})
            )
        )
    assert sum(not c.get("availability_only") for c in calls) == 1
    assert "collection" in memory["containers"]["alarms"]
    assert not any(
        key.startswith("expected/") for key in memory["containers"]["alarms"]
    )
    assert containers.snapshot()["status"] == "stale"


def test_snapshot_uses_collector_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import containers

    configure(monkeypatch)
    monkeypatch.setattr(
        containers,
        "_latest",
        {
            "enabled": True,
            "source": "collector",
            "status": "ok",
            "metrics_status": "partial",
            "fetched_at": 1000,
            "every_s": 300,
            "rows": [],
        },
    )
    monkeypatch.setattr(containers, "_completed_mono", 100)
    monkeypatch.setattr(containers, "time", SimpleNamespace(monotonic=lambda: 200))
    assert containers.snapshot()["status"] == "ok"
    monkeypatch.setattr(containers, "time", SimpleNamespace(monotonic=lambda: 1001))
    assert containers.snapshot()["status"] == "stale"


@pytest.mark.parametrize("status", ["error", "disabled"])
def test_initial_error_file_confirms_collection_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: str,
) -> None:
    from horatio import alarm_state, alarms, container_snapshot

    configure(monkeypatch)
    path = tmp_path / "containers.json"
    source = payload()
    source.update(status=status, rows=[], metrics_status=status)
    path.write_text(json.dumps(source))
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)
    at = [100.0]
    monkeypatch.setattr(
        container_snapshot,
        "time",
        SimpleNamespace(monotonic=lambda: at[0], time=lambda: at[0] + 1000),
    )
    memory: dict[str, Any] = {}

    async def callback(value: dict[str, Any], seq: int, grace: bool) -> None:
        alarms._apply_container_observation(memory, value, seq, grace)

    async def sleep(delay: float) -> None:
        at[0] += 10
        if at[0] > 240:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        container_snapshot,
        "asyncio",
        SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep),
    )
    alarm_state._alarm_memory = {}
    alarms._alarm_ready.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            container_snapshot.run_collector_reader(
                callback, saved=alarm_state._alarm_memory.get("containers", {})
            )
        )
    assert "collection" in memory["containers"]["alarms"]
    assert memory["containers"]["source_cursor"]["sequence"] == 1


@pytest.mark.parametrize("unavailable", ["error", "invalid", "missing", "stale"])
def test_unavailable_collection_never_counts_as_crash_loop_quiet_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unavailable: str
) -> None:
    from horatio import container_snapshot, containers

    configure(monkeypatch)
    path = tmp_path / "containers.json"
    path.write_text(json.dumps(payload()))
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)
    at = [100.0]
    clock = SimpleNamespace(monotonic=lambda: at[0], time=lambda: 1000 + at[0])
    monkeypatch.setattr(container_snapshot, "time", clock)
    monkeypatch.setattr(containers, "time", clock)
    outcomes: dict[float, str] = {}
    unknown_seen = []

    async def callback(value: dict[str, Any], seq: int, grace: bool) -> None:
        outcomes[at[0]] = value["expected"][0]["outcome"]
        if value["status"] != "ok":
            unknown_seen.append(at[0])
            assert not containers._restarts
            assert not containers._restart_quiet_since
            assert A in containers._looping

    async def sleep(delay: float) -> None:
        at[0] += 60
        if at[0] > 1420:
            raise asyncio.CancelledError
        seq = int((at[0] - 100) / 60) + 1
        current = payload(seq, mono=at[0])
        if at[0] < 820:
            if unavailable == "missing":
                path.unlink(missing_ok=True)
                return
            if unavailable == "invalid":
                path.write_text("{broken")
                return
            if unavailable == "stale":
                return
            current.update(status="error", metrics_status="error", rows=[])
        path.write_text(json.dumps(current))

    monkeypatch.setattr(
        container_snapshot,
        "asyncio",
        SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            container_snapshot.run_collector_reader(
                callback, saved={"looping_ids": [A]}
            )
        )
    assert unknown_seen
    assert outcomes[100] == "violated"
    assert outcomes[820] == "violated", "unknown time cannot prove quiet recovery"
    assert outcomes[1360] == "violated"
    assert outcomes[1420] == "satisfied", (
        "a newly observed ten-minute quiet window clears"
    )


@pytest.mark.parametrize("readable", [True, False])
def test_callback_failure_retries_same_observation_including_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, readable: bool
) -> None:
    from horatio import container_snapshot

    configure(monkeypatch)
    path = tmp_path / "containers.json"
    if readable:
        path.write_text(json.dumps(payload()))
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)
    monkeypatch.setattr(
        container_snapshot,
        "time",
        SimpleNamespace(monotonic=lambda: 100, time=lambda: 1100),
    )
    attempts: list[tuple[dict[str, Any], int, bool]] = []
    sleeps = []

    async def callback(value: dict[str, Any], seq: int, grace: bool) -> None:
        attempts.append((copy.deepcopy(value), seq, grace))
        if len(attempts) == 1:
            raise OSError("temporary callback persistence failure")

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        container_snapshot,
        "asyncio",
        SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(container_snapshot.run_collector_reader(callback, saved={}))
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[1][0]["status"] == ("ok" if readable else "error")


def test_wall_clock_jump_does_not_break_contiguous_collector_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    configure(monkeypatch)
    memory: dict[str, Any] = {}
    for sequence, stamp in ((1, 1100), (2, 1100 + 86400)):
        alarms._apply_container_observation(
            memory,
            {
                "source": "collector",
                "status": "ok",
                "every_s": 60,
                "fetched_at": stamp,
                "source_gap": False,
                "source_cursor": {
                    "boot_id": BOOT,
                    "run_id": "run",
                    "sequence": sequence,
                },
                "expected": [
                    {
                        "id": "app",
                        "name": "app",
                        "outcome": "violated",
                        "reason": "exited",
                    }
                ],
            },
            sequence,
            False,
        )
    assert "expected/app" in memory["containers"]["alarms"]


@pytest.mark.parametrize(
    "previous_source, source, replaced",
    [
        ("collector", "docker", False),
        ("collector", "docker", True),
        ("docker", "collector", False),
        ("docker", "collector", True),
        ("collector", "collector", False),
        ("collector", "collector", True),
        ("docker", "docker", False),
        ("docker", "docker", True),
        ("legacy", "docker", False),
        ("legacy", "collector", False),
        ("legacy-unavailable", "docker", False),
        ("legacy-unavailable", "collector", False),
    ],
)
def test_restart_restores_crash_loop_by_instance_through_either_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    previous_source: str,
    source: str,
    replaced: bool,
) -> None:
    """Real startup wiring and both readers preserve faults, not old identities."""
    import httpx

    from horatio import alarm_state, alarms, app, container_snapshot, containers, core

    def select_source(value: str) -> None:
        monkeypatch.setattr(
            containers,
            "SETTINGS",
            containers.read_settings(
                {
                    "containers": {
                        "enabled": True,
                        "source": value,
                        "docker_host": "http://docker",
                        "expected": [{"id": "app", "name": "app"}],
                    }
                }
            ),
        )

    legacy = previous_source.startswith("legacy")
    select_source("docker" if legacy else previous_source)
    memory: dict[str, Any] = {}
    for seq in (1, 2):
        alarms._apply_container_observation(
            memory,
            {
                "status": "ok",
                "fetched_at": 800 + seq * 15,
                "looping_ids": [A],
                "expected": [
                    {
                        "id": "app",
                        "name": "app",
                        "outcome": "violated",
                        "reason": "restarting repeatedly (crash loop)",
                    }
                ],
            },
            seq,
            False,
        )
    if legacy:
        del memory["containers"]["looping_ids"]
    state_path = tmp_path / "alarm-state.json"
    alarm_state._save_alarm_memory(memory, state_path)
    memory = alarm_state._load_alarm_memory(state_path)
    monkeypatch.setattr(alarm_state, "_alarm_memory", memory)
    alarms._alarm_ready.set()
    select_source(source)
    # The actual tracker reconciles saved policy before its first observation.
    alarms._apply_container_observation(
        memory, {"fetched_at": 1000, "status": "pending", "expected": []}, 0, True
    )
    assert ("looping_ids" in memory["containers"]) == (not legacy)
    monkeypatch.setattr(core, "_BOOT_ID", BOOT)
    identity = "b" * 64 if replaced else A
    at = [100.0]
    clock = SimpleNamespace(monotonic=lambda: at[0], time=lambda: at[0] + 1000)
    monkeypatch.setattr(containers, "time", clock)
    monkeypatch.setattr(container_snapshot, "time", clock)
    path = tmp_path / "containers.json"
    monkeypatch.setattr(container_snapshot, "SNAPSHOT_PATH", path)

    def write_sample() -> None:
        value = payload(int((at[0] - 100) / 15) + 1, interval=15, mono=at[0])
        value["rows"][0].update(
            id="docker:" + identity,
            container_id=identity,
            restart_count=0 if replaced else 2,
        )
        path.write_text(json.dumps(value))

    write_sample()

    unavailable = [False]

    def docker_response(request: httpx.Request) -> httpx.Response:
        if unavailable[0]:
            return httpx.Response(503)
        if request.url.path == "/api/4/containers":
            body: Any = []
        elif request.url.path == "/containers/json":
            body = [{"Id": identity}]
        else:
            body = {
                "Id": identity,
                "Name": "/app",
                "RestartCount": 0 if replaced else 2,
                "State": {
                    "Status": "running",
                    "Running": True,
                    "Paused": False,
                    "Restarting": False,
                    "Dead": False,
                    "Health": {"Status": "healthy"},
                },
            }
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient

    def mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return client(
            base_url="http://docker", transport=httpx.MockTransport(docker_response)
        )

    monkeypatch.setattr(containers.httpx, "AsyncClient", mock_client)
    monkeypatch.setattr(core, "_glances_client", mock_client)
    monkeypatch.setattr(core.state, "glances_url", "http://glances", raising=False)
    observations = []
    cleared = []

    async def callback(value: dict[str, Any], sequence: int, grace: bool) -> None:
        changes = alarms._apply_container_observation(memory, value, sequence, grace)
        observations.append((at[0] - 100, value["expected"][0]["outcome"]))
        cleared.extend(
            at[0] - 100
            for event in changes
            if event["key"] == "expected/app" and event["event"] == "cleared"
        )
        if at[0] - 100 < (15 if replaced else 615):
            assert "expected/app" in memory["containers"]["alarms"]

    async def sleep(delay: float) -> None:
        at[0] += 15
        if at[0] > 715:
            raise asyncio.CancelledError
        write_sample()

    patched_asyncio = SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
    monkeypatch.setattr(containers, "asyncio", patched_asyncio)
    monkeypatch.setattr(container_snapshot, "asyncio", patched_asyncio)
    if previous_source == "legacy-unavailable":
        unavailable[0] = True
        path.unlink()

        async def save_unavailable(
            value: dict[str, Any], sequence: int, grace: bool
        ) -> None:
            assert value["status"] == "error"
            alarms._apply_container_observation(memory, value, sequence, grace)
            assert "looping_ids" not in memory["containers"]
            alarm_state._save_alarm_memory(memory, state_path)
            raise asyncio.CancelledError

        monkeypatch.setattr(alarms, "observe_container_alarms", save_unavailable)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(app._container_observer())
        # Restart again after that unavailable observation was persisted.
        memory = alarm_state._load_alarm_memory(state_path)
        monkeypatch.setattr(alarm_state, "_alarm_memory", memory)
        monkeypatch.setattr(containers, "_sequence", 0)
        unavailable[0] = False
        write_sample()

    monkeypatch.setattr(alarms, "observe_container_alarms", callback)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app._container_observer())
    assert cleared == ([15] if replaced else [615])
    assert all(
        outcome == ("violated" if not replaced and elapsed < 600 else "satisfied")
        for elapsed, outcome in observations
    )


def test_modern_empty_loop_ids_do_not_restore_held_fault_by_name() -> None:
    from horatio import containers

    containers.restore_restart_state(
        {
            "looping_ids": [],
            "matchers": {"app": ["docker", "app"]},
            "alarms": {"expected/app": {"value": "restarting repeatedly (crash loop)"}},
        }
    )
    rows = payload()["rows"]
    containers.count_recent_restarts(rows, 100)
    assert not rows[0]["crash_loop"]
