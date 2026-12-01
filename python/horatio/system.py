"""Host probes and their endpoints: GPU, ping, CPU, public IP, filesystems and
disk I/O, network interfaces, ZFS, local mail, and the collector's snapshot reader.

May import: core, processes.
"""

from __future__ import annotations

import _thread
import asyncio
import email
import email.message
import email.policy
import getpass
import json
import mailbox
import math
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import Any, BinaryIO, Final

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import Response

from horatio import core, hostcheck, measurements, netio, processes, storage, zfs

router: APIRouter = APIRouter()


# ============================================================================
# GPU Memory Helper
# ============================================================================


# nvidia-smi --query-gpu field -> the key _parse_gpu_stats gives it.
GPU_STAT_KEYS: Final[dict[str, str]] = {
    "index": "index",
    "utilization.gpu": "util_percent",
    "memory.used": "memory_used_mb",
    "memory.total": "memory_total_mb",
    "temperature.gpu": "temperature",
    "power.draw": "power_draw",
    "temperature.memory": "temperature_memory",
    "clocks_event_reasons_counters.sw_thermal_slowdown": "throttle_sw_thermal_us",
    "clocks_event_reasons_counters.hw_thermal_slowdown": "throttle_hw_thermal_us",
    # Percent of the fan's maximum (nvidia-smi gives no RPM); N/A on passive cards.
    "fan.speed": "fan_percent",
    "uuid": "uuid",
    "name": "name",
    "power.limit": "power_limit",
    "driver_version": "driver_version",
}
# The order of the older queries, for a caller that does not say.
GPU_STAT_FIELDS: Final[tuple[str, ...]] = tuple(GPU_STAT_KEYS)[:9]


def _parse_gpu_stats(
    stdout: str, fields: Sequence[str] = GPU_STAT_FIELDS
) -> list[dict[str, Any]]:
    """Parse nvidia-smi --query-gpu CSV whose columns are ``fields`` (in order).

    Each metric field degrades to None on '[N/A]'/'[Not Supported]' (nvidia-smi's
    tokens for unreadable fields) rather than dropping the whole GPU row; only an
    unparseable index drops the row, since the index is the GPU's key. A shorter
    line (an older query) leaves the missing fields None. Pure (no I/O) so the
    parsing, including the N/A handling, is unit-testable.
    """

    def _f(s: str) -> float | None:
        try:
            return core._num(float(s))
        except (ValueError, TypeError):
            return None

    gpus: list[dict[str, Any]] = []
    line: str
    for line in stdout.strip().split("\n"):
        if not line.strip():
            continue
        parts: list[str] = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            core.logger.warning("Skipping malformed nvidia-smi GPU line: %s", line)
            continue
        try:
            index: int = int(parts[0])
        except (ValueError, TypeError):
            core.logger.warning("Skipping nvidia-smi GPU line with bad index: %s", line)
            continue
        gpu: dict[str, Any] = {key: None for key in GPU_STAT_KEYS.values()}
        name: str
        part: str
        for name, part in zip(fields, parts):
            gpu[GPU_STAT_KEYS[name]] = (
                part
                if name in ("name", "driver_version")
                or (name == "uuid" and part.startswith("GPU-"))
                else None
                if name == "uuid"
                else _f(part)
            )
        gpu["index"] = index
        for optional in ("uuid", "name", "fan.speed", "power.limit", "driver_version"):
            if optional not in fields:
                del gpu[GPU_STAT_KEYS[optional]]  # not requested, not unreadable
        gpus.append(gpu)
    return gpus


_nvidia_logged: set[str] = set()


def _log_nvidia_failure(result: subprocess.CompletedProcess[str]) -> None:
    """Log a failed nvidia-smi once per distinct message, not on every poll.
    nvidia-smi prints its errors on stdout (a driver/library mismatch: exit 18),
    so both streams are read."""
    message: str = (
        result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
    ).splitlines()[0]
    if message in _nvidia_logged:
        return
    _nvidia_logged.add(message)
    if hostcheck.MISMATCH_TEXT in message:
        message += " (the driver was updated under the running module: reboot)"
    core.logger.warning("nvidia-smi failed (exit %d): %s", result.returncode, message)


# Retry only recognized optional-field rejections. Both consumers use this policy;
# counters are a pair because older drivers reject both names independently.
GPU_OPTIONAL_GROUPS: Final[tuple[tuple[str, ...], ...]] = (
    ("temperature.memory",),
    (
        "clocks_event_reasons_counters.sw_thermal_slowdown",
        "clocks_event_reasons_counters.hw_thermal_slowdown",
    ),
)


def _query_gpu(fields: Sequence[str]) -> list[dict[str, Any]]:
    """One parser and optional-field fallback for live and recorded GPU data."""
    requested = list(fields)
    try:
        while True:
            result = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=" + ",".join(requested),
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                return _parse_gpu_stats(result.stdout, requested)
            diagnostic = result.stdout + result.stderr
            rejected = next(
                (
                    group
                    for group in GPU_OPTIONAL_GROUPS
                    if any(
                        field in requested
                        and f'Field "{field}" is not a valid field to query'
                        in diagnostic
                        for field in group
                    )
                ),
                None,
            )
            if rejected is None:
                _log_nvidia_failure(result)
                return []
            requested = [field for field in requested if field not in rejected]
    except FileNotFoundError:
        core.logger.debug("nvidia-smi not found")
    except (subprocess.TimeoutExpired, OSError) as error:
        core.logger.warning("nvidia-smi error: %s", error)
    return []


def get_gpu_stats() -> list[dict[str, Any]]:
    """Driver-native history readings; missing/unsupported values stay unknown."""
    return _query_gpu(
        [
            "index",
            "utilization.gpu",
            "memory.used",
            "memory.total",
            "temperature.gpu",
            "power.draw",
            "temperature.memory",
            "fan.speed",
            "clocks_event_reasons_counters.sw_thermal_slowdown",
            "clocks_event_reasons_counters.hw_thermal_slowdown",
            "uuid",
            "name",
        ]
    )


# ============================================================================
# Ping Helper
# ============================================================================


