"""The recorder and the history API: collecting a sample, appending records,
the recorder loop, serving and exporting history, and the history settings.

May import: core, processes, system, alarm_state.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Final

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from starlette.types import Send

from horatio import (
    alarm_state,
    core,
    measurements,
    netio,
    plugincards,
    processes,
    storage,
    system,
)

router: APIRouter = APIRouter()
_last_manual_record_time: float = 0.0


def _gb(value: object) -> float | None:
    value = core._num(value)
    return round(value / (1024**3), 2) if value is not None else None


def compute_stats(samples: Sequence[object]) -> dict[str, float | None]:
    """min/avg/max over the finite samples, or all-None when there are none.

    None/non-finite samples are dropped (an unreadable sample is not a zero); an
    empty window yields None stats (unknown), never a misleading {0, 0, 0}. A real
    idle sample of 0.0 is kept and averages normally.
    """
    vals: list[float] = [v for v in (core._num(s) for s in samples) if v is not None]
    if not vals:
        return {"avg": None, "min": None, "max": None}
    return {
        "avg": round(sum(vals) / len(vals), 2),
        "min": round(min(vals), 2),
        "max": round(max(vals), 2),
    }


def aggregate_cpu_cores(
    percpu_samples: dict[int, list[object]],
) -> dict[str, float] | None:
    """Cross-core spread: min/median/max across per-core burst averages.

    ``percpu_samples`` maps core index -> that core's ``total`` samples over the
    burst. Each core is first averaged over the burst (dropping None/non-finite
    samples via ``_num``); the spread is then taken across those per-core averages.
    Returns None when no core had any finite sample (so the caller omits the key).
    """
    core_avgs: list[float] = []
    samples: list[object]
    for samples in percpu_samples.values():
        vals: list[float] = [
            v for v in (core._num(s) for s in samples) if v is not None
        ]
        if vals:
            core_avgs.append(sum(vals) / len(vals))
    if not core_avgs:
        return None
    return {
        "min": round(min(core_avgs), 2),
        "median": round(statistics.median(core_avgs), 2),
        "max": round(max(core_avgs), 2),
    }


def aggregate_ping(
    ping_samples: dict[str, list[Any]], ping_attempts: dict[str, int]
) -> dict[str, Any]:
    """Per-target ping stats plus the fraction of the burst that was lost.

    Each target entry is {avg,min,max,loss} when at least one ping succeeded
    (stats over the successes, loss = failed/attempts), or
    {avg:None,min:None,max:None,loss:1.0} when every attempt timed out. A missing
    target key means "never measured" (ping disabled), distinct from a full
    outage. Pure (no I/O) so the behaviour is unit-testable.
    """
    result: dict[str, Any] = {}
    target: str
    attempts: int
    for target, attempts in ping_attempts.items():
        vals: list[float] = [
            v
            for v in (core._num(s) for s in ping_samples.get(target, []))
            if v is not None
        ]
        if vals:
            failed: int = max(0, attempts - len(vals))
            loss: float = round(failed / attempts, 4) if attempts else 0.0
            result[target] = {**compute_stats(vals), "loss": loss}
        else:
            result[target] = {"avg": None, "min": None, "max": None, "loss": 1.0}
    return result


def aggregate_cpu_freq(
    freq_samples: Sequence[object], limits: dict[str, float | None] | None = None
) -> dict[str, float | None] | None:
    """min/median/avg/max MHz over every (core, sample) reading of the burst.

    Per-core readings are pooled rather than averaged first: the point is to see
    whether some cores sit at idle clocks while others boost, which an all-core
    mean (Glances' quicklook ``cpu_hz_current``) blurs away. None when nothing
    was readable, so the caller omits the key; the hardware range rides along.
    """
    vals: list[float] = sorted(
        v for v in (core._num(s) for s in freq_samples) if v is not None
    )
    if not vals:
        return None
    return {
        "min": round(vals[0], 1),
        "median": round(statistics.median(vals), 1),
        "avg": round(sum(vals) / len(vals), 1),
        "max": round(vals[-1], 1),
        **(limits or {}),
    }


async def collect_history_sample(
    glances_url: str, live: bool = False
) -> dict[str, Any]:
    """Collect a single history sample from all data sources.

    Takes samples over the configured duration and computes min/avg/max
    for volatile metrics. ``live`` (the /text snapshot) takes one immediate
    sample with no process list or IP lookup, so a request returns in about a
    second instead of a whole sample window, and never calls out to ipify.
    """
    sample_duration: int = 0 if live else core.state.history_sample_duration
    sample_count: int = 1 if live else core.state.history_sample_count
    sample_interval: float = sample_duration / max(1, sample_count)

    cpu_samples: list[object] = []
    # Per-core CPU usage across the burst, keyed by core index: {idx: [total, ...]}
    percpu_samples: dict[int, list[object]] = {}
    # Normalized interface observations, one per iteration (including failures).
    network_samples: list[dict[str, Any]] = []
    # Caps each interface / drive rate sample and remembers which went over
    # (see _RateCaps); summarised into the record's `rate_capped` note.
    caps: core._RateCaps = core._RateCaps()
    # Normalized device observations, one per iteration (including failures).
    disk_iter_samples: list[dict[str, Any]] = []
    # Per-core clocks, pooled over the burst (see aggregate_cpu_freq).
    freq_samples: list[float] = []
    processes_enabled: bool = core.state.history_processes_enabled and not live
    process_count: int = core.state.history_process_count
    ping_enabled: bool = core.state.ping_enabled
    ping_samples: dict[str, list[float]] = (
        {t: [] for t in system.PING_TARGETS} if ping_enabled else {}
    )
    ping_attempts: dict[str, int] = (
        {t: 0 for t in system.PING_TARGETS} if ping_enabled else {}
    )

    async def ping_round(i: int) -> None:
        """Ping every target once, recording each success in ping_samples."""
        # Count an attempt per target up front so a gather-timeout (which
        # skips the append below) still counts as a loss, not a non-event.
        target: str
        for target in system.PING_TARGETS:
            ping_attempts[target] += 1
        e: Exception
        try:
            # Live (/text) pings get a short leash: the request waits on
            # this, and a dead target would otherwise hold it 2-8 s.
            ping_results: list[float | None] = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        asyncio.to_thread(system._run_ping, t, 1 if live else 2)
                        for t in system.PING_TARGETS
                    )
                ),
                timeout=2.5 if live else 8,
            )
            latency: float | None
            for target, latency in zip(system.PING_TARGETS, ping_results):
                if latency is not None:
                    ping_samples[target].append(latency)
        except Exception as e:
            core.logger.warning("Ping sample %d failed: %s", i, e)

    failures: dict[str, int] = {}
    network_complete = {"in": 0, "out": 0}

    def failed(source: str, error: object) -> None:
        failures[source] = failures.get(source, 0) + 1
        core.logger.warning("History %s: %s", source, error)

    async def fetch_metric(plugin: str, default: Any, timeout: float = 5) -> Any:
        try:
            response = await client.get(
                f"{glances_url}/api/4/{plugin}", timeout=timeout
            )
            if response.status_code == 404 and plugin == "gpu":
                return default  # Glances need not provide a GPU plugin.
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            data = response.json()
            if not isinstance(data, type(default)):
                raise ValueError("Unexpected response shape")
            return data
        except (httpx.HTTPError, OSError, ValueError) as error:
            failed(plugin, error)
            return default

    # Independent sources share transport handling, not exception boundaries.
    burst_start: float = time.monotonic()
    client: httpx.AsyncClient
    async with core._glances_client(recording=not live) as client:
        for i in range(sample_count):
            iteration_start = time.monotonic()
            cpu_data = await fetch_metric("cpu", {})
            cpu_samples.append(cpu_data.get("total"))
            for idx, cpu_core in enumerate(await fetch_metric("percpu", [])):
                if isinstance(cpu_core, dict):
                    percpu_samples.setdefault(idx, []).append(cpu_core.get("total"))
                else:
                    failed("percpu", "Invalid core row")
            try:
                freq_samples.extend(await asyncio.to_thread(system._read_cpu_freqs))
            except OSError as error:
                failed("cpu_freq", error)

            network_sample = await asyncio.to_thread(
                system._network_sample, await fetch_metric("network", []), caps
            )
            network_samples.append(network_sample)
            for issue in network_sample["issues"]:
                if issue == netio.MALFORMED:
                    failed("network", "Invalid interface row")
            network_complete["in"] += network_sample["in_complete"]
            network_complete["out"] += network_sample["out_complete"]
            disk_data = await fetch_metric("diskio", [])
            disk_iter_samples.append(
                await asyncio.to_thread(system._disk_sample, disk_data, caps)
            )

            # Keep the configured spacing without racing through overdue slots.
            await asyncio.gather(
                ping_round(i) if ping_enabled else asyncio.sleep(0),
                asyncio.sleep(
                    max(0.0, iteration_start + sample_interval - time.monotonic())
                    if i < sample_count - 1
                    else 0
                ),
            )
        burst_elapsed = time.monotonic() - burst_start

        memory_data = await fetch_metric("mem", {})
        swap_data = await fetch_metric("memswap", {})
        gpu_data = await fetch_metric("gpu", [])
        # These two parse local files, so a bug or an odd row is as likely as an
        # OSError. Whatever they raise costs this source, never the record.
        temps_data: list[dict[str, Any]] = []
        try:
            temps_data = (await asyncio.to_thread(alarm_state.get_hw_sensors))["rows"]
        except Exception as error:
            failed("hwmon", error)
        load_data = await fetch_metric("load", {})
        process_data = (
            await fetch_metric("processlist", [], 10) if processes_enabled else []
        )
        fs_data: list[dict[str, Any]] = []
        try:
            fs_data = await asyncio.to_thread(
                system._shape_fs,
                await fetch_metric("fs", []),
                system._live_dataset_rates if live else system._recorded_dataset_rates,
            )
        except Exception as error:
            failed("fs", error)

    # Stamped before the public-IP lookup, which takes seconds when the WAN is
    # down: exactly when the record's place on the time axis matters.
    recorded_at: str = datetime.now(timezone.utc).isoformat()

    # Fetch IP info (point-in-time)
    ip_data: dict[str, Any] = {}
    try:
        if not live:
            ip_data = await system._ip_info_cached()
    except Exception as e:
        core.logger.warning("History: failed to fetch IP info: %s", e)

    # Build the record
    record: dict[str, Any] = {
        "timestamp": recorded_at,
        "duration_sec": sample_duration,
        "collection": {
            "burst_elapsed_sec": round(burst_elapsed, 3),
            "samples": sample_count,
            "cpu_samples": sum(core._num(v) is not None for v in cpu_samples),
            "network_in_samples": sum(
                s["in_mbps"] is not None for s in network_samples
            ),
            "network_out_samples": sum(
                s["out_mbps"] is not None for s in network_samples
            ),
            "network_complete": network_complete,
            "failed": failures,
        },
    }

    # CPU (with min/avg/max)
    if cpu_samples:
        record["cpu"] = compute_stats(cpu_samples)

    # CPU core spread: min/median/max across cores. Distinguishes "one core pinned"
    # from "all cores evenly loaded" — the total-only "cpu" stat cannot. Omitted
    # when /api/4/percpu is never readable.
    cpu_cores: dict[str, float] | None = aggregate_cpu_cores(percpu_samples)
    if cpu_cores is not None:
        record["cpu_cores"] = cpu_cores

    # CPU clocks: min/median/avg/max MHz over every core and sample of the burst,
    # with the hardware range. Omitted on a box without cpufreq.
    if freq_samples:
        cpu_freq: dict[str, float | None] | None = aggregate_cpu_freq(
            freq_samples, await asyncio.to_thread(system._cpu_freq_limits)
        )
        if cpu_freq is not None:
            record["cpu_freq"] = cpu_freq

    # Memory (point-in-time)
    if memory_data:
        record["memory"] = {
            "used_gb": _gb(memory_data.get("used")),
            "total_gb": _gb(memory_data.get("total")),
            "percent": core._round(memory_data.get("percent"), 1),
        }

    # Swap (point-in-time)
    if swap_data and (core._num(swap_data.get("total")) or 0) > 0:
        record["swap"] = {
            "used_gb": _gb(swap_data.get("used")),
            "total_gb": _gb(swap_data.get("total")),
            "percent": core._round(swap_data.get("percent"), 1),
        }

    # Same accounting as /api/network-io: counted interfaces only in the totals.
    if network_samples:
        record["network"] = netio.aggregate(network_samples, compute_stats)

    # Same normalization/accounting as /api/disk-io, independent of mounts.
    record["disk_io"] = storage.aggregate(disk_iter_samples, compute_stats)
    disk_labels = {
        d["device"]: d["name"] for sample in disk_iter_samples for d in sample["drives"]
    }

    # The caps this record was collected under, per interface / per drive. Its
    # presence tells clamp_record_rates the totals are already sane sums (older
    # records only have totals, so reading clamps those instead).
    record["rate_caps"] = {
        "network_mbps": core.MAX_NETWORK_MBPS,
        "disk_io_mbps": core.MAX_DISK_IO_MBPS,
    }
    capped: list[dict[str, Any]] = caps.note(disk_labels)
    if capped:
        record["rate_capped"] = capped
        if not live:
            core.logger.warning(
                "Rate cap hit: %s",
                "; ".join(
                    f"{c['metric']} {c.get('interface') or c.get('drive') or c.get('device')} "
                    f"{c['samples']}/{c['of']} samples, raw max {c['raw_max']:g} MB/s (cap {c['cap']:g})"
                    for c in capped
                ),
            )

    record["filesystems"] = fs_data

    # GPUs (point-in-time). Sourced from nvidia-smi (Glances reports some datacenter
    # GPUs as all-null); Glances utilization is a fallback. Unreadable fields stay None.
    # Offloaded: get_gpu_stats() shells out to nvidia-smi (up to ~5s), which would
    # otherwise block the event loop for the whole recording cycle.
    gpu_stats: list[dict[str, Any]] = await asyncio.to_thread(system.get_gpu_stats)
    gpus: list[dict[str, Any]] = system.build_gpu_records(gpu_stats, gpu_data)
    if gpus:
        record["gpus"] = gpus
    # Normalize once for recording and the source APIs. Labels cannot overwrite
    # readings from another source, and power components are never summed.
    sensors = await asyncio.to_thread(
        system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
    )
    health = await asyncio.to_thread(system._get_storage_health)
    boot = core._BOOT_ID or core._MEASUREMENT_SCOPE
    inventory = await asyncio.to_thread(system._disk_inventory)
    physical_drives = storage.physical_rows(
        inventory, core.DISK_IO_CONFIG, health, boot=core._BOOT_ID or ""
    )
    readings = [
        row for raw in temps_data if (row := measurements.hwmon(raw, boot)) is not None
    ]
    readings += measurements.collector(sensors, boot)
    readings += measurements.drives(physical_drives, boot)
    readings += measurements.gpu(gpu_stats, boot, snapshot=sensors)
    native_indices = {g.get("index") for g in gpu_stats}
    readings += measurements.gpu(
        [
            {
                "index": identity,
                "name": g.get("name"),
                "temperature": g.get("temperature"),
            }
            for g in gpu_data
            if (identity := system._glances_gpu_id(g)) is not None
            and identity not in native_indices
        ],
        boot,
        "glances",
    )
    record.update(measurements.record(readings, record["timestamp"]))

    record["physical_drives"] = physical_drives
    rates_by_id = {d["id"]: d for d in record["disk_io"]["drives"]}
    for physical in record["physical_drives"]:
        rates = rates_by_id.get(physical["id"], {})
        for direction in ("read_mbps", "write_mbps"):
            physical[direction] = rates.get(direction, compute_stats([]))
    record["zfs"] = alarm_state._cached_host_checks()[1]

    # Load (point-in-time)
    if load_data:
        record["load"] = {
            "min1": core._round(load_data.get("min1"), 2),
            "min5": core._round(load_data.get("min5"), 2),
            "min15": core._round(load_data.get("min15"), 2),
        }

    # Top processes (point-in-time), only when enabled. GPU memory per process
    # comes from nvidia-smi; a box without it just gets no GPU fields. Offloaded:
    # nvidia-smi shells out and the sanitizer reads /proc per process.
    # Like every other section, a failure here drops only this key: the record's
    # cpu/memory/... must never be lost to one unreadable process.
    if processes_enabled:
        gpu_procs: list[dict[str, Any]] = []
        try:
            gpu_procs = await asyncio.to_thread(system._get_gpu_processes)
        except FileNotFoundError:
            pass
        except Exception as e:
            core.logger.warning("History: failed to read GPU processes: %s", e)
        try:
            record["processes"] = await asyncio.to_thread(
                processes.build_process_records,
                process_data if isinstance(process_data, list) else [],
                gpu_procs,
                process_count,
            )
        except Exception as e:
            core.logger.warning("History: failed to build process records: %s", e)

    # Ping. A target with zero successful samples is recorded as None (all
    # attempts timed out) rather than omitted, so a failure is distinguishable
    # from "never measured" — see aggregate_ping.
    if ping_samples:
        record["ping"] = aggregate_ping(ping_samples, ping_attempts)

    # IP addresses (point-in-time)
    if ip_data:
        record["ip"] = ip_data

    record["collection"]["elapsed_sec"] = round(time.monotonic() - burst_start, 3)
    return record


def append_history_record(record: dict[str, Any]) -> None:
    """Append a history record to the JSONL file.

    The scheduled recorder and a manual /api/history/record both call this from
    worker threads; the lock keeps two records from interleaving into one torn
    line (a record over the 8 KiB text buffer is more than one write()).
    """
    core._append_jsonl(core.HISTORY_FILE, record)
    core.logger.info("History record saved: %s", record.get("timestamp"))


def missing_core_metrics(record: dict[str, Any]) -> list[str]:
    """Core metric groups that are absent, or present but entirely null.

    Presence of the key is not evidence the sample worked: a Glances brownout
    returning null totals still yields ``cpu_samples == [None, ...]``, which is a
    truthy list, so ``record["cpu"]`` gets written as ``{"avg": None, ...}``.
    Callers use this to avoid reporting a near-empty record as a healthy one.
    """
    missing: list[str] = []
    cpu: Any = record.get("cpu")
    if not isinstance(cpu, dict) or cpu.get("avg") is None:
        missing.append("cpu")
    memory: Any = record.get("memory")
    if not isinstance(memory, dict) or memory.get("percent") is None:
        missing.append("memory")
    return missing


def _apply_record_health(record: dict[str, Any]) -> None:
    """Update the recording-health state from a just-written record.

    A partial record deliberately does NOT refresh ``history_last_success``: the
    health block derives ``stale`` purely from that timestamp's age, so letting a
    near-empty record refresh it would keep reporting "healthy" right through a
    Glances outage. Withholding it lets ``stale`` trip on schedule, and
    ``last_error`` supplies the reason.
    """
    missing: list[str] = missing_core_metrics(record)
    if missing:
        core.state.history_last_error = f"partial record, missing {missing}"
        core.logger.warning("History record is partial, missing %s", missing)
    else:
        core.state.history_last_success = record.get("timestamp")
        failed = list(record.get("collection", {}).get("failed", {}))
        core.state.history_last_error = (
            f"partial record, failed checks: {failed}" if failed else None
        )


# One record saved at a time: the plugin-card readings a record carries are
# marked as written only after its save, so two saves must not interleave.
_history_store_lock: asyncio.Lock | None = None


async def _store_history_record(record: dict[str, Any]) -> None:
    """Add the plugin_cards block, append the record, then mark its plugin
    readings as written and update the recording health. A failed save leaves
    the readings for the next record."""
    global _history_store_lock
    if _history_store_lock is None:
        _history_store_lock = asyncio.Lock()
    async with _history_store_lock:
        block: dict[str, Any] | None = None
        marks: dict[str, int] = {}
        e: Exception
        try:
            block, marks = plugincards.history_block()
        except Exception as e:
            collection: Any = record.setdefault("collection", {})
            failures: Any = collection.setdefault("failed", {})
            failures["plugin_cards"] = failures.get("plugin_cards", 0) + 1
            core.logger.warning("History plugin_cards: %s", e)
        if block is not None:
            record["plugin_cards"] = block
        await asyncio.to_thread(append_history_record, record)
        plugincards.mark_recorded(marks)
    _apply_record_health(record)


async def history_recorder() -> None:
    """Background task that records metrics at the configured interval."""
    # Wait for initial interval before first recording
    await asyncio.sleep(core.state.history_record_interval)

    while True:
        e: Exception
        try:
            glances_url: str = core.state.glances_url
            record: dict[str, Any] = await collect_history_sample(glances_url)
            await _store_history_record(record)
        except Exception as e:
            # Surfaced to the frontend via /api/history's "recording" block so a
            # stalled recorder is visible instead of silently rotting for days.
            core.state.history_last_error = str(e)
            core.logger.error("History recording failed: %s", e)

        await asyncio.sleep(core.state.history_record_interval)


async def wait_for_glances_warm(glances_url: str, timeout: float = 20.0) -> bool:
    """Wait until Glances' CPU readings are real.

    A fresh Glances returns garbage for its first two refresh cycles (~4 s):
    cycle 1 has a plausible total but per-core values measured over milliseconds
    (median ~87%), cycle 2 has total 0.0 and every core at 100%. A sample taken
    then records cpu.min 0.0 and a cores median of ~45% on an idle box. Each
    plugin warms up on its own first requests, so poll cpu and percpu together
    until the cpu total has changed twice (two refreshes have passed) and is > 0.
    Returns False on timeout (the caller samples anyway).
    """
    deadline: float = time.monotonic() + timeout
    last: float | None = None
    changes: int = 0
    client: httpx.AsyncClient
    async with core._glances_client(recording=True) as client:
        while time.monotonic() < deadline:
            try:
                resp: httpx.Response = await client.get(
                    f"{glances_url}/api/4/cpu", timeout=5.0
                )
                total: float | None = (
                    core._num(resp.json().get("total"))
                    if resp.status_code == 200
                    else None
                )
                # Per-core warms up separately, on its own first requests.
                await client.get(f"{glances_url}/api/4/percpu", timeout=5.0)
            except Exception:
                total = None
            if total is not None:
                if last is not None and total != last:
                    changes += 1
                last = total
                if changes >= 2 and total > 0:
                    return True
            await asyncio.sleep(0.5)
    return False


async def record_initial_sample(glances_url: str) -> None:
    """Record initial history sample on startup (runs in background)."""
    e: Exception
    try:
        if not await wait_for_glances_warm(glances_url):
            core.logger.warning(
                "Glances CPU readings still cold after 20 s; recording anyway"
            )
        core.logger.info("Recording initial history sample")
        initial_sample: dict[str, Any] = await collect_history_sample(glances_url)
        await _store_history_record(initial_sample)
    except Exception as e:
        core.state.history_last_error = str(e)
        core.logger.warning("Failed to record startup history: %s", e)


def _serve_history_window(
    window: core._HistoryWindow, cutoff: float, since: float | None
) -> tuple[list[dict[str, Any]], int, bool, float]:
    """A request's (records, skipped, truncated, cutoff) from a window: the
    records at or after the cutoff and (with ``since``) strictly newer than it.
    The record dicts are the window's own: callers must not change them."""
    records: list[dict[str, Any]] = [
        record
        for ts, record in window.records
        if ts >= cutoff and (since is None or ts > since)
    ]
    truncated: bool = window.hit_cap and not core._history_window_covers(
        window, cutoff, since
    )
    return records, window.skipped, truncated, cutoff


def _recording_health() -> dict[str, Any]:
    """Recorder liveness for the frontend: last success, last error, and whether
    it looks stalled — no successful record within ~2 record intervals plus one
    sample window (comfortably longer than a normal gap, so it doesn't false-fire
    every cycle). This is what turns a silently-dead recorder into a visible one.
    """
    last_success: str | None = getattr(core.state, "history_last_success", None)
    interval: float = getattr(
        core.state, "history_record_interval", core.DEFAULT_HISTORY_RECORD_INTERVAL
    )
    duration: float = getattr(
        core.state, "history_sample_duration", core.DEFAULT_HISTORY_SAMPLE_DURATION
    )
    stale: bool = False
    # No success since start: age from the start time, so a recorder that has
    # never worked (Glances dead from boot) still trips stale on schedule.
    since: str | None = last_success or getattr(core.state, "started_at", None)
    if since:
        try:
            age: float = (
                datetime.now(timezone.utc).timestamp()
                - datetime.fromisoformat(str(since).replace("Z", "+00:00")).timestamp()
            )
            stale = age > 2 * interval + duration
        except ValueError:
            pass
    return {
        "last_success": last_success,
        "last_error": getattr(core.state, "history_last_error", None),
        "interval_sec": interval,
        "stale": stale,
    }


def _history_view(record: dict[str, Any]) -> dict[str, Any]:
    """Compatibility views of one record, without changing cached/stored evidence."""
    if "drives" in record:
        return record
    drives = [
        {
            "mount": fs["mnt_point"],
            "used_gb": _gb(fs.get("used")),
            "total_gb": _gb(fs.get("size")),
            "percent": core._round(fs.get("percent"), 1),
            "inodes_percent": core._round(fs.get("inodes_percent"), 1),
            "inodes_used": fs.get("inodes_used"),
        }
        for fs in record.get("filesystems") or []
        if isinstance(fs, dict) and fs.get("mnt_point")
    ]
    return {**record, "drives": drives} if drives else record


@router.get("/api/history")
async def get_history(hours: float = 24, since: str | None = None) -> Response:
    """Return historical data for the specified time range.

    Args:
        hours: Number of hours of history to return (default 24, max
            history.max_hours, 8760 unless set).
        since: Only records strictly newer than this timestamp are returned
            (the client merges them and trims against ``cutoff``). Responses
            carry ``now`` (the server's clock) for the client's next since.
    """
    hours = core._clamp_hours(hours)
    since_ts: float | None | Response = core._parse_since(since)
    if isinstance(since_ts, Response):
        return since_ts
    result: tuple[list[dict[str, Any]], int, bool, float] | str = await _history_result(
        hours, since_ts
    )

    if isinstance(result, str):
        return Response(
            content=json.dumps({"error": "Failed to read history", "detail": result}),
            status_code=500,
            media_type="application/json",
        )

    records: list[dict[str, Any]]
    skipped: int
    truncated: bool
    cutoff: float
    records, skipped, truncated, cutoff = result
    # Records embed an `ip` block (LAN/public/Tailscale). Nothing in the UI reads it
    # from history — the IP-Info card uses live /api/ip-info — so don't serve a
    # network-topology history to unauthenticated LAN clients. The password-gated
    # /api/history/raw still exposes it for deliberate export.
    # The heavy per-record fields are served by /api/history/field/<name> on demand.
    # The records are shared with other requests (the parsed-history cache), so
    # the fields are left out of copies, never popped.
    left_out: frozenset[str] = frozenset({"ip", *core.HISTORY_SIDE_FIELDS})
    recording: dict[str, Any] = _recording_health()

    def encode() -> str:
        return json.dumps(
            {
                "records": [
                    {
                        **{
                            key: value
                            for key, value in rec.items()
                            if key not in left_out and key != "sensor_meta"
                        },
                        **(
                            {
                                "sensor_meta": {
                                    k: v
                                    for k, v in rec["sensor_meta"].items()
                                    if k not in left_out
                                }
                            }
                            if "sensor_meta" in rec
                            else {}
                        ),
                    }
                    for rec in map(_history_view, records)
                ],
                "count": len(records),
                "skipped_lines": skipped,
                "truncated": truncated,
                "cutoff": cutoff,
                "now": cutoff + hours * 3600,
                "recording": recording,
            }
        )

    # A long range is many MB of JSON: build and encode it off the event loop.
    return Response(
        content=await asyncio.to_thread(encode), media_type="application/json"
    )


@router.get("/api/history/field/{name}")
async def get_history_field(
    name: str, hours: float = 24, since: str | None = None
) -> Response:
    """One heavy record field over the range: ``[{timestamp, <name>}, ...]``.

    Only the names in HISTORY_SIDE_FIELDS (the ones /api/history leaves out) are
    served; a record without the field keeps its timestamp so the chart's x-axis
    matches /api/history and the missing field draws as a gap. ``since`` works
    as in /api/history.
    """
    if name not in core.HISTORY_SIDE_FIELDS:
        return Response(
            content=json.dumps(
                {"error": f"unknown field; one of {sorted(core.HISTORY_SIDE_FIELDS)}"}
            ),
            status_code=404,
            media_type="application/json",
        )
    hours = core._clamp_hours(hours)
    since_ts: float | None | Response = core._parse_since(since)
    if isinstance(since_ts, Response):
        return since_ts
    result: tuple[list[dict[str, Any]], int, bool, float] | str = await _history_result(
        hours, since_ts
    )
    if isinstance(result, str):
        return Response(
            content=json.dumps({"error": "Failed to read history", "detail": result}),
            status_code=500,
            media_type="application/json",
        )
    records: list[dict[str, Any]]
    skipped: int
    truncated: bool
    cutoff: float
    records, skipped, truncated, cutoff = result
    slim: list[dict[str, Any]] = [
        {
            "timestamp": rec.get("timestamp"),
            **({name: rec[name]} if name in rec else {}),
            **({"collection": rec["collection"]} if "collection" in rec else {}),
            **(
                {
                    "sensor_schema": rec["sensor_schema"],
                    "sensor_meta": {name: rec.get("sensor_meta", {}).get(name, {})},
                }
                if "sensor_schema" in rec and name == "temps"
                else {}
            ),
        }
        for rec in records
    ]
    body: dict[str, Any] = {
        "field": name,
        "records": slim,
        "count": len(slim),
        "skipped_lines": skipped,
        "truncated": truncated,
        "cutoff": cutoff,
        "now": cutoff + hours * 3600,
    }
    return Response(
        content=await asyncio.to_thread(json.dumps, body), media_type="application/json"
    )


def _history_export_stat() -> os.stat_result:
    # Wait for an in-progress append to finish, then release the writer lock
    # before sending anything. A slow download must never stall recording.
    with core._history_write_lock:
        return core.HISTORY_FILE.stat()


class _HistoryFileResponse(FileResponse):
    """Keep FileResponse's range support, but bound full exports to their size."""

    async def _handle_simple(
        self: _HistoryFileResponse,
        send: Send,
        send_header_only: bool,
        send_pathsend: bool,
    ) -> None:
        remaining: int = int(self.headers["content-length"])
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        if send_header_only or not remaining:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        # FileResponse normally reads to EOF (or delegates to pathsend).
        # History keeps growing: read only the bytes advertised at startup.
        file: anyio.AsyncFile[bytes]
        async with await anyio.open_file(self.path, mode="rb") as file:
            while remaining:
                chunk: bytes = await file.read(min(self.chunk_size, remaining))
                if not chunk:
                    raise OSError("History file shrank during export")
                remaining -= len(chunk)
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk,
                        "more_body": remaining > 0,
                    }
                )


