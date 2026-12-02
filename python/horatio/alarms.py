"""Acting on alarms: the tracker loop that refreshes and saves the memory in
alarm_state.py, /api/alarms and its history, retiring and reviewing, and the
file-drop inbox.

May import: core, system, services, plugincards, alarm_state, notify.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import Response

from horatio import (
    alarm_state,
    containers,
    core,
    drive_presence,
    notify,
    plugincards,
    services,
    system,
    zfs,
)

router: APIRouter = APIRouter()

_T = TypeVar("_T")
_alarm_memory_saved: float = -math.inf
_alarm_update_lock: asyncio.Lock = asyncio.Lock()
_alarm_ready: asyncio.Event = asyncio.Event()


def _apply_container_observation(
    memory: dict[str, Any],
    snapshot: dict[str, Any],
    sequence: int,
    grace: bool,
) -> list[dict[str, Any]]:
    """One scheduled round, never one browser read. Runtime streaks are not loaded."""
    seen = memory.get("containers", {})
    if seen.get("sequence", -1) >= sequence:
        return []
    source_cursor = snapshot.get("source_cursor")
    if source_cursor is not None and source_cursor == seen.get("source_cursor"):
        return []
    ts = snapshot["fetched_at"]
    previous = dict(seen.get("alarms", {}))
    matchers = (
        {e.id: [e.engine, e.name] for e in containers.SETTINGS.expected}
        if containers.SETTINGS.enabled
        else {}
    )
    events = []
    for key, entry in list(previous.items()):
        if (
            key.startswith("expected/") and key[9:] not in matchers
        ) or not containers.SETTINGS.enabled:
            events.append(
                {
                    "event": "retired",
                    **{
                        k: v for k, v in entry.items() if k in alarm_state._ALARM_FIELDS
                    },
                    "reason": "expectation_removed"
                    if containers.SETTINGS.enabled
                    else "monitoring_disabled",
                }
            )
            del previous[key]
    cadence = snapshot.get(
        "every_s",
        seen.get("every_s", 60)
        if containers.SETTINGS.source == "collector"
        else containers.SETTINGS.check_interval,
    )
    gap = (
        not seen
        or bool(snapshot.get("source_gap"))
        or seen.get("source_mode", containers.SETTINGS.source)
        != containers.SETTINGS.source
        or (
            containers.SETTINGS.source != "collector"
            and ts - seen.get("ts", ts) > 3 * cadence
        )
    )
    failures = dict(seen.get("failures", {})) if not gap else {}
    # A successful retirement supersedes already captured evidence for that
    # key, including a callback retry whose earlier append failed. Newer rounds
    # discard the boundary and establish their own confirmation streak.
    retired_through = {
        key: cutoff
        for key, cutoff in seen.get("retired_through", {}).items()
        if sequence <= cutoff
    }
    old_matchers = seen.get("matchers", {})
    for identity, matcher in matchers.items():
        if old_matchers.get(identity) != matcher:
            failures.pop("expected/" + identity, None)
    for key, entry in previous.items():
        changed = key.startswith("expected/") and old_matchers.get(
            key[9:]
        ) != matchers.get(key[9:])
        if gap or changed:
            entry = dict(entry)
            entry.pop("absent", None)
            previous[key] = entry
            failures.pop(key, None)
    outcomes = {
        "expected/" + e["id"]: (
            e["outcome"],
            f"{e['name']}: {e['reason']}",
            e["reason"],
        )
        for e in snapshot.get("expected", [])
    }
    if containers.SETTINGS.enabled:
        outcomes["collection"] = (
            "satisfied"
            if snapshot["status"] == "ok"
            else "unknown"
            if snapshot["status"] == "pending"
            else "violated",
            "Container state collection unavailable",
            "unavailable",
        )
    items, checked = [], []
    for key, (outcome, text, reason) in outcomes.items():
        if key in retired_through:
            failures.pop(key, None)
            continue
        if outcome == "violated":
            failures[key] = failures.get(key, 0) + 1
            unresolved = key in previous and "cleared_at" not in previous[key]
            if unresolved or (failures[key] >= 2 and not grace):
                items.append(
                    {
                        "key": key,
                        "text": text,
                        "value": reason,
                        "severity": "warning" if key == "collection" else "critical",
                    }
                )
            checked.append(key)
        elif outcome == "satisfied":
            failures.pop(key, None)
            checked.append(key)
        # Unknown preserves the bad count: a flaky Docker must not hide a fault.
        # track_alarms still resets the consecutive-good recovery count below.
    updated, changes = alarm_state.track_alarms(
        previous, items, checked, ts, 2, latch=alarm_state.latch_patterns("containers")
    )
    for key, entry in updated.items():
        # A failed collection is not a new observation of the retained fault.
        # Keep this source-specific timestamp through track_alarms' projection.
        entry["observed_at"] = (
            ts if key in checked else previous.get(key, {}).get("observed_at")
        )
    memory["containers"] = {
        "ts": ts,
        "boot_id": None,
        "alarms": updated,
        "sequence": sequence,
        "failures": failures,
        "matchers": matchers,
        "source_mode": containers.SETTINGS.source,
        # Absence marks legacy state whose fault can only be restored by name.
        # Pending reconciliation must not manufacture a modern empty ID list.
        **(
            {"looping_ids": snapshot.get("looping_ids", seen.get("looping_ids"))}
            if "looping_ids" in snapshot or "looping_ids" in seen
            else {}
        ),
        # Runtime only: the loader discards this with sequence/failure counters.
        "retired_through": retired_through,
        **(
            {
                "source_cursor": source_cursor or seen.get("source_cursor"),
                "every_s": cadence,
            }
            if containers.SETTINGS.source == "collector"
            else {}
        ),
    }
    return [
        {"timestamp": alarm_state._iso(ts), "source": "containers", **event}
        for event in events + changes
    ]


async def observe_container_alarms(
    snapshot: dict[str, Any], sequence: int, grace: bool
) -> None:
    await _alarm_ready.wait()
    await _finish_alarm_update(
        asyncio.create_task(_observe_containers_locked(snapshot, sequence, grace))
    )


async def _observe_containers_locked(
    snapshot: dict[str, Any], sequence: int, grace: bool
) -> None:
    global _alarm_memory_saved
    async with _alarm_update_lock:
        memory = json.loads(json.dumps(alarm_state._alarm_memory))
        events = _apply_container_observation(memory, snapshot, sequence, grace)
        alarm_state._alarm_memory = memory
        if not await _send_and_record(events):
            return
        # Already applied in memory: retrying this observation would block the
        # next collection (and startup reconciliation). A later round retries.
        if await _save_memory(memory):
            _alarm_memory_saved = snapshot["fetched_at"]


def _append_container_presentation(body: dict[str, Any]) -> None:
    current = containers.snapshot()
    known = alarm_state._alarm_memory.get("containers", {}).get("alarms", {})
    if not current["enabled"] and not known:
        return
    body["sources"]["containers"] = {
        "status": current["status"],
        "expected": current["enabled"],
        "ts": current["fetched_at"],
        "age_sec": current["age_sec"],
    }
    for entry in known.values():
        if "cleared_at" in entry:
            continue  # alarms_snapshot already supplies latched entries.
        row = {
            "source": "containers",
            **{k: v for k, v in entry.items() if k in alarm_state._ALARM_FIELDS},
        }
        if current["status"] != "ok" and entry["key"] != "collection":
            body["last_known"].append(
                {**row, "last_observed": entry.get("observed_at")}
            )
        elif "unchecked_since" in entry:
            body["held"].append({**row, "unchecked_since": entry["unchecked_since"]})
        else:
            body["active"].append(row)


def _server_findings_or_none() -> dict[str, Any] | None:
    """server_findings for the tracker (sync): None, logged, when it fails."""
    try:
        return alarm_state.server_findings()
    except Exception:
        core.logger.exception("alarm history: cannot read the server's own findings")
        return None


async def _finish_alarm_update(operation: asyncio.Task[_T]) -> _T:
    """Keep the writer lock until disk work finishes, even during cancellation."""
    cancelled: asyncio.CancelledError | None = None
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
        except Exception:
            break
    if cancelled is not None:
        # Retrieve failures even if the operation finished as cancellation arrived.
        # A failed save must not turn shutdown into another tracker iteration.
        try:
            operation.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            core.logger.exception("Alarm update failed while cancellation was pending")
        raise cancelled
    return operation.result()


# Observation state advances in memory even if the log is unwritable. Keep the
# actual events until a write succeeds, so recovery/escalation remain distinct
# and a retry does not notify twice. All accesses own _alarm_update_lock.
# This queue is process-local; restart durability still requires a writable disk.
_pending_events: list[dict[str, Any]] = []
_alarm_log_failed = False


def _flush_pending_events() -> None:
    """Flush before saving state or an operator action; caller owns the lock."""
    global _alarm_log_failed
    if not _pending_events:
        return
    # An event that cannot be encoded would block every later one forever.
    for event in list(_pending_events):
        try:
            json.dumps(event)
        except (TypeError, ValueError):
            core.logger.error("Dropping unencodable alarm event: %r", event)
            _pending_events.remove(event)
    alarm_state._append_events(_pending_events)
    _pending_events.clear()
    _alarm_log_failed = False


async def _send_and_record(events: list[dict[str, Any]]) -> bool:
    """Notify new transitions and retry pending writes, even on a quiet pass.

    Callers already applied these transitions in memory. False prevents saving
    that memory ahead of its event log, without stopping further observations.
    """
    global _alarm_log_failed
    if events:
        _pending_events.extend(copy.deepcopy(events))
        notify.alarm_events(events)
    try:
        await asyncio.to_thread(_flush_pending_events)
    except Exception as error:
        if not _alarm_log_failed:
            core.logger.exception(
                "Alarm history cannot be written; retaining pending events"
            )
            notify.warn(f"Alarm history cannot be written: {error}")
        _alarm_log_failed = True
        return False
    return True


_alarm_save_failed = False


async def _save_memory(memory: dict[str, Any]) -> bool:
    """Save alarm memory; on failure log and notify once per outage, never raise.

    Memory was already applied, so observations go on and a later pass retries.
    /api/alarms shows the error (persistence.memory_write) the whole time.
    """
    global _alarm_save_failed
    try:
        await asyncio.to_thread(alarm_state._save_alarm_memory, memory)
    except OSError as error:
        if not _alarm_save_failed:
            core.logger.exception("Alarm state cannot be saved; retrying each pass")
            notify.warn(f"Alarm state cannot be saved (disk full?): {error}")
        _alarm_save_failed = True
        return False
    if _alarm_save_failed:
        core.logger.info("Alarm state saved again")
    _alarm_save_failed = False
    return True


async def track_alarms_once() -> None:
    await _finish_alarm_update(asyncio.create_task(_track_alarms_locked()))


async def _track_alarms_locked() -> None:
    # Outside the lock: Glances and the filesystem read can take ~20 s when they
    # are failing, and plugin observations waiting on the lock would be marked
    # stalled. It only reads the memory, which is replaced, never mutated.
    # Filesystem alarms raised now keep their level until the reading drops
    # clear_margin_percent below the threshold (hostcheck.filesystem_capacity).
    await system.refresh_filesystem_capacity(
        {
            key: entry.get("severity", "warning")
            for key, entry in alarm_state._alarm_memory.get("dashboard", {})
            .get("alarms", {})
            .items()
            if key.startswith("filesystem/") and "cleared_at" not in entry
        }
    )
    # Retirement and observation must not overwrite each other's memory or files.
    async with _alarm_update_lock:
        await _track_alarms_once()


def _apply_plugin_observation(
    memory: dict[str, Any], observation: plugincards.AlarmObservation
) -> list[dict[str, Any]]:
    seen = memory.get("plugin_cards")
    runs = dict((seen or {}).get("runs", {}))
    if runs.get(observation.entry_id, 0) >= observation.sequence:
        return []
    prefix = f"card/{observation.entry_id}."
    known = (seen or {}).get("alarms", {})
    own = {k: a for k, a in known.items() if k.startswith(prefix)}
    updated, events = alarm_state.track_alarms(
        own if own or observation.entry_id in runs else None,
        observation.items,
        None if observation.ok else [],
        observation.ts,
        1,
        latch=alarm_state.latch_patterns("plugin_cards"),
    )
    runs[observation.entry_id] = observation.sequence
    memory["plugin_cards"] = {
        "ts": max((seen or {}).get("ts", observation.ts), observation.ts),
        "boot_id": None,
        "alarms": {k: a for k, a in known.items() if not k.startswith(prefix)}
        | updated,
        # Runtime run numbers are intentionally discarded by _load_alarm_memory.
        "runs": runs,
    }
    return [
        {"timestamp": alarm_state._iso(observation.ts), "source": "plugin_cards", **e}
        for e in events
    ]


def _observe_plugins(memory: dict[str, Any], now: float) -> list[dict[str, Any]]:
    known = memory.get("plugin_cards", {}).get("alarms", {})
    if not plugincards.STATES and not known:
        return []
    events = []
    unchanged = []
    for st in plugincards.STATES.values():
        if st.alarm_observation is not None:
            if (
                memory.get("plugin_cards", {}).get("runs", {}).get(st.entry.id, 0)
                < st.alarm_observation.sequence
            ):
                unchanged.append(f"card/{st.entry.id}.")
            events += _apply_plugin_observation(memory, st.alarm_observation)
    runs = memory.get("plugin_cards", {}).get("runs", {})
    # Completed healthy runs were applied above. Only unavailable entries need
    # another unchecked observation; never replay a healthy run after retirement.
    events += alarm_state.observe_alarms(
        memory,
        "plugin_cards",
        [],
        [],
        now,
        unchanged=unchanged
        + [
            f"card/{entry_id}."
            for entry_id, st in plugincards.STATES.items()
            if plugincards.current(st)[0] == "ok"
        ],
    )
    memory["plugin_cards"]["runs"] = runs
    return events


async def observe_plugin_alarms(
    observation: plugincards.AlarmObservation,
) -> None:
    """Record every completed run, including runs between periodic tracker passes."""
    await _finish_alarm_update(
        asyncio.create_task(_observe_plugins_locked(observation))
    )


async def _observe_plugins_locked(
    observation: plugincards.AlarmObservation,
) -> None:
    global _alarm_memory_saved
    async with _alarm_update_lock:
        memory = json.loads(json.dumps(alarm_state._alarm_memory))
        now = time.time()
        events = _apply_plugin_observation(memory, observation)
        alarm_state._alarm_memory = memory
        if not await _send_and_record(events):
            return
        if await _save_memory(memory):
            _alarm_memory_saved = now


async def _track_alarms_once() -> None:
    """One pass: every source that has something new since the last pass.

    Observation memory moves on while unwritten events remain queued, so a full
    disk cannot hide a later escalation or recovery. Persisted memory waits for
    the queued events to be written.
    The one way to get a line twice is the server dying between that write and
    saving the memory. A source that cannot be read or makes no sense is skipped
    for this pass; the others are still followed."""
    global _alarm_memory_saved
    state: dict[str, Any]
    sensors: dict[str, Any]
    hw: dict[str, Any] | None
    state, sensors, hw = await asyncio.gather(
        asyncio.to_thread(system._get_storage_health),
        asyncio.to_thread(
            system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
        ),
        asyncio.to_thread(_server_findings_or_none),
    )
    memory: dict[str, Any] = json.loads(json.dumps(alarm_state._alarm_memory))
    now: float = time.time()
    # Was this tracker itself away (a restart, the server down)? Then a collector
    # whose snapshots went unseen was not necessarily away too: only the tracker's
    # own gap is logged, on its own source.
    own: dict[str, Any] | None = memory.get("dashboard")
    away: bool = own is None or now - own["ts"] > alarm_state.ALARM_TRACKER_GAP_SEC
    events: list[dict[str, Any]] = []
    previous_registry = (own or {}).get("drive_registry")
    try:
        inventory = await asyncio.to_thread(system._disk_inventory)
        registry, policy_retirements, learned_drives = drive_presence.observe(
            previous_registry, inventory, core.DRIVE_PRESENCE_CONFIG, now
        )
    except Exception as error:
        # A failed inventory cannot clear a missing drive or erase its identity.
        from horatio.storage import Inventory

        registry, policy_retirements, learned_drives = drive_presence.observe(
            previous_registry,
            Inventory({}, set(), [str(error)[:200]]),
            core.DRIVE_PRESENCE_CONFIG,
            now,
        )
    drive_items, drive_checked = drive_presence.findings(registry)
    for key, reason in policy_retirements.items():
        old = (own or {}).get("alarms", {}).pop(key, None)
        if old:
            events.append(
                {
                    "timestamp": alarm_state._iso(now),
                    "source": "dashboard",
                    "event": "retired",
                    **{k: old[k] for k in alarm_state._ALARM_FIELDS if k in old},
                    "reason": reason,
                }
            )
    source: str
    snapshot: dict[str, Any]
    for source, snapshot in (("state", state), ("sensors", sensors)):
        tracked: tuple[list[Any], list[str]] | None = alarm_state._collector_alarms(
            snapshot
        )
        if tracked is None or memory.get(source, {}).get("ts") == snapshot["ts"]:
            continue
        hidden: Any = snapshot.get("alarm_hidden")
        unchanged = []
        observations = []
        observed_times = {}
        if source == "sensors":
            for table, capture in (
                ("fan", "fan"),
                ("temperature", "temp"),
                ("current", "power"),
                ("voltage", "voltage"),
            ):
                key = f"{table}_observed_at"
                observed = snapshot.get(key)
                if not alarm_state._epoch(observed):
                    continue
                observed_times[key] = observed
                if snapshot.get(f"{table}_polled") is not False or snapshot.get(
                    f"{table}_status"
                ) not in ("ok", "error"):
                    continue
                prefixes = [
                    f"bmc/{capture}/",
                    f"capture/{capture}",
                    f"unparsed/{capture}",
                ]
                if table == "fan":
                    prefixes.append("fans/ceiling")
                unchanged.extend(prefixes)
                retained = snapshot.get(f"{table}_alarm_items")
                coverage = snapshot.get(f"{table}_checked")
                new = memory.get(source, {}).get(key) != observed and isinstance(
                    retained, list
                )
                observations.append(
                    {
                        "ts": observed,
                        "prefixes": prefixes,
                        "items": retained if new else [],
                        "checked": (
                            [k for k in coverage if isinstance(k, str)]
                            if isinstance(coverage, list)
                            else []
                        )
                        if new
                        else None,
                    }
                )
        try:
            events += alarm_state.observe_alarms(
                memory,
                source,
                tracked[0],
                tracked[1],
                snapshot["ts"],
                snapshot.get("boot_id")
                if isinstance(snapshot.get("boot_id"), str)
                else None,
                snapshot.get("boot"),
                [k for k in hidden if isinstance(k, str)]
                if isinstance(hidden, list)
                else (),
                log_gap=not away,
                unchanged=unchanged,
                retained_observations=observations,
            )
            # Keep consumed observation boundaries across restarts and retirement.
            memory[source].update(observed_times)
        except Exception:
            core.logger.exception(
                "alarm history: cannot follow the %s snapshot", source
            )
    # The server's own findings: when they cannot be read the pass goes on without
    # them (nothing of theirs is cleared), so they never cost the collectors' events.
    if hw is not None or drive_items or registry:
        try:
            capture = (hw or {}).get("zfs", {}).get("observed_at")
            previous = memory.get("dashboard", {}).get("zfs_observed_at")
            unchanged_dashboard = (
                tuple(
                    key
                    for key in (own or {}).get("alarms", {})
                    if not key.startswith("drive/")
                )
                if hw is None
                else ("zfs/",)
                if capture is not None and capture == previous
                else ()
            )
            events += alarm_state.observe_alarms(
                memory,
                "dashboard",
                [
                    item
                    for item in (hw or {}).get("alarm_items", [])
                    if not item.get("key", "").startswith("drive/")
                ]
                + drive_items,
                [
                    key
                    for key in (hw or {}).get("checked", [])
                    if not key.startswith("drive/")
                ]
                + drive_checked,
                now,
                core._BOOT_ID,
                unchanged=unchanged_dashboard,
            )
            memory["dashboard"]["drive_registry"] = registry
            if capture is not None:
                memory["dashboard"]["zfs_observed_at"] = capture
        except Exception:
            core.logger.exception(
                "alarm history: cannot follow the server's own findings"
            )
    events += _observe_plugins(memory, now)
    pending = bool(_pending_events)
    collectors_moved: bool = any(
        memory.get(s, {}).get("ts") != alarm_state._alarm_memory.get(s, {}).get("ts")
        for s in ("state", "sensors")
    )
    alarm_state._alarm_memory = memory
    if not await _send_and_record(events):
        return
    # The file also says when the tracker last ran, which is how a restart knows
    # how long it was away: so it is refreshed about once a minute regardless.
    if (
        events
        or pending
        or collectors_moved
        or learned_drives
        or _alarm_save_failed
        or now - _alarm_memory_saved >= 60
    ) and await _save_memory(memory):
        _alarm_memory_saved = now


async def alarm_tracker() -> None:
    """Background task: follow the alarms of every source for as long as the
    server runs. A pass that fails is logged and the next one tries again."""

    async with _alarm_update_lock:
        alarm_state._alarm_memory = await asyncio.to_thread(
            alarm_state._load_alarm_memory
        )
    _alarm_ready.set()
    # Retry reconciliation on persistence failure, including when disabled.
    reconcile = containers.SETTINGS.enabled or "containers" in alarm_state._alarm_memory
    while True:
        try:
            if reconcile:
                await observe_container_alarms(
                    {"fetched_at": time.time(), "status": "pending", "expected": []},
                    0,
                    True,
                )
                reconcile = False
            await track_alarms_once()
        except Exception:
            core.logger.exception("alarm history: a pass failed")
        # Separately: a failing pass must not leave operator requests unanswered.
        try:
            await process_alarm_actions()
        except Exception:
            core.logger.exception("alarm actions: a pass failed")
        await asyncio.sleep(alarm_state.ALARM_TRACK_INTERVAL)


@router.get("/api/alarms/history")
async def alarm_history(hours: float = 24) -> Response:
    """Recorded hardware/host events, not a reconstructed continuous health state."""
    now = time.time()
    cutoff = now - core._clamp_hours(hours) * 3600

    def encode() -> str:
        return json.dumps(alarm_state._read_alarm_history(cutoff, now))

    try:
        body = await asyncio.to_thread(encode)
    except OSError:
        core.logger.exception("Cannot read alarm history")
        return _alarm_response(503, error="Alarm history could not be read")
    return Response(content=body, media_type="application/json")


@router.get("/api/alarms")
async def alarms() -> Response:
    """Every active alarm in one list (both collector snapshots, the server's own
    fan rules and host checks, service checks marked "alarm", and plugin cards at
    warning or critical) with since when, plus the newest lines of the event log.
    Always 200; ``sources`` says which could be read."""
    state: dict[str, Any]
    sensors: dict[str, Any]
    hw: dict[str, Any]
    events: list[dict[str, Any]]
    state, sensors, hw, events = await asyncio.gather(
        asyncio.to_thread(system._get_storage_health),
        asyncio.to_thread(
            system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
        ),
        asyncio.to_thread(alarm_state.server_findings, False),
        asyncio.to_thread(alarm_state._read_events),
    )
    state["expected"], sensors["expected"] = await asyncio.gather(
        asyncio.to_thread(alarm_state._collector_expected, "state", state),
        asyncio.to_thread(alarm_state._collector_expected, "sensors", sensors),
    )
    now: float = time.time()
    body: dict[str, Any] = alarm_state.alarms_snapshot(
        now,
        state,
        sensors,
        hw["alarm_items"],
        await services.services_snapshot(now),
        alarm_state._alarm_memory,
        events,
        hw.get("status", "ok"),
    )
    # The server's own notes (setup hints, a reboot pending under a week, a scrub
    # running): not alarms, but what a login script or an agent should see too.
    body["notes"] = [
        *hw["notes"],
        *(state.get("info") or []),
        *(sensors.get("info") or []),
    ]
    body["persistence"] = {**alarm_state._alarm_io_errors, **zfs.persistence_errors}
    body["sources"]["dashboard"]["status"] = hw.get("status", "ok")
    if hw.get("partial"):
        body["sources"]["dashboard"]["partial"] = True
    body["retirement"] = {
        "supported": True,
        "password_configured": core.PASSWORD_FILE.exists(),
    }
    body["review"] = dict(body["retirement"])
    for row in [*body["active"], *body["held"]]:
        if row["source"] == "dashboard" and _missing_pool_name(row.get("key", "")):
            row["retirement"] = "pool"
        elif row["source"] == "dashboard" and drive_presence.missing_key(
            row.get("key", "")
        ):
            if not row["key"].startswith("drive/bay/"):
                row["retirement"] = "drive"
    for row in body["last_known"]:
        if (
            row["source"] in ("state", "sensors")
            and body["sources"][row["source"]].get("expected") is False
        ):
            row["retirement"] = "collector"
    plugin_known = alarm_state._alarm_memory.get("plugin_cards", {}).get("alarms", {})
    if plugincards.STATES or plugin_known:
        findings = plugincards.alarm_findings(plugin_known)
        applied = alarm_state._alarm_memory.get("plugin_cards", {}).get("runs", {})
        # A retired occurrence must not reappear just because an old completed
        # run looks fresh again. The next actual run may raise it normally.
        findings["alarm_items"] = [
            item
            for item in findings["alarm_items"]
            if item["key"] in plugin_known
            or any(
                item["key"].startswith(f"card/{entry_id}.")
                and applied.get(entry_id, 0) < st.run_seq
                for entry_id, st in plugincards.STATES.items()
            )
        ]
        current_rows = alarm_state.alarm_rows(
            "plugin_cards", findings["alarm_items"], alarm_state._alarm_memory
        )
        body["active"].extend(current_rows)
        current_keys = {row["key"] for row in current_rows}
        body["held"].extend(
            row
            for row in alarm_state.held_rows(
                "plugin_cards", None, alarm_state._alarm_memory
            )
            if row["key"] not in current_keys
        )
        body["latched"] = [
            row
            for row in body["latched"]
            if row["source"] != "plugin_cards" or row["key"] not in current_keys
        ]
        body["sources"]["plugin_cards"] = findings["source"]
    _append_container_presentation(body)
    return core.json_response(body)


def _persist_alarm_action(memory: dict[str, Any], event: dict[str, Any]) -> None:
    """Append evidence before replacing state; the caller owns the action lock."""
    _flush_pending_events()
    alarm_state._append_events([event])
    with alarm_state.EVENTS_FILE.open("rb") as log:
        os.fsync(log.fileno())
    alarm_state._save_alarm_memory(memory)


def _missing_pool_name(key: str) -> str | None:
    match = re.fullmatch(r"zfs/([^/]+)/missing", key)
    return match[1] if match else None


def _persist_pool_retirement(
    pool: str, memory: dict[str, Any], event: dict[str, Any]
) -> None:
    """Recheck discovery and remove one expectation under the existing ZFS lock.

    Expectation removal precedes occurrence closure. A failed closure can be
    retried with the same occurrence; this is deliberately not a multi-file transaction.
    """
    # Fail before touching the seen file if the event log is still unwritable.
    _flush_pending_events()
    with system._zfs_lock:
        configured = core._CONFIG.get("zfs_pools") or []
        if pool in configured:
            raise ValueError(
                "Pool is still explicitly configured; remove it from zfs_pools and restart first"
            )
        labels = zfs.zfs_member_labels(strict=True)
        if pool in labels:
            raise ValueError("Discovered ZFS member disks still expect this pool")
        seen = zfs._read_seen(system.ZFS_SEEN_FILE, strict=True)
        _, summary = zfs.zfs_findings(
            configured,
            core._CONFIG.get("zfs_scrub_max_days"),
            system.ZFS_SEEN_FILE,
            labels=lambda: labels,
        )
        if summary.get("status") != "ok":
            raise OSError(
                "Cannot verify current imported pools; retirement was not applied"
            )
        if any(p.get("name") == pool for p in summary.get("pools", [])):
            raise ValueError("Pool is currently imported")
        # Preserve other pools discovered by the fresh check.
        seen |= zfs._read_seen(system.ZFS_SEEN_FILE, strict=True)
        seen |= {p["name"] for p in summary.get("pools", [])}
        zfs._write_seen(system.ZFS_SEEN_FILE, seen - {pool}, strict=True)
        system._zfs_cache.update(at=-math.inf, data=None)
        try:
            _persist_alarm_action(memory, event)
        except OSError as error:
            raise OSError(
                "Pool expectation was removed, but alarm retirement could not be saved. Refresh and retry the same action"
            ) from error


async def _retire_pool_alarm(
    key: str, since: float, note: str, action_id: str | None
) -> ActionResult:
    global _alarm_memory_saved
    pool = _missing_pool_name(key)
    assert pool is not None
    async with _alarm_update_lock:
        entry = (
            alarm_state._alarm_memory.get("dashboard", {})
            .get("alarms", {})
            .get(key, {})
        )
        if entry.get("since") != since:
            return _result(409, error="Alarm changed; refresh and try again")
        memory = json.loads(json.dumps(alarm_state._alarm_memory))
        del memory["dashboard"]["alarms"][key]
        now = time.time()
        event = {
            "timestamp": alarm_state._iso(now),
            "source": "dashboard",
            "event": "retired",
            **{
                field: entry[field]
                for field in alarm_state._ALARM_FIELDS
                if field in entry
            },
            "reason": "pool_removed",
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }
        try:
            await asyncio.to_thread(_persist_pool_retirement, pool, memory, event)
        except ValueError as error:
            return _result(409, error=str(error))
        except OSError as error:
            return _result(503, error=str(error))
        alarm_state._alarm_memory = memory
        _alarm_memory_saved = now
        return _result(status="retired", source="dashboard", key=key)


async def _retire_drive_alarm(
    key: str, since: float, note: str, action_id: str | None
) -> ActionResult:
    """Remove a proved-absent expectation and its occurrence in one state save."""
    global _alarm_memory_saved
    async with _alarm_update_lock:
        memory = copy.deepcopy(alarm_state._alarm_memory)
        dashboard = memory.get("dashboard", {})
        entry = dashboard.get("alarms", {}).get(key, {})
        if entry.get("since") != since or "cleared_at" in entry:
            return _result(409, error="Alarm changed or cleared; refresh and try again")
        registry = drive_presence.load(dashboard.get("drive_registry"))
        if registry.get("blocked"):
            return _result(
                503, error="Drive registry needs repair; retirement was not applied"
            )
        identity = drive_presence.retirement_id(registry, key)
        if identity is None:
            return _result(409, error="Drive expectation is no longer present")
        try:
            inventory = await asyncio.to_thread(system._disk_inventory)
            current, _, _ = drive_presence.observe(
                registry, inventory, core.DRIVE_PRESENCE_CONFIG, time.time()
            )
            if (
                current.get("blocked")
                or current["drives"][identity]["status"] != "missing"
            ):
                return _result(
                    409,
                    error="Drive is present, excluded, or absence cannot be verified",
                )
            # Do not learn other drives through an action: only the tracker learns.
            del registry["drives"][identity]
            dashboard["drive_registry"] = registry
            del dashboard["alarms"][key]
            now = time.time()
            event = {
                "timestamp": alarm_state._iso(now),
                "source": "dashboard",
                "event": "retired",
                **{k: entry[k] for k in alarm_state._ALARM_FIELDS if k in entry},
                "reason": "drive_removed",
                **({"note": note} if note else {}),
                **({"action_id": action_id} if action_id else {}),
            }
            await asyncio.to_thread(_persist_alarm_action, memory, event)
        except (OSError, ValueError) as error:
            return _result(503, error=f"Could not verify or save retirement: {error}")
        alarm_state._alarm_memory = memory
        _alarm_memory_saved = now
        return _result(status="retired", source="dashboard", key=key)


async def _retire_held_alarm(
    source: str,
    key: str,
    since: float,
    unchecked_since: float | None,
    note: str = "",
    action_id: str | None = None,
    removed: bool = False,
    cleared_at: float | None = None,
) -> ActionResult:
    """Forget one held occurrence, never suppress future observations of its key."""
    global _alarm_memory_saved
    async with _alarm_update_lock:
        entry: dict[str, Any] = (
            alarm_state._alarm_memory.get(source, {}).get("alarms", {}).get(key, {})
        )
        if (
            entry.get("since") != since
            or cleared_at is not None
            and entry.get("cleared_at") != cleared_at
            or cleared_at is None
            and not removed
            and entry.get("unchecked_since") != unchecked_since
        ):
            return _result(
                409, error="Alarm changed or is no longer held; refresh and try again"
            )
        # Collectors can publish a recurring fault between tracker passes. The
        # memory lock cannot stop that external write, so also check what the API
        # currently serves. A later observation is never suppressed by retirement.
        current: dict[str, Any]
        try:
            if source == "dashboard":
                current = await asyncio.to_thread(alarm_state.server_findings, False)
            elif source == "plugin_cards":
                current = plugincards.alarm_findings()
            elif source == "containers":
                current = containers.findings()
            else:
                current = await asyncio.to_thread(
                    system._get_storage_health,
                    system.STATE_PATH if source == "state" else system.SENSORS_PATH,
                    system.STATE_STALE_SEC
                    if source == "state"
                    else system.SENSORS_STALE_SEC,
                )
        except Exception:
            core.logger.exception("Cannot check current findings before retirement")
            return _result(
                503, error="Could not check current alarms; refresh and try again"
            )
        hidden: Any = current.get("alarm_hidden")
        if removed and (
            source not in ("state", "sensors")
            or current.get("status") != "missing"
            or await asyncio.to_thread(alarm_state._collector_expected, source, current)
        ):
            return _result(
                409, error="Collector removal is not confirmed; refresh and try again"
            )
        if (isinstance(hidden, list) and key in hidden) or any(
            isinstance(item, dict) and item.get("key") == key
            for item in (current.get("alarm_items") or [])
        ):
            return _result(
                409,
                error="The source currently reports this alarm as active; refresh and review it",
            )
        memory: dict[str, Any] = json.loads(json.dumps(alarm_state._alarm_memory))
        del memory[source]["alarms"][key]
        if source == "containers":
            seen = memory[source]
            seen.get("failures", {}).pop(key, None)
            seen.setdefault("retired_through", {})[key] = max(
                seen.get("sequence", 0), containers._sequence
            )
        now: float = time.time()
        event: dict[str, Any] = {
            "timestamp": alarm_state._iso(now),
            "source": source,
            "event": "retired",
            **{
                field: entry[field]
                for field in alarm_state._ALARM_FIELDS
                if field in entry
            },
            **(
                {"reason": "collector_removed"}
                if removed
                else {"reason": "latched", "cleared_at": cleared_at}
                if cleared_at is not None
                else {"unchecked_since": unchecked_since}
            ),
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }

        try:
            await asyncio.to_thread(_persist_alarm_action, memory, event)
        except OSError:
            core.logger.exception("Alarm retirement could not be saved")
            return _result(
                500,
                error="Could not save retirement; the alarm is still held. Retry after checking storage.",
            )
        alarm_state._alarm_memory = memory
        _alarm_memory_saved = now
        return _result(status="retired", source=source, key=key)


class ActionResult(NamedTuple):
    """What a retire or review request gets back: the HTTP status, and the JSON
    body sent to a web client or written into a file request's receipt."""

    status_code: int
    body: dict[str, Any]