def _read_ping_targets(cfg: dict[str, Any]) -> list[str]:
    """The ping_targets addresses, in config order; an entry without an address
    is skipped and null means the defaults, as in the frontend. Any other shape
    is fatal like _load_config's errors rather than skipped: the frontend reads
    the raw config.json and reads ``t.address`` of each entry, so a server that
    limped on would still serve a broken ping card, and a bare string here used
    to die at import with a traceback."""
    targets: Any = cfg.get("ping_targets")
    if targets is None:
        targets = [{"address": "8.8.8.8"}, {"address": "192.168.1.1"}]
    if not isinstance(targets, list) or not all(
        isinstance(t, dict) and isinstance(t.get("address") or "", str) for t in targets
    ):
        sys.exit(
            f'{core.CONFIG_FILE}: ping_targets must be a list of {{"address": "<host>"}}'
            f" objects, got {json.dumps(targets)}"
        )
    return [t["address"] for t in targets if t.get("address")]


PING_TARGETS: Final[list[str]] = _read_ping_targets(core._CONFIG)


def _run_ping(target: str = "8.8.8.8", timeout: int = 2) -> float | None:
    """Run a single ping and return latency in ms, or None on failure."""
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout), target],
            capture_output=True,
            text=True,
            timeout=timeout + 2,
        )
        if result.returncode != 0:
            return None
        # Parse "time=12.3 ms" from ping output
        line: str
        for line in result.stdout.split("\n"):
            if "time=" in line:
                part: str
                for part in line.split():
                    if part.startswith("time="):
                        return float(part.split("=")[1])
        return None
    except (subprocess.TimeoutExpired, ValueError, FileNotFoundError):
        return None


# ============================================================================
# History Recording
# ============================================================================


def _glances_gpu_id(gpu: dict[str, Any]) -> int | str | None:
    """Match NVIDIA slots to nvidia-smi; preserve other vendors' opaque IDs."""
    identity = gpu.get("gpu_id")
    if isinstance(identity, str) and identity:
        nvidia = re.fullmatch(r"nvidia(\d+)", identity)
        return int(nvidia[1]) if nvidia else identity
    if isinstance(identity, int) and not isinstance(identity, bool) and identity >= 0:
        return identity  # Older Glances NVIDIA rows used numeric slots.
    return None


def _visible_mounts(mountinfo: str, sources: bool = False) -> dict[str, Any]:
    """Mount point -> fs type of the mounts a path lookup can reach, from
    /proc/self/mountinfo text.

    The service's sandbox (ProtectHome=tmpfs) lays an empty tmpfs over /home; a
    disk mounted at or under /home is still listed by psutil, but statvfs on it
    reports the tmpfs, so Glances shows the wrong size. A mount is hidden when
    another mount sits at its path or an enclosing one and is not one of its
    ancestors (mountinfo's parent ids): mounted over it, not under it. Line order
    can't be used: mounts made in the initramfs (/sys, /proc, a separate /usr) are
    listed before / after the switch to the real root.

    With sources=True, retain source identity to reject same-type overmounts.
    """
    mounts: dict[
        str, tuple[str, str, str]
    ] = {}  # id -> (parent id, mount point, fs type)
    source_by_id: dict[str, str] = {}
    line: str
    for line in mountinfo.splitlines():
        fields: list[str]
        rest: list[str]
        fields, rest = (part.split() for part in line.split(" - ", 1))
        # Mount points escape space, tab, newline and backslash as \ooo.
        mnt: str = re.sub(r"\\([0-7]{3})", lambda o: chr(int(o.group(1), 8)), fields[4])
        mounts[fields[0]] = (fields[1], mnt, rest[0])
        source = re.sub(r"\\([0-7]{3})", lambda o: chr(int(o.group(1), 8)), rest[1])
        source_by_id[fields[0]] = storage.filesystem_source(
            {"device_name": source, "fs_type": rest[0]}
        )

    def ancestors(mount_id: str) -> set[str]:
        seen: set[str] = set()
        while mount_id in mounts and mount_id not in seen:
            seen.add(mount_id)
            mount_id = mounts[mount_id][0]
        return seen

    # Mount ids by mount point ("/" as ""), so each mount is checked against the
    # mounts at its own path and its parent directories only, not against all.
    at_path: dict[str, list[str]] = {}
    mount_id: str
    for mount_id, (_, mnt, _) in mounts.items():
        at_path.setdefault(mnt.rstrip("/"), []).append(mount_id)

    visible: dict[str, Any] = {}
    fstype: str
    for mount_id, (_, mnt, fstype) in mounts.items():
        below: set[str] = ancestors(mount_id)
        path: str = mnt.rstrip("/")
        hidden: bool = False
        while True:
            if any(other not in below for other in at_path.get(path, ())):
                hidden = True
                break
            if not path:
                break
            path = path.rpartition("/")[0]
        if not hidden:
            visible[mnt] = (fstype, source_by_id[mount_id]) if sources else fstype
    return visible


def _drop_hidden_mounts(
    fs_entries: list[dict[str, Any]], mountinfo: str
) -> list[dict[str, Any]]:
    """Reject covered mounts; kernel root aliases cannot identify a device path."""
    visible = _visible_mounts(mountinfo, sources=True)
    rows = []
    for fs in fs_entries:
        mount = fs.get("mnt_point", "")
        kind, source = visible.get(mount, (None, None))
        if kind == fs.get("fs_type") and (
            source == storage.filesystem_source(fs)
            # A kernel-mounted root can be named /dev/root without a symlink.
            # Only the visible root gets this exception, never other mounts.
            or mount == "/"
            and source in ("/dev/root", "rootfs")
        ):
            rows.append(fs)
    return rows


def _add_inode_usage(fs_entries: list[dict[str, Any]]) -> None:
    """Set inodes_used/inodes_percent on each fs row, from statvfs of its mount.

    Glances doesn't report inodes. None when the fs has no fixed inode table
    (btrfs, vfat report f_files=0) or the mount is gone (OSError), so one vanished
    mount can't fail the whole request.
    """
    fs: dict[str, Any]
    for fs in fs_entries:
        st: os.statvfs_result | None
        try:
            st = os.statvfs(fs["mnt_point"])
        except OSError:
            st = None
        used: int | None = st.f_files - st.f_ffree if st and st.f_files else None
        fs["inodes_used"] = used
        fs["inodes_percent"] = (
            round(used / st.f_files * 100, 1) if st and used is not None else None
        )


ZFS_KSTAT_ROOT: Final[Path] = Path("/proc/spl/kstat/zfs")
_live_dataset_rates = storage.DatasetRates()
_recorded_dataset_rates = storage.DatasetRates()


