"""Explicit retirement removes one held occurrence without suppressing recurrence."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request

STAMP = 1_790_000_000.0
KEY = "fan/legacy"


def request(body: Any) -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode()}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/alarms/retire",
            "client": ("198.51.100.7", 1234),
        },
        receive,
    )


@pytest.fixture
def payload(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from horatio import alarm_state, core, system

    monkeypatch.setattr(core, "PBKDF2_ITERATIONS", 1000)
    monkeypatch.setattr(
        alarm_state, "server_findings", lambda refresh=False: {"alarm_items": []}
    )
    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"status": "missing"}
    )
    core.PASSWORD_FILE.write_text(core._hash_password("correct"))
    memory: dict[str, Any] = {}
    events = alarm_state.observe_alarms(
        memory, "dashboard", [{"key": KEY, "text": "old fan stopped"}], [], STAMP
    )
    alarm_state.observe_alarms(memory, "dashboard", [], [], STAMP + 60)
    alarm_state._alarm_memory = memory
    alarm_state._save_alarm_memory(memory)
    alarm_state._append_events(events)
    return {
        "source": "dashboard",
        "key": KEY,
        "since": STAMP,
        "unchecked_since": STAMP + 60,
        "password": "correct",
    }


def test_retirement_persists_history_and_allows_recurrence(
    payload: dict[str, Any],
) -> None:
    from horatio import alarm_state, alarms

    response = asyncio.run(alarms.retire_alarm(request(payload)))
    assert response.status_code == 200
    assert KEY not in alarm_state._alarm_memory["dashboard"]["alarms"]
    loaded = alarm_state._load_alarm_memory()
    assert loaded == alarm_state._alarm_memory
    events = alarm_state._read_events()
    assert [event["event"] for event in events] == ["raised", "retired"]
    assert events[-1]["since"] == STAMP
    assert events[-1]["unchecked_since"] == STAMP + 60
    assert "password" not in events[-1]
    # No new evidence leaves retirement intact, including after a restart.
    assert alarm_state.observe_alarms(loaded, "dashboard", [], [], STAMP + 120) == []
    raised = alarm_state.observe_alarms(
        loaded,
        "dashboard",
        [{"key": KEY, "text": "fan stopped again"}],
        [KEY],
        STAMP + 180,
    )
    assert raised[0]["event"] == "raised"
    assert raised[0]["since"] == STAMP + 180
    assert not raised[0].get("initial")


@pytest.mark.parametrize("blocker", [None, "marker", "unit", "snapshot", "occurrence"])
def test_removed_collector_retirement_requires_fresh_removal_evidence(
    payload: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocker: str | None,
) -> None:
    from horatio import alarm_state, alarms, system

    units = tmp_path / "units"
    units.mkdir()
    marker = tmp_path / "collectors-disabled"
    marker.write_text("uninstalled")
    monkeypatch.setattr(alarm_state, "COLLECTOR_UNIT_DIRS", (units,))
    monkeypatch.setattr(alarm_state, "COLLECTORS_DISABLED_FILE", marker)
    key = "journal/removed"
    alarm_state.observe_alarms(
        alarm_state._alarm_memory,
        "state",
        [{"key": key, "text": "Old fault"}],
        [key],
        STAMP,
    )
    body = {
        "source": "state",
        "key": key,
        "since": STAMP,
        "password": "correct",
        "retirement": "collector",
    }
    if blocker == "marker":
        marker.unlink()
    elif blocker == "unit":
        (units / "horatio-collect.service").write_text("installed")
    elif blocker == "snapshot":
        monkeypatch.setattr(
            system, "_get_storage_health", lambda *args: {"status": "error"}
        )
    elif blocker == "occurrence":
        body["since"] = STAMP - 1
    before = alarm_state.EVENTS_FILE.read_bytes()
    response = asyncio.run(alarms.retire_alarm(request(body)))
    assert response.status_code == (409 if blocker else 200)
    if blocker:
        assert alarm_state.EVENTS_FILE.read_bytes() == before
        assert key in alarm_state._alarm_memory["state"]["alarms"]
    else:
        assert key not in alarm_state._alarm_memory["state"]["alarms"]
        assert alarm_state.EVENTS_FILE.read_bytes().startswith(before)
        assert alarm_state._read_events()[-1]["reason"] == "collector_removed"


def test_retirement_rejects_active_or_changed_occurrences(
    payload: dict[str, Any],
) -> None:
    from horatio import alarm_state, alarms

    old = json.loads(json.dumps(alarm_state._alarm_memory))
    for change in (
        {"since": STAMP - 1},
        {"unchecked_since": STAMP + 61},
        {"key": "unknown"},
    ):
        assert (
            asyncio.run(alarms.retire_alarm(request(payload | change))).status_code
            == 409
        )
        assert alarm_state._alarm_memory == old
    alarm_state.observe_alarms(
        alarm_state._alarm_memory,
        "dashboard",
        [{"key": KEY, "text": "fault returned"}],
        [KEY],
        STAMP + 120,
    )
    assert asyncio.run(alarms.retire_alarm(request(payload))).status_code == 409
    assert KEY in alarm_state._alarm_memory["dashboard"]["alarms"]


def test_retirement_requires_password_and_uses_throttle(
    payload: dict[str, Any],
) -> None:
    from horatio import alarm_state, alarms, core

    wrong = payload | {"password": "incorrect"}
    for _ in range(core.AUTH_MAX_FAILS):
        assert asyncio.run(alarms.retire_alarm(request(wrong))).status_code == 403
    assert asyncio.run(alarms.retire_alarm(request(payload))).status_code == 429
    core.PASSWORD_FILE.unlink()
    assert asyncio.run(alarms.retire_alarm(request(payload))).status_code == 503
    assert KEY in alarm_state._alarm_memory["dashboard"]["alarms"]
    assert [event["event"] for event in alarm_state._read_events()] == ["raised"]


@pytest.mark.parametrize("unchecked", [False, True])
def test_hidden_fault_resets_held_and_absence_bookkeeping(unchecked: bool) -> None:
    from horatio import alarm_state

    key = "journal/abcdef01"
    known, _ = alarm_state.track_alarms(
        None, [{"key": key, "text": "disk read failed"}], ["journal"], STAMP, 2
    )
    original = dict(known[key])
    known, _ = alarm_state.track_alarms(known, [], ["journal"], STAMP + 60, 2)
    assert known[key]["absent"] == 1
    if unchecked:
        known, _ = alarm_state.track_alarms(known, [], [], STAMP + 120, 2)
        assert "absent" not in known[key]
        assert known[key]["unchecked_since"] == STAMP + 120

    # The collector still sees this message, beyond its eight displayed rows.
    known, events = alarm_state.track_alarms(
        known, [], ["journal"], STAMP + 180, 2, hidden=[key]
    )
    assert known[key] == original
    assert events == []
    assert alarm_state.held_rows("state", None, {"state": {"alarms": known}}) == []

    # Confirmation of presence restarts the consecutive-absence requirement.
    known, events = alarm_state.track_alarms(known, [], ["journal"], STAMP + 240, 2)
    assert key in known
    assert events == []
    known, events = alarm_state.track_alarms(known, [], ["journal"], STAMP + 300, 2)
    assert key not in known
    assert [event["event"] for event in events] == ["cleared"]
    assert events[0]["since"] == STAMP


@pytest.mark.parametrize("source", ["state", "sensors", "dashboard"])
@pytest.mark.parametrize("field", ["alarm_items", "alarm_hidden"])
def test_new_active_observation_blocks_stale_retirement(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, source: str, field: str
) -> None:
    from horatio import alarm_state, alarms, system

    alarm_state._alarm_memory[source] = alarm_state._alarm_memory["dashboard"]
    # The source has confirmed recurrence, but the tracker has not run yet.
    active = {
        field: (
            [KEY]
            if field == "alarm_hidden"
            else [{"key": KEY, "text": "fault returned"}]
        )
    }
    monkeypatch.setattr(alarm_state, "server_findings", lambda refresh=False: active)
    monkeypatch.setattr(system, "_get_storage_health", lambda *args: active)
    result = asyncio.run(alarms.retire_alarm(request(payload | {"source": source})))
    assert result.status_code == 409
    assert KEY in alarm_state._alarm_memory[source]["alarms"]
    assert [event["event"] for event in alarm_state._read_events()] == ["raised"]


@pytest.mark.parametrize(
    "change",
    [
        {"source": "services"},
        {"source": []},
        {"key": None},
        {"since": 10**1000},
        {"unchecked_since": False},
        {"password": 1},
    ],
)
def test_retirement_rejects_bad_requests(
    payload: dict[str, Any], change: dict[str, Any]
) -> None:
    from horatio import alarm_state, alarms

    assert (
        asyncio.run(alarms.retire_alarm(request(payload | change))).status_code == 400
    )
    assert KEY in alarm_state._alarm_memory["dashboard"]["alarms"]


@pytest.mark.parametrize("failed", ["_append_events", "_save_alarm_memory"])
def test_storage_failure_keeps_alarm_held(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    from horatio import alarm_state, alarms

    def fail(*args: Any) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(alarm_state, failed, fail)
    assert asyncio.run(alarms.retire_alarm(request(payload))).status_code == 500
    assert KEY in alarm_state._alarm_memory["dashboard"]["alarms"]
    assert KEY in alarm_state._load_alarm_memory()["dashboard"]["alarms"]


def test_duplicate_requests_retire_only_once(payload: dict[str, Any]) -> None:
    from horatio import alarm_state, alarms

    async def concurrent() -> list[int]:
        replies = await asyncio.gather(
            *(alarms.retire_alarm(request(payload)) for _ in range(2))
        )
        return sorted(reply.status_code for reply in replies)

    assert asyncio.run(concurrent()) == [200, 409]
    assert [event["event"] for event in alarm_state._read_events()] == [
        "raised",
        "retired",
    ]


def test_cancellation_waits_for_persistence(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, alarms

    saving = threading.Event()
    release = threading.Event()
    save: Callable[..., None] = alarm_state._save_alarm_memory

    def delayed(memory: dict[str, Any]) -> None:
        saving.set()
        if not release.wait(5):
            raise RuntimeError("test did not release save")
        save(memory)

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", delayed)

    async def interrupted() -> None:
        task = asyncio.create_task(alarms.retire_alarm(request(payload)))
        try:
            assert await asyncio.to_thread(saving.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert alarms._alarm_update_lock.locked()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupted())
    assert not alarms._alarm_update_lock.locked()
    assert KEY not in alarm_state._alarm_memory["dashboard"]["alarms"]
    assert alarm_state._load_alarm_memory() == alarm_state._alarm_memory


def test_tracker_observation_and_retirement_cannot_overwrite_each_other(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, alarms, system

    reading = threading.Event()
    release = threading.Event()

    def new_fault() -> dict[str, Any]:
        reading.set()
        if not release.wait(5):
            raise RuntimeError("test did not release observation")
        return {
            "alarm_items": [{"key": KEY, "text": "fault returned"}],
            "checked": [KEY],
        }

    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"status": "missing"}
    )
    monkeypatch.setattr(alarms, "_server_findings_or_none", new_fault)

    async def overlapping() -> None:
        tracker = asyncio.create_task(alarms.track_alarms_once())
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            retirement = asyncio.create_task(alarms.retire_alarm(request(payload)))
            await asyncio.sleep(0)
        finally:
            release.set()
        await tracker
        assert (await retirement).status_code == 409

    asyncio.run(overlapping())
    entry = alarm_state._alarm_memory["dashboard"]["alarms"][KEY]
    assert entry["text"] == "fault returned" and "unchecked_since" not in entry
    assert not any(event["event"] == "retired" for event in alarm_state._read_events())


@pytest.mark.parametrize("cancellations", [1, 3])
def test_cancelled_tracker_finishes_save_before_retirement(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, cancellations: int
) -> None:
    from horatio import alarm_state, alarms, core

    saving = threading.Event()
    release = threading.Event()
    save: Callable[..., None] = alarm_state._save_alarm_memory

    def delayed_once(memory: dict[str, Any]) -> None:
        if not saving.is_set():
            saving.set()
            if not release.wait(5):
                raise RuntimeError("test did not release tracker save")
        save(memory)

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", delayed_once)
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )
    # Keep the held occurrence recent and force persistence this pass.
    monkeypatch.setattr(core.time, "time", lambda: STAMP + 120)
    alarms._alarm_memory_saved = 0

    async def interrupted() -> None:
        tracker = asyncio.create_task(alarms.track_alarms_once())
        try:
            assert await asyncio.to_thread(saving.wait, 5)
            retirement = asyncio.create_task(alarms.retire_alarm(request(payload)))
            for attempt in range(cancellations):
                tracker.cancel(f"stop tracker {attempt}")
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert alarms._alarm_update_lock.locked()
                assert not tracker.done() and not retirement.done()
        finally:
            release.set()
        # Python 3.10 drops the cancellation message when awaiting another task.
        with pytest.raises(asyncio.CancelledError):
            await tracker
        assert (await retirement).status_code == 200

    asyncio.run(interrupted())
    assert KEY not in alarm_state._alarm_memory["dashboard"]["alarms"]
    assert alarm_state._load_alarm_memory() == alarm_state._alarm_memory


def test_failed_save_does_not_replace_tracker_cancellation(
    payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from horatio import alarm_state, alarms, core

    saving = threading.Event()
    release = threading.Event()

    def failed_save(memory: dict[str, Any]) -> None:
        saving.set()
        if not release.wait(5):
            raise RuntimeError("test did not release tracker save")
        raise OSError("disk full")

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", failed_save)
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )
    monkeypatch.setattr(core.time, "time", lambda: STAMP + 120)
    alarms._alarm_memory_saved = 0

    async def interrupted() -> None:
        tracker = asyncio.create_task(alarms.track_alarms_once())
        try:
            assert await asyncio.to_thread(saving.wait, 5)
            tracker.cancel("shutdown")
            await asyncio.sleep(0)
            assert alarms._alarm_update_lock.locked()
        finally:
            release.set()
        # OSError here would be caught by alarm_tracker, restarting its loop
        # while lifespan waits indefinitely for the cancelled tracker to exit.
        with pytest.raises(asyncio.CancelledError):
            await tracker

    asyncio.run(interrupted())
    assert not alarms._alarm_update_lock.locked()
    assert "disk full" in caplog.text


def test_failure_is_observed_when_cancellation_arrives_after_operation_finishes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from horatio import alarms

    async def failed() -> None:
        await asyncio.sleep(0)
        raise OSError("completed save failed")

    async def interrupted() -> None:
        operation = asyncio.create_task(failed())
        waiter = asyncio.create_task(alarms._finish_alarm_update(operation))
        operation.add_done_callback(lambda done: waiter.cancel("shutdown"))
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert operation.done()

    asyncio.run(interrupted())
    assert "completed save failed" in caplog.text


@pytest.fixture
def pool_payload(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    from horatio import alarm_state, core, system, zfs

    key = "zfs/tank/missing"
    alarm_state.observe_alarms(
        alarm_state._alarm_memory,
        "dashboard",
        [{"key": key, "text": "tank missing"}],
        [key],
        STAMP,
    )
    alarm_state._save_alarm_memory(alarm_state._alarm_memory)
    system.ZFS_SEEN_FILE.write_text('["tank", "other"]')
    monkeypatch.setitem(core._CONFIG, "zfs_pools", [])
    monkeypatch.setattr(zfs, "zfs_member_labels", lambda **kwargs: set())
    monkeypatch.setattr(
        zfs,
        "zfs_findings",
        lambda *a, **kw: (
            alarm_state.hostcheck.Findings(),
            {"status": "ok", "pools": []},
        ),
    )
    return {
        "source": "dashboard",
        "key": key,
        "since": STAMP,
        "password": "correct",
        "note": "Removed disk",
    }


@pytest.mark.parametrize("held", [False, True])
def test_missing_pool_actions_have_pool_semantics(
    pool_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    from horatio import alarm_state, alarms

    item = {"key": pool_payload["key"], "text": "tank missing"}
    if held:
        alarm_state.observe_alarms(
            alarm_state._alarm_memory, "dashboard", [], [], STAMP + 60
        )
    monkeypatch.setattr(
        alarm_state,
        "server_findings",
        lambda *a: {
            "status": "ok",
            "partial": held,
            "alarm_items": [] if held else [item],
            "notes": [],
        },
    )
    monkeypatch.setattr(alarm_state, "_collector_expected", lambda *a: False)
    result = json.loads(bytes(asyncio.run(alarms.alarms()).body))
    rows = result["held" if held else "active"]
    pool = next(row for row in rows if row["key"] == pool_payload["key"])
    assert pool["retirement"] == "pool"
    assert all(
        "retirement" not in row
        for row in result["held"]
        if row["key"] != pool_payload["key"]
    )


def test_pool_retirement_uses_existing_action_and_preserves_recurrence(
    pool_payload: dict[str, Any],
) -> None:
    from horatio import alarm_state, alarms, system

    before = alarm_state.EVENTS_FILE.read_bytes()
    system._zfs_cache.update(at=1, data="old observation")
    response = asyncio.run(alarms.retire_alarm(request(pool_payload)))
    assert response.status_code == 200
    assert json.loads(system.ZFS_SEEN_FILE.read_text()) == ["other"]
    assert pool_payload["key"] not in alarm_state._alarm_memory["dashboard"]["alarms"]
    assert system._zfs_cache["data"] is None
    assert alarm_state.EVENTS_FILE.read_bytes().startswith(before)
    assert alarm_state._read_events()[-1]["reason"] == "pool_removed"
    events = alarm_state.observe_alarms(
        alarm_state._alarm_memory,
        "dashboard",
        [{"key": pool_payload["key"], "text": "Missing again"}],
        [pool_payload["key"]],
        STAMP + 100,
    )
    assert events[0]["event"] == "raised"


@pytest.mark.parametrize(
    "reason", ["configured", "labels", "imported", "unknown", "label_error", "changed"]
)
def test_pool_retirement_rechecks_expectations(
    pool_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    from horatio import alarm_state, alarms, core, system, zfs

    if reason == "configured":
        monkeypatch.setitem(core._CONFIG, "zfs_pools", ["tank"])
    elif reason == "labels":
        monkeypatch.setattr(zfs, "zfs_member_labels", lambda **kw: {"tank"})
    elif reason in ("imported", "unknown"):
        monkeypatch.setattr(
            zfs,
            "zfs_findings",
            lambda *a, **kw: (
                None,
                {
                    "status": "ok" if reason == "imported" else "error",
                    "pools": [{"name": "tank"}],
                },
            ),
        )
    elif reason == "label_error":

        def failed(**kwargs: Any) -> set[str]:
            raise OSError("lsblk unavailable")

        monkeypatch.setattr(zfs, "zfs_member_labels", failed)
    else:
        pool_payload["since"] = STAMP - 1
    before = system.ZFS_SEEN_FILE.read_bytes()
    response = asyncio.run(alarms.retire_alarm(request(pool_payload)))
    assert response.status_code in (409, 503)
    assert system.ZFS_SEEN_FILE.read_bytes() == before
    assert pool_payload["key"] in alarm_state._alarm_memory["dashboard"]["alarms"]


@pytest.mark.parametrize("boundary", ["_save_alarm_memory", "_append_events"])
def test_pool_retirement_reports_partial_failure_and_can_retry(
    pool_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from horatio import alarm_state, alarms, system

    operation = getattr(alarm_state, boundary)

    def failed(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(alarm_state, boundary, failed)
    response = asyncio.run(alarms.retire_alarm(request(pool_payload)))
    assert response.status_code == 503
    assert "expectation was removed" in json.loads(bytes(response.body))["error"]
    assert "tank" not in json.loads(system.ZFS_SEEN_FILE.read_text())
    assert pool_payload["key"] in alarm_state._alarm_memory["dashboard"]["alarms"]
    monkeypatch.setattr(alarm_state, boundary, operation)
    assert asyncio.run(alarms.retire_alarm(request(pool_payload))).status_code == 200
    assert "pool_action" not in alarm_state._alarm_io_errors


def test_failed_pool_expectation_save_does_not_close_alarm(
    pool_payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, alarms, system, zfs

    def failed(*args: Any, **kwargs: Any) -> None:
        raise OSError("Cannot save remembered pools")

    seen = system.ZFS_SEEN_FILE.read_bytes()
    events = alarm_state.EVENTS_FILE.read_bytes()
    monkeypatch.setattr(zfs, "_write_seen", failed)
    response = asyncio.run(alarms.retire_alarm(request(pool_payload)))
    assert response.status_code == 503
    assert system.ZFS_SEEN_FILE.read_bytes() == seen
    assert alarm_state.EVENTS_FILE.read_bytes() == events
    assert pool_payload["key"] in alarm_state._alarm_memory["dashboard"]["alarms"]