@router.get("/api/history/raw")
async def get_history_raw(request: Request) -> Response:
    """Stream the raw history JSONL file (full export, no parsing).

    Password-gated: every record carries an ``ip`` block (LAN, public v4/v6 and
    Tailscale addresses), so this is a one-request export of the host's network
    topology over time. The dashboard UI never calls it — it exists for manual
    export — so the gate costs nothing in the browser. Pass the password as
    ``?password=`` or an ``X-Dashboard-Password`` header.
    """
    if not core.PASSWORD_FILE.exists():
        return Response(
            content=json.dumps({"error": "No password configured on server"}),
            status_code=503,
            media_type="application/json",
        )
    password: str = request.query_params.get("password") or request.headers.get(
        "X-Dashboard-Password", ""
    )
    denied: Response | None = await core._verify_password_throttled(request, password)
    if denied is not None:
        return denied

    try:
        stat_result: os.stat_result = await asyncio.to_thread(_history_export_stat)
    except FileNotFoundError:
        return Response(
            content=json.dumps({"error": "No history file"}),
            status_code=404,
            media_type="application/json",
        )
    return _HistoryFileResponse(
        core.HISTORY_FILE,
        media_type="application/x-ndjson",
        filename="history.jsonl",
        stat_result=stat_result,
    )