def _shape_fs(
    fs_entries: list[dict[str, Any]], rates: storage.DatasetRates
) -> list[dict[str, Any]]:
    """Glances' fs rows as served and recorded: duplicate views of one device
    collapsed, hidden mounts dropped, inode usage added. Source aliases and
    selectors have the same meaning for live requests and recording.
    Sync, for a thread: every step reads the filesystem."""
    if not isinstance(fs_entries, list) or any(
        not isinstance(row, dict)
        or any(
            not isinstance(row.get(field, ""), str)
            for field in ("mnt_point", "device_name", "fs_type")
        )
        for row in fs_entries
    ):
        raise ValueError("Invalid filesystem row or identity/path field")
    mountinfo = storage.MOUNTINFO_PATH.read_text()
    fs_entries = _drop_hidden_mounts(fs_entries, mountinfo)
    cached = _zfs_cache.get("data")
    fresh = bool(cached and time.monotonic() - _zfs_cache["at"] <= 3 * ZFS_CACHE_SEC)
    current_datasets = cached[1].get("datasets", []) if cached else []
    datasets = list(_zfs_dataset_identities.values())
    if fresh and cached[1].get("datasets_status") == "ok":
        datasets = current_datasets
    rows = storage.filesystem_rows(
        fs_entries, core.FILESYSTEM_CONFIG, datasets, mountinfo
    )
    _add_inode_usage(rows)
    observed_rates = rates.read(ZFS_KSTAT_ROOT)
    for row in rows:
        if row.get("fs_type") == "zfs":
            row.update(
                observed_rates.get(
                    row.get("device_name"),
                    {
                        "read_mbps": None,
                        "write_mbps": None,
                        "io_status": "unavailable",
                        "io_basis": "zfs_objset_bytes",
                    },
                )
            )
    return rows


FILESYSTEM_READ_TIMEOUT: Final[float] = 10.0
_filesystem_read_lock = asyncio.Lock()
_filesystem_work: Future[list[dict[str, Any]]] | None = None


async def filesystem_rows(
    entries: list[dict[str, Any]], rates: storage.DatasetRates
) -> list[dict[str, Any]]:
    """Bound filesystem work for live reads, recording and alarms alike.

    A kernel filesystem call cannot be cancelled. Keep at most one worker, outside
    asyncio's shared executor, so a stuck mount cannot exhaust the threads used by
    alarm persistence. Late results are discarded; a later request retries once
    the worker returns. A daemon worker cannot prevent process shutdown.
    """

    global _filesystem_work
    stuck = TimeoutError(
        f"Filesystem collection exceeded {FILESYSTEM_READ_TIMEOUT:g}s; "
        "a filesystem may be stuck. Capacity and inode checks are unavailable."
    )
    # Only the read itself is timed: waiting behind another caller's read is not
    # a stuck filesystem. Each holder gives up after the deadline, so the wait is
    # bounded too.
    async with _filesystem_read_lock:
        if _filesystem_work is not None and not _filesystem_work.done():
            raise stuck
        work: Future[list[dict[str, Any]]] = Future()

        def read() -> None:
            try:
                work.set_result(_shape_fs(entries, rates))
            except BaseException as error:
                work.set_exception(error)

        threading.Thread(target=read, name="filesystem-read", daemon=True).start()
        _filesystem_work = work
        pending = asyncio.wrap_future(work)
        # Retrieve a late exception even if this request has timed out.
        pending.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        try:
            return await asyncio.wait_for(
                asyncio.shield(pending), FILESYSTEM_READ_TIMEOUT
            )
        except (TimeoutError, asyncio.TimeoutError):  # distinct before 3.11
            raise stuck from None


def _gpu_mem_fields(st: dict[str, Any]) -> dict[str, float | None]:
    """Memory fields from an nvidia-smi stats dict, preserving None."""
    used_mb: float | None = core._num(st.get("memory_used_mb"))
    total_mb: float | None = core._num(st.get("memory_total_mb"))
    used_gb: float | None = (
        core._round(used_mb / 1024, 2) if used_mb is not None else None
    )
    total_gb: float | None = (
        core._round(total_mb / 1024, 2) if total_mb is not None else None
    )
    percent: float | None = (
        core._round(used_mb / total_mb * 100, 1)
        if used_mb is not None and total_mb
        else None
    )
    return {"mem_used_gb": used_gb, "mem_total_gb": total_gb, "mem_percent": percent}