def _result(code: int = 200, **body: Any) -> ActionResult:
    return ActionResult(code, body)


def _alarm_response(code: int = 200, **body: Any) -> Response:
    return core.json_response(body, status_code=code)


async def _review_alarm(
    source: str,
    key: str,
    since: float,
    evidence: list[str],
    note: str = "",
    action_id: str | None = None,
) -> ActionResult:
    """Review one exact set of historical evidence, never suppress a live fault."""
    global _alarm_memory_saved
    async with _alarm_update_lock:
        entry = alarm_state._alarm_memory.get(source, {}).get("alarms", {}).get(key, {})
        if entry.get("since") != since or "unchecked_since" in entry:
            return _result(
                409,
                error="Alarm changed or is no longer current; refresh and try again",
            )
        try:
            current = await asyncio.to_thread(system._get_storage_health)
        except Exception:
            core.logger.exception("Cannot check current evidence before review")
            return _result(503, error="Could not check current evidence")
        if current.get("status") != "ok":
            return _result(409, error="Current evidence is unavailable or stale")
        item = next(
            (
                item
                for item in current.get("alarm_items", [])
                if isinstance(item, dict) and item.get("key") == key
            ),
            {},
        )
        actual = alarm_state._alarm_evidence(item.get("evidence"))
        if (
            actual != evidence
            or alarm_state._alarm_evidence(entry.get("evidence")) != evidence
        ):
            return _result(
                409, error="Alarm evidence changed; refresh and review it again"
            )
        if alarm_state._review_still_applies(entry, evidence):
            return _result(409, error="This evidence is already reviewed")
        now = time.time()
        memory = json.loads(json.dumps(alarm_state._alarm_memory))
        updated = memory[source]["alarms"][key]
        updated["reviewed"] = {"timestamp": now, "note": note, "evidence": evidence}
        event = {
            "timestamp": alarm_state._iso(now),
            "source": source,
            "event": "reviewed",
            **{
                field: entry[field]
                for field in alarm_state._ALARM_FIELDS
                if field in entry
            },
            "evidence": evidence,
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }

        try:
            await asyncio.to_thread(_persist_alarm_action, memory, event)
        except OSError:
            core.logger.exception("Alarm review could not be saved")
            return _result(
                500, error="Could not save review; the alarm remains unreviewed"
            )
        alarm_state._alarm_memory = memory
        _alarm_memory_saved = now
        return _result(status="reviewed", source=source, key=key)