@router.post("/api/history/record")
async def trigger_history_record() -> Response:
    """Manually trigger a history recording (at most one per
    history.min_record_interval seconds; 0 turns the limit off)."""
    global _last_manual_record_time

    now: float = time.time()
    elapsed: float = now - _last_manual_record_time
    if elapsed < core.state.manual_record_min_interval:
        return Response(
            content=json.dumps(
                {
                    "status": "skipped",
                    "reason": "rate_limited",
                    "retry_after": int(core.state.manual_record_min_interval - elapsed),
                }
            ),
            media_type="application/json",
            status_code=429,
        )

    e: Exception
    try:
        _last_manual_record_time = now
        glances_url: str = core.state.glances_url
        record: dict[str, Any] = await collect_history_sample(glances_url)
        await _store_history_record(record)
        # Echo without `ip` (see get_history). Build a new dict rather than popping:
        # `record` is the object that was just written and must stay intact.
        echoed: dict[str, Any] = {
            key: value for key, value in _history_view(record).items() if key != "ip"
        }
        return Response(
            content=json.dumps({"status": "ok", "record": echoed}),
            media_type="application/json",
        )
    except Exception as e:
        core.logger.error("Manual history recording failed: %s", e)
        return Response(
            content=json.dumps({"error": "Recording failed", "detail": str(e)}),
            status_code=500,
            media_type="application/json",
        )