def build_gpu_records(
    gpu_stats: list[dict[str, Any]], gpu_data: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Assemble per-GPU history records (utilization + memory + thermal slowdown).

    nvidia-smi (``gpu_stats``) is the primary source — it reads GPUs that
    Glances' pynvml binding reports as null (some datacenter GPUs, e.g. the Tesla P40). Glances ``proc``
    supplies missing NVIDIA utilization and independently observed GPUs from
    other vendors. Unreadable fields stay None; unidentified rows are omitted.
    Pure (no I/O) so identity and missing-data behavior are testable.
    """
    glances = {
        identity: g
        for g in (gpu_data or [])
        if (identity := _glances_gpu_id(g)) is not None
    }

    gpus: list[dict[str, Any]] = []
    if gpu_stats:
        st: dict[str, Any]
        for st in gpu_stats:
            idx: Any = st.get("index")
            if idx is None:
                continue
            util: float | None = core._num(st.get("util_percent"))
            if util is None:  # nvidia-smi had no util; try Glances for this GPU
                util = core._num(glances.get(idx, {}).get("proc"))
            sw_us: float | None = core._num(st.get("throttle_sw_thermal_us"))
            hw_us: float | None = core._num(st.get("throttle_hw_thermal_us"))
            gpus.append(
                {
                    "index": idx,
                    "id": st.get("uuid")
                    or json.dumps([core._BOOT_ID or core._MEASUREMENT_SCOPE, idx]),
                    "util_percent": core._round(util, 1),
                    **_gpu_mem_fields(st),
                    # Seconds of thermal slowdown since driver load (cumulative:
                    # a rise between two records is slowdown in that interval).
                    "throttle_sw_thermal_s": core._round(sw_us / 1e6, 1)
                    if sw_us is not None
                    else None,
                    "throttle_hw_thermal_s": core._round(hw_us / 1e6, 1)
                    if hw_us is not None
                    else None,
                }
            )
    native_indices = {g["index"] for g in gpus}
    for identity, gpu in glances.items():
        if identity not in native_indices:
            # Other vendors and NVIDIA slots absent from the native response.
            # The existing index field keeps vendor-qualified names (e.g. amd0).
            gpus.append(
                {
                    "index": identity,
                    "id": json.dumps(
                        [core._BOOT_ID or core._MEASUREMENT_SCOPE, identity]
                    ),
                    "util_percent": core._round(gpu.get("proc"), 1),
                    "mem_used_gb": None,
                    "mem_total_gb": None,
                    "mem_percent": None,
                    "throttle_sw_thermal_s": None,
                    "throttle_hw_thermal_s": None,
                }
            )
    return gpus


CPUFREQ_DIR: Final[Path] = Path("/sys/devices/system/cpu/cpufreq")


def _read_cpu_freqs() -> list[float]:
    """Current clock of every cpufreq policy (one per logical core on most boxes), in MHz.

    ``scaling_cur_freq`` is the kernel's last known frequency and world-readable
    (``cpuinfo_cur_freq`` is root-only). A box without cpufreq (most VMs) has no
    policies and yields [], so the caller omits the record key. Sync: thread pool.
    """
    freqs: list[float] = []
    path: Path
    for path in CPUFREQ_DIR.glob("policy*/scaling_cur_freq"):
        try:
            freqs.append(int(path.read_text().strip()) / 1000)
        except (OSError, ValueError):
            continue
    return freqs


def _cpu_freq_limits() -> dict[str, float | None]:
    """The hardware clock range (MHz) from policy0, None when unreadable."""
    out: dict[str, float | None] = {}
    key: str
    name: str
    for key, name in (("min_mhz", "cpuinfo_min_freq"), ("max_mhz", "cpuinfo_max_freq")):
        try:
            out[key] = int((CPUFREQ_DIR / "policy0" / name).read_text().strip()) / 1000
        except (OSError, ValueError):
            out[key] = None
    return out


def _disk_inventory() -> storage.Inventory:
    return storage.read_inventory()


def _disk_sample(rows: Any, caps: core._RateCaps) -> dict[str, Any]:
    """Shared live/recorded device observation; run off the event loop."""
    inventory = _disk_inventory()
    sample = storage.sample(
        rows,
        inventory,
        core.DISK_IO_CONFIG,
        lambda value, device, field: caps.sample(
            value, core.MAX_DISK_IO_MBPS, (f"disk_io.{field}", device)
        ),
    )
    sample["observed_at"] = time.time()
    return sample


def _network_hardware() -> set[str]:
    return netio.read_hardware()


def _network_sample(rows: Any, caps: core._RateCaps) -> dict[str, Any]:
    """Shared live/recorded interface observation; run off the event loop."""
    return netio.sample(
        rows,
        _network_hardware(),
        core.NETWORK_IO_CONFIG,
        lambda value, interface, field: caps.sample(
            value, core.MAX_NETWORK_MBPS, (f"network.{field}", interface)
        ),
    )


@router.get("/api/ping")
async def ping() -> Response:
    """Ping all configured targets and return latencies."""
    if not core.state.ping_enabled:
        return core.json_response({"disabled": True})

    async def ping_all() -> list[float | None]:
        try:
            return await asyncio.wait_for(
                asyncio.gather(
                    *(asyncio.to_thread(_run_ping, t) for t in PING_TARGETS)
                ),
                timeout=8,
            )
        # asyncio.TimeoutError is a distinct class from builtin TimeoutError before
        # Python 3.11 (the declared floor is 3.10), so catch both.
        except (asyncio.TimeoutError, TimeoutError):
            return [None] * len(PING_TARGETS)

    # Under the UI's fastest poll (1 s): one round of pings serves every browser.
    results: list[float | None] = await core._cached("ping", 0.9, ping_all)
    targets: dict[str, Any] = {}
    target: str
    latency: float | None
    for target, latency in zip(PING_TARGETS, results):
        if latency is not None:
            targets[target] = {"latency_ms": round(latency, 2)}
        else:
            targets[target] = {"error": "timeout"}
    return core.json_response({"targets": targets})


_cuda_version: str = ""  # nvidia-smi's CUDA version once read (see _get_gpu_info)


def _get_gpu_info() -> list[dict[str, int | float | str | None]]:
    """Detailed GPU info from nvidia-smi (sync, called from thread pool).

    One shape: a list of GPU dicts, empty when nvidia-smi is missing, times out
    or fails (like get_gpu_stats); the reason goes to the log. Unsupported
    metric fields stay None so, for example, unavailable MIG utilization does
    not hide the GPU's usable memory totals from the live charts.
    """
    gpus = _query_gpu(
        [
            "index",
            "name",
            "utilization.gpu",
            "memory.used",
            "memory.total",
            "temperature.gpu",
            "power.draw",
            "power.limit",
            "driver_version",
            "fan.speed",
            "uuid",
            "temperature.memory",
        ]
    )
    if not gpus:
        return []

    # Get CUDA version from nvidia-smi header. It changes only with the driver,
    # so once read it is kept: no second nvidia-smi run per request.
    global _cuda_version
    cuda_version: str = _cuda_version
    line: str
    if not cuda_version:
        try:
            cuda_result: subprocess.CompletedProcess[str] = subprocess.run(
                ["nvidia-smi"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            for line in cuda_result.stdout.split("\n"):
                if "CUDA Version:" in line:
                    # Extract version like "12.4" from "CUDA Version: 12.4"
                    version_parts: list[str] = (
                        line.split("CUDA Version:")[1].strip().split()
                    )
                    cuda_version = version_parts[0] if version_parts else ""
                    break
            _cuda_version = cuda_version
        except Exception:
            pass  # CUDA version is optional — GPU data still valid

    # Preserve the public endpoint's names; the recorder uses its existing shape.
    projection = {
        "index": "index",
        "name": "name",
        "utilization": "util_percent",
        "memory_used": "memory_used_mb",
        "memory_total": "memory_total_mb",
        "temperature": "temperature",
        "temperature_memory": "temperature_memory",
        "power_draw": "power_draw",
        "power_limit": "power_limit",
        "driver_version": "driver_version",
        "fan_percent": "fan_percent",
        "uuid": "uuid",
    }
    return [
        {
            **{key: g.get(field) for key, field in projection.items()},
            "cuda_version": cuda_version,
        }
        for g in gpus
    ]


@router.get("/api/gpu-info")
async def gpu_info() -> Response:
    """Detailed GPU info from nvidia-smi; [] when it is unavailable."""
    result: list[dict[str, float | str | None]] = await core._cached(
        "gpu-info", 5.0, lambda: asyncio.to_thread(_get_gpu_info)
    )
    snapshot = await asyncio.to_thread(
        _get_storage_health, SENSORS_PATH, SENSORS_STALE_SEC
    )
    return core.json_response(
        [
            {
                **g,
                "measurements": measurements.gpu(
                    [g], core._BOOT_ID or core._MEASUREMENT_SCOPE, snapshot=snapshot
                ),
            }
            for g in result
        ]
    )


def _get_cpu_info() -> dict[str, Any]:
    """Get detailed CPU info from /proc/cpuinfo (sync, called from thread pool)."""
    cpuinfo_path: Path = Path("/proc/cpuinfo")
    if not cpuinfo_path.exists():
        return {}

    content: str = cpuinfo_path.read_text()

    model_name: str = ""
    physical_cores: set[tuple[str, str]] = set()
    logical_cores: int = 0
    cache_size: str = ""

    block: str
    for block in re.split(r"\n\s*\n", content.strip()):
        fields: dict[str, str] = {
            key.strip(): value.strip()
            for key, value in (
                line.split(":", 1) for line in block.splitlines() if ":" in line
            )
        }
        model_name = model_name or fields.get("model name", "")
        cache_size = cache_size or fields.get("cache size", "")
        if "processor" in fields:
            logical_cores += 1
            # Core IDs repeat across sockets; block parsing makes field order irrelevant.
            if fields.get("core id"):
                physical_cores.add((fields.get("physical id", ""), fields["core id"]))

    # Try to get L3 cache from sysfs
    l3_cache: str = ""
    l3_path: Path = Path("/sys/devices/system/cpu/cpu0/cache/index3/size")
    if l3_path.exists():
        l3_cache = l3_path.read_text().strip()

    return {
        "model": model_name,
        "physical_cores": len(physical_cores) if physical_cores else logical_cores,
        "logical_cores": logical_cores,
        "cache_size": cache_size,
        "l3_cache": l3_cache,
    }


@router.get("/api/cpu-info")
async def cpu_info() -> Response:
    """Get detailed CPU info from /proc/cpuinfo."""
    e: Exception
    try:
        result: dict[str, Any] = await core._cached(
            "cpu-info", math.inf, lambda: asyncio.to_thread(_get_cpu_info)
        )
        return core.json_response(result)
    except Exception as e:
        core.logger.warning("Failed to read CPU info: %s", e)
        return core.json_response({"error": "Failed to read CPU info"}, status_code=500)


def _get_ip_info() -> dict[str, Any]:
    """Collect IP addresses: LAN, public, and Tailscale (sync, thread pool)."""
    result: dict[str, Any] = {"lan": [], "public": {}, "tailscale": {}}

    # --- LAN IPs via `ip -j addr show` ---
    e: Exception
    try:
        ip_out: subprocess.CompletedProcess[str] = subprocess.run(
            ["ip", "-j", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if ip_out.returncode == 0:
            interfaces: list[dict[str, Any]] = json.loads(ip_out.stdout)
            iface: dict[str, Any]
            for iface in interfaces:
                name: str = iface.get("ifname", "")
                if name == "lo":
                    continue
                ipv4_addrs: list[str] = []
                ipv6_addrs: list[str] = []
                addr_info: dict[str, Any]
                for addr_info in iface.get("addr_info", []):
                    family: str = addr_info.get("family", "")
                    local: str = addr_info.get("local", "")
                    if not local:
                        continue
                    if family == "inet":
                        ipv4_addrs.append(local)
                    elif family == "inet6" and not local.startswith("fe80"):
                        ipv6_addrs.append(local)
                if ipv4_addrs or ipv6_addrs:
                    entry: dict[str, Any] = {"interface": name}
                    if ipv4_addrs:
                        entry["ipv4"] = (
                            ipv4_addrs if len(ipv4_addrs) > 1 else ipv4_addrs[0]
                        )
                    if ipv6_addrs:
                        entry["ipv6"] = (
                            ipv6_addrs if len(ipv6_addrs) > 1 else ipv6_addrs[0]
                        )
                    result["lan"].append(entry)
    except Exception as e:
        core.logger.warning("Failed to get LAN IPs: %s", e)

    # --- Public IP via external services ---
    try:
        client: httpx.Client
        with httpx.Client(timeout=3) as client:
            try:
                resp: httpx.Response = client.get("https://api.ipify.org")
                if resp.status_code == 200 and resp.text.strip():
                    result["public"]["ipv4"] = resp.text.strip()
            except Exception as e:
                core.logger.debug("Failed to get public IPv4: %s", e)
            try:
                resp = client.get("https://api64.ipify.org")
                if resp.status_code == 200 and resp.text.strip():
                    addr: str = resp.text.strip()
                    # api64 can return IPv4, including when the first lookup failed.
                    result["public"].setdefault("ipv6" if ":" in addr else "ipv4", addr)
            except Exception as e:
                core.logger.debug("Failed to get public IPv6: %s", e)
    except Exception as e:
        core.logger.warning("Failed to create HTTP client for public IP: %s", e)

    if not result["public"].get("ipv4") and not result["public"].get("ipv6"):
        result["public"]["error"] = "lookup failed"

    # --- Tailscale IP ---
    try:
        ts_out: subprocess.CompletedProcess[str] = subprocess.run(
            ["tailscale", "ip"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if ts_out.returncode == 0:
            lines: list[str] = [
                ln.strip() for ln in ts_out.stdout.strip().splitlines() if ln.strip()
            ]
            line: str
            for line in lines:
                if ":" in line:
                    result["tailscale"]["ipv6"] = line
                else:
                    result["tailscale"]["ipv4"] = line
    except FileNotFoundError:
        core.logger.debug("tailscale not installed")
    except Exception as e:
        core.logger.warning("Failed to get Tailscale IPs: %s", e)

    return result


async def _ip_info_cached() -> dict[str, Any]:
    """_get_ip_info, at most once a minute: it starts two processes and asks an
    outside service for the public address. Shared by /api/ip-info and the
    history sampler, so a record's ``ip`` can be up to a minute old."""
    return await core._cached("ip-info", 60.0, lambda: asyncio.to_thread(_get_ip_info))


@router.get("/api/ip-info")
async def ip_info() -> Response:
    """Get IP addresses: LAN, public, and Tailscale."""
    e: Exception
    try:
        result: dict[str, Any] = await _ip_info_cached()
        return core.json_response(result)
    except Exception as e:
        core.logger.warning("Failed to get IP info: %s", e)
        return core.json_response({"error": "Failed to get IP info"}, status_code=500)


def _parse_pmon(
    stdout: str,
) -> dict[tuple[int, int], tuple[float | None, float | None]]:
    """{(gpu index, pid): (sm %, mem %)} from ``nvidia-smi pmon -c 1 -s u``.

    Columns: gpu pid type sm mem enc dec jpg ofa command; '#' lines are headers.
    '-' is "no sample" (the driver had nothing for that pid in the window: an
    idle process, or a GPU that does not support per-process accounting) and
    becomes None, which the callers keep apart from 0.
    """
    out: dict[tuple[int, int], tuple[float | None, float | None]] = {}
    line: str
    for line in stdout.splitlines():
        parts: list[str] = line.split()
        if not parts or parts[0].startswith("#") or len(parts) < 5:
            continue
        try:
            key: tuple[int, int] = (int(parts[0]), int(parts[1]))
        except ValueError:
            continue

        def pct(tok: str) -> float | None:
            try:
                return float(tok)  # '-' -> ValueError -> None
            except ValueError:
                return None

        out[key] = (pct(parts[3]), pct(parts[4]))
    return out


def _gpu_process_utilization() -> dict[
    tuple[int, int], tuple[float | None, float | None]
]:
    """Per-process SM / memory-bandwidth utilization, {} when pmon is unusable.

    ``--query-compute-apps`` has no utilization field; ``pmon`` is the only
    source without accounting mode (root to enable). One 1 s sample, ~0.1 s.
    pmon watches at most four GPUs (its own limit); a fifth gets no rows, so
    those processes read as None, never as 0. Any failure is a missing column,
    not a missing process list.
    """
    e: OSError | subprocess.SubprocessError
    try:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            ["nvidia-smi", "pmon", "-c", "1", "-s", "u"],
            capture_output=True,
            text=True,
            # The command column is the kernel's 15-byte comm, which can end
            # mid-character (or be any bytes a process set): never raise on it.
            errors="replace",
            # It takes ~0.1 s; a stalled pmon must not outlast the browser's 5 s
            # fetch timeout, or the whole process list is lost with it.
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError) as e:
        core.logger.debug("nvidia-smi pmon failed: %s", e)
        return {}
    if result.returncode != 0:
        core.logger.debug(
            "nvidia-smi pmon exit %d: %s",
            result.returncode,
            result.stderr.strip()[:200],
        )
        return {}
    return _parse_pmon(result.stdout)