async def _apply_alarm_action(
    action: str, body: Any, action_id: str | None = None
) -> ActionResult:
    """Shared validation and actions for authenticated HTTP and trusted local files."""
    if not isinstance(body, dict):
        return _result(400, error="Expected a JSON object")
    source, key, since = body.get("source"), body.get("key"), body.get("since")
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > alarm_state.ALARM_NOTE_LIMIT:
        return _result(
            400,
            error=f"note must be a string of at most {alarm_state.ALARM_NOTE_LIMIT} characters",
        )
    if (
        not isinstance(source, str)
        or source not in alarm_state.ALARM_SOURCES
        or not isinstance(key, str)
        or not key
        or not alarm_state._epoch(since)
    ):
        return _result(
            400, error="source, key and since must identify an alarm occurrence"
        )
    note = note.strip()
    if action == "retire":
        if "cleared_at" in body:
            if not alarm_state._epoch(body["cleared_at"]):
                return _result(400, error="cleared_at must identify a latched alarm")
            return await _retire_held_alarm(
                source, key, since, None, note, action_id, cleared_at=body["cleared_at"]
            )
        if source == "dashboard" and _missing_pool_name(key):
            return await _retire_pool_alarm(key, since, note, action_id)
        if source == "dashboard" and drive_presence.missing_key(key):
            return await _retire_drive_alarm(key, since, note, action_id)
        unchecked_since = body.get("unchecked_since")
        if body.get("retirement") == "collector" and source in ("state", "sensors"):
            return await _retire_held_alarm(
                source, key, since, None, note, action_id, removed=True
            )
        if not alarm_state._epoch(unchecked_since):
            return _result(400, error="unchecked_since must identify a held alarm")
        return await _retire_held_alarm(
            source, key, since, unchecked_since, note, action_id
        )
    if action == "review":
        evidence = alarm_state._alarm_evidence(body.get("evidence"))
        if not alarm_state._reviewable_alarm(source, key) or evidence is None:
            return _result(
                400,
                error="Only journal or SEL alarms with complete evidence can be reviewed",
            )
        return await _review_alarm(source, key, since, evidence, note, action_id)
    return _result(400, error="action must be retire or review")