@router.get("/api/history/settings")
async def get_history_settings() -> Response:
    """Return current history recording settings."""
    return Response(
        content=json.dumps(
            {
                "record_interval": core.state.history_record_interval,
                "sample_duration": core.state.history_sample_duration,
                "sample_count": core.state.history_sample_count,
                "min_record_interval": core.state.manual_record_min_interval,
                "ping_enabled": core.state.ping_enabled,
                "processes_enabled": core.state.history_processes_enabled,
                "process_count": core.state.history_process_count,
                "defaults": {
                    "record_interval": core.DEFAULT_HISTORY_RECORD_INTERVAL,
                    "sample_duration": core.DEFAULT_HISTORY_SAMPLE_DURATION,
                    "sample_count": core.DEFAULT_HISTORY_SAMPLE_COUNT,
                    "min_record_interval": core.DEFAULT_MANUAL_RECORD_MIN_INTERVAL,
                    "ping_enabled": True,
                    "processes_enabled": core.DEFAULT_HISTORY_PROCESSES_ENABLED,
                    "process_count": core.DEFAULT_HISTORY_PROCESS_COUNT,
                },
                "password_configured": core.PASSWORD_FILE.exists(),
                "storage": await asyncio.to_thread(_history_storage),
            }
        ),
        media_type="application/json",
    )


