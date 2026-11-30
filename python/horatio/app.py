"""Horatio's server: serves the static frontend, spawns Glances as a subprocess and
proxies /api/4/* to it, and wires together the feature files of this package.

This file owns the FastAPI application: Glances start/stop and its watchdog,
lifespan, middleware, logging, the routes that belong to no feature (version,
endpoint list, the Glances proxy, index, config, themes) and the command line.
It may import every other file; none of them may import it.

Run: uv run python python/server.py   (config.json must exist; ./install.sh creates it)
"""

from __future__ import annotations

import _thread
import argparse
import asyncio
import getpass
import json
import logging
import math
import os
import re
import secrets
import socket
import stat
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Sequence,
)
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    Final,
    Literal,
    NamedTuple,
    TypeAlias,
    TypeVar,
)

import anyio
import httpx
import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from horatio import (
    core,
    hostcheck,
    hwmon,
    measurements,
    netio,
    processes,
    services,
    storage,
    system,
    zfs,
)

_T = TypeVar("_T")

# Request headers never forwarded to Glances. "host" must be rewritten; the
# credential headers are dropped so a browser's cookies/auth for this origin are
# not handed to the upstream process.
PROXY_STRIPPED_REQUEST_HEADERS: Final[set[str]] = {
    "host",
    "cookie",
    "authorization",
    "proxy-authorization",
}

# Headers that should not be forwarded when proxying
HOP_BY_HOP_HEADERS: Final[set[str]] = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "content-length",
    "content-encoding",
}

# Client connection tracking
CLIENT_TIMEOUT: Final[int] = 30  # seconds
client_last_seen: dict[str, float] = {}  # IP -> timestamp
_last_manual_record_time: float = 0.0


def start_glances(port: int) -> subprocess.Popen[bytes]:
    """Start the Glances web server subprocess."""
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "glances",
            "--webserver",
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--quiet",
            # Glances otherwise phones PyPI on every start and tries to create
            # ~/.cache/glances, which is read-only under the systemd unit.
            "--disable-check-update",
            # Sensors come from hwmon.py, which the server serves at /api/4/sensors.
            "--disable-plugin",
            "sensors",
        ],
        stdout=subprocess.DEVNULL,
        # Its crash reason, if it ever dies (the watchdog in
        # check_disconnected_clients restarts it and points here).
        stderr=(core.LOGS_DIR / "glances.log").open("ab"),
    )


def stop_glances(process: subprocess.Popen[bytes]) -> None:
    """Stop the Glances subprocess."""
    if process.poll() is None:
        core.logger.info("Stopping Glances process...")
        process.terminate()  # SIGTERM first (graceful)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            core.logger.warning("Glances didn't stop gracefully, killing...")
            process.kill()
            process.wait()
        core.logger.info("Glances process stopped")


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
    sample_duration: int = 0 if live else APP.state.history_sample_duration
    sample_count: int = 1 if live else APP.state.history_sample_count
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
    processes_enabled: bool = APP.state.history_processes_enabled and not live
    process_count: int = APP.state.history_process_count
    ping_enabled: bool = APP.state.ping_enabled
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
            temps_data = (await asyncio.to_thread(get_hw_sensors))["rows"]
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
    record["zfs"] = _cached_host_checks()[1]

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
        APP.state.history_last_error = f"partial record, missing {missing}"
        core.logger.warning("History record is partial, missing %s", missing)
    else:
        APP.state.history_last_success = record.get("timestamp")
        failed = list(record.get("collection", {}).get("failed", {}))
        APP.state.history_last_error = (
            f"partial record, failed checks: {failed}" if failed else None
        )


async def history_recorder() -> None:
    """Background task that records metrics at the configured interval."""
    # Wait for initial interval before first recording
    await asyncio.sleep(APP.state.history_record_interval)

    while True:
        e: Exception
        try:
            glances_url: str = APP.state.glances_url
            record: dict[str, Any] = await collect_history_sample(glances_url)
            await asyncio.to_thread(append_history_record, record)
            _apply_record_health(record)
        except Exception as e:
            # Surfaced to the frontend via /api/history's "recording" block so a
            # stalled recorder is visible instead of silently rotting for days.
            APP.state.history_last_error = str(e)
            core.logger.error("History recording failed: %s", e)

        await asyncio.sleep(APP.state.history_record_interval)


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
        await asyncio.to_thread(append_history_record, initial_sample)
        _apply_record_health(initial_sample)
    except Exception as e:
        APP.state.history_last_error = str(e)
        core.logger.warning("Failed to record startup history: %s", e)


GLANCES_MAX_MISSES: Final[int] = (
    3  # failed 5 s probes in a row (~30 s) before a restart
)