async def _web_alarm_action(request: Request, action: str) -> Response:
    if not core.PASSWORD_FILE.exists():
        return _alarm_response(503, error="No password configured on server")
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("password"), str):
        return _alarm_response(
            400, error="Expected a JSON object with a password string"
        )
    denied = await core._verify_password_throttled(request, body["password"])
    if denied is not None:
        return denied
    operation = asyncio.create_task(_apply_alarm_action(action, body))
    result = await _finish_alarm_update(operation)
    return core.json_response(result.body, status_code=result.status_code)


@router.post("/api/alarms/retire")
async def retire_alarm(request: Request) -> Response:
    """Close an unchecked occurrence, with an optional explanation in its history."""
    return await _web_alarm_action(request, "retire")


@router.post("/api/alarms/review")
async def review_alarm(request: Request) -> Response:
    """Mark this exact journal/SEL evidence reviewed using the dashboard password."""
    return await _web_alarm_action(request, "review")


def _pending_alarm_actions(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return [
        path
        for path in sorted(directory.glob("*.json"))
        if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", path.stem)
        and not path.with_name(path.stem + ".result.json").exists()
    ][:32]


def _read_alarm_action(path: Path) -> Any:
    # Producers write a temporary file then rename it into the inbox. Never
    # follow a command symlink or block on a pipe supplied in the directory.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as request_file:
        info = os.fstat(request_file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > alarm_state.ALARM_ACTION_MAX_BYTES
        ):
            raise ValueError("Action must be a regular JSON file no larger than 64 KiB")
        return json.loads(request_file.read(alarm_state.ALARM_ACTION_MAX_BYTES + 1))


def _write_alarm_action_result(path: Path, outcome: ActionResult) -> None:
    result = {
        "action_id": path.stem,
        "status_code": outcome.status_code,
        **outcome.body,
    }
    destination = path.with_name(path.stem + ".result.json")
    core._atomic_write(destination, (json.dumps(result) + "\n").encode())


async def process_alarm_actions(
    directory: Path = alarm_state.ALARM_ACTIONS_DIR,
) -> None:
    """Apply up to 32 local requests per tracker pass; receipts prevent replay.

    Local write access is authorization. Never place passwords in these files.
    A crash between persistence and receipt can require checking the event's
    action_id before submitting a new request; this is not an exactly-once queue.
    """
    paths = await asyncio.to_thread(_pending_alarm_actions, directory)
    for path in paths:
        try:
            body = await asyncio.to_thread(_read_alarm_action, path)
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            outcome = _result(400, error=f"Invalid action file: {error}")
        else:
            action = body.get("action") if isinstance(body, dict) else None
            outcome = await _finish_alarm_update(
                asyncio.create_task(
                    _apply_alarm_action(
                        action if isinstance(action, str) else "", body, path.stem
                    )
                )
            )
        await asyncio.to_thread(_write_alarm_action_result, path, outcome)