def _history_storage() -> dict[str, Any]:
    """Stored bytes, including archives, without reading or changing records."""
    total = count = 0
    try:
        for path in core.LOGS_DIR.iterdir():
            if (
                path.name in ("history.jsonl", "events.jsonl", "services.jsonl")
                or path.name.startswith(("history-", "events-", "services-"))
                and path.name.endswith((".jsonl", ".jsonl.gz"))
            ):
                total += path.stat().st_size
                count += 1
    except FileNotFoundError:
        if core.LOGS_DIR.exists():
            return {
                "bytes": total,
                "files": count,
                "error": "History files changed during measurement; retry",
            }
    except OSError as error:
        return {"bytes": total, "files": count, "error": str(error)}
    return {"bytes": total, "files": count}


_history_settings_lock: asyncio.Lock = asyncio.Lock()


@router.post("/api/history/settings")
async def update_history_settings(request: Request) -> Response:
    """Update history recording settings (requires password)."""
    if not core.PASSWORD_FILE.exists():
        return Response(
            content=json.dumps({"error": "No password configured on server"}),
            status_code=503,
            media_type="application/json",
        )

    try:
        body: dict[str, Any] | None = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return Response(
            content=json.dumps({"error": "Invalid JSON: expected an object"}),
            status_code=400,
            media_type="application/json",
        )

    password: Any = body.get("password", "")
    if not isinstance(password, str):
        # Before the throttle: a malformed body is not a guess, and the KDF's
        # .encode() would turn it into a 500 that still counted as a failure.
        return Response(
            content=json.dumps({"error": "password must be a string"}),
            status_code=400,
            media_type="application/json",
        )
    denied: Response | None = await core._verify_password_throttled(request, password)
    if denied is not None:
        return denied

    # Validate new values
    record_interval: Any = body.get("record_interval")
    sample_duration: Any = body.get("sample_duration")
    sample_count: Any = body.get("sample_count")
    min_record_interval: Any = body.get("min_record_interval")
    process_count: Any = body.get("process_count")
    errors: list[str] = []

    if record_interval is not None:
        try:
            record_interval = int(record_interval)
            if not (10 <= record_interval <= 86400):
                errors.append("record_interval must be between 10 and 86400 seconds")
        except (ValueError, TypeError, OverflowError):
            errors.append("record_interval must be an integer")

    if sample_duration is not None:
        try:
            sample_duration = int(sample_duration)
            if not (1 <= sample_duration <= 300):
                errors.append("sample_duration must be between 1 and 300 seconds")
        except (ValueError, TypeError, OverflowError):
            errors.append("sample_duration must be an integer")

    if sample_count is not None:
        try:
            sample_count = int(sample_count)
            if not (1 <= sample_count <= 100):
                errors.append("sample_count must be between 1 and 100")
        except (ValueError, TypeError, OverflowError):
            errors.append("sample_count must be an integer")

    if min_record_interval is not None:
        try:
            min_record_interval = int(min_record_interval)
            if not (0 <= min_record_interval <= 3600):
                errors.append("min_record_interval must be between 0 and 3600 seconds")
        except (ValueError, TypeError, OverflowError):
            errors.append("min_record_interval must be an integer")

    if process_count is not None:
        try:
            process_count = int(process_count)
            if not (1 <= process_count <= 50):
                errors.append("process_count must be between 1 and 50")
        except (ValueError, TypeError, OverflowError):
            errors.append("process_count must be an integer")

    flag: str
    for flag in ("ping_enabled", "processes_enabled"):
        # Anything but a JSON boolean used to read as "off".
        if body.get(flag) is not None and not isinstance(body[flag], bool):
            errors.append(f"{flag} must be true or false")

    if errors:
        return Response(
            content=json.dumps({"error": "Validation failed", "details": errors}),
            status_code=422,
            media_type="application/json",
        )

    async with _history_settings_lock:
        # Apply changes
        changed: bool = False
        interval_changed: bool = (
            record_interval is not None
            and record_interval != core.state.history_record_interval
        )
        if interval_changed:
            core.state.history_record_interval = record_interval
            changed = True
        if (
            sample_duration is not None
            and sample_duration != core.state.history_sample_duration
        ):
            core.state.history_sample_duration = sample_duration
            changed = True
        if sample_count is not None and sample_count != core.state.history_sample_count:
            core.state.history_sample_count = sample_count
            changed = True
        if (
            min_record_interval is not None
            and min_record_interval != core.state.manual_record_min_interval
        ):
            core.state.manual_record_min_interval = min_record_interval
            changed = True

        if (
            process_count is not None
            and process_count != core.state.history_process_count
        ):
            core.state.history_process_count = process_count
            changed = True

        ping_enabled: Any = body.get("ping_enabled")
        if ping_enabled is not None and core.state.ping_enabled != (
            ping_enabled is True
        ):
            core.state.ping_enabled = ping_enabled is True
            changed = True

        processes_enabled: Any = body.get("processes_enabled")
        if processes_enabled is not None and core.state.history_processes_enabled != (
            processes_enabled is True
        ):
            core.state.history_processes_enabled = processes_enabled is True
            changed = True

        # Only interval changes reset the timer; other options apply to the next sample.
        if interval_changed and core.state.history_task is not None:
            core.state.history_task.cancel()
            try:
                await core.state.history_task
            except asyncio.CancelledError:
                pass
            core.state.history_task = asyncio.create_task(history_recorder())
        if changed:
            core.logger.info(
                "History settings updated: interval=%ds, duration=%ds, count=%d, min_record=%ds, ping=%s, processes=%s (top %d)",
                core.state.history_record_interval,
                core.state.history_sample_duration,
                core.state.history_sample_count,
                core.state.manual_record_min_interval,
                core.state.ping_enabled,
                core.state.history_processes_enabled,
                core.state.history_process_count,
            )

        return Response(
            content=json.dumps(
                {
                    "status": "ok",
                    "record_interval": core.state.history_record_interval,
                    "sample_duration": core.state.history_sample_duration,
                    "sample_count": core.state.history_sample_count,
                    "min_record_interval": core.state.manual_record_min_interval,
                    "ping_enabled": core.state.ping_enabled,
                    "processes_enabled": core.state.history_processes_enabled,
                    "process_count": core.state.history_process_count,
                }
            ),
            media_type="application/json",
        )