def _get_gpu_processes() -> list[dict[str, Any]]:
    """Get processes using GPU from nvidia-smi (sync, called from thread pool).

    # TODO: surface per-line parse warnings to the frontend

    Returns a list of process dicts ([] when nvidia-smi is missing); raises
    when it fails.
    """
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [
            "nvidia-smi",
            "--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        errors="replace",  # process paths are bytes, not necessarily UTF-8
        timeout=5,
    )
    if result.returncode != 0:
        return []

    # Get GPU index mapping from UUID
    uuid_result: subprocess.CompletedProcess[str] = subprocess.run(
        ["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
    )
    if uuid_result.returncode != 0:
        core.logger.warning(
            "Cannot map GPU processes to devices: nvidia-smi UUID query failed"
        )
        return []
    uuid_to_index: dict[str, int] = {}
    line: str
    for line in uuid_result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        parts: list[str] = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            try:
                uuid_to_index[parts[1]] = int(parts[0])
            except ValueError:
                core.logger.warning("Skipping GPU UUID line with bad index: %s", line)

    util: dict[tuple[int, int], tuple[float | None, float | None]] = (
        _gpu_process_utilization()
    )

    found: list[dict[str, Any]] = []
    for line in result.stdout.strip().split("\n"):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            e: ValueError | IndexError
            try:
                gpu_uuid: str = parts[0]
                if gpu_uuid not in uuid_to_index:
                    core.logger.warning("Skipping process on unmapped GPU %s", gpu_uuid)
                    continue
                pid: int = int(parts[1])
                nvidia_name: str = parts[2]
                # Get sanitized process info from /proc
                info: dict[str, str] = processes.get_sanitized_process_info(
                    pid, Path(nvidia_name).name, nvidia_name
                )
                gpu_index: int = uuid_to_index[gpu_uuid]
                sm: float | None
                membw: float | None
                sm, membw = util.get((gpu_index, pid), (None, None))
                found.append(
                    {
                        "gpu_index": gpu_index,
                        "pid": pid,
                        "name": info["name"],
                        "path": info["path"],
                        "gpu_memory_mib": float(parts[3]),
                        # SM and memory-bandwidth utilization of this pid on this
                        # GPU over pmon's 1 s sample; None when the driver had no
                        # sample for it (an idle process, or pmon unavailable).
                        "gpu_util_percent": sm,
                        "gpu_mem_util_percent": membw,
                    }
                )
            except (ValueError, IndexError) as e:
                core.logger.warning(
                    "Skipping malformed GPU process line: %s (%s)", line, e
                )

    return found


@router.get("/api/gpu-processes")
async def gpu_processes() -> Response:
    """Get processes using GPU from nvidia-smi."""

    async def read() -> list[dict[str, Any]]:
        try:
            return await asyncio.to_thread(_get_gpu_processes)
        except FileNotFoundError:
            core.logger.debug("nvidia-smi not found for GPU processes")
        except subprocess.TimeoutExpired:
            core.logger.warning("nvidia-smi timed out for GPU processes")
        return []

    # Three nvidia-smi runs per read; under the UI's fastest poll (1 s), so one
    # read serves every browser. The empty result is kept too: a box without
    # nvidia-smi would otherwise try to start it on every request.
    result: list[dict[str, Any]] = await core._cached("gpu-processes", 0.9, read)
    return core.json_response(result)


@router.get("/api/disk-io")
async def disk_io_snapshot() -> Response:
    """Whole-device activity with explicit completeness; raw /4/diskio stays raw."""
    rows: Any = None
    async with core._glances_client() as client:
        try:
            response = await client.get(
                f"{core.state.glances_url}/api/4/diskio", timeout=5.0
            )
            if response.status_code == 200:
                rows = response.json()
        except (httpx.HTTPError, ValueError):
            pass
    caps = core._RateCaps()
    sample = await asyncio.to_thread(_disk_sample, rows, caps)
    sample["rate_capped"] = caps.note(
        {d["device"]: d["name"] for d in sample["drives"]}
    )
    return core.json_response(sample)


@router.get("/api/network-io")
async def network_io_snapshot() -> Response:
    """Off-machine totals and every interface's own rates; /4/network stays raw."""
    rows: Any = None
    async with core._glances_client() as client:
        try:
            response = await client.get(
                f"{core.state.glances_url}/api/4/network", timeout=5.0
            )
            if response.status_code == 200:
                rows = response.json()
        except (httpx.HTTPError, ValueError):
            pass
    caps = core._RateCaps()
    sample = await asyncio.to_thread(_network_sample, rows, caps)
    sample["rate_capped"] = caps.note({})
    return core.json_response(sample)


_filesystem_alarm_cache: dict[str, Any] = {"at": -math.inf, "data": None}
_alarm_dataset_rates = storage.DatasetRates()
# The capacity checks themselves failing is an alarm: a disk or mount in a state
# nothing expected must be loud, not a note. Glances HTTP failures get this many
# failed passes first (about 90 s). Local collection timeouts and unexpected
# errors alarm at once. A successful check clears it.
FILESYSTEM_CHECK_KEY: Final[str] = "filesystem/checks"
FILESYSTEM_CHECK_GRACE: Final[int] = 3
_filesystem_check_failures: int = 0


async def refresh_filesystem_capacity(raised: dict[str, str] | None = None) -> None:
    """Read the filesystems and judge their capacity alarms; ``raised`` are the
    filesystem alarms the tracker holds now, with their severity. Never raises:
    a failure becomes the FILESYSTEM_CHECK_KEY alarm, so it cannot stop the
    tracker's pass for every other source."""
    global _filesystem_check_failures
    try:
        async with core._glances_client() as client:
            response = await client.get(
                f"{core.state.glances_url}/api/4/fs", timeout=10.0
            )
            response.raise_for_status()
            rows = await filesystem_rows(response.json(), _alarm_dataset_rates)
        found = hostcheck.filesystem_capacity(rows, core.FILESYSTEM_ALARMS, raised)
        found.checked.append(FILESYSTEM_CHECK_KEY)
        _filesystem_check_failures = 0
    except Exception as error:
        _filesystem_check_failures += 1
        unreachable: bool = isinstance(error, httpx.HTTPError)
        if not unreachable:
            core.logger.exception("Filesystem capacity checks failed")
        detail: str = str(error) or type(error).__name__
        found = hostcheck.Findings(
            notes=[f"Filesystem capacity checks unavailable: {detail}"], partial=True
        )
        if not unreachable or _filesystem_check_failures >= FILESYSTEM_CHECK_GRACE:
            found.alarms.append(
                {
                    "key": FILESYSTEM_CHECK_KEY,
                    "text": f"Filesystem capacity checks failing: {detail}",
                    "value": "critical",
                    "severity": "critical",
                }
            )
    _filesystem_alarm_cache.update(at=time.monotonic(), data=found)


def filesystem_capacity_findings() -> hostcheck.Findings:
    cached = _filesystem_alarm_cache.copy()
    if cached["data"] is None or time.monotonic() - cached["at"] > 90:
        return hostcheck.Findings(
            notes=["Filesystem capacity checks pending or stale"], partial=True
        )
    return cached["data"]


@router.get("/api/4/fs")
async def proxy_fs(request: Request) -> Response:
    """Serve the same filesystem normalization used by recording."""
    glances_url: str = request.app.state.glances_url
    client: httpx.AsyncClient
    async with core._glances_client() as client:
        error: httpx.RequestError | ValueError | OSError
        try:
            resp: httpx.Response = await client.get(
                f"{glances_url}/api/4/fs", timeout=10.0
            )
            if resp.status_code == 200:
                body: str = json.dumps(
                    await filesystem_rows(resp.json(), _live_dataset_rates)
                )
                return Response(content=body, media_type="application/json")
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type="application/json",
            )
        except (httpx.RequestError, ValueError, OSError) as error:
            core.logger.error("Glances fs API unavailable: %s", error)
            return core.json_response([], status_code=502)