async def _glances_answers() -> bool:
    try:
        # Its own client: in the shared pool the probe queues behind the page's
        # requests, and a pool timeout would count as a dead Glances.
        # verify=False: plain HTTP on localhost, and building the TLS context
        # costs ~10 ms on the event loop at every probe.
        client: httpx.AsyncClient
        async with httpx.AsyncClient(verify=False) as client:
            resp: httpx.Response = await client.get(
                f"{APP.state.glances_url}/api/4/cpu", timeout=5.0
            )
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def check_disconnected_clients() -> None:
    """Background task (every 5 s): restart Glances if it died or stopped
    answering, and log clients inactive for 30+ seconds."""
    while True:
        await asyncio.sleep(5)
        try:
            # systemd only restarts the unit when THIS process exits; a dead or
            # hung Glances (stuck on a dead mount, a sensor read) would otherwise
            # leave every card 502 and the history partial for good. At most one
            # restart a minute: a Glances that cannot start at all must not be
            # respawned every 5 s forever.
            glances: subprocess.Popen[bytes] = APP.state.glances_process
            why: str | None = None
            if glances.poll() is not None:
                why = f"exited with code {glances.returncode}"
            elif await _glances_answers():
                APP.state.glances_misses = 0
            else:
                APP.state.glances_misses = getattr(APP.state, "glances_misses", 0) + 1
                if APP.state.glances_misses >= GLANCES_MAX_MISSES:
                    why = f"has not answered for {APP.state.glances_misses} checks"
            if why and time.time() - APP.state.glances_started_at >= 60:
                core.logger.error("Glances %s; restarting (see logs/glances.log)", why)
                if glances.poll() is None:
                    glances.kill()
                    await asyncio.to_thread(glances.wait, 5)
                APP.state.glances_process = start_glances(APP.state.glances_port)
                APP.state.glances_started_at = time.time()
                APP.state.glances_misses = 0
            now: float = time.time()
            disconnected: list[str] = [
                ip for ip, ts in client_last_seen.items() if now - ts > CLIENT_TIMEOUT
            ]
            ip: str
            for ip in disconnected:
                del client_last_seen[ip]
                core.logger.info("Client disconnected: %s", ip)
        except Exception:
            # An unhandled exception would end this task silently, and with it
            # every future Glances restart. Log it and keep ticking.
            core.logger.exception("watchdog tick failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage Glances subprocess lifecycle and background tasks."""
    glances_port: int = app.state.glances_port

    # Startup
    # Enforce 0600 on the password hash even if it was created/edited another way
    # (a group- or world-readable .password leaks the PBKDF2 hash for offline attack).
    # Only when loose: the systemd unit mounts the checkout read-only, so the
    # chmod fails there and should warn only when the file actually needs it.
    if core.PASSWORD_FILE.exists() and core.PASSWORD_FILE.stat().st_mode & 0o077:
        e: OSError
        try:
            core.PASSWORD_FILE.chmod(0o600)
        except OSError as e:
            core.logger.warning(
                "Could not tighten permissions on %s: %s", core.PASSWORD_FILE, e
            )

    async with core._glances_clients():
        tasks: list[asyncio.Task[None]] = []
        process_started: bool = False
        app.state.history_task = None
        try:
            core.logger.info("Starting Glances web server on port %d...", glances_port)
            app.state.glances_process = start_glances(glances_port)
            process_started = True
            app.state.glances_started_at = time.time()
            app.state.started_at = datetime.now(timezone.utc).isoformat()

            # Initialize mutable history recording settings
            app.state.history_record_interval = core.DEFAULT_HISTORY_RECORD_INTERVAL
            app.state.history_sample_duration = core.DEFAULT_HISTORY_SAMPLE_DURATION
            app.state.history_sample_count = core.DEFAULT_HISTORY_SAMPLE_COUNT
            app.state.manual_record_min_interval = (
                core.DEFAULT_MANUAL_RECORD_MIN_INTERVAL
            )
            # Recorder health, surfaced via /api/history so a stalled recorder is visible.
            app.state.history_last_success = None
            app.state.history_last_error = None
            app.state.ping_enabled = True
            app.state.history_processes_enabled = core.DEFAULT_HISTORY_PROCESSES_ENABLED
            app.state.history_process_count = core.DEFAULT_HISTORY_PROCESS_COUNT

            # Start background task for client disconnect detection
            disconnect_task: asyncio.Task[None] = asyncio.create_task(
                check_disconnected_clients()
            )

            tasks.append(disconnect_task)

            # Start background task for history recording
            app.state.history_task = asyncio.create_task(history_recorder())
            tasks.append(app.state.history_task)
            core.logger.info(
                "History recording enabled (every %d seconds)",
                core.DEFAULT_HISTORY_RECORD_INTERVAL,
            )

            # Always on: the server's own fan rules need no collector to be installed.
            alarm_task: asyncio.Task[None] = asyncio.create_task(alarm_tracker())

            tasks.append(alarm_task)

            services_task: asyncio.Task[None] | None = None
            if services.HTTP_TARGETS:
                services_task = asyncio.create_task(services.services_checker())
                tasks.append(services_task)
                core.logger.info(
                    "Service checks enabled (%d targets every %d seconds)",
                    len(services.HTTP_TARGETS),
                    services.SERVICES_CHECK_INTERVAL,
                )

            # Give Glances time to start
            await asyncio.sleep(2)

            # Record initial sample in background (non-blocking, last step of startup)
            initial_sample_task: asyncio.Task[None] = asyncio.create_task(
                record_initial_sample(app.state.glances_url)
            )

            tasks.append(initial_sample_task)

            yield  # Server runs here
        finally:
            # Interval changes can replace the recorder while the app is running.
            # Drain the current task as well as any task started before a failure.
            if (
                app.state.history_task is not None
                and app.state.history_task not in tasks
            ):
                tasks.append(app.state.history_task)
            task: asyncio.Task[None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if process_started:
                # The watchdog may have replaced the original subprocess.
                stop_glances(app.state.glances_process)


# No /docs, /redoc, /openapi.json: nothing uses them and the service is unauthenticated.
APP: FastAPI = FastAPI(
    lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
)
# One state object for the whole application: the other files reach it as
# core.state, without importing this one.
APP.state = core.state


class _GZipUnlessRange:
    """GZipMiddleware, except for requests with a Range header: starlette would
    gzip a 206 body while Content-Range still counts uncompressed bytes, so a
    resumed download (curl -C - of /api/history/raw) would splice gzip into the
    file."""

    def __init__(
        self: _GZipUnlessRange,
        app: ASGIApp,
        minimum_size: int = 500,
        compresslevel: int = 9,
    ) -> None:
        self.app: ASGIApp = app
        self.gzip: GZipMiddleware = GZipMiddleware(
            app, minimum_size=minimum_size, compresslevel=compresslevel
        )

    async def __call__(
        self: _GZipUnlessRange, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http" and any(k == b"range" for k, _ in scope["headers"]):
            await self.app(scope, receive, send)
        else:
            await self.gzip(scope, receive, send)


# History JSON shrinks 5-10x gzipped; a 30-day window is ~6 MB raw. Only clients
# that send Accept-Encoding: gzip get it (browsers, httpx), so tui.py's urllib
# keeps reading /text uncompressed. Proxied Glances bodies arrive decoded with
# content-encoding stripped (HOP_BY_HOP_HEADERS), so recompressing them is safe.
# Level 1: compression runs on the event loop, and on JSON it gets most of
# level 6's ratio for a fraction of the time.
APP.add_middleware(_GZipUnlessRange, minimum_size=1000, compresslevel=1)


def setup_logging() -> None:
    """Configure logging to write to logs/ directory."""
    core.LOGS_DIR.mkdir(exist_ok=True)

    log_file: Path = core.LOGS_DIR / "server.log"

    formatter: logging.Formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # File handler. Rotating because this log is long-lived and a single noisy
    # failure mode can burst thousands of lines a minute; 5 x 5 MiB caps it.
    file_handler: logging.Handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=5
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)

    # Console handler
    console_handler: logging.StreamHandler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)

    core.logger.setLevel(logging.INFO)
    core.logger.addHandler(file_handler)
    core.logger.addHandler(console_handler)


class _RevalidatedStaticFiles(StaticFiles):
    """StaticFiles with Cache-Control: no-cache. Without it browsers cache the JS
    and CSS by heuristic, so an update keeps running the old frontend; with it
    each load revalidates, and an unchanged file is a 304."""

    def file_response(
        self: _RevalidatedStaticFiles,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response: Response = super().file_response(
            full_path, stat_result, scope, status_code
        )
        response.headers["Cache-Control"] = "no-cache"
        return response


APP.mount("/static", _RevalidatedStaticFiles(directory=core.STATIC_DIR), name="static")


@APP.middleware("http")
async def log_connections(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    """Log client connections (new clients or clients not seen in 30s)."""
    client_ip: str = request.client.host if request.client else "unknown"
    now: float = time.time()
    if (
        client_ip not in client_last_seen
        or now - client_last_seen[client_ip] > CLIENT_TIMEOUT
    ):
        core.logger.info("Client connected: %s", client_ip)
    client_last_seen[client_ip] = now
    return await call_next(request)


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
    last_success: str | None = getattr(APP.state, "history_last_success", None)
    interval: float = getattr(
        APP.state, "history_record_interval", core.DEFAULT_HISTORY_RECORD_INTERVAL
    )
    duration: float = getattr(
        APP.state, "history_sample_duration", core.DEFAULT_HISTORY_SAMPLE_DURATION
    )
    stale: bool = False
    # No success since start: age from the start time, so a recorder that has
    # never worked (Glances dead from boot) still trips stale on schedule.
    since: str | None = last_success or getattr(APP.state, "started_at", None)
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
        "last_error": getattr(APP.state, "history_last_error", None),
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


@APP.get("/api/history")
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


@APP.get("/api/history/field/{name}")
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


@APP.get("/api/history/raw")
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


@APP.post("/api/history/record")
async def trigger_history_record() -> Response:
    """Manually trigger a history recording (at most one per
    history.min_record_interval seconds; 0 turns the limit off)."""
    global _last_manual_record_time

    now: float = time.time()
    elapsed: float = now - _last_manual_record_time
    if elapsed < APP.state.manual_record_min_interval:
        return Response(
            content=json.dumps(
                {
                    "status": "skipped",
                    "reason": "rate_limited",
                    "retry_after": int(APP.state.manual_record_min_interval - elapsed),
                }
            ),
            media_type="application/json",
            status_code=429,
        )

    e: Exception
    try:
        _last_manual_record_time = now
        glances_url: str = APP.state.glances_url
        record: dict[str, Any] = await collect_history_sample(glances_url)
        await asyncio.to_thread(append_history_record, record)
        _apply_record_health(record)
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


@APP.get("/api/history/settings")
async def get_history_settings() -> Response:
    """Return current history recording settings."""
    return Response(
        content=json.dumps(
            {
                "record_interval": APP.state.history_record_interval,
                "sample_duration": APP.state.history_sample_duration,
                "sample_count": APP.state.history_sample_count,
                "min_record_interval": APP.state.manual_record_min_interval,
                "ping_enabled": APP.state.ping_enabled,
                "processes_enabled": APP.state.history_processes_enabled,
                "process_count": APP.state.history_process_count,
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


@APP.post("/api/history/settings")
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
            and record_interval != APP.state.history_record_interval
        )
        if interval_changed:
            APP.state.history_record_interval = record_interval
            changed = True
        if (
            sample_duration is not None
            and sample_duration != APP.state.history_sample_duration
        ):
            APP.state.history_sample_duration = sample_duration
            changed = True
        if sample_count is not None and sample_count != APP.state.history_sample_count:
            APP.state.history_sample_count = sample_count
            changed = True
        if (
            min_record_interval is not None
            and min_record_interval != APP.state.manual_record_min_interval
        ):
            APP.state.manual_record_min_interval = min_record_interval
            changed = True

        if (
            process_count is not None
            and process_count != APP.state.history_process_count
        ):
            APP.state.history_process_count = process_count
            changed = True

        ping_enabled: Any = body.get("ping_enabled")
        if ping_enabled is not None and APP.state.ping_enabled != (
            ping_enabled is True
        ):
            APP.state.ping_enabled = ping_enabled is True
            changed = True

        processes_enabled: Any = body.get("processes_enabled")
        if processes_enabled is not None and APP.state.history_processes_enabled != (
            processes_enabled is True
        ):
            APP.state.history_processes_enabled = processes_enabled is True
            changed = True

        # Only interval changes reset the timer; other options apply to the next sample.
        if interval_changed and APP.state.history_task is not None:
            APP.state.history_task.cancel()
            try:
                await APP.state.history_task
            except asyncio.CancelledError:
                pass
            APP.state.history_task = asyncio.create_task(history_recorder())
        if changed:
            core.logger.info(
                "History settings updated: interval=%ds, duration=%ds, count=%d, min_record=%ds, ping=%s, processes=%s (top %d)",
                APP.state.history_record_interval,
                APP.state.history_sample_duration,
                APP.state.history_sample_count,
                APP.state.manual_record_min_interval,
                APP.state.ping_enabled,
                APP.state.history_processes_enabled,
                APP.state.history_process_count,
            )

        return Response(
            content=json.dumps(
                {
                    "status": "ok",
                    "record_interval": APP.state.history_record_interval,
                    "sample_duration": APP.state.history_sample_duration,
                    "sample_count": APP.state.history_sample_count,
                    "min_record_interval": APP.state.manual_record_min_interval,
                    "ping_enabled": APP.state.ping_enabled,
                    "processes_enabled": APP.state.history_processes_enabled,
                    "process_count": APP.state.history_process_count,
                }
            ),
            media_type="application/json",
        )


COLLECTOR_UNIT_DIRS: Final[tuple[Path, ...]] = tuple(
    Path(path)
    for path in (
        "/etc/systemd/system",
        "/run/systemd/system",
        "/usr/local/lib/systemd/system",
        "/usr/lib/systemd/system",
        "/lib/systemd/system",
    )
)
COLLECTORS_DISABLED_FILE: Final[Path] = Path("/etc/horatio/collectors-disabled")
_collectors_seen: set[str] = set()


def _collector_expected(source: str, snapshot: dict[str, Any]) -> bool:
    """Missing collectors remain expected unless never installed or removed.

    Intentional uninstall leaves a marker without deleting remembered faults.
    Current snapshots and installed units take precedence over that marker;
    failed discovery is unknown, never proof that monitoring was removed.
    """
    if snapshot.get("status") != "missing":
        _collectors_seen.add(source)
        return True
    unit: str = "horatio-collect" if source == "state" else "horatio-sensors"
    for directory in COLLECTOR_UNIT_DIRS:
        for suffix in (".timer", ".service"):
            try:
                (directory / (unit + suffix)).lstat()
                return True
            except FileNotFoundError:
                continue
            except OSError:
                return True
    try:
        if not stat.S_ISREG(COLLECTORS_DISABLED_FILE.lstat().st_mode):
            return True
        with COLLECTORS_DISABLED_FILE.open("rb") as marker:
            marker.read(1)
        return False
    except FileNotFoundError:
        return source in _collectors_seen or source in _alarm_memory
    except OSError:
        return True


@APP.get("/api/storage-health")
async def storage_health() -> Response:
    """The collector's hardware health snapshot with alarms. Always 200; ``status`` says
    freshness. ``sensor_alarms`` / ``sensor_notes`` are the server's own (hwmon fan
    rules, setup hints), present whatever the collector's state, so the Hardware card
    shows them even on a box without the collector."""
    result: dict[str, Any] = with_alarm_history(
        "state", await asyncio.to_thread(system._get_storage_health), _alarm_memory
    )
    result["expected"] = await asyncio.to_thread(_collector_expected, "state", result)
    hw: dict[str, Any] = await asyncio.to_thread(server_findings, False)
    result["sensor_alarms"] = hw["alarms"]
    # The same alarms with since when (the server's alarm history).
    result["sensor_alarm_items"] = [
        {k: v for k, v in row.items() if k != "source" and v is not None}
        for row in alarm_rows("dashboard", hw["alarm_items"], _alarm_memory)
    ]
    # The server's own alarms it could not look at again (a ruled fan whose chip
    # stopped answering, a pool zpool could not read): unchecked, not clear.
    result["sensor_alarm_held"] = [
        {k: v for k, v in row.items() if k != "source" and v is not None}
        for row in held_rows("dashboard", None, _alarm_memory)
    ]
    result["sensor_notes"] = hw["notes"]
    result["sensor_status"] = hw.get("status", "ok")
    # ZFS pools as the server read them: {status ok|error|absent, error?, pools}.
    result["zfs"] = hw["zfs"]
    boot = core._BOOT_ID or core._MEASUREMENT_SCOPE
    result["physical_drives"] = await asyncio.to_thread(
        lambda: storage.physical_rows(
            system._disk_inventory(),
            core.DISK_IO_CONFIG,
            result,
            boot=core._BOOT_ID or "",
        )
    )
    result["measurements"] = measurements.drives(result["physical_drives"], boot)
    return Response(content=json.dumps(result), media_type="application/json")


@APP.get("/api/sensors")
async def sensors_snapshot() -> Response:
    """The 60 s fans / temps / power snapshot. Always 200; ``status`` says freshness."""
    result: dict[str, Any] = with_alarm_history(
        "sensors",
        await asyncio.to_thread(
            system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
        ),
        _alarm_memory,
    )
    result["expected"] = await asyncio.to_thread(_collector_expected, "sensors", result)
    result["power_rows"] = collector_power_rows(result)
    result["measurements"] = measurements.collector(
        result, core._BOOT_ID or core._MEASUREMENT_SCOPE
    )
    return Response(content=json.dumps(result), media_type="application/json")


# ---------------------------------------------------------------------------
# Hardware sensors from hwmon (hwmon.py): temperatures, fans, power. World-readable,
# so the server reads them itself; the root collectors keep only what needs root.
# ---------------------------------------------------------------------------

HWMON_CACHE_SEC: Final[float] = 5.0  # several cards and the recorder read per poll
_hwmon_lock: _thread.LockType = threading.Lock()
_hwmon_cache: dict[str, Any] = {"at": -math.inf, "data": None}
# Fans seen above 0 RPM since the server started: one of these at 0 has stopped,
# it is not an empty header, so hide_if_zero no longer hides it.
_fans_spun: set[str] = set()


def _sensor_hide_patterns() -> list[re.Pattern[str]]:
    """config.json sensor_hide: regexps matched (from the start, like Glances'
    ``hide``) against a sensor's own name and its sensor_labels name. Empty by
    default. A pattern that does not compile is logged and skipped."""
    raw: Any = core._CONFIG.get("sensor_hide")
    patterns: list[re.Pattern[str]] = []
    text: Any
    for text in raw if isinstance(raw, list) else []:
        if not isinstance(text, str):
            continue
        try:
            patterns.append(re.compile(text))
        except re.error as e:
            core.logger.error(
                "config sensor_hide: %r is not a regexp (%s); ignored", text, e
            )
    return patterns


_SENSOR_HIDE: list[re.Pattern[str]] = []  # set at startup, below TEMP_LABELS


def _sensor_hidden(label: str) -> bool:
    names: list[str] = [label, core.TEMP_LABELS.get(label, label)]
    if label.startswith("@") and label.count("/") >= 2:
        _, chip, channel = label.rsplit("/", 2)
        friendly: str = f"{chip} {channel}"
        names.extend((friendly, core.TEMP_LABELS.get(friendly, friendly)))
    return any(p.match(n) for p in _SENSOR_HIDE for n in names)


def get_hw_sensors() -> dict[str, Any]:
    """``rows`` (Glances-shaped, fan rules applied), ``alarms`` and ``notes`` (sync).

    The fan rules and the setup hints run here, in the one place that reads the
    sensors, so the dashboard, history and /api/alarms always agree."""
    with _hwmon_lock:
        now: float = time.monotonic()
        if now - _hwmon_cache["at"] < HWMON_CACHE_SEC and _hwmon_cache["data"]:
            return _hwmon_cache["data"]
        raw: list[dict[str, Any]] = []
        hidden: set[str] = set()
        for r in hwmon.read_sensors():
            identity: str = r.get("id") or r["label"]
            if _sensor_hidden(identity) or _sensor_hidden(r["label"]):
                hidden.update((identity, r["label"]))
            else:
                raw.append(r)

        def excluded(name: str) -> bool:
            return (
                name in hidden
                or _sensor_hidden(name)
                or any(core.TEMP_LABELS.get(n) == name for n in hidden)
            )

        _fans_spun.update(
            r.get("id") or r["label"]
            for r in raw
            if r.get("type") == hwmon.FAN and r["value"] > 0
        )
        fan_rules: Any = core._CONFIG.get("fans")
        fan_rules = {
            n: rule
            for n, rule in (fan_rules.items() if isinstance(fan_rules, dict) else [])
            if n == "default" or not excluded(n)
        }
        known: set[str] = {
            key.removeprefix("fan/")
            for key in _alarm_memory.get("dashboard", {}).get("alarms", {})
            if key.startswith("fan/")
        }
        rows, items, notes, checked = hwmon.fan_status(
            raw,
            fan_rules,
            _fans_spun,
            core.TEMP_LABELS,
            known={n for n in known if not excluded(n)},
        )
        # Deliberate configuration exclusions can resolve remembered alarms;
        # temporarily unreadable sensors cannot.
        checked.extend(f"fan/{n}" for n in known if excluded(n))
        notes = [*notes, *hwmon.setup_notes(raw)]
        data: dict[str, Any] = {
            "rows": rows,
            "alarms": [item["text"] for item in items],
            # The same alarms with their keys, for the alarm history, and which
            # fans were really read: a fan that has stopped answering is not a fan
            # that is fine again.
            "alarm_items": items,
            "checked": checked,
            "notes": notes,
        }
        _hwmon_cache.update(at=now, data=data)
        return data


@APP.get("/api/4/sensors")
async def hw_sensors() -> Response:
    """Temperatures, fans and power from hwmon, in Glances' sensors shape (it used to
    be Glances' plugin; the Lua backend serves the same shape). Power rows carry
    ``total``: true only for a reading of the whole machine."""
    data: dict[str, Any] = await asyncio.to_thread(get_hw_sensors)
    return Response(
        content=json.dumps(
            [
                {
                    **row,
                    "measurement": measurements.hwmon(
                        row, core._BOOT_ID or core._MEASUREMENT_SCOPE
                    ),
                }
                for row in data["rows"]
            ]
        ),
        media_type="application/json",
    )


HOST_CHECK_CACHE_SEC: Final[float] = 30.0  # the tracker's pass; modinfo on a mismatch
_host_lock: _thread.LockType = threading.Lock()
_host_cache: dict[str, Any] = {"at": -math.inf, "data": None}


def _host_findings() -> hostcheck.Findings:
    """hostcheck.host_findings, cached (sync)."""
    with _host_lock:
        now: float = time.monotonic()
        if now - _host_cache["at"] < HOST_CHECK_CACHE_SEC and _host_cache["data"]:
            return _host_cache["data"]
        data: hostcheck.Findings = hostcheck.host_findings()
        _host_cache.update(at=now, data=data)
        return data


def _cached_host_checks() -> tuple[hostcheck.Findings, dict[str, Any], str]:
    """Read the tracker's latest checks without making HTTP requests wait on tools."""
    now: float = time.monotonic()
    host_cache: dict[str, Any] = _host_cache.copy()
    zfs_cache: dict[str, Any] = system._zfs_cache.copy()
    host: hostcheck.Findings = host_cache["data"] or hostcheck.Findings(
        notes=["host checks pending"]
    )
    pools, summary = zfs_cache["data"] or (
        hostcheck.Findings(notes=["ZFS check pending"]),
        {"status": "pending", "pools": []},
    )
    found: hostcheck.Findings = host.merge(pools)
    status: str = "ok" if host_cache["data"] and zfs_cache["data"] else "pending"
    if host_cache["data"] and now - host_cache["at"] > 3 * HOST_CHECK_CACHE_SEC:
        found.notes.append("host checks stale: waiting for the alarm tracker")
        status = "stale"
    if zfs_cache["data"] and now - zfs_cache["at"] > 3 * system.ZFS_CACHE_SEC:
        found.notes.append("ZFS check stale: waiting for the alarm tracker")
        summary = {**summary, "status": "stale"}
        status = "stale"
    return found, summary, status


def server_findings(refresh: bool = True) -> dict[str, Any]:
    """Everything the server decides itself, as one alarm source ("dashboard"):
    the hwmon fan rules and setup hints (get_hw_sensors) plus the host checks
    (hostcheck: a pending reboot, an NVIDIA driver/library mismatch; zfs: pool
    health and scrubs). The same
    shape as get_hw_sensors without ``rows`` (sync)."""
    hw: dict[str, Any] = get_hw_sensors()
    host: hostcheck.Findings
    if refresh:
        host = _host_findings()
        pools, summary = system.get_zfs()
        host = host.merge(pools)
        status = "ok"
    else:
        host, summary, status = _cached_host_checks()
    items: list[dict[str, Any]] = [*hw["alarm_items"], *host.alarms]
    return {
        "status": status,
        "zfs": summary,
        "alarms": [item["text"] for item in items],
        "alarm_items": items,
        "checked": [*hw["checked"], *host.checked],
        "partial": host.partial,
        "notes": [*hw.get("notes", []), *host.notes],
    }


def collector_power_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Compatibility view of individual Watts readings; no inferred sums."""
    rows = measurements.collector(
        {**snapshot, "status": "ok"}, core._BOOT_ID or core._MEASUREMENT_SCOPE
    )
    return [
        {"label": r["label"], "value": r["value"], "total": r["role"] == "total"}
        for r in rows
        if r["metric"] == "power" and r["value"] is not None
    ]


# ---------------------------------------------------------------------------
# Alarm history: when each alarm started, changed and cleared.
#
# Three places decide that something is wrong: the two root collectors (each
# snapshot's ``alarms``, with a stable key per alarm in ``alarm_items``) and this
# server (hwmon fan rules). None of them remembers anything: a snapshot says
# what is wrong now. The remembering is done here, once, for all three, so every
# alarm has a start time whoever raised it and there is one log of what
# happened: logs/events.jsonl, one line per alarm raised, changed in value or
# cleared, plus boots and gaps. Nothing is written while an alarm just stays.
#
# Services are not in the log: logs/services.jsonl already has every check.
# ---------------------------------------------------------------------------

EVENTS_FILE: Final[Path] = core.LOGS_DIR / "events.jsonl"
# What the tracker knows between runs and across restarts: per source the last
# snapshot it saw and every alarm it holds, with ``since``. Rewritten in place.
ALARM_MEMORY_FILE: Final[Path] = core.LOGS_DIR / "alarms-state.json"
ALARM_TRACK_INTERVAL: Final[float] = 30.0
# Per source: seconds between its snapshots (three missed is a gap; None for the
# server's own rules, judged on every pass), and how many snapshots in a row an
# alarm must be absent before it counts as cleared. One for the 15-min run; three
# for the 60 s one and for the fan rules, so a value on its threshold does not
# write two lines a minute.
ALARM_SOURCES: Final[dict[str, tuple[float | None, int]]] = {
    "state": (900.0, 1),
    "sensors": (60.0, 3),
    "dashboard": (None, 3),
}
# An alarm that could not be re-checked (a failing drive that is asleep or gone)
# is held this long, then dropped with an ``expired`` line. It also takes this
# many unchecked snapshots in a row, so one snapshot stamped by a clock that was
# far ahead (an RTC before NTP) cannot expire a held alarm.
ALARM_HELD_EXPIRE_SEC: Final[int] = 30 * 86400
ALARM_HELD_EXPIRE_SNAPSHOTS: Final[int] = 3
# No pass for this long means the tracker itself was not running.
ALARM_TRACKER_GAP_SEC: Final[float] = 10 * ALARM_TRACK_INTERVAL
EVENTS_RECENT: Final[int] = 50
# Read from the end of the log: 50 events are a few KiB, so this is generous.
EVENTS_TAIL_BYTES: Final[int] = 256 * 1024
ALARM_HISTORY_MAX_BYTES: Final[int] = 4 * 1024 * 1024
ALARM_ACTIONS_DIR: Final[Path] = core.LOGS_DIR / "alarm-actions"
ALARM_NOTE_LIMIT: Final[int] = 2000
ALARM_ACTION_MAX_BYTES: Final[int] = 64 * 1024
_ALARM_FIELDS: Final[tuple[str, ...]] = (
    "key",
    "text",
    "value",
    "since",
    "initial",
    "severity",
)

# Source -> {"ts": its newest snapshot seen, "boot_id", "alarms": {key: entry}}.
# An entry is {key, text, value?, since, initial?, boot?}; one that is absent but
# not known to be gone also has ``absent`` (a count of snapshots) and/or
# ``unchecked_since``. Only the event loop replaces this.
_alarm_memory: dict[str, Any] = {}
_alarm_memory_saved: float = -math.inf
_alarm_update_lock: asyncio.Lock = asyncio.Lock()


def _number(value: Any) -> bool:
    try:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    except OverflowError:
        return False


def _epoch(value: Any) -> bool:
    """A number that can be a time: after 1970 and before 2100, so it can always
    be printed as a date and compared."""
    return _number(value) and 0 < value < 4102444800


_SUFFIX: Final[re.Pattern[str]] = re.compile(r"#\d+$")


def _covered(key: str, checked: Sequence[str] | None) -> bool:
    """True when a snapshot says it really evaluated this key (collector/README.md,
    ``checked``). None means the source evaluates everything every time. A ``#2``
    suffix (the collector's mark on a repeated key, e.g. two drives reporting one
    serial) is covered by whatever covers the key without it."""
    key = _SUFFIX.sub("", key)
    return checked is None or any(
        key == prefix or key.startswith(prefix + "/") for prefix in checked
    )


def _alarm_evidence(value: Any) -> list[str] | None:
    """Bounded collector identities of the underlying journal/SEL records."""
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 256
        or not all(isinstance(token, str) and 1 <= len(token) <= 128 for token in value)
    ):
        return None
    return sorted({token for token in value if isinstance(token, str)})


def _reviewable_alarm(source: str, key: str) -> bool:
    return source == "state" and (
        key.startswith("journal/") or key in {"sel/memory", "sel/hardware"}
    )


def _review_still_applies(entry: dict[str, Any], evidence: list[str] | None) -> bool:
    review = entry.get("reviewed")
    return bool(
        evidence
        and isinstance(review, dict)
        and _alarm_evidence(review.get("evidence"))
        and _epoch(review.get("timestamp"))
        and isinstance(review.get("note", ""), str)
        and len(review.get("note", "")) <= ALARM_NOTE_LIMIT
        and set(evidence).issubset(review["evidence"])
    )


def track_alarms(
    known: dict[str, dict[str, Any]] | None,
    items: Sequence[Any],
    checked: Sequence[str] | None,
    now: float,
    clear_after: int,
    boot_id: str | None = None,
    hidden: Collection[str] = (),
    unchanged: Collection[str] = (),
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """One source's alarms as of ``now`` against what was known of them: the new
    knowledge and the events between the two. Pure; ``known`` is not changed.

    ``known`` is None the first time a source is seen: its alarms were already
    there, so they are ``initial`` (the real start is unknown). An alarm that is
    gone is ``cleared`` only if the snapshot ``checked`` it, and only after
    ``clear_after`` checked snapshots in a row without it. An unchecked snapshot
    resets that count and keeps the alarm known. ``hidden`` are keys the source
    says still exist though it does not list them (journal messages past the ones it
    prints): they remain active. Each entry remembers the boot it was last
    seen on, so a clear that follows a reboot says so: counters that reset at
    boot (ECC, failed units) take their alarms with them."""
    before: dict[str, dict[str, Any]] = dict(known or {})
    after: dict[str, dict[str, Any]] = {
        k: before.pop(k)
        for k in list(before)
        if any(k.startswith(p) for p in unchanged)
    }
    items = [
        item
        for item in items
        if not isinstance(item, dict)
        or not any(str(item.get("key", "")).startswith(p) for p in unchanged)
    ]
    events: list[dict[str, Any]] = []

    def event(kind: str, entry: dict[str, Any], **more: Any) -> None:
        events.append(
            {
                "event": kind,
                **{k: entry[k] for k in _ALARM_FIELDS if k in entry},
                **(
                    {"evidence": entry["evidence"]}
                    if "evidence" in entry and kind != "changed"
                    else {}
                ),
                **more,
            }
        )

    item: Any
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("key"), str)
            or item["key"] in after  # the same key twice: the first one counts
        ):
            continue
        entry: dict[str, Any] = {"key": item["key"], "text": str(item.get("text", ""))}
        if item.get("severity") in ("warning", "critical"):
            entry["severity"] = item["severity"]
        # A value is a count or a short word; anything else (NaN, a list) is dropped.
        if _number(item.get("value")) or isinstance(item.get("value"), str):
            entry["value"] = item["value"]
        evidence = _alarm_evidence(item.get("evidence"))
        if evidence:
            entry["evidence"] = evidence
        old: dict[str, Any] | None = before.pop(entry["key"], None)
        requires: Any = item.get("requires")
        if (
            isinstance(requires, list)
            and requires
            and all(isinstance(k, str) and k for k in requires)
        ):
            # An aggregate that remains faulty cannot forget a missing member.
            entry["requires"] = sorted(
                set(requires) | set((old or {}).get("requires", []))
            )
        elif old and "requires" in old:
            entry["requires"] = old["requires"]
        if old is None:
            entry["since"] = now
            if known is None:
                entry["initial"] = True
            event("raised", entry)
        else:
            entry["since"] = old["since"]
            old_evidence = _alarm_evidence(old.get("evidence"))
            if old.get("initial"):
                entry["initial"] = True
            if _review_still_applies(old, evidence):
                entry["reviewed"] = old["reviewed"]
            elif "reviewed" in old:
                event(
                    "reopened",
                    entry,
                    reason="new_evidence" if evidence else "evidence_unavailable",
                )
            # Missing metadata (an upgrade or incomplete capture) is an unknown
            # baseline, not proof that every returning log entry is new.
            elif evidence and old_evidence and set(evidence) - set(old_evidence):
                event("changed", entry, reason="new_evidence")
            elif "value" in entry and "value" in old and entry["value"] != old["value"]:
                event("changed", entry, was=old["value"])
        if boot_id:
            entry["boot"] = boot_id
        after[entry["key"]] = entry

    key: str
    for key, old in before.items():
        gone: dict[str, Any] = {
            k: old[k] for k in (*_ALARM_FIELDS, "boot", "requires") if k in old
        }
        # Retaining an occurrence must retain its investigation and comparison
        # baseline, even while it is held or awaiting enough clear checks.
        retained = gone | {k: old[k] for k in ("evidence", "reviewed") if k in old}
        if key in hidden:
            # Hidden means positively present, so earlier failed checks and
            # absences no longer apply to this occurrence. Keep the evidence
            # and review while the collector's display limit hides its details.
            after[key] = retained
            continue
        absent: int = int(old.get("absent", 0))
        if _covered(key, checked) or (
            old.get("requires") and all(_covered(k, checked) for k in old["requires"])
        ):
            absent += 1
            if absent < clear_after:
                after[key] = {**retained, "absent": absent}
                continue
            # A clock that stepped back must not give a negative duration.
            more: dict[str, Any] = {"active_for_s": max(0, int(now - gone["since"]))}
            if boot_id and gone.get("boot") and gone["boot"] != boot_id:
                more["after_boot"] = True
            event("cleared", gone, **more)
        else:
            unchecked_since: float = old.get("unchecked_since", now)
            unchecked: int = int(old.get("unchecked", 0)) + 1
            if (
                now - unchecked_since > ALARM_HELD_EXPIRE_SEC
                and unchecked >= ALARM_HELD_EXPIRE_SNAPSHOTS
            ):
                event("expired", gone, unchecked_since=unchecked_since)
            else:
                # Unknown observations break the consecutive healthy streak.
                after[key] = {
                    **retained,
                    "unchecked_since": unchecked_since,
                    "unchecked": unchecked,
                }
    return after, events


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def observe_alarms(
    memory: dict[str, Any],
    source: str,
    items: Sequence[Any],
    checked: Sequence[str] | None,
    ts: float,
    boot_id: str | None = None,
    boot: Any = None,
    hidden: Collection[str] = (),
    log_gap: bool = True,
    unchanged: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Take in one new snapshot of one source (``ts`` is when it was taken):
    update ``memory[source]`` and return the log lines for what changed.
    ``log_gap`` is False when the tracker itself was away: that a collector's
    snapshots were not seen then says nothing about the collector."""
    cadence: float | None
    clear_after: int
    cadence, clear_after = ALARM_SOURCES[source]
    seen: dict[str, Any] | None = memory.get(source)
    events: list[dict[str, Any]] = []
    rebooted: bool = False
    if seen is not None:
        gap: float = ts - seen["ts"]
        if log_gap and gap > (3 * cadence if cadence else ALARM_TRACKER_GAP_SEC):
            # Nothing looked for this long: the box was off or a timer stopped; on
            # the server's own source, this tracker was not running.
            events.append({"event": "gap", "from": _iso(seen["ts"]), "to": _iso(ts)})
        rebooted = bool(seen.get("boot_id") and boot_id and seen["boot_id"] != boot_id)
        if rebooted and isinstance(boot, dict):
            events.append({"event": "boot", **boot})
    alarms: dict[str, dict[str, Any]]
    changes: list[dict[str, Any]]
    alarms, changes = track_alarms(
        seen["alarms"] if seen is not None else None,
        items,
        checked,
        ts,
        clear_after,
        boot_id,
        hidden,
        unchanged,
    )
    memory[source] = {"ts": ts, "boot_id": boot_id, "alarms": alarms}
    stamp: str = _iso(ts)
    return [{"timestamp": stamp, "source": source, **e} for e in events + changes]


# Read-loss stays visible for this process; a later save cannot recover lost evidence.
_alarm_io_errors: dict[str, str] = {}


def _load_alarm_memory(path: Path = ALARM_MEMORY_FILE) -> dict[str, Any]:
    """What the tracker knew when it last ran (sync). A missing or unreadable file
    is an empty memory: every current alarm is then ``initial`` again."""
    e: OSError | ValueError
    try:
        memory: Any = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _alarm_io_errors["memory_read"] = (
            f"Alarm memory could not be read; previous evidence may be lost: {e}"
        )
        core.logger.error("Alarm history: cannot read %s (%s); starting over", path, e)
        return {}

    # Only what the tracker itself could have written is taken back, entry by
    # entry: one bad value must not stop every later pass.
    def sound(key: Any, entry: Any) -> bool:
        return (
            isinstance(entry, dict)
            and entry.get("key") == key
            and isinstance(entry.get("text"), str)
            and _epoch(entry.get("since"))
            and ("absent" not in entry or isinstance(entry["absent"], int))
            and ("unchecked_since" not in entry or _epoch(entry["unchecked_since"]))
            and ("unchecked" not in entry or isinstance(entry["unchecked"], int))
            and (
                "requires" not in entry
                or isinstance(entry["requires"], list)
                and bool(entry["requires"])
                and all(isinstance(k, str) and k for k in entry["requires"])
            )
        )

    out: dict[str, Any] = {}
    source: Any
    seen: Any
    for source, seen in (memory if isinstance(memory, dict) else {}).items():
        if (
            source in ALARM_SOURCES
            and isinstance(seen, dict)
            and _epoch(seen.get("ts"))
            and isinstance(seen.get("alarms"), dict)
        ):
            out[source] = {
                "ts": seen["ts"],
                "boot_id": seen["boot_id"]
                if isinstance(seen.get("boot_id"), str)
                else None,
                "alarms": {k: a for k, a in seen["alarms"].items() if sound(k, a)},
                **(
                    {"zfs_observed_at": seen["zfs_observed_at"]}
                    if _epoch(seen.get("zfs_observed_at"))
                    else {}
                ),
            }
    if (
        not isinstance(memory, dict)
        or len(out) != len(memory)
        or any(
            len(out[source]["alarms"]) != len(memory[source]["alarms"])
            for source in out
        )
    ):
        _alarm_io_errors["memory_read"] = (
            "Invalid alarm memory entries were skipped; previous evidence may be lost"
        )
    return out


def _save_alarm_memory(memory: dict[str, Any], path: Path = ALARM_MEMORY_FILE) -> None:
    """Replace the memory file (sync): written beside it, then renamed."""
    try:
        path.parent.mkdir(exist_ok=True)
        tmp: Path = path.with_name(path.name + ".tmp")
        f: BinaryIO
        with open(tmp, "wb") as f:
            f.write(json.dumps(memory).encode())
            f.flush()
            os.fsync(
                f.fileno()
            )  # an empty file after a power cut would forget every start
        os.replace(tmp, path)
    except OSError as error:
        _alarm_io_errors["memory_write"] = str(error)
        raise
    _alarm_io_errors.pop("memory_write", None)


def _collector_alarms(snapshot: dict[str, Any]) -> tuple[list[Any], list[str]] | None:
    """A collector snapshot's (alarm_items, checked), or None when it cannot be
    tracked: no snapshot, an unreadable one, or one from a collector that gives
    its alarms no keys."""
    items: Any = snapshot.get("alarm_items")
    checked: Any = snapshot.get("checked")
    if (
        snapshot.get("schema") != 1
        or snapshot.get("status") in ("error", "missing")
        or not isinstance(items, list)
        or not _epoch(snapshot.get("ts"))
    ):
        return None
    return items, [p for p in checked if isinstance(p, str)] if isinstance(
        checked, list
    ) else []


def _append_events(events: list[dict[str, Any]], path: Path = EVENTS_FILE) -> None:
    """Append the lines of one pass in a single write (sync), so a pass is in the
    log whole or not at all."""
    if not events:
        return
    lines: bytes = b"".join(json.dumps(e).encode("utf-8") + b"\n" for e in events)
    try:
        path.parent.mkdir(exist_ok=True)
        f: BinaryIO
        with core._history_write_lock, open(path, "a+b") as f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":  # a torn line from an earlier failed write
                    lines = b"\n" + lines
            f.seek(0, os.SEEK_END)
            f.write(lines)
            f.flush()
    except OSError as error:
        _alarm_io_errors["events_write"] = str(error)
        raise
    _alarm_io_errors.pop("events_write", None)


def _server_findings_or_none() -> dict[str, Any] | None:
    """server_findings for the tracker (sync): None, logged, when it fails."""
    try:
        return server_findings()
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


async def track_alarms_once() -> None:
    await _finish_alarm_update(asyncio.create_task(_track_alarms_locked()))


async def _track_alarms_locked() -> None:
    # Retirement and observation must not overwrite each other's memory or files.
    async with _alarm_update_lock:
        await _track_alarms_once()


async def _track_alarms_once() -> None:
    """One pass: every source that has something new since the last pass.

    The memory moves on only once the pass's lines are written (in one write),
    so a log that cannot be written repeats them later instead of losing them.
    The one way to get a line twice is the server dying between that write and
    saving the memory. A source that cannot be read or makes no sense is skipped
    for this pass; the others are still followed."""
    global _alarm_memory, _alarm_memory_saved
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
    memory: dict[str, Any] = json.loads(json.dumps(_alarm_memory))
    now: float = time.time()
    # Was this tracker itself away (a restart, the server down)? Then a collector
    # whose snapshots went unseen was not necessarily away too: only the tracker's
    # own gap is logged, on its own source.
    own: dict[str, Any] | None = memory.get("dashboard")
    away: bool = own is None or now - own["ts"] > ALARM_TRACKER_GAP_SEC
    events: list[dict[str, Any]] = []
    source: str
    snapshot: dict[str, Any]
    for source, snapshot in (("state", state), ("sensors", sensors)):
        tracked: tuple[list[Any], list[str]] | None = _collector_alarms(snapshot)
        if tracked is None or memory.get(source, {}).get("ts") == snapshot["ts"]:
            continue
        hidden: Any = snapshot.get("alarm_hidden")
        try:
            events += observe_alarms(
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
            )
        except Exception:
            core.logger.exception(
                "alarm history: cannot follow the %s snapshot", source
            )
    # The server's own findings: when they cannot be read the pass goes on without
    # them (nothing of theirs is cleared), so they never cost the collectors' events.
    if hw is not None:
        try:
            capture = hw.get("zfs", {}).get("observed_at")
            previous = memory.get("dashboard", {}).get("zfs_observed_at")
            events += observe_alarms(
                memory,
                "dashboard",
                hw["alarm_items"],
                hw["checked"],
                now,
                core._BOOT_ID,
                unchanged=("zfs/",)
                if capture is not None and capture == previous
                else (),
            )
            if capture is not None:
                memory["dashboard"]["zfs_observed_at"] = capture
        except Exception:
            core.logger.exception(
                "alarm history: cannot follow the server's own findings"
            )
    await asyncio.to_thread(_append_events, events)
    collectors_moved: bool = any(
        memory.get(s, {}).get("ts") != _alarm_memory.get(s, {}).get("ts")
        for s in ("state", "sensors")
    )
    _alarm_memory = memory
    # The file also says when the tracker last ran, which is how a restart knows
    # how long it was away: so it is refreshed about once a minute regardless.
    if events or collectors_moved or now - _alarm_memory_saved >= 60:
        await asyncio.to_thread(_save_alarm_memory, memory)
        _alarm_memory_saved = now


async def alarm_tracker() -> None:
    """Background task: follow the alarms of every source for as long as the
    server runs. A pass that fails is logged and the next one tries again."""
    global _alarm_memory
    async with _alarm_update_lock:
        _alarm_memory = await asyncio.to_thread(_load_alarm_memory)
    while True:
        try:
            await track_alarms_once()
            await process_alarm_actions()
        except Exception:
            core.logger.exception("alarm history: a pass failed")
        await asyncio.sleep(ALARM_TRACK_INTERVAL)


def _read_events(
    path: Path = EVENTS_FILE,
    limit: int = EVENTS_RECENT,
    max_bytes: int = EVENTS_TAIL_BYTES,
) -> list[dict[str, Any]]:
    """The newest ``limit`` lines of the event log, oldest first (sync). Never
    raises: no file, an unreadable one or a torn line is fewer events, not an
    error."""
    try:
        f: BinaryIO
        with open(path, "rb") as f:
            size: int = f.seek(0, os.SEEK_END)
            start: int = max(0, size - max_bytes)
            f.seek(start)
            lines: list[bytes] = f.read().split(b"\n")
    except FileNotFoundError:
        return []
    except OSError as error:
        _alarm_io_errors["events_read"] = str(error)
        return []
    _alarm_io_errors.pop("events_read", None)
    if start > 0:
        lines = lines[1:]  # the read began mid-line
    events: list[dict[str, Any]] = []
    line: bytes
    for line in lines:
        try:
            event: Any = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("event"), str):
            events.append(event)
    return events[-limit:]


def _read_alarm_history(
    cutoff: float,
    now: float,
    path: Path = EVENTS_FILE,
    max_bytes: int = ALARM_HISTORY_MAX_BYTES,
) -> dict[str, Any]:
    """Read a bounded, complete-line snapshot; source clocks need not be ordered."""
    result: dict[str, Any] = {
        "cutoff": cutoff,
        "now": now,
        "events": [],
        "truncated": False,
        "skipped": 0,
    }
    try:
        with path.open("rb") as log:
            size = os.fstat(log.fileno()).st_size
            start = max(0, size - max_bytes)
            log.seek(start)
            data = log.read(size - start)
    except FileNotFoundError:
        return result
    result["truncated"] = start > 0
    if start:
        # The first bytes may be the tail of a line, never a complete event.
        _, _, data = data.partition(b"\n")
    lines = data.split(b"\n")
    if lines[-1]:
        result["skipped"] += 1  # interrupted or currently appending last line
    parsed: list[tuple[float, dict[str, Any]]] = []
    kinds = {
        "raised",
        "changed",
        "cleared",
        "retired",
        "expired",
        "reviewed",
        "reopened",
        "boot",
        "gap",
    }
    for line in lines[:-1]:
        if not line:
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("event") not in kinds:
                raise ValueError("not an alarm event")
            stamp = event.get("timestamp")
            timestamp = core._parse_since(stamp) if isinstance(stamp, str) else None
            if (
                not isinstance(timestamp, (int, float))
                or not _epoch(timestamp)
                or event.get("source") not in ALARM_SOURCES
            ):
                raise ValueError("invalid event timestamp or source")
            if event["event"] not in {"boot", "gap"} and not (
                isinstance(event.get("key"), str)
                and event["key"]
                and isinstance(event.get("text"), str)
            ):
                raise ValueError("invalid alarm identity")
            if cutoff <= timestamp <= now:
                parsed.append((timestamp, event))
        except (ValueError, TypeError, UnicodeError):
            result["skipped"] += 1
    # Python's stable sort keeps file order for equal observation times.
    parsed.sort(key=lambda pair: pair[0])
    result["events"] = [event for _, event in parsed]
    return result


@APP.get("/api/alarms/history")
async def alarm_history(hours: float = 24) -> Response:
    """Recorded hardware/host events, not a reconstructed continuous health state."""
    now = time.time()
    cutoff = now - core._clamp_hours(hours) * 3600

    def encode() -> str:
        return json.dumps(_read_alarm_history(cutoff, now))

    try:
        body = await asyncio.to_thread(encode)
    except OSError:
        core.logger.exception("Cannot read alarm history")
        return _alarm_response(503, error="Alarm history could not be read")
    return Response(content=body, media_type="application/json")


def alarm_rows(
    source: str, items: Any, memory: dict[str, Any], texts: Any = None
) -> list[dict[str, Any]]:
    """A source's current alarms as ``{source, key, text, value, since, initial}``
    rows: what it says now, with since when from the tracker's memory. ``texts``
    is the plain ``alarms`` list of a collector that gives no keys: the text is
    then all there is. Whatever is not what it should be is left out."""
    if not isinstance(items, list):
        items = [
            {"text": t}
            for t in (texts if isinstance(texts, list) else [])
            if isinstance(t, str)
        ]
    known: dict[str, Any] = memory.get(source, {}).get("alarms", {})
    rows: list[dict[str, Any]] = []
    item: Any
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        key: str | None = item["key"] if isinstance(item.get("key"), str) else None
        entry: dict[str, Any] = known.get(key, {}) if key is not None else {}
        value: Any = item.get("value")
        evidence = (
            _alarm_evidence(item.get("evidence"))
            if key and _reviewable_alarm(source, key)
            else None
        )
        rows.append(
            {
                "source": source,
                "key": key,
                "text": item["text"],
                **(
                    {"severity": item["severity"]}
                    if item.get("severity") in ("warning", "critical")
                    else {}
                ),
                "value": value if _number(value) or isinstance(value, str) else None,
                "since": entry.get("since"),
                "initial": entry.get("initial"),
                **({"evidence": evidence} if evidence else {}),
                **(
                    {"reviewed": entry["reviewed"]}
                    if _review_still_applies(entry, evidence)
                    else {}
                ),
            }
        )
    return rows


def held_rows(
    source: str, snapshot: dict[str, Any] | None, memory: dict[str, Any]
) -> list[dict[str, Any]]:
    """The alarms of a source that are absent from its newest snapshot only
    because it could not check them: still alarms as far as anyone knows. None
    when the snapshot is one the tracker does not follow (missing, or from a
    collector whose alarms it cannot read): what it remembers is then old.
    ``snapshot`` None is the server's own source, which is always followed."""
    if snapshot is not None and _collector_alarms(snapshot) is None:
        return []
    return [
        {
            "source": source,
            **{k: entry.get(k) for k in _ALARM_FIELDS if k != "severity" or k in entry},
        }
        | {"unchecked_since": entry["unchecked_since"]}
        | (
            {"reviewed": entry["reviewed"]}
            if _reviewable_alarm(source, entry.get("key", ""))
            and _review_still_applies(entry, _alarm_evidence(entry.get("evidence")))
            else {}
        )
        for entry in memory.get(source, {}).get("alarms", {}).values()
        if "unchecked_since" in entry
    ]


def with_alarm_history(
    source: str, snapshot: dict[str, Any], memory: dict[str, Any]
) -> dict[str, Any]:
    """A collector snapshot as the API serves it: each ``alarm_items`` entry gains
    ``since`` and ``initial``, and ``alarm_held`` lists what could not be
    re-checked. A snapshot the tracker does not follow is returned as it is."""
    if _collector_alarms(snapshot) is None:
        return snapshot
    rows = alarm_rows(source, snapshot["alarm_items"], memory)
    reviewed = [row for row in rows if "reviewed" in row]
    active = [row for row in rows if "reviewed" not in row]
    return {
        **snapshot,
        **({"alarms": [row["text"] for row in active]} if reviewed else {}),
        "alarm_reviewed": reviewed,
        "alarm_items": [
            {k: v for k, v in row.items() if k != "source" and v is not None}
            for row in active
        ],
        "alarm_held": [
            {k: v for k, v in row.items() if k != "source" and v is not None}
            for row in held_rows(source, snapshot, memory)
        ],
    }


def alarms_snapshot(
    now: float,
    state: dict[str, Any],
    sensors: dict[str, Any],
    dashboard: list[dict[str, Any]],
    services: dict[str, Any],
    memory: dict[str, Any],
    events: list[dict[str, Any]],
    dashboard_status: str = "ok",
) -> dict[str, Any]:
    """One presentation of current, held, reviewed and last-known evidence.

    Source loss changes presentation, not stored occurrences or action eligibility.
    """
    active: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    last_known: list[dict[str, Any]] = []
    sources = {}
    snapshots = {
        "state": state,
        "sensors": sensors,
        "dashboard": {"status": dashboard_status, "alarm_items": dashboard},
    }
    for source, snapshot in snapshots.items():
        sources[source] = {
            k: snapshot[k]
            for k in ("status", "age_sec", "expected", "detail", "path", "ts")
            if k in snapshot
        }
        rows = alarm_rows(
            source, snapshot.get("alarm_items"), memory, snapshot.get("alarms")
        )
        if snapshot.get("status") == "ok":
            active.extend(rows)
            held.extend(
                held_rows(source, None if source == "dashboard" else snapshot, memory)
            )
        else:
            # Retained evidence is useful even when the snapshot cannot be read.
            remembered = memory.get(source, {})
            known = {
                key: {"source": source, **entry}
                for key, entry in remembered.get("alarms", {}).items()
            }
            if snapshot.get("status") == "stale" or source == "dashboard":
                known.update({row.get("key") or row["text"]: row for row in rows})
            last_known.extend(
                {
                    **row,
                    "last_observed": snapshot.get("ts")
                    if snapshot.get("status") == "stale"
                    else remembered.get("ts"),
                }
                for row in known.values()
            )
    # The host's richer diagnosis supersedes the same collector finding.
    if any(
        row.get("source") == "dashboard" and row.get("key") == "gpu/driver-mismatch"
        for row in active
    ):
        active = [
            row
            for row in active
            if row.get("key") != "gpu/driver-mismatch" or row["source"] == "dashboard"
        ]
        held = [row for row in held if row.get("key") != "gpu/driver-mismatch"]
        last_known = [
            row for row in last_known if row.get("key") != "gpu/driver-mismatch"
        ]
    for target in services["targets"]:
        if target["ok"] is False:
            row = {
                "source": "services",
                "key": f"service/{target['name']}",
                "text": f"{target['name']}: down ({target['error']})",
                "value": None,
                "since": target["down_since"],
                "initial": None,
            }
            if services["stale"]:
                last_known.append({**row, "last_observed": target.get("checked")})
            else:
                active.append(row)
    sources["services"] = {
        "status": "stale" if services["stale"] else "ok",
        "targets": len(services["targets"]),
    }
    return {
        "schema": 1,
        "now": now,
        "sources": sources,
        "active": [row for row in active if "reviewed" not in row],
        "reviewed": [row for row in active if "reviewed" in row],
        "held": held,
        "last_known": last_known,
        "recent": events,
    }


@APP.get("/api/alarms")
async def alarms() -> Response:
    """Every active alarm in one list (both collector snapshots, the server's own
    fan rules and host checks, and the service checks) with since when, plus the newest lines of
    the event log. Always 200; ``sources`` says which could be read."""
    state: dict[str, Any]
    sensors: dict[str, Any]
    hw: dict[str, Any]
    events: list[dict[str, Any]]
    state, sensors, hw, events = await asyncio.gather(
        asyncio.to_thread(system._get_storage_health),
        asyncio.to_thread(
            system._get_storage_health, system.SENSORS_PATH, system.SENSORS_STALE_SEC
        ),
        asyncio.to_thread(server_findings, False),
        asyncio.to_thread(_read_events),
    )
    state["expected"], sensors["expected"] = await asyncio.gather(
        asyncio.to_thread(_collector_expected, "state", state),
        asyncio.to_thread(_collector_expected, "sensors", sensors),
    )
    now: float = time.time()
    body: dict[str, Any] = alarms_snapshot(
        now,
        state,
        sensors,
        hw["alarm_items"],
        await services.services_snapshot(now),
        _alarm_memory,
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
    body["persistence"] = {**_alarm_io_errors, **zfs.persistence_errors}
    body["sources"]["dashboard"]["status"] = hw.get("status", "ok")
    if hw.get("partial"):
        body["sources"]["dashboard"]["partial"] = True
    body["retirement"] = {
        "supported": True,
        "password_configured": core.PASSWORD_FILE.exists(),
    }
    body["review"] = dict(body["retirement"])
    for row in body["active"]:
        if row["source"] == "dashboard" and _missing_pool_name(row.get("key", "")):
            row["retirement"] = "pool"
    for row in body["last_known"]:
        if (
            row["source"] in ("state", "sensors")
            and body["sources"][row["source"]].get("expected") is False
        ):
            row["retirement"] = "collector"
    return Response(content=json.dumps(body), media_type="application/json")


def _persist_alarm_action(memory: dict[str, Any], event: dict[str, Any]) -> None:
    """Append evidence before replacing state; the caller owns the action lock."""
    _append_events([event])
    with EVENTS_FILE.open("rb") as log:
        os.fsync(log.fileno())
    _save_alarm_memory(memory)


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
) -> Response:
    global _alarm_memory, _alarm_memory_saved
    pool = _missing_pool_name(key)
    assert pool is not None
    async with _alarm_update_lock:
        entry = _alarm_memory.get("dashboard", {}).get("alarms", {}).get(key, {})
        if entry.get("since") != since:
            return _alarm_response(409, error="Alarm changed; refresh and try again")
        memory = json.loads(json.dumps(_alarm_memory))
        del memory["dashboard"]["alarms"][key]
        now = time.time()
        event = {
            "timestamp": _iso(now),
            "source": "dashboard",
            "event": "retired",
            **{field: entry[field] for field in _ALARM_FIELDS if field in entry},
            "reason": "pool_removed",
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }
        try:
            await asyncio.to_thread(_persist_pool_retirement, pool, memory, event)
        except ValueError as error:
            return _alarm_response(409, error=str(error))
        except OSError as error:
            return _alarm_response(503, error=str(error))
        _alarm_memory = memory
        _alarm_memory_saved = now
        return _alarm_response(status="retired", source="dashboard", key=key)


async def _retire_held_alarm(
    source: str,
    key: str,
    since: float,
    unchecked_since: float | None,
    note: str = "",
    action_id: str | None = None,
    removed: bool = False,
) -> Response:
    """Forget one held occurrence, never suppress future observations of its key."""
    global _alarm_memory, _alarm_memory_saved
    async with _alarm_update_lock:
        entry: dict[str, Any] = (
            _alarm_memory.get(source, {}).get("alarms", {}).get(key, {})
        )
        if (
            entry.get("since") != since
            or not removed
            and entry.get("unchecked_since") != unchecked_since
        ):
            return _alarm_response(
                409, error="Alarm changed or is no longer held; refresh and try again"
            )
        # Collectors can publish a recurring fault between tracker passes. The
        # memory lock cannot stop that external write, so also check what the API
        # currently serves. A later observation is never suppressed by retirement.
        current: dict[str, Any]
        try:
            if source == "dashboard":
                current = await asyncio.to_thread(server_findings, False)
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
            return _alarm_response(
                503, error="Could not check current alarms; refresh and try again"
            )
        hidden: Any = current.get("alarm_hidden")
        if removed and (
            source not in ("state", "sensors")
            or current.get("status") != "missing"
            or await asyncio.to_thread(_collector_expected, source, current)
        ):
            return _alarm_response(
                409, error="Collector removal is not confirmed; refresh and try again"
            )
        if (isinstance(hidden, list) and key in hidden) or any(
            isinstance(item, dict) and item.get("key") == key
            for item in (current.get("alarm_items") or [])
        ):
            return _alarm_response(
                409,
                error="The source currently reports this alarm as active; refresh and review it",
            )
        memory: dict[str, Any] = json.loads(json.dumps(_alarm_memory))
        del memory[source]["alarms"][key]
        now: float = time.time()
        event: dict[str, Any] = {
            "timestamp": _iso(now),
            "source": source,
            "event": "retired",
            **{field: entry[field] for field in _ALARM_FIELDS if field in entry},
            **(
                {"reason": "collector_removed"}
                if removed
                else {"unchecked_since": unchecked_since}
            ),
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }

        try:
            await asyncio.to_thread(_persist_alarm_action, memory, event)
        except OSError:
            core.logger.exception("Alarm retirement could not be saved")
            return _alarm_response(
                500,
                error="Could not save retirement; the alarm is still held. Retry after checking storage.",
            )
        _alarm_memory = memory
        _alarm_memory_saved = now
        return _alarm_response(status="retired", source=source, key=key)


def _alarm_response(code: int = 200, **body: Any) -> Response:
    return Response(
        content=json.dumps(body), status_code=code, media_type="application/json"
    )


async def _review_alarm(
    source: str,
    key: str,
    since: float,
    evidence: list[str],
    note: str = "",
    action_id: str | None = None,
) -> Response:
    """Review one exact set of historical evidence, never suppress a live fault."""
    global _alarm_memory, _alarm_memory_saved
    async with _alarm_update_lock:
        entry = _alarm_memory.get(source, {}).get("alarms", {}).get(key, {})
        if entry.get("since") != since or "unchecked_since" in entry:
            return _alarm_response(
                409,
                error="Alarm changed or is no longer current; refresh and try again",
            )
        try:
            current = await asyncio.to_thread(system._get_storage_health)
        except Exception:
            core.logger.exception("Cannot check current evidence before review")
            return _alarm_response(503, error="Could not check current evidence")
        if current.get("status") != "ok":
            return _alarm_response(
                409, error="Current evidence is unavailable or stale"
            )
        item = next(
            (
                item
                for item in current.get("alarm_items", [])
                if isinstance(item, dict) and item.get("key") == key
            ),
            {},
        )
        actual = _alarm_evidence(item.get("evidence"))
        if actual != evidence or _alarm_evidence(entry.get("evidence")) != evidence:
            return _alarm_response(
                409, error="Alarm evidence changed; refresh and review it again"
            )
        if _review_still_applies(entry, evidence):
            return _alarm_response(409, error="This evidence is already reviewed")
        now = time.time()
        memory = json.loads(json.dumps(_alarm_memory))
        updated = memory[source]["alarms"][key]
        updated["reviewed"] = {"timestamp": now, "note": note, "evidence": evidence}
        event = {
            "timestamp": _iso(now),
            "source": source,
            "event": "reviewed",
            **{field: entry[field] for field in _ALARM_FIELDS if field in entry},
            "evidence": evidence,
            **({"note": note} if note else {}),
            **({"action_id": action_id} if action_id else {}),
        }

        try:
            await asyncio.to_thread(_persist_alarm_action, memory, event)
        except OSError:
            core.logger.exception("Alarm review could not be saved")
            return _alarm_response(
                500, error="Could not save review; the alarm remains unreviewed"
            )
        _alarm_memory = memory
        _alarm_memory_saved = now
        return _alarm_response(status="reviewed", source=source, key=key)


async def _apply_alarm_action(
    action: str, body: Any, action_id: str | None = None
) -> Response:
    """Shared validation and actions for authenticated HTTP and trusted local files."""
    if not isinstance(body, dict):
        return _alarm_response(400, error="Expected a JSON object")
    source, key, since = body.get("source"), body.get("key"), body.get("since")
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > ALARM_NOTE_LIMIT:
        return _alarm_response(
            400, error=f"note must be a string of at most {ALARM_NOTE_LIMIT} characters"
        )
    if (
        not isinstance(source, str)
        or source not in ALARM_SOURCES
        or not isinstance(key, str)
        or not key
        or not _epoch(since)
    ):
        return _alarm_response(
            400, error="source, key and since must identify an alarm occurrence"
        )
    note = note.strip()
    if action == "retire":
        if source == "dashboard" and _missing_pool_name(key):
            return await _retire_pool_alarm(key, since, note, action_id)
        unchecked_since = body.get("unchecked_since")
        if body.get("retirement") == "collector" and source in ("state", "sensors"):
            return await _retire_held_alarm(
                source, key, since, None, note, action_id, removed=True
            )
        if not _epoch(unchecked_since):
            return _alarm_response(
                400, error="unchecked_since must identify a held alarm"
            )
        return await _retire_held_alarm(
            source, key, since, unchecked_since, note, action_id
        )
    if action == "review":
        evidence = _alarm_evidence(body.get("evidence"))
        if not _reviewable_alarm(source, key) or evidence is None:
            return _alarm_response(
                400,
                error="Only journal or SEL alarms with complete evidence can be reviewed",
            )
        return await _review_alarm(source, key, since, evidence, note, action_id)
    return _alarm_response(400, error="action must be retire or review")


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
    return await _finish_alarm_update(operation)


@APP.post("/api/alarms/retire")
async def retire_alarm(request: Request) -> Response:
    """Close an unchecked occurrence, with an optional explanation in its history."""
    return await _web_alarm_action(request, "retire")


@APP.post("/api/alarms/review")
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
        if not stat.S_ISREG(info.st_mode) or info.st_size > ALARM_ACTION_MAX_BYTES:
            raise ValueError("Action must be a regular JSON file no larger than 64 KiB")
        return json.loads(request_file.read(ALARM_ACTION_MAX_BYTES + 1))


def _write_alarm_action_result(path: Path, response: Response) -> None:
    result = {
        "action_id": path.stem,
        "status_code": response.status_code,
        **json.loads(bytes(response.body)),
    }
    destination = path.with_name(path.stem + ".result.json")
    temporary = path.with_name(f".{path.stem}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("x") as output:
            json.dump(result, output)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


async def process_alarm_actions(directory: Path = ALARM_ACTIONS_DIR) -> None:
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
            response = _alarm_response(400, error=f"Invalid action file: {error}")
        else:
            action = body.get("action") if isinstance(body, dict) else None
            response = await _finish_alarm_update(
                asyncio.create_task(
                    _apply_alarm_action(
                        action if isinstance(action, str) else "", body, path.stem
                    )
                )
            )
        await asyncio.to_thread(_write_alarm_action_result, path, response)


# The Glances plugins the UI reads, the only ones the /api proxy forwards. An
# allowlist, not a deny-list: Glances decodes and normalizes the path again, so
# any blocked view (/4/processlist, /4/all: full command lines) has encoded
# spellings (process%256cist, /api/../api/4/...) a deny-list check never sees.
GLANCES_PROXY_PLUGINS: Final[tuple[str, ...]] = (
    "cpu",
    "percpu",
    "mem",
    "memswap",
    "gpu",
    "network",
    "diskio",
    "load",
    "uptime",
    "system",
    "fs",
)


@APP.get("/api/version")
async def version() -> Response:
    """The running release and, on a git checkout, the commit it was installed from."""
    return Response(
        content=json.dumps({"version": core.VERSION, "build": core.BUILD}),
        media_type="application/json",
        headers={"Cache-Control": "no-cache"},
    )


@APP.get("/api/list-endpoints")
async def list_endpoints() -> Response:
    """Return list of all API endpoints this server implements."""
    endpoints: list[str] = [
        *(f"/4/{plugin}" for plugin in GLANCES_PROXY_PLUGINS),
        "/4/sensors",
        "/cpu-info",
        "/gpu-info",
        "/ip-info",
        "/ping",
        "/gpu-processes",
        "/disk-processes",
        "/disk-io",
        "/network-io",
        "/network-processes",
        "/processlist",
        "/history",
        "/history/settings",
        "/history/record",
        "/history/field/temps",
        "/history/field/processes",
        "/mail",
        "/storage-health",
        "/sensors",
        "/alarms",
        "/alarms/history",
        "/alarms/retire",
        "/alarms/review",
        "/services",
        "/services/history",
        "/version",
        "/list-endpoints",
    ]
    return Response(
        content=json.dumps({"endpoints": endpoints, "backend": "python"}),
        media_type="application/json",
    )


# Each feature file registers its own routes on a router. They are included
# here, above the proxy, because the proxy matches every other /api/ path.
APP.include_router(processes.router)
APP.include_router(system.router)
APP.include_router(services.router)


@APP.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy_api(path: str, request: Request) -> Response:
    """Proxy the UI's Glances plugins (GLANCES_PROXY_PLUGINS) to Glances.

    Exact match on the decoded path, so what is forwarded is one of the allowed
    literals. Everything else is 404, including Glances' raw process views
    (full command lines); /api/processlist is the sanitized route.
    """
    if not path.startswith("4/") or path[2:] not in GLANCES_PROXY_PLUGINS:
        return Response(status_code=404)
    glances_url: str = request.app.state.glances_url
    client: httpx.AsyncClient
    async with core._glances_client() as client:
        url: str = f"{glances_url}/api/{path}"
        error: httpx.RequestError
        try:
            resp: httpx.Response = await client.request(
                method=request.method,
                url=url,
                params=dict(request.query_params),
                headers={
                    key: value
                    for key, value in request.headers.items()
                    if key.lower() not in PROXY_STRIPPED_REQUEST_HEADERS
                },
                content=await request.body(),
                timeout=10.0,
            )
            response_headers: dict[str, str] = {
                key: value
                for key, value in resp.headers.items()
                if key.lower() not in HOP_BY_HOP_HEADERS
            }
            content = resp.content
            if path == "4/gpu" and request.method == "GET" and resp.status_code == 200:
                try:
                    payload = resp.json()
                    if isinstance(payload, list) and all(
                        isinstance(g, dict) for g in payload
                    ):
                        for g in payload:
                            g["measurements"] = measurements.gpu(
                                [
                                    {
                                        "index": system._glances_gpu_id(g),
                                        "name": g.get("name"),
                                        "temperature": g.get("temperature"),
                                    }
                                ],
                                core._BOOT_ID or core._MEASUREMENT_SCOPE,
                                "glances",
                            )
                        content = json.dumps(payload).encode()
                        response_headers = {
                            k: v
                            for k, v in response_headers.items()
                            if k.lower()
                            not in {"content-length", "content-encoding", "etag"}
                        }
                except ValueError:
                    pass  # preserve the upstream response if it is not valid JSON
            return Response(
                content=content,
                status_code=resp.status_code,
                headers=response_headers,
                media_type=resp.headers.get("content-type"),
            )
        except httpx.RequestError as error:
            core.logger.error("Glances API unavailable: %s", error)
            return Response(
                content=json.dumps(
                    {"error": "Glances API unavailable", "detail": str(error)}
                ),
                status_code=502,
                media_type="application/json",
            )


# ── Console text view (/text) ────────────────────────────────────────────────
# A curl-able rendering of the history file: the latest record as a snapshot
# and/or a downsampled table of recent records. "ascii" is plain 7-bit text;
# "unicode" adds block bars and sparklines.

TEXT_BAR_WIDTH: Final[int] = 20
# Default report width. The server can't see the client's terminal, so callers
# pass ?width=$COLUMNS; at TEXT_TWO_COLUMN_WIDTH or wider the default view puts
# the snapshot and the history side by side.
TEXT_WIDTH: Final[int] = 80
TEXT_MIN_WIDTH: Final[int] = 60
TEXT_TWO_COLUMN_WIDTH: Final[int] = 160
_SPARK_CHARS: Final[str] = "▁▂▃▄▅▆▇█"
_SPARK_ASCII: Final[str] = "_-#"
# The frontend's metric colours (static/style.css variables, as mapped in
# static/config.js), drawn with 24-bit ANSI escapes when colour is on.
TEXT_COLORS: Final[dict[str, str]] = {
    "cpu": "#3b82f6",  # --color-accent
    "cpu_cores": "#14b8a6",  # --color-cpu-cores
    "memory": "#059669",  # darker than the dashboard's --color-success, for contrast with ok
    "swap": "#a855f7",  # --color-swap
    "gpu": "#8b5cf6",  # --color-gpu
    "drive": "#84cc16",  # --color-read (drive usage card)
    "load": "#f59e0b",  # --color-warning (1-minute load)
    "net_in": "#06b6d4",  # --color-download
    "net_out": "#f97316",  # --color-upload
    "read": "#84cc16",  # --color-read
    "write": "#ef4444",  # --color-write
    "temp": "#f59e0b",  # --color-warning
    "ping": "#f59e0b",  # --color-ping-0
    "error": "#ef4444",  # --color-error
    "warning": "#f59e0b",  # --color-warning (the orange-card threshold)
    "ok": "#10b981",  # --color-success
    "temp_mid": "#eab308",  # --color-temp-mid
    "gpu_mem": "#ec4899",  # --color-gpu-mem
    "load_5m": "#eab308",  # --color-load-5m
    "load_15m": "#ca8a04",  # --color-load-15m
    "ping_0": "#f59e0b",  # --color-ping-0
    "ping_1": "#8b5cf6",  # --color-ping-1
    "ping_2": "#06b6d4",  # --color-ping-2
    "title": "#f0f0f0",  # --text-primary
    "muted": "#808080",
    "stat_min": "#6b7280",  # min / mean / max columns, darker for the smaller
    "stat_mean": "#a3a3a3",
}


def _ansi_256(r: int, g: int, b: int) -> int:
    """Nearest xterm-256 colour: the grey ramp for near-greys, else the 6x6x6 cube."""
    if max(r, g, b) - min(r, g, b) < 16:
        return 232 + min(23, round((r + g + b) / 3 / 255 * 23))
    return 16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5)


_ANSI_16: Final[list[tuple[int, int, int]]] = [
    (0, 0, 0),
    (205, 49, 49),
    (13, 188, 121),
    (229, 229, 16),
    (36, 114, 200),
    (188, 63, 188),
    (17, 168, 205),
    (229, 229, 229),
]


def _ansi_16(r: int, g: int, b: int) -> int:
    """Nearest of the 8 base colours (30-37), bright (90-97) when it's light."""
    i: int = min(
        range(8),
        key=lambda k: sum((a - c) ** 2 for a, c in zip((r, g, b), _ANSI_16[k])),
    )
    return (90 if max(r, g, b) > 191 else 30) + i


ColorDepth: TypeAlias = bool | Literal["24", "256", "16"]


def _paint(text: str, key: str, on: ColorDepth) -> str:
    """Colour `text` with TEXT_COLORS[key]. `on` is the colour depth: False for
    none, True or "24" for 24-bit, "256" or "16" for older terminals."""
    if not on or not text:
        return text
    h: str = TEXT_COLORS[key].lstrip("#")
    r: int
    g: int
    b: int
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    bold: str = "1;" if key == "title" else ""
    if on == "256":
        return f"\033[{bold}38;5;{_ansi_256(r, g, b)}m{text}\033[0m"
    if on == "16":
        return f"\033[{bold}{_ansi_16(r, g, b)}m{text}\033[0m"
    return f"\033[{bold}38;2;{r};{g};{b}m{text}\033[0m"


def _fmt(value: object, spec: str = ".1f", none: str = "-") -> str:
    v: float | None = core._num(value)
    return none if v is None else format(v, spec)


def _bar(
    percent: object,
    unicode: bool,
    key: str = "cpu",
    color: ColorDepth = False,
    width: int = TEXT_BAR_WIDTH,
) -> str:
    p: float | None = core._num(percent)
    filled: int = 0 if p is None else round(max(0.0, min(p, 100.0)) / 100 * width)
    if unicode:
        return _paint("█" * filled, key, color) + _paint(
            "░" * (width - filled), "muted", color
        )
    return "[" + _paint("#" * filled, key, color) + " " * (width - filled) + "]"


def _range_bar(
    lo: object,
    mid: object,
    hi: object,
    unicode: bool,
    key: str,
    color: ColorDepth,
    width: int = TEXT_BAR_WIDTH,
) -> str:
    """A 0-100 track with min..max filled and the median marked."""
    vals: list[float] = [
        v for v in (core._num(lo), core._num(mid), core._num(hi)) if v is not None
    ]
    if len(vals) < 3:
        return _bar(None, unicode, key, color, width)
    a: int
    m: int
    b: int
    a, m, b = (round(max(0.0, min(v, 100.0)) / 100 * (width - 1)) for v in vals)
    track: str
    span: str
    mark: str
    track, span, mark = ("░", "▬", "◆") if unicode else (" ", "-", "|")
    cells: list[str] = []
    i: int
    for i in range(width):
        if i == m:
            cells.append(_paint(mark, key, color))
        elif a <= i <= b:
            cells.append(_paint(span, key, color))
        else:
            cells.append(_paint(track, "muted", color))
    body: str = "".join(cells)
    return body if unicode else f"[{body}]"


def _sparkline(
    values: list[float | None],
    chars: str = _SPARK_CHARS,
    lo: float | None = None,
    hi: float | None = None,
) -> str:
    """One character per value on the scale lo..hi (default: the data's own
    min..max); values outside it are clamped."""
    nums: list[float] = [v for v in values if v is not None]
    if not nums:
        return ""
    lo = min(nums) if lo is None else lo
    hi = max(nums) if hi is None else hi
    span: float = (hi - lo) or 1.0
    top: int = len(chars) - 1
    return "".join(
        " " if v is None else chars[round(max(0.0, min(1.0, (v - lo) / span)) * top)]
        for v in values
    )


class _HistRow(NamedTuple):
    """One history metric: its sparkline row, table column and stats."""

    slot: str  # the _render_latest line it sits beside in two-column mode
    name: str
    values: list[float | None]  # per record (the record's average)
    spec: str  # number format
    key: str  # TEXT_COLORS key
    threshold: object  # orange-card threshold, or None
    scale: Literal["pct", "zero", "load", "temp"]
    lows: list[float | None] | None = None  # per-record burst minimum, when kept
    peaks: list[float | None] | None = None  # per-record burst maximum, when kept

    def bounds(self: _HistRow) -> tuple[float, float]:
        """The sparkline scale: fixed for percentages, from 0 for rates, so a
        72-74% memory wobble doesn't fill the whole height."""
        # Scale to the averages actually drawn, not burst peaks: one 60 MB/s
        # spike would otherwise flatten every other column.
        top: float = max([v for v in self.values if v is not None], default=0.0)
        if self.scale == "pct":
            return 0.0, 100.0
        if self.scale == "load":
            return 0.0, max(float(os.cpu_count() or 1), top)
        if self.scale == "temp":
            thr: float = _default_temp_limit(self.threshold)
            return min(20.0, thr - 10), max(thr + 10, top)
        return 0.0, max(top, 1.0)


def _time_buckets(
    times: list[float | None],
    values: list[float | None],
    start: float,
    end: float,
    width: int,
    hold: float,
) -> list[float | None]:
    """Values on a real time axis: `width` equal slices of [start, end], each the
    mean of the records inside it. An empty slice repeats the last earlier record
    when that record is at most `hold` seconds old (records are sparser than
    columns), and stays blank across real gaps (box off, recorder down)."""
    span: float = (end - start) / width or 1.0
    sums: list[float] = [0.0] * width
    counts: list[int] = [0] * width
    t: float | None
    v: float | None
    for t, v in zip(times, values):
        if t is None or v is None or not start <= t <= end:
            continue
        b: int = min(width - 1, int((t - start) / span))
        sums[b] += v
        counts[b] += 1
    out: list[float | None] = []
    last_v: float | None = None
    last_t: float = -math.inf
    for b in range(width):
        if counts[b]:
            last_v = sums[b] / counts[b]
            last_t = start + (b + 1) * span
            out.append(last_v)
        elif last_v is not None and start + b * span - last_t <= hold:
            out.append(last_v)
        else:
            out.append(None)
    return out


def _temps_of(record: dict[str, Any]) -> list[float]:
    return [
        v
        for v in (core._num(t) for t in (record.get("temps") or {}).values())
        if v is not None
    ]


def _record_time(record: dict[str, Any]) -> datetime | None:
    try:
        ts: str = str(record.get("timestamp", "")).replace("Z", "+00:00")
        return datetime.fromisoformat(ts).astimezone()
    except ValueError:
        return None


def _age(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "?"
    sec: int = max(0, int((now - then).total_seconds()))
    if sec < 120:
        return f"{sec}s ago"
    if sec < 7200:
        return f"{sec // 60}m ago"
    return f"{sec / 3600:.1f}h ago"


def _get(record: dict[str, Any], *path: str) -> Any:
    cur: Any = record
    key: str
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _gpu_field(record: dict[str, Any], i: int, field: str) -> Any:
    gpus: list[dict[str, Any]] = record.get("gpus") or []
    return gpus[i].get(field) if i < len(gpus) and isinstance(gpus[i], dict) else None


def _section(
    name: str,
    unicode: bool,
    color: ColorDepth,
    extra: str = "",
    width: int = TEXT_WIDTH,
) -> str:
    dash: str = "─" if unicode else "-"
    head: str = f"{dash * 2} {_paint(name, 'title', color)} "
    tail: str = f" {extra}" if extra else ""
    pad: int = max(2, width - len(name) - 4 - len(_strip_ansi(tail)))
    return head + _paint(dash * pad, "muted", color) + tail


def _strip_ansi(text: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", text)


def _level(value: object, threshold: object, key: str) -> str:
    """The value's own colour, or the warning colour at/over the card threshold."""
    v: float | None
    t: float | None
    v, t = core._num(value), core._num(threshold)
    return "warning" if v is not None and t is not None and v >= t else key


# config.json sensor_hide, read at startup like the other sensor keys.
_SENSOR_HIDE = _sensor_hide_patterns()


def _default_temp_limit(value: object) -> float:
    limit = core._num(value)
    return 60.0 if limit is None else limit


def _record_temp_limit(record: dict[str, Any], key: str, default: float) -> float:
    meta = record.get("sensor_meta", {}).get("temps", {}).get(key, {})
    for name in (key, meta.get("selector"), meta.get("label")):
        if not name:
            continue
        for candidate in (name, core.TEMP_LABELS.get(name)):
            if candidate in core.TEMP_THRESHOLDS:
                return float(core.TEMP_THRESHOLDS[candidate])
    warning = core._num(meta.get("warning"))
    return default if warning is None else warning


def _worst_temp(record: dict[str, Any], threshold: object) -> float | None:
    """Most severe reading against its own identity/label limit, on global scale."""
    base = _default_temp_limit(threshold)
    shifted = [
        v - (_record_temp_limit(record, key, base) - base)
        for key, value in (record.get("temps") or {}).items()
        if (v := core._num(value)) is not None
    ]
    return max(shifted) if shifted else None


def _temp_key(value: object, threshold: object) -> str:
    v: float | None
    t: float
    v, t = core._num(value), _default_temp_limit(threshold)
    if v is None:
        return "muted"
    return "ok" if v < t - 10 else "temp_mid" if v < t else "error"


def _render_latest(
    record: dict[str, Any],
    unicode: bool,
    now: datetime,
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    width: int = TEXT_WIDTH,
    services: Sequence[dict[str, Any]] | None = None,
) -> list[tuple[str, str]]:
    """Snapshot lines as (slot, line). The slot names the history sparkline that
    belongs beside the line in two-column mode ("" for none). ``services`` is
    services_snapshot()'s targets list: it is live state, not part of a record."""
    th: dict[str, Any] = thresholds or {}
    lines: list[tuple[str, str]] = []

    def add(line: str, slot: str = "") -> None:
        lines.append((slot, line))

    def sec(name: str, extra: str = "") -> str:
        return _section(name, unicode, color, extra, width)

    then: datetime | None = _record_time(record)
    when: str = then.strftime("%Y-%m-%d %H:%M:%S %Z") if then else "?"
    deg: str = "°C" if unicode else " C"
    add(
        sec("Snapshot", f"{when} " + _paint(f"({_age(then, now)})", "muted", color)),
        "@header",
    )

    def row(
        label: str,
        percent: object,
        detail: str,
        key: str,
        thr: object = None,
        slot: str = "",
    ) -> None:
        pct: str = _paint(f"{_fmt(percent):>5}%", _level(percent, thr, key), color)
        add(
            _paint(f"{label:<10}", key, color)
            + f" {_bar(percent, unicode, key, color)} {pct}  {detail}",
            slot,
        )

    def gb(m: dict[str, Any], used: str = "used_gb", total: str = "total_gb") -> str:
        return _paint(f"{_fmt(m.get(used))} / {_fmt(m.get(total))} GB", "muted", color)

    cpu: Any = record.get("cpu") or {}
    burst: float = core._num(record.get("duration_sec")) or 0
    row(
        "CPU",
        cpu.get("avg"),
        _paint(f"max {_fmt(cpu.get('max'))}%", "muted", color) if burst else "",
        "cpu",
        th.get("cpu_percent"),
        "cpu",
    )
    spread: Any = record.get("cpu_cores") or {}
    if spread:
        lo: Any
        med: Any
        hi: Any
        lo, med, hi = (spread.get(k) for k in ("min", "median", "max"))
        add(
            _paint(f"{'  cores':<10}", "cpu_cores", color)
            + f" {_range_bar(lo, med, hi, unicode, 'cpu_cores', color)} "
            + _paint(f"{_fmt(med):>5}%", "cpu_cores", color)
            + _paint(f"  median, range {_fmt(lo)}-{_fmt(hi)}%", "muted", color),
            "cpu_cores",
        )

    load: Any = record.get("load") or {}
    cores: int = os.cpu_count() or 1
    load1: float | None = core._num(load.get("min1"))
    load_pct: None | float = None if load1 is None else 100 * load1 / cores
    row(
        "Load",
        load_pct,
        "  ".join(
            _paint(f"{label} {_fmt(load.get(k), '.2f')}", key, color)
            for label, k, key in (
                ("1m", "min1", "load"),
                ("5m", "min5", "load_5m"),
                ("15m", "min15", "load_15m"),
            )
        )
        + _paint(f"  / {cores} cores", "muted", color),
        "load",
        slot="load",
    )
    key: str
    label: str
    for key, label in (("memory", "Memory"), ("swap", "Swap")):
        m: Any = record.get(key) or {}
        row(label, m.get("percent"), gb(m), key, th.get(f"{key}_percent"), key)

    temps: Any = record.get("temps") or {}
    gpus: list[dict[str, Any]] = record.get("gpus") or []
    if gpus:
        add(sec("GPUs"))
    i: int
    gpu: dict[str, Any]
    for i, gpu in enumerate(gpus):
        idx: Any = gpu.get("index")
        temp_key = next(
            (
                key
                for key, meta in record.get("sensor_meta", {}).get("temps", {}).items()
                if meta.get("kind") == "gpu_core" and meta.get("gpu_index") == idx
            ),
            f"GPU {idx}",
        )
        t: Any = temps.get(temp_key)
        temp: str = (
            ""
            if t is None
            else _paint(
                f"{_fmt(t, '.0f')}{deg}",
                _temp_key(
                    t,
                    _record_temp_limit(
                        record, temp_key, _default_temp_limit(th.get("temp_celsius"))
                    ),
                ),
                color,
            )
        )
        row(
            f"GPU {idx}",
            gpu.get("util_percent"),
            temp,
            "gpu",
            th.get("gpu_util_percent"),
            f"gpu{i}",
        )
        row(
            "  memory",
            gpu.get("mem_percent"),
            gb(gpu, "mem_used_gb", "mem_total_gb"),
            "gpu_mem",
            th.get("gpu_memory_percent"),
            f"gmem{i}",
        )

    if record.get("power"):
        power = record["power"]
        meta = record.get("sensor_meta", {}).get("power", {})
        total_key = record.get("power_total")
        if record.get("sensor_schema") != 1 and not total_key:
            total_key = next(
                (k for k in power if measurements.TOTAL_NAME.fullmatch(k)), None
            )
        total = core._num(power.get(total_key))
        add(sec("Power"))
        add(
            f"{'Measured' if record.get('sensor_schema') == 1 else 'Legacy'} total: {_fmt(total, '.0f') + ' W' if total is not None else 'unavailable'}; readings may overlap"
        )
        for identity, watts in power.items():
            descriptor = meta.get(identity, {})
            label = descriptor.get("label", identity)
            display = next(
                (
                    core.TEMP_LABELS[name]
                    for name in (identity, descriptor.get("selector"), label)
                    if name in core.TEMP_LABELS
                ),
                label,
            )
            source = descriptor.get("source", "legacy")
            add(f"  {display} ({source}): {_fmt(watts, '.0f')} W")

    add(sec("I/O"))
    up: str
    down: str
    up, down = ("↑", "↓") if unicode else ("^", "v")
    net_thr: Any
    io_thr: Any
    net_thr, io_thr = th.get("network_mbps"), th.get("disk_io_mbps")
    io: list[tuple[str, str, str, Any, str, Any]] = [
        (
            "Network",
            down,
            "in",
            _get(record, "network", "in_mbps", "avg"),
            "net_in",
            net_thr,
        ),
        (
            "Network",
            up,
            "out",
            _get(record, "network", "out_mbps", "avg"),
            "net_out",
            net_thr,
        ),
        (
            "Disk I/O",
            up,
            "read",
            _get(record, "disk_io", "read_mbps", "avg"),
            "read",
            io_thr,
        ),
        (
            "Disk I/O",
            down,
            "write",
            _get(record, "disk_io", "write_mbps", "avg"),
            "write",
            io_thr,
        ),
    ]

    def io_cell(arrow: str, name: str, v: object, k: str, thr: object) -> str:
        return _paint(f"{arrow} {name:<5}", k, color) + _paint(
            f"{_fmt(v, '.2f'):>8}", _level(v, thr, k), color
        )

    pair: list[tuple[str, str, str, Any, str, Any]]
    for pair in (io[:2], io[2:]):
        add(
            _paint(f"{pair[0][0]:<10}", pair[0][4], color)
            + " "
            + "    ".join(io_cell(*c[1:]) for c in pair)
            + _paint("  MB/s", "muted", color),
            pair[0][4],
        )

    pings: list[tuple[str, dict[str, Any]]] = [
        (t, p) for t, p in (record.get("ping") or {}).items() if isinstance(p, dict)
    ]
    cells: list[str] = []
    target: Any
    p: dict[str, Any]
    for i, (target, p) in enumerate(pings):
        key = f"ping_{i % 3}"
        avg: float | None
        loss: float
        avg, loss = core._num(p.get("avg")), core._num(p.get("loss")) or 0.0
        # Target's colour on the marker, the address muted, the measurement in
        # the target's colour (orange over the threshold), so they read apart.
        dot: str = (
            _paint("●" if unicode else "*", key, color)
            + " "
            + _paint(target, "muted", color)
            + " "
        )
        if avg is None:
            cells.append(dot + _paint("DOWN", "error", color))
            continue
        cell: str = dot + _paint(
            f"{avg:.1f} ms", _level(avg, th.get("ping_ms"), key), color
        )
        if loss > 0:
            cell += _paint(f" {loss * 100:.0f}% loss", "warning", color)
        cells.append(cell)
    if cells:
        add(
            _paint(f"{'Ping':<10}", "ping", color) + " " + "   ".join(cells),
            f"ping:{pings[0][0]}",
        )

    # Services: up or down at the last check and the 24 h uptime, wrapped to
    # the width (names are free text and there may be many).
    service_cells: list[str] = []
    service: dict[str, Any]
    for service in services or []:
        ok: Any = service.get("ok")
        day: dict[str, Any] = (service.get("uptime") or {}).get("24") or {}
        state: str = (
            _paint("?", "muted", color)
            if ok is None
            else _paint("UP", "ok", color)
            if ok
            else _paint("DOWN", "error", color)
        )
        share: str = (
            f" {100 * day['up'] / day['checks']:.1f}%" if day.get("checks") else ""
        )
        service_cells.append(
            _paint(
                "●" if unicode else "*",
                # Not checked yet or stale is unknown, not down.
                "muted" if ok is None else "ok" if ok else "error",
                color,
            )
            + " "
            + _paint(str(service.get("name")), "muted", color)
            + " "
            + state
            + _paint(share, "muted", color)
        )
    service_line: str = _paint(f"{'Services':<10}", "ok", color)
    on_line: int = 0
    for cell in service_cells:
        if on_line and len(_strip_ansi(service_line + cell)) + 3 > width:
            add(service_line)
            service_line, on_line = " " * 10, 0
        service_line += (" " if not on_line else "   ") + cell
        on_line += 1
    if on_line:
        add(service_line)

    readings: list[float] = _temps_of(record)
    if readings:
        add(sec(f"Temperatures ({deg.strip()})", f"{len(readings)} sensors"))
        thr: Any = th.get("temp_celsius")
        # "max" takes its colour from the sensor nearest its own limit
        # (temp_thresholds), which need not be the hottest one.
        add(
            "   ".join(
                _paint(f"{label} ", "muted", color)
                + _paint(
                    f"{value:>3.0f}",
                    _temp_key(
                        _worst_temp(record, thr) if label == "max" else value, thr
                    ),
                    color,
                )
                for label, value in (
                    ("min", min(readings)),
                    ("median", statistics.median(readings)),
                    ("mean", statistics.fmean(readings)),
                    ("max", max(readings)),
                )
            ),
            "maxt",
        )

    drives: list[dict[str, Any]] = _history_view(record).get("drives") or []
    if drives:
        add(sec("Drives"))
    d: Any
    for d in drives:
        mount: str = str(d.get("mount", "?"))
        row(
            mount
            if len(mount) <= 10
            else "…" + mount[-9:]
            if unicode
            else ".." + mount[-8:],
            d.get("percent"),
            gb(d),
            "drive",
            th.get("disk_percent"),
        )
    return lines


TEXT_STATS_WIDTH: Final[int] = 23  # "    min    mean     max"
TEXT_AUTO_HOURS: Final[tuple[float, float]] = (1.0, 3.0)


def _text_layout(width: int, view: str, unicode: bool) -> tuple[int, bool, int]:
    """(width, two-column?, column width) for a requested report width."""
    width = max(TEXT_MIN_WIDTH, width)
    two_col: bool = view == "both" and unicode and width >= TEXT_TWO_COLUMN_WIDTH
    return width, two_col, (width - 3) // 2 if two_col else width


def _spark_field_width(col_w: int) -> int:
    return max(10, col_w - 8 - 2 - TEXT_STATS_WIDTH)


def auto_history_hours(
    width: int, view: str, unicode: bool, record_interval: float
) -> float:
    """Default window: as many records as the sparklines have columns, so each
    column is about one record, kept between 1 and 3 hours."""
    col_w: int
    _, _, col_w = _text_layout(width, view, unicode)
    span: float = _spark_field_width(col_w) * max(1.0, record_interval) / 3600
    lo: float
    hi: float
    lo, hi = TEXT_AUTO_HOURS
    return round(min(hi, max(lo, span)), 2)


def _render_history(
    records: list[dict[str, Any]],
    unicode: bool,
    hours: float,
    rows: int,
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    table: bool = False,
    width: int = TEXT_WIDTH,
    now: datetime | None = None,
    sparks: bool = True,
) -> tuple[str, list[tuple[str, str]], list[str], list[str]]:
    """(section header, sparkline rows as (slot, line), footer, table lines).

    Rows follow the snapshot's order; slots match _render_latest's so two-column
    mode can pair each row with its snapshot line. The footer is the time axis
    and legend. sparks=False leaves out the sparklines and axis (a requested
    table that wouldn't fit otherwise takes their place).
    """
    th: dict[str, Any] = thresholds or {}
    labels: str = f"{'min':>7} {'mean':>7} {'max':>7}"
    header: str = _section(
        f"History, last {hours:g}h ({len(records)} records)",
        unicode,
        color,
        _paint(labels, "muted", color),
        width,
    )
    if not records:
        return header, [], [_paint("No history records yet.", "muted", color)], []
    n_gpus: int = max((len(r.get("gpus") or []) for r in records), default=0)

    def series(fn: Callable[[dict[str, Any]], object]) -> list[float | None]:
        return [core._num(fn(r)) for r in records]

    def avg_min_max(*path: str) -> dict[str, list[float | None]]:
        return {
            "values": series(lambda r: _get(r, *path, "avg")),
            "lows": series(lambda r: _get(r, *path, "min")),
            "peaks": series(lambda r: _get(r, *path, "max")),
        }

    columns: list[_HistRow] = [
        _HistRow(
            "cpu",
            "CPU%",
            spec=".1f",
            key="cpu",
            threshold=th.get("cpu_percent"),
            scale="pct",
            **avg_min_max("cpu"),
        ),
        _HistRow(
            "cpu_cores",
            "Cores",
            series(lambda r: _get(r, "cpu_cores", "median")),
            ".1f",
            "cpu_cores",
            None,
            "pct",
        ),
        _HistRow(
            "load",
            "Load1",
            series(lambda r: _get(r, "load", "min1")),
            ".2f",
            "load",
            None,
            "load",
        ),
        _HistRow(
            "memory",
            "Mem%",
            series(lambda r: _get(r, "memory", "percent")),
            ".1f",
            "memory",
            th.get("memory_percent"),
            "pct",
        ),
        _HistRow(
            "swap",
            "Swap%",
            series(lambda r: _get(r, "swap", "percent")),
            ".1f",
            "swap",
            th.get("swap_percent"),
            "pct",
        ),
    ]
    i: int
    for i in range(n_gpus):
        columns.append(
            _HistRow(
                f"gpu{i}",
                f"GPU{i}%",
                series(lambda r, i=i: _gpu_field(r, i, "util_percent")),
                ".0f",
                "gpu",
                th.get("gpu_util_percent"),
                "pct",
            )
        )
        columns.append(
            _HistRow(
                f"gmem{i}",
                f"GMem{i}",
                series(lambda r, i=i: _gpu_field(r, i, "mem_percent")),
                ".0f",
                "gpu_mem",
                th.get("gpu_memory_percent"),
                "pct",
            )
        )
    slot: str
    name: str
    path: tuple[str, str]
    key: str
    thr: Any
    for slot, name, path, key, thr in (
        ("net_in", "NetIn", ("network", "in_mbps"), "net_in", th.get("network_mbps")),
        (
            "net_out",
            "NetOut",
            ("network", "out_mbps"),
            "net_out",
            th.get("network_mbps"),
        ),
        ("read", "DiskR", ("disk_io", "read_mbps"), "read", th.get("disk_io_mbps")),
        ("write", "DiskW", ("disk_io", "write_mbps"), "write", th.get("disk_io_mbps")),
    ):
        columns.append(
            _HistRow(
                slot,
                name,
                spec=".2f",
                key=key,
                threshold=thr,
                scale="zero",
                **avg_min_max(*path),
            )
        )
    # The hottest sensor in each record.
    columns.append(
        _HistRow(
            "maxt",
            "MaxT",
            [max(t) if t else None for t in map(_temps_of, records)],
            ".0f",
            "temp",
            th.get("temp_celsius"),
            "temp",
        )
    )

    # Sparkline field fills the width so the stats line up under the header labels.
    field_w: int = _spark_field_width(width)
    spark_w: int = field_w
    # Real time axis: the window ends now and spans `hours`.
    end_dt: datetime = now or datetime.now(timezone.utc).astimezone()
    end: float = end_dt.timestamp()
    start: float = end - hours * 3600
    rec_times: list[float | None] = [
        t.timestamp() if t else None for t in map(_record_time, records)
    ]
    # Hold a value across empty columns for up to 1.5 record intervals.
    interval: float = getattr(
        APP.state, "history_record_interval", core.DEFAULT_HISTORY_RECORD_INTERVAL
    )
    hold: float = 1.5 * max(float(interval), (end - start) / spark_w)
    chars: str = _SPARK_CHARS if unicode else _SPARK_ASCII
    spark_rows: list[tuple[str, str]] = []
    row: _HistRow
    for row in columns:
        vals: list[float | None]
        spec: str
        slot, name, vals, spec, key, thr = row[:6]
        nums: list[float] = [v for v in vals if v is not None]
        # min / max come from the bursts' own extremes when records keep them,
        # so a short spike shows in "max" even though the average hides it.
        lows: list[float] = [v for v in (row.lows or []) if v is not None] or nums
        peaks: list[float] = [v for v in (row.peaks or []) if v is not None] or nums

        def cell(v: float, shade: str) -> str:
            return _paint(f"{format(v, spec):>7}", _level(v, thr, shade), color)

        stats: str = (
            " ".join(
                cell(v, shade)
                for v, shade in (
                    (min(lows), "stat_min"),
                    (sum(nums) / len(nums), "stat_mean"),
                    (max(peaks), "title"),
                )
            )
            if nums
            else _paint(f"{'no data':>{TEXT_STATS_WIDTH}}", "muted", color)
        )
        spark: str = _paint(
            f"{_sparkline(_time_buckets(rec_times, vals, start, end, spark_w, hold), chars, *row.bounds()):<{field_w}}",
            key,
            color,
        )
        spark_rows.append(
            (slot, f"{_paint(f'{name:<7}', key, color)} {spark}  {stats}")
        )

    # Time axis under the sparklines: window start, middle and end (now).
    fmt: str = "%m-%d %H:%M" if hours > 20 else "%H:%M"

    def label(ts: float) -> str:
        # Resolve local time at each tick: end_dt's fixed offset may be on the
        # other side of a DST transition, unlike the record timestamps below.
        return datetime.fromtimestamp(ts).strftime(fmt)

    if spark_w >= 3:
        rule: str = (
            ("└" + "─" * (spark_w - 2) + "┘")
            if unicode
            else ("+" + "-" * (spark_w - 2) + "+")
        )
    else:
        rule = ("─" if unicode else "-") * spark_w
    first: str
    last: str
    first, last = label(start), label(end)
    ticks: str = first + last.rjust(max(0, spark_w - len(first)))
    mid: str = label((start + end) / 2)
    if spark_w >= len(first) + len(mid) + len(last) + 4:
        at: int = spark_w // 2 - len(mid) // 2
        ticks = ticks[:at] + mid + ticks[at + len(mid) :]
        # A tick on the rule over the middle label's centre.
        centre: int = at + len(mid) // 2
        rule = rule[:centre] + ("┬" if unicode else "+") + rule[centre + 1 :]
    deg: str = "°C" if unicode else "C"
    legend: str = _paint(
        f"Blank = no records. Net/Disk MB/s, MaxT = hottest sensor {deg}.",
        "muted",
        color,
    )
    foot: list[str] = [
        " " * 8 + _paint(rule, "muted", color),
        " " * 8 + _paint(ticks, "muted", color),
        legend,
    ]
    if not sparks:
        spark_rows, foot = [], [legend]
    if not table:
        return header, spark_rows, foot, []

    # Evenly sample at most `rows` records, always including the newest.
    count: int = len(records)
    shown: int = min(rows, count)
    picks: list[int] = (
        [count - 1]
        if shown == 1
        else [round(k * (count - 1) / (shown - 1)) for k in range(shown)]
    )
    sep: str = " │ " if unicode else " | "
    table_w: int = 14 + len(sep) + 7 * len(columns) - 1
    tail: list[str] = [""] if sparks else []
    tail.append(
        f"{'Time':<14}"
        + sep
        + " ".join(_paint(f"{c.name[:6]:>6}", c.key, color) for c in columns)
    )
    tail.append(("─" if unicode else "-") * table_w)
    idx: int
    for idx in picks:
        t: datetime | None = _record_time(records[idx])
        stamp: str = t.strftime("%m-%d %H:%M:%S") if t else "?"
        cells: str = " ".join(
            _paint(f"{_fmt(c.values[idx], c.spec):>6}", "warning", color)
            if _level(c.values[idx], c.threshold, "") == "warning"
            else f"{_fmt(c.values[idx], c.spec):>6}"
            for c in columns
        )
        tail.append(
            _paint(f"{stamp:<14}", "muted", color) + _paint(sep, "muted", color) + cells
        )
    return header, spark_rows, foot, tail


def render_text(
    records: list[dict[str, Any]],
    *,
    style: str = "unicode",
    view: str = "both",
    hours: float = 1,
    rows: int = 24,
    title: str = "",
    color: ColorDepth = False,
    thresholds: dict[str, Any] | None = None,
    table: bool = False,
    live: dict[str, Any] | None = None,
    width: int = TEXT_WIDTH,
    now: datetime | None = None,
    sparks: bool = True,
    services: Sequence[dict[str, Any]] | None = None,
) -> str:
    """Render history records as a console report (pure; unit-tested).

    The snapshot is `live` (a fresh sample) when given, else the newest record.
    """
    unicode: bool = style == "unicode"
    now = now or datetime.now(timezone.utc).astimezone()
    heading: str = title or socket.gethostname()
    host: str = socket.gethostname()
    sub: str = "" if heading == host else (f"· {host}" if unicode else f"- {host}")
    # The header must fit the actual terminal even when metric layouts need
    # their minimum width. Reserve the help link before shortening the title.
    header_width: int = max(10, width)
    two_col: bool
    col_w: int
    width, two_col, col_w = _text_layout(width, view, unicode)
    span: int = header_width - 2 if unicode else header_width
    hint: str = "options and API: /help " if span >= 40 else "/help "
    title_budget: int = span - len(hint) - 2
    if len(heading) + 1 + len(sub) > title_budget:
        sub = ""
    inner: str = _paint(" " + heading[:title_budget], "title", color)
    if sub:
        inner += _paint(" " + sub, "muted", color)
    fill: int = span - len(_strip_ansi(inner)) - len(hint)
    if unicode:
        out: list[str] = [
            _paint("╭" + "─" * span + "╮", "cpu", color),
            _paint("│", "cpu", color)
            + inner
            + " " * fill
            + _paint(hint, "muted", color)
            + _paint("│", "cpu", color),
            _paint("╰" + "─" * span + "╯", "cpu", color),
        ]
    else:
        out = [
            "=" * header_width,
            inner + " " * fill + _paint(hint, "muted", color),
            "=" * header_width,
        ]
    left: list[tuple[str, str]] = []
    if view in ("latest", "both"):
        if live or records:
            left = _render_latest(
                live or records[-1], unicode, now, color, thresholds, col_w, services
            )
        else:
            left = [("", "No data yet.")]
    hist: tuple[str, list[tuple[str, str]], list[str], list[str]] | None = None
    if view in ("history", "both"):
        hist = _render_history(
            records, unicode, hours, rows, color, thresholds, table, col_w, now, sparks
        )

    if two_col and hist:
        # Snapshot on the left, history on the right. Each history row goes
        # beside the snapshot line with its slot when that line is still ahead,
        # else on the next free line; the axis and legend follow.
        header: str
        spark_rows: list[tuple[str, str]]
        foot: list[str]
        table_lines: list[str]
        header, spark_rows, foot, table_lines = hist
        index: dict[str, int] = {slot: i for i, (slot, _) in enumerate(left) if slot}
        right: list[str] = [header] + [""] * (len(left) - 1)
        pos: int = 1
        slot: str
        line: str
        for slot, line in spark_rows + [("", t) for t in foot]:
            at: int = index.get(slot, -1)
            at = at if at >= pos else pos
            while at < len(right) and right[at]:
                at += 1
            if at >= len(right):
                right += [""] * (at - len(right) + 1)
            right[at] = line
            pos = at + 1
        extra: list[str] = right[len(left) :]
        rows_left: list[str] = [line for _, line in left] + [""] * len(extra)
        a: str
        b: str
        for a, b in zip(rows_left, right):
            out.append(a + " " * max(0, col_w - len(_strip_ansi(a))) + "   " + b)
        out += table_lines  # the optional table, full width below
    else:
        out += [line for _, line in left]
        if left and hist:
            out.append("")
        if hist:
            header, spark_rows, foot, table_lines = hist
            out += [header] + [line for _, line in spark_rows] + foot + table_lines
    return "\n".join(out) + "\n"


TEXT_USAGE: Final[str] = (
    "usage: /text?view=latest|history|both&style=unicode|ascii|simple&color=auto|on|off"
    "&hours=N&width=80&height=N&live=0|1&table=0|1&rows=24  (see /help)\n"
)

HELP_TEXT: Final[str] = """\
Horatio <version>: system monitor for this machine. Plain-text help, for people and agents.

QUICK START
  curl "http://<host>:8080/text?width=$COLUMNS"   # colour report: live snapshot + history
  curl http://<host>:8080/text?style=simple      # plain ASCII, no colour (best for agents/logs)
  curl -fsS http://<host>:8080/tui.py | python3 -   # live, auto-updating view
  python3 python/tui.py                          # the same, from a horatio checkout on the box

LIVE VIEW (tui.py)
  Standard library only (Python 3.8+, Linux/macOS). Detects terminal size,
  colour depth (NO_COLOR, FORCE_COLOR, COLORTERM, TERM) and UTF-8, and redraws
  every 2 s (--interval). Keys, listed at the bottom: q quit, r refresh,
  v cycle view, t table, +/- history window. --color on|256|16|off and --style override the
  detection; --once prints a single frame. Piping from curl runs whatever the
  server sends: fine on your own network. Otherwise download, read, then run:
    curl -fsS -o tui.py http://<host>:8080/tui.py && python3 tui.py
  From a horatio checkout: python3 python/tui.py on the box itself (finds the local
  server), or python3 python/tui.py http://<host>:8080 (or set HORATIO_URL).

/text  console report built from the history file
  view   both (default) | latest | history
         latest  = a live snapshot, sampled when you request it
         history = per-metric sparklines (incl. max temperature) over the window
  style  unicode (default: bars, sparklines, box drawing)
         | ascii (7-bit characters)
         | simple (ascii with no colour)
  color  auto (default: on for unicode, off for ascii/simple) | on | 256 | 16 | off
         on is 24-bit ANSI; 256/16 for older terminals; turn it off when parsing
  hours  history window (0.1 to the config's history.max_hours, 8760 unless set).
         Default: 1 to 3 hours, picked so the sparklines have about one record
         per column (wider terminals and slower recording intervals get the
         longer window)
  width  terminal width in columns, default 80 (10 to 400). The header fits narrow
         terminals; metric layouts still need at least 60 columns. The server can't see
         your terminal, so pass it:  curl "http://<host>:8080/text?width=$COLUMNS"
         At 160 or wider, the unicode report shows snapshot and history side by side.
  height trim to N lines: a requested table shrinks to fit, and if it still
         doesn't fit it replaces the sparklines; anything still over is cut,
         with a note saying how much
  live   0 to use the newest history record instead of sampling now
  table  1 to add a table of evenly sampled records (default off)
  rows   max table rows, default 24 (1 to 500)
  Bad parameters return 400 with a usage line.

  Reading the report:
  - The snapshot is sampled live (one instant reading; rates are Glances'
    latest values). History records are written every history.record_interval
    seconds (600 by default), and each one averages several samples.
  - Temperatures: min / median / mean / max over every sensor (CPU, drives,
    GPUs, ...). The MaxT history row is the hottest sensor in each record.
  - Percentages are 0-100. Network and disk I/O are MB/s (megabytes). Each
    network interface and each drive is capped at config.json's
    limits.network_mbps / limits.disk_io_mbps (defaults 1250 and 15000, read at
    startup); the totals are their sums and are not capped. A record that hit a
    cap lists it under rate_capped. The network total covers traffic entering
    or leaving the machine: hardware interfaces only, not bridges, veths or
    tunnels (config.json network_io changes the selection). Temperatures are
    Celsius. Ping is round-trip ms; DOWN means every probe was lost.
  - Load: the bar is the 1-minute load divided by the CPU core count.
  - Sparklines are on a real time axis, window start (left) to now (right);
    a blank stretch means no records then (box off, recorder down). Each sparkline
    has a fixed scale: percentages 0-100, rates and disk from 0 to the peak, load
    from 0 to the core count (or the peak), MaxT from 20 C. Beside it: min, mean
    and max; for CPU, network and disk, min/max are the extremes within each
    record's sampling burst, so short spikes show even when averaged away.
  - "-" means no data (a metric that is missing from that record).
  - Values at or over the thresholds in /config.json are drawn orange.

JSON API (machine-readable; prefer these for exact values)
  GET /api/history?hours=24      records (no temps/processes/ip): cpu, memory, swap,
                                 gpus, drives, network, disk_io, load, ping, cpu_freq;
                                 &since=<timestamp, URL-encoded> returns only
                                 records newer than it. Every response has cutoff
                                 (window start) and now (epoch s). Records may carry
                                 rate_capped: [{metric, interface | device, drive,
                                 samples, of, raw_max, cap}] and rate_caps
  GET /api/history/field/temps   [{timestamp, temps}] for the same range (?hours=, &since=)
  GET /api/history/field/processes   per-process rows, when process logging is on
  GET /api/history/settings      recording interval and sampling settings
  GET /api/processlist           live process list (arguments stripped)
  GET /api/disk-io               normalized whole-device I/O, with completeness
  GET /api/network-io            traffic entering or leaving the machine (hardware
                                 interfaces, or config.json network_io), plus every
                                 interface's own rates
  GET /api/gpu-info              live NVIDIA GPU details
  GET /api/gpu-processes         live processes holding GPU memory, with per-GPU
                                 gpu_util_percent / gpu_mem_util_percent (null: no sample)
  GET /api/cpu-info              CPU model and core counts
  GET /api/version               {version, build}: the running release and, on a
                                 git checkout, the commit it was installed from
  GET /api/ping                  ping the configured targets now
  GET /api/services              each http_targets URL: up or down at the last check,
                                 uptime {up, checks} over the last 1 / 24 / 168 h
  GET /api/services/history?hours=24   [passed, failed] checks per target per time bucket
  GET /api/sensors               fans/temps/power snapshot (root collector, when installed)
  GET /api/alarms/history?hours=24 recorded hardware/host alarm events in a time range
  POST /api/alarms/retire        close an unchecked alarm, password and optional note
  POST /api/alarms/review        review exact journal/SEL evidence, password and optional note
  GET /api/alarms                current concerns, reviewed evidence and recent changes:
                                 {now, sources, active, held, reviewed, recent, notes,
                                 retirement, review}; source status reports stale data
  GET /api/storage-health        drive SMART/RAID/ECC snapshot (root collector)
  GET /api/4/sensors             temperatures, fans, power from hwmon (the server's own)
  GET /api/4/<plugin>            live Glances metrics, raw (rates not capped): cpu,
                                 mem, memswap, load, network, diskio, fs, gpu
  GET /config.json               the config file as written: title, ping targets,
                                 http targets, thresholds, limits if set
  GET /themes/index.json         names of the themes in themes/ (see themes/README.md)

Dashboard: http://<host>:8080/   This page: /help
"""


@APP.get("/text")
async def text_view(
    view: str = "both",
    style: str = "unicode",
    color: str = "auto",
    hours_arg: str | None = Query(None, alias="hours"),
    rows_arg: str | None = Query(None, alias="rows"),
    table: bool = False,
    width_arg: str | None = Query(None, alias="width"),
    height_arg: str | None = Query(None, alias="height"),
    live: bool = True,
) -> Response:
    """Plain-text report for terminals: `curl http://<host>:8080/text`.

    style=simple is ascii without colour. Colour defaults on (24-bit) for
    unicode and off otherwise; color=on|256|16|off overrides. height=N trims the
    report to N lines (the TUI passes its terminal size). live=0 uses the newest
    record instead of a fresh sample. Documented at /help.
    """
    # Parsed here, not by FastAPI: a bad number gets the usage line like every
    # other bad option, and an empty one (width=$COLUMNS with COLUMNS unset) the
    # default.
    try:
        hours: float | None = float(hours_arg) if hours_arg else None
        # int(float()): width=80.0 was accepted before and still is.
        rows: int = int(float(rows_arg)) if rows_arg else 24
        width: int = int(float(width_arg)) if width_arg else TEXT_WIDTH
        height: int | None = int(float(height_arg)) if height_arg else None
    except (ValueError, OverflowError):
        return Response(content=TEXT_USAGE, status_code=400, media_type="text/plain")
    if (
        view not in ("latest", "history", "both")
        or style not in ("ascii", "unicode", "simple")
        or color not in ("auto", "on", "256", "16", "off")
    ):
        return Response(content=TEXT_USAGE, status_code=400, media_type="text/plain")
    if hours is None:
        hours = auto_history_hours(
            width,
            view,
            style == "unicode",
            getattr(
                APP.state,
                "history_record_interval",
                core.DEFAULT_HISTORY_RECORD_INTERVAL,
            ),
        )
    hours = core._clamp_hours(hours)
    rows = max(1, min(rows, 500))
    requested_rows: int = rows
    result: tuple[list[dict[str, Any]], int, bool, float] | str = await _history_result(
        hours, None
    )
    if isinstance(result, str):
        return Response(
            content=f"Failed to read history: {result}\n",
            status_code=500,
            media_type="text/plain",
        )
    records: list[dict[str, Any]]
    _skipped: int
    _truncated: bool
    _cutoff: float
    records, _skipped, _truncated, _cutoff = result
    sample: dict[str, Any] | None = None
    if live and view in ("latest", "both"):
        e: Exception
        try:
            sample = await _live_sample()
        except Exception as e:
            core.logger.warning(
                "/text: live sample failed, using the newest record: %s", e
            )
    if style == "simple":
        style, color = "ascii", "off"
    # Capture service state before rendering; uptime counting runs in a worker.
    services_now: list[dict[str, Any]] = []
    if view != "history":
        snapshot: dict[str, Any] = await services.services_snapshot(time.time())
        # Stale results draw as "?", not as the last UP or DOWN.
        services_now = [
            {**t, "ok": None} if snapshot["stale"] else t for t in snapshot["targets"]
        ]
    depths: dict[str, ColorDepth] = {"on": "24", "256": "256", "16": "16", "off": False}
    depth: ColorDepth = depths.get(color, "24" if style == "unicode" else False)

    def render(with_table: bool, sparks: bool = True) -> str:
        return render_text(
            records,
            style=style,
            view=view,
            hours=hours,
            rows=rows,
            title=str(core._CONFIG.get("title") or ""),
            color=depth,
            thresholds=core._CONFIG.get("thresholds") or {},
            table=with_table,
            live=sample,
            width=max(10, min(width, 400)),
            sparks=sparks,
            services=services_now,
        )

    def layout() -> str:
        nonlocal rows, height
        body: str = render(table)
        if height is not None:
            height = max(5, height)
            if table and body.count("\n") > height:
                # Asked for the table: shrink it to the rows that fit (at least 3)
                # before cutting. It shows min(rows, records) rows, so shrink that.
                shown: int = min(rows, len(records))
                rows = max(3, shown - (body.count("\n") - height))
                body = render(True)
                if body.count("\n") > height:
                    # Still too tall: the table replaces the sparklines, then fills
                    # whatever room that frees.
                    body = render(True, sparks=False)
                    over: int = body.count("\n") - height  # negative = spare lines
                    rows = max(3, min(requested_rows, min(rows, len(records)) - over))
                    body = render(True, sparks=False)
            body = _fit_height(body, height, depth)
        return body

    # A long window takes a second or more to render: keep it off the event loop.
    body: str = await asyncio.to_thread(layout)
    return Response(content=body, media_type="text/plain; charset=utf-8")


def _fit_height(body: str, height: int, color: ColorDepth) -> str:
    """Trim a report to `height` lines, noting how many were cut."""
    lines: list[str] = body.rstrip("\n").split("\n")
    if len(lines) <= height:
        return body
    cut: int = len(lines) - (height - 1)
    return (
        "\n".join(
            lines[: height - 1]
            + [
                _paint(
                    f"... {cut} more lines (taller terminal, or another view)",
                    "muted",
                    color,
                )
            ]
        )
        + "\n"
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
        lambda: collect_history_sample(APP.state.glances_url, live=True),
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


@APP.get("/tui.py")
async def tui_script(request: Request) -> Response:
    """The live terminal client, so it runs without a checkout:
    curl -fsS http://<host>:8080/tui.py | python3 -
    The copy served has SERVED_URL set to the address it was fetched from, so
    it connects back here with no argument."""
    source: str = (core.SOURCE_DIR / "tui.py").read_text()
    base: str = _base_url(request)
    source = source.replace('SERVED_URL: str = ""', f"SERVED_URL: str = {base!r}", 1)
    # The usage comments too, so someone who just curls it sees commands that work.
    source = source.replace("http://<host>:8080", base)
    return Response(content=source, media_type="text/x-python; charset=utf-8")


def _base_url(request: Request) -> str:
    """This server as the client reached it (its Host header), e.g. http://box:8080."""
    return str(request.base_url).rstrip("/")


@APP.get("/help")
async def help_page(request: Request) -> Response:
    """Plain-text guide to /text and the JSON API, with this server's real
    address in the examples so they can be pasted as-is."""
    body: str = HELP_TEXT.replace("http://<host>:8080", _base_url(request)).replace(
        "<version>", f"v{core.VERSION}", 1
    )
    return Response(content=body, media_type="text/plain; charset=utf-8")


@APP.get("/")
async def index() -> FileResponse:
    """Serve index.html, revalidated on every load (see _RevalidatedStaticFiles)."""
    return FileResponse(core.INDEX_FILE, headers={"Cache-Control": "no-cache"})


@APP.get("/config.json")
async def config_json() -> FileResponse:
    """Serve dashboard configuration."""
    return FileResponse(core.CONFIG_FILE)


def _theme_names() -> list[str]:
    """Stems of themes/*.css that the page can load, sorted; [] without the dir."""
    return sorted(
        path.stem
        for path in core.THEMES_DIR.glob("*.css")
        if core.THEME_NAME_RE.fullmatch(path.stem) and path.stem != "default"
    )


@APP.get("/themes/index.json")
async def theme_index() -> Response:
    """The theme picker's options. Not cached, so a newly added theme shows up."""
    return Response(
        content=json.dumps(_theme_names()),
        media_type="application/json",
        headers={"Cache-Control": "no-cache"},
    )


@APP.get("/themes/{name}.css")
async def theme_css(name: str) -> Response:
    """One theme stylesheet. The name rule rules out traversal; no-cache so an
    edited theme shows on a plain reload."""
    if name not in _theme_names() or not (core.THEMES_DIR / f"{name}.css").is_file():
        return Response(status_code=404)
    return FileResponse(
        core.THEMES_DIR / f"{name}.css",
        media_type="text/css",
        headers={"Cache-Control": "no-cache"},
    )


@APP.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    """Log unhandled exceptions and return 500."""
    core.logger.exception(
        "Unhandled exception on %s %s", request.method, request.url.path
    )
    return Response(
        content=json.dumps({"error": "Internal server error"}),
        status_code=500,
        media_type="application/json",
    )


def is_port_available(port: int, host: str = "0.0.0.0") -> bool:
    """Check if a port is available for binding.

    SO_REUSEADDR, as uvicorn sets it: without it the probe fails for a minute
    after a restart because the previous server's client connections are still
    in TIME_WAIT, and systemd then loops on "already in use" with nobody listening.
    """
    sock: socket.socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def get_local_ip() -> str | None:
    """Get the local IP address used for LAN communication."""
    try:
        sock: socket.socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Connect to external IP (doesn't send data, just determines route)
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def main(port: int, glances_port: int, host: str = core.DEFAULT_HOST) -> None:
    """Start Glances and the dashboard server."""
    setup_logging()

    # Check if ports are available
    if not is_port_available(port):
        core.logger.error("Port %d is already in use", port)
        sys.exit(1)

    if not is_port_available(glances_port, host="127.0.0.1"):
        core.logger.error("Glances port %d is already in use", glances_port)
        sys.exit(1)

    # Store config in app state for lifespan and proxy route
    APP.state.glances_url = f"http://127.0.0.1:{glances_port}"
    APP.state.glances_port = glances_port

    core.logger.info(
        "Starting Horatio v%s (build %s) on port %d",
        core.VERSION,
        core.BUILD or "unknown",
        port,
    )
    core.logger.info("  Local:   http://localhost:%d", port)
    local_ip: str | None = get_local_ip()
    if local_ip:
        core.logger.info(
            "  Network: http://%s:%d  <-- use this from other devices", local_ip, port
        )

    uvicorn.run(APP, host=host, port=port, log_level="warning")


class Arguments(argparse.Namespace):
    port: int
    glances_port: int
    host: str
    set_password: bool


def cli() -> None:
    """The command line: set the history password, or start the server."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        description="Homelab dashboard server",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=core.DEFAULT_PORT,
        help=f"Port to run the dashboard on (default: {core.DEFAULT_PORT})",
    )
    parser.add_argument(
        "--glances-port",
        type=int,
        default=core.DEFAULT_GLANCES_PORT,
        help=f"Port for Glances backend (default: {core.DEFAULT_GLANCES_PORT})",
    )
    parser.add_argument(
        "--host",
        default=core.DEFAULT_HOST,
        help=(
            f"Address to bind the dashboard to (default: {core.DEFAULT_HOST}, all "
            "interfaces). Use 127.0.0.1 to restrict access to this machine."
        ),
    )
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="Set the history settings password and exit",
    )
    args: Arguments = parser.parse_args(namespace=Arguments())

    if args.set_password:
        pw: str = getpass.getpass("Enter new password: ")
        pw2: str = getpass.getpass("Confirm password: ")
        if pw != pw2:
            print("Passwords do not match.")
            sys.exit(1)
        core.PASSWORD_FILE.write_text(core._hash_password(pw) + "\n")
        # Restrict permissions — hash is sensitive (offline brute-force target)
        core.PASSWORD_FILE.chmod(0o600)
        print(f"Password saved to {core.PASSWORD_FILE}")
        sys.exit(0)

    main(port=args.port, glances_port=args.glances_port, host=args.host)