# Short-lived caches so several terminals polling /text every second cost one
# live sample per second and one history parse per new record.
_LIVE_TTL: Final[float] = 1.0
# One history parse at a time: a year-long range over a large file parses up to
# HISTORY_MAX_TAIL_READ of JSON (hundreds of MB in Python objects); several at
# once could exhaust a small box. A request the cached window answers does not
# take the lock.
_history_read_lock: asyncio.Lock = asyncio.Lock()
# The last parsed window, shared by /api/history, /api/history/field and /text:
# a page opening several history cards, its since= top-ups and every terminal
# are answered from one parse until the next record is appended.
_history_cache: dict[str, core._HistoryWindow | None] = {"window": None}
# A window spanning more of the file than this is served but not kept: parsed
# records take several times their size on disk.
HISTORY_CACHE_MAX_WINDOW: Final[int] = 8 * 1024 * 1024


async def _live_sample() -> dict[str, Any]:
    return await core._cached(
        "live",
        _LIVE_TTL,
        lambda: collect_history_sample(core.state.glances_url, live=True),
    )


def _history_from_cache(
    hours: float, since: float | None
) -> tuple[list[dict[str, Any]], int, bool, float] | None:
    """A history request answered from the cached window, or None when the file
    has changed since it was parsed or the window does not reach far enough back
    (sync: one stat)."""
    window: core._HistoryWindow | None = _history_cache["window"]
    if window is None:
        return None
    try:
        st: os.stat_result = core.HISTORY_FILE.stat()
    except OSError:
        return None
    if (st.st_mtime_ns, st.st_size) != window.stat:
        return None
    cutoff: float = datetime.now(timezone.utc).timestamp() - (hours * 3600)
    if not (window.hit_cap or core._history_window_covers(window, cutoff, since)):
        return None
    return _serve_history_window(window, cutoff, since)