# ---------------------------------------------------------------------------
# System mail: smartd / mdadm / cron notifications delivered by a local-only MTA
# to the service user's mbox spool (root aliased to that user in /etc/aliases).
# Only the count and the newest subjects are served; the full text is read with
# mail(1) on the box.
# ---------------------------------------------------------------------------

# systemd's User= sets $USER, and getpass falls back to the password database.
MAIL_SPOOL: Final[str] = f"/var/mail/{getpass.getuser()}"
MAIL_LIMIT: Final[int] = 10


def _redact_cron_subject(subject: str) -> str:
    """Reduce cron's "Cron <user@host> <command line>" subject to the program's
    name: the command line can carry a token or password, and subjects are served
    unauthenticated. Other subjects pass through unchanged.

    Words are split the way the shell would (quotes, and operators like > and &&),
    so a quoted value with spaces stays one word. Anything that can't be split
    that way, $(...) and backticks, or a name that isn't a plain file name leaves
    only "Cron <user@host>": the fallback hides the command rather than guess.
    """
    m: re.Match[str] | None = re.fullmatch(r"(Cron <[^>]*>)\s+(.*)", subject, re.S)
    if m is None:
        return subject
    command: str = m.group(2)
    if "$(" in command or "`" in command:
        return m.group(1)
    lexer: shlex.shlex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words: list[str]
    try:
        words = list(lexer)
    except ValueError:  # unbalanced quotes
        return m.group(1)
    # Leading VAR=value words are environment assignments, not the program (and a
    # usual place for a secret). One with $ may be ${X:-a b}, which the shell keeps
    # as one word but shlex splits, so a piece of its value would become the program.
    while words and re.match(r"[A-Za-z_]\w*=", words[0]):
        if "$" in words.pop(0):
            return m.group(1)
    if not words:
        return m.group(1)
    name: str = processes._sanitize_process_argv(words)["name"]
    if not re.fullmatch(r"[\w.+-]+", name):
        return m.group(1)
    return f"{m.group(1)} {name}"


