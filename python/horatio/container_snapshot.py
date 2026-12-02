"""Read-only adapter for the independently scheduled root container collector.

The latest file is an observation, not a queue. Gaps break confirmation continuity;
availability checks never replay a container observation.
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from horatio import containers, core

SNAPSHOT_PATH = Path("/var/lib/horatio/containers.json")
RUN_ID = re.compile(r"[a-zA-Z0-9-]{1,80}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")


def finite(value: Any) -> bool:
    try:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        )
    except OverflowError:
        return False


def read_snapshot(
    path: Path = SNAPSHOT_PATH, *, boot_id: str, now_mono: float
) -> dict[str, Any]:
    """Validate and allowlist a single atomically published observation."""
    with path.open("rb") as stream:
        data = stream.read(containers.MAX_RESPONSE_BYTES + 1)
    if len(data) > containers.MAX_RESPONSE_BYTES:
        raise ValueError("Container snapshot exceeds the size limit")
    raw = json.loads(data)
    if (
        not isinstance(raw, dict)
        or type(raw.get("schema")) is not int
        or raw["schema"] != 1
    ):
        raise ValueError("Unsupported container snapshot schema")
    if not boot_id or raw.get("boot_id") != boot_id:
        raise ValueError("Container snapshot belongs to another or unknown host boot")
    run = raw.get("run_id")
    seq, interval = raw.get("sequence"), raw.get("every_s")
    observed, mono = raw.get("observed_at"), raw.get("observed_mono")
    if (
        not isinstance(run, str)
        or not RUN_ID.fullmatch(run)
        or type(seq) is not int
        or seq < 1
        or type(interval) is not int
        or not 10 <= interval <= 300
        or not finite(observed)
        or observed <= 0
        or observed >= 253402300800
        or not finite(mono)
        or mono > now_mono + 1
        or raw.get("status") not in ("ok", "error", "disabled")
        or raw.get("metrics_status") not in ("ok", "partial", "error", "disabled")
    ):
        raise ValueError("Invalid container snapshot metadata")
    rows = raw.get("rows")
    if not isinstance(rows, list) or len(rows) > containers.MAX_CONTAINERS:
        raise ValueError("Invalid container inventory")
    clean = []
    ids: set[str] = set()
    names: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid container row")
        identity, name = row.get("container_id"), row.get("name")
        count = row.get("restart_count")
        if (
            not isinstance(identity, str)
            or not containers.FULL_ID.fullmatch(identity)
            or identity in ids
            or not isinstance(name, str)
            or not NAME.fullmatch(name)
            or name in names
            or row.get("id") != "docker:" + identity
            or row.get("engine") != "docker"
            or row.get("state") not in containers.STATES
            or row.get("health")
            not in ("healthy", "unhealthy", "starting", "none", "unknown")
            or count is not None
            and (type(count) is not int or count < 0)
            or row.get("metrics_status")
            not in ("ok", "partial", "error", "unavailable")
        ):
            raise ValueError("Invalid or duplicate container identity/state")
        ids.add(identity)
        names.add(name)
        times = {}
        for key in (
            "observed_at",
            "observed_mono",
            "metrics_observed_at",
            "metrics_observed_mono",
        ):
            value = row.get(key)
            if value is not None and (
                not finite(value)
                or key.endswith("_mono")
                and value > now_mono + 1
                or key.endswith("_at")
                and value >= 253402300800
            ):
                raise ValueError("Invalid container observation time")
            times[key] = value
        metrics = {}
        for key in containers.METRICS:
            value = row.get(key)
            if value is not None and not finite(value):
                raise ValueError("Invalid container resource measurement")
            metrics[key] = value if row["state"] == "running" else None
        if any(v is not None for v in metrics.values()) and not all(
            finite(times[k]) for k in ("metrics_observed_at", "metrics_observed_mono")
        ):
            raise ValueError("Resource measurements require their observation time")
        started = row.get("started_at")
        if started is not None and (not isinstance(started, str) or len(started) > 80):
            raise ValueError("Invalid container execution identity")
        clean.append(
            {
                "id": "docker:" + identity,
                "container_id": identity,
                "engine": "docker",
                "name": name,
                "state": row["state"],
                "health": row["health"],
                "restart_count": count,
                "started_at": started,
                "recent_restarts": None,
                "crash_loop": False,
                "metrics_status": row["metrics_status"],
                **times,
                **metrics,
            }
        )
    cursor = {"boot_id": boot_id, "run_id": run, "sequence": seq}
    return {
        "enabled": True,
        "source": "collector",
        "source_cursor": cursor,
        "sample_id": f"{boot_id}:{run}:{seq}",
        "every_s": interval,
        "fetched_at": observed,
        "observed_mono": mono,
        "status": raw["status"],
        "metrics_status": raw["metrics_status"],
        # The file has a fixed schema, but still don't expose arbitrary errors.
        "error": None
        if raw["status"] == "ok"
        else "Root container collection is " + raw["status"],
        "rows": clean if raw["status"] == "ok" else [],
    }


def contiguous(previous: Any, current: dict[str, Any]) -> bool:
    return (
        isinstance(previous, dict)
        and previous.get("boot_id") == current["boot_id"]
        and previous.get("run_id") == current["run_id"]
        and type(previous.get("sequence")) is int
        and previous["sequence"] + 1 == current["sequence"]
    )


async def run_collector_reader(
    callback: Callable[[dict[str, Any], int, bool], Awaitable[None]],
    *,
    saved: dict[str, Any],
) -> None:
    cursor = saved.get("source_cursor")
    interval = saved.get("every_s", 60)
    if type(interval) is not int or not 10 <= interval <= 300:
        interval = 60
    containers._looping = set(saved.get("looping_ids", []))
    # Older/direct-mode memories may record the fault without an instance ID.
    # Re-establish a quiet window rather than clearing it just by switching source.
    legacy_loops = {
        matcher[1]
        for identity, matcher in saved.get("matchers", {}).items()
        if isinstance(matcher, list)
        and len(matcher) == 2
        and saved.get("alarms", {}).get("expected/" + identity, {}).get("value")
        == "restarting repeatedly (crash loop)"
        and "cleared_at" not in saved["alarms"]["expected/" + identity]
    }
    containers._restarts.clear()
    containers._restart_quiet_since.clear()
    began = time.monotonic()
    last_callback = -math.inf
    last_observed_mono: float | None = None
    last_rows: list[dict[str, Any]] = []

    async def deliver(result: dict[str, Any], grace: bool) -> None:
        # A failed callback retries the same observation and sequence, including
        # local availability checks. Never turn a callback error into a failed
        # file read or terminate the reader from inside its error handler.
        containers._sequence += 1
        sequence = containers._sequence
        while True:
            try:
                await callback(result, sequence, grace)
                return
            except Exception:
                core.logger.exception("Container observation callback failed; retrying")
                await asyncio.sleep(1)

    while True:
        now = time.monotonic()
        try:
            result = await asyncio.to_thread(
                read_snapshot, SNAPSHOT_PATH, boot_id=core._BOOT_ID or "", now_mono=now
            )
            interval = result["every_s"]
            source_cursor = result["source_cursor"]
            new = source_cursor != cursor
            age = max(0.0, now - result["observed_mono"])
            if age > 3 * interval:
                result["status"] = "stale"
                result["metrics_status"] = "error"
                result["error"] = "Root container snapshot is stale"
            if result["status"] == "disabled":
                result["status"] = "error"
            healthy = result["status"] == "ok"
            gap = new and (
                not contiguous(cursor, source_cursor)
                or last_observed_mono is not None
                and result["observed_mono"] - last_observed_mono > 3 * interval
            )
            if new and healthy:
                containers._looping.update(
                    row["container_id"]
                    for row in result["rows"]
                    if row["name"] in legacy_loops
                )
                legacy_loops.clear()
                if gap:
                    containers._restarts.clear()
                    containers._restart_quiet_since.clear()
                containers.count_recent_restarts(
                    result["rows"], result["observed_mono"]
                )
                last_rows = copy.deepcopy(result["rows"])
            elif healthy:
                for row in result["rows"]:
                    row["crash_loop"] = row["container_id"] in containers._looping
            else:
                # An unavailable read is not evidence that an existing crash
                # loop has stayed quiet. Retain the fault but require a fresh
                # observed quiet window when lifecycle collection recovers.
                containers._restarts.clear()
                containers._restart_quiet_since.clear()
                result["rows"] = copy.deepcopy(last_rows)
                for row in result["rows"]:
                    row.update(dict.fromkeys(containers.METRICS))
            result["expected"] = containers.expectations(
                result["rows"], result["status"]
            )
            result["source_gap"] = bool(gap)
            fresh_attempt = new and age <= 3 * interval
            emit = fresh_attempt or not healthy and now - last_callback >= interval
            if not fresh_attempt and not healthy:
                # Check liveness now; do not count old source time as a new check.
                result["fetched_at"] = time.time()
                result["availability_only"] = True
                result["source_gap"] = False
                result.pop("source_cursor", None)
            elif not new:
                emit = False
            # Publish observation age independently of callback completion.
            containers._latest = result
            containers._completed_mono = result["observed_mono"]
            if emit:
                result["looping_ids"] = sorted(containers._looping)
                await deliver(result, now - began < 60)
                last_callback = time.monotonic()
                if fresh_attempt:
                    cursor = source_cursor
                    last_observed_mono = result["observed_mono"]
        except (OSError, ValueError, TypeError, KeyError) as error:
            containers._restarts.clear()
            containers._restart_quiet_since.clear()
            result = {
                "enabled": True,
                "source": "collector",
                "status": "error",
                "metrics_status": "error",
                "error": f"Container snapshot unavailable ({type(error).__name__})",
                "fetched_at": time.time(),
                "every_s": interval,
                "rows": copy.deepcopy(last_rows),
                "availability_only": True,
            }
            for row in result["rows"]:
                row.update(dict.fromkeys(containers.METRICS))
            result["expected"] = containers.expectations(result["rows"], "error")
            containers._latest = result
            containers._completed_mono = now
            if now - last_callback >= interval:
                result["looping_ids"] = sorted(containers._looping)
                await deliver(result, now - began < 60)
                last_callback = time.monotonic()
        except Exception:
            core.logger.exception("Container snapshot observer failed; retrying")
        await asyncio.sleep(1)