def _read_history_cached(
    hours: float, since: float | None = None
) -> tuple[list[dict[str, Any]], int, bool, float] | str:
    """Read the requested tail through the cached window: parse only when it
    has changed or the request reaches further back than the window (sync).
    Callers must not mutate the returned records. ``skipped`` counts the whole
    window's malformed lines, which may span more than this request's range."""
    hit: tuple[list[dict[str, Any]], int, bool, float] | None = _history_from_cache(
        hours, since
    )
    if hit is not None:
        return hit
    cutoff: float = datetime.now(timezone.utc).timestamp() - (hours * 3600)
    if not core.HISTORY_FILE.exists():
        return [], 0, False, cutoff
    e: Exception
    try:
        window: core._HistoryWindow = core._read_history_window(cutoff, since)
    except Exception as e:
        core.logger.error("Failed to read history file: %s", e)
        return str(e)
    _history_cache["window"] = (
        window if window.size <= HISTORY_CACHE_MAX_WINDOW else None
    )
    return _serve_history_window(window, cutoff, since)


async def _history_result(
    hours: float, since: float | None
) -> tuple[list[dict[str, Any]], int, bool, float] | str:
    """A history read for a request: from the cached window when it answers the
    request, else one parse at a time (see _history_read_lock)."""
    hit: tuple[list[dict[str, Any]], int, bool, float] | None = await asyncio.to_thread(
        _history_from_cache, hours, since
    )
    if hit is not None:
        return hit
    async with _history_read_lock:
        return await asyncio.to_thread(_read_history_cached, hours, since=since)