def _get_mail(path: str = MAIL_SPOOL, limit: int = MAIL_LIMIT) -> dict[str, Any]:
    """Message count and the newest ``limit`` subjects of an mbox spool (sync). Never raises."""
    result: dict[str, Any] = {
        "status": "ok",
        "detail": None,
        "path": path,
        "count": 0,
        "unreadable": 0,
        "messages": [],
    }
    try:
        # create=False: a mistyped path must not create an empty spool. The box is
        # never flushed, so it never writes.
        box: mailbox.mbox = mailbox.mbox(path, create=False)
        try:
            keys: list[str] = box.keys()
            result["count"] = len(keys)
            key: str
            for key in reversed(keys[-limit:]):
                e: Exception
                try:
                    msg: email.message.EmailMessage[Any, Any] = (
                        email.message_from_bytes(
                            box.get_bytes(key), policy=email.policy.default
                        )
                    )
                    # With policy.default the header is a DateHeader whose .datetime
                    # is None on garbage; the header itself is None when absent.
                    d: Any = msg["Date"]
                    entry: dict[str, Any] = {
                        "date_epoch": (
                            d.datetime.timestamp()
                            if d is not None and d.datetime is not None
                            else None
                        ),
                        "subject": _redact_cron_subject(str(msg.get("Subject", "")))
                        or "(no subject)",
                    }
                except Exception as e:
                    # Never skipped: the row itself says this message could not be
                    # parsed, the readable ones around it still show, and the count
                    # of these turns the whole card red (renderMail) -- loud, nothing hidden.
                    result["unreadable"] += 1
                    entry = {
                        "date_epoch": None,
                        "subject": f"unreadable message ({type(e).__name__})",
                        "error": type(e).__name__,
                    }
                result["messages"].append(entry)
        finally:
            box.close()
    except mailbox.NoSuchMailboxError:
        result["status"] = "missing"
    except Exception as e:
        # One bad message or an unreadable spool must not take the card down; say why.
        result["status"] = "error"
        result["detail"] = type(e).__name__
    return result


_mail_cache: dict[str, Any] = {"key": None, "result": None}


def _get_mail_cached() -> dict[str, Any]:
    """Re-read the spool when its contents, identity or access metadata changes."""
    global _mail_cache
    try:
        st: os.stat_result = os.stat(MAIL_SPOOL)
    except OSError:
        return _get_mail()  # missing or unreadable: cheap, and reports why
    # Access metadata matters even on filesystems whose timestamps are coarse:
    # fixing an unreadable spool must invalidate a cached permission error.
    key: tuple[int, ...] = (
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mode,
        st.st_uid,
        st.st_gid,
    )
    cached = _mail_cache
    if cached["key"] == key:
        return cached["result"]
    result = _get_mail()
    _mail_cache = {"key": key, "result": result}
    return result


@router.get("/api/mail")
async def mail() -> Response:
    """Local system mail: count and newest subjects. Always 200; ``status`` says why not."""
    result: dict[str, Any] = await asyncio.to_thread(_get_mail_cached)
    return core.json_response(result)


# ---------------------------------------------------------------------------
# Hardware health: the root collector (collector/health-collect.sh, every
# 15 min on a systemd timer) writes one JSON file with the alarm
# rules already applied (``alarms``). The dashboard serves it as-is plus a
# freshness status, so the web process never needs smartctl, ipmitool or sudo.
# ---------------------------------------------------------------------------

STATE_PATH: Final[str] = "/var/lib/horatio/state.json"
STATE_STALE_SEC: Final[int] = 60 * 60  # four missed 15-min runs
# The 60 s sensors snapshot (fans, chassis temps, BMC + RAPL power) written by
# health-sensors.sh next to state.json; the full collector alarms past 300 s too.
SENSORS_PATH: Final[str] = "/var/lib/horatio/sensors.json"
SENSORS_STALE_SEC: Final[int] = 300


def _get_storage_health(
    path: str = STATE_PATH, stale_sec: int = STATE_STALE_SEC
) -> dict[str, Any]:
    """A collector snapshot plus ``status``/``age_sec`` (sync). Never raises."""
    result: dict[str, Any] = {
        "status": "ok",
        "detail": None,
        "age_sec": None,
        "path": path,
    }
    e: OSError | ValueError
    try:
        f: BinaryIO
        with open(path, "rb") as f:
            state: Any = json.load(f)
    except FileNotFoundError:
        result["status"] = "missing"
        return result
    except (OSError, ValueError) as e:
        result["status"] = "error"
        result["detail"] = type(e).__name__
        return result
    if not isinstance(state, dict):
        result["status"] = "error"
        result["detail"] = "not a JSON object"
        return result
    ts: Any = state.get("ts")
    # json.load accepts NaN/Infinity and ints of any length; those are an error.
    stamp: float | None = core._num(ts)
    if stamp is not None:
        result["age_sec"] = int(time.time() - stamp)
        if stamp > time.time() + 5:
            result["status"] = "error"
            result["detail"] = "snapshot timestamp is in the future"
        elif result["age_sec"] > stale_sec:
            result["status"] = "stale"
    else:
        # No ts (or a non-number) can never be "ok": nothing would ever go stale.
        result["status"] = "error"
        result["detail"] = "ts missing" if ts is None else "ts is not a finite number"
    # The collector's own keys first, so status/age/path can never be overridden.
    return {**state, **result}


ZFS_CACHE_SEC: Final[float] = 60.0
# Pools this server has seen, so one that disappears is an alarm (zfs.py).
ZFS_SEEN_FILE: Final[Path] = core.LOGS_DIR / "zfs-pools.json"
_zfs_lock: _thread.LockType = threading.Lock()
_zfs_cache: dict[str, Any] = {"at": -math.inf, "data": None}
_zfs_dataset_identities: dict[str, dict[str, str]] = {}


def get_zfs() -> tuple[hostcheck.Findings, dict[str, Any]]:
    """zfs.zfs_findings with config.json zfs_pools / zfs_scrub_max_days, cached
    (sync): zpool runs at most once a minute."""
    global _zfs_dataset_identities
    with _zfs_lock:
        now: float = time.monotonic()
        if now - _zfs_cache["at"] < ZFS_CACHE_SEC and _zfs_cache["data"]:
            return _zfs_cache["data"]
        data: tuple[hostcheck.Findings, dict[str, Any]] = zfs.zfs_findings(
            core._CONFIG.get("zfs_pools"),
            core._CONFIG.get("zfs_scrub_max_days"),
            ZFS_SEEN_FILE,
        )
        details, summary = zfs.storage_details(data[1], core.ZFS_STORAGE_CONFIG)
        if summary.get("datasets_status") == "ok":
            _zfs_dataset_identities = {
                d["name"]: {"name": d["name"], "id": d["id"]}
                for d in summary.get("datasets", [])
            }
        found = data[0].merge(details)
        data = (found, {**summary, "alarms": found.alarms})
        _zfs_cache.update(at=time.monotonic(), data=data)
        return data
