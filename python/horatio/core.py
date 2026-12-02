"""Shared by every other file: paths, config.json and the settings read from it,
the logger, the shared `state`, the Glances HTTP clients, the password check,
the JSONL append and tail-read primitives, and small numeric and parsing helpers.

Imports no other application file, only the libraries (measurements, storage, ...).
Put a thing here only when two or more files use it.
"""

from __future__ import annotations

import _thread
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Final, NamedTuple, TypeVar

import httpx
from fastapi import Request
from fastapi.responses import Response
from starlette.datastructures import State

from horatio import drive_presence, hostcheck, netio, storage, zfs
from horatio.measurements import number as _num

_MEASUREMENT_SCOPE = secrets.token_hex(8)

# Most startup warnings a server keeps until setup_logging (see below).
STARTUP_WARNINGS_KEPT: Final[int] = 200


class _StartupWarnings(logging.Handler):
    """Warnings given while the server loads (config.json problems), before
    app.setup_logging opens server.log. Each still goes to stderr at once, as
    Python's last-resort output did; setup_logging copies the kept ones into
    server.log, so a bad setting is in the log people read, not only the journal."""

    def __init__(self: _StartupWarnings) -> None:
        super().__init__(logging.WARNING)
        self.kept: list[logging.LogRecord] = []

    def emit(self: _StartupWarnings, record: logging.LogRecord) -> None:
        if len(self.kept) < STARTUP_WARNINGS_KEPT:
            self.kept.append(record)
        try:
            sys.stderr.write(self.format(record) + "\n")
        except Exception:
            self.handleError(record)


def _keep_startup_warnings() -> _StartupWarnings:
    log: logging.Logger = logging.getLogger("dashboard")
    # Loading the app again (each unit test does) replaces the last one's.
    for old in [h for h in log.handlers if type(h).__name__ == "_StartupWarnings"]:
        log.removeHandler(old)
    handler: _StartupWarnings = _StartupWarnings()
    log.addHandler(handler)
    return handler


startup_warnings: Final[_StartupWarnings] = _keep_startup_warnings()

# The python/ folder: this package's parent, where tui.py sits.
SOURCE_DIR: Final[Path] = Path(__file__).resolve().parent.parent
ROOT_DIR: Final[Path] = SOURCE_DIR.parent

STATIC_DIR: Final[Path] = ROOT_DIR / "static"
INDEX_FILE: Final[Path] = ROOT_DIR / "index.html"
THEMES_DIR: Final[Path] = ROOT_DIR / "themes"
LOGS_DIR: Final[Path] = ROOT_DIR / "logs"
HISTORY_FILE: Final[Path] = LOGS_DIR / "history.jsonl"
# Start small, then grow the read window to cover the requested time range.
HISTORY_INITIAL_TAIL_READ: Final[int] = 1024 * 1024
# Record fields /api/history leaves out because they dwarf the rest (a 72-core
# box writes ~70 temps per record; the process rows are several KB): a card
# that draws one asks for it alone via /api/history/field/<name>.
HISTORY_SIDE_FIELDS: Final[frozenset[str]] = frozenset(
    {"processes", "temps", "plugin_cards", "containers"}
)
# One line per round of service checks (http_targets). Its own file: the checks
# run every minute, history records every ten. Never rotated, like history.jsonl;
# the name must not match scripts/history-merge.sh's history-*.jsonl.gz glob.
SERVICES_FILE: Final[Path] = LOGS_DIR / "services.jsonl"
PASSWORD_FILE: Final[Path] = ROOT_DIR / ".password"
CONFIG_FILE: Final[Path] = ROOT_DIR / "config.json"


def _read_stamp(path: Path) -> str | None:
    """A version file's text, stripped, or None when it is missing or empty."""
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


# VERSION is the release (docs/operations.md: Versions and updates); .build is the commit
# install.sh saw (`git describe`), so a box tracking main tells its pulls apart.
VERSION: Final[str] = _read_stamp(ROOT_DIR / "VERSION") or "unknown"
BUILD: Final[str | None] = _read_stamp(ROOT_DIR / ".build")
DEFAULT_PORT: Final[int] = 8080
DEFAULT_GLANCES_PORT: Final[int] = 61208
# All interfaces by default (the dashboard is meant to be reached from other
# devices); override with --host 127.0.0.1 to keep it local-only.
DEFAULT_HOST: Final[str] = "0.0.0.0"


def _load_config() -> dict[str, Any]:
    """Load config.json, the per-machine config install.sh creates from
    config.example.json. Missing or malformed is fatal on purpose: silently
    running on defaults is how a box ends up pinging the wrong router for
    months."""
    if not CONFIG_FILE.exists():
        sys.exit(
            f"{CONFIG_FILE} is missing: run ./install.sh, or "
            f"cp {CONFIG_FILE.parent / 'config.example.json'} {CONFIG_FILE}"
        )
    e: json.JSONDecodeError
    try:
        cfg: Any = json.loads(CONFIG_FILE.read_text())
    except json.JSONDecodeError as e:
        sys.exit(f"{CONFIG_FILE}: invalid JSON: {e}")
    if not isinstance(cfg, dict):
        sys.exit(f"{CONFIG_FILE}: must be a JSON object, got {type(cfg).__name__}")
    return cfg


def _cfg_int(
    cfg: dict[str, Any],
    key: str,
    default: int,
    lo: int,
    hi: int,
    section: str = "history",
) -> int:
    """Read an int setting from one config.json section, clamped to [lo, hi].

    For ``history`` the bounds are the same ones /api/history/settings enforces.
    Unvalidated, an out-of-range config value produces a silently degenerate
    recorder: ``"sample_count": 0`` makes ``range(0)`` take no samples at all, so
    every ping target is recorded as a full outage that never actually happened.
    """
    value: Any = cfg.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not (lo <= value <= hi):
        logging.getLogger("dashboard").warning(
            "config.json %s.%s=%r is invalid or outside [%d, %d]; using %d",
            section,
            key,
            value,
            lo,
            hi,
            default,
        )
        return default
    return value


def _cfg_num(
    cfg: dict[str, Any],
    key: str,
    default: float,
    lo: float,
    hi: float,
    section: str,
) -> float:
    """Read a numeric (int or float) setting, like _cfg_int. The range check
    also rejects inf and NaN (every comparison with them is False)."""
    value: Any = cfg.get(key, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not (lo <= value <= hi)
    ):
        logging.getLogger("dashboard").warning(
            "config.json %s.%s=%r is invalid or outside [%g, %g]; using %g",
            section,
            key,
            value,
            lo,
            hi,
            default,
        )
        return float(default)
    return float(value)


_CONFIG: Final[dict[str, Any]] = _load_config()
try:
    DRIVE_PRESENCE_CONFIG: Final[dict[str, Any]] = drive_presence.settings(
        _CONFIG.get("drive_presence", {})
    )
    DISK_IO_CONFIG: Final[dict[str, Any]] = storage.settings(_CONFIG.get("disk_io", {}))
    FILESYSTEM_CONFIG: Final[dict[str, Any]] = storage.settings(
        _CONFIG.get("filesystems", {})
    )
    # The browser applies voltage display rules; a typo must not pass silently.
    storage.settings(_CONFIG.get("voltage", {}), "voltage")
    NETWORK_IO_CONFIG: Final[dict[str, Any]] = netio.settings(
        _CONFIG.get("network_io", {})
    )
    ZFS_STORAGE_CONFIG: Final[dict[str, Any]] = zfs.storage_settings(
        _CONFIG.get("zfs_storage", {})
    )
    FILESYSTEM_ALARMS: Final[dict[str, dict[str, float]]] = (
        hostcheck.filesystem_alarm_settings(_CONFIG.get("filesystem_alarms", {}))
    )
    ALARM_HELD_EXPIRE_DAYS = _CONFIG.get("alarm_held_expire_days", 30)
    if ALARM_HELD_EXPIRE_DAYS is not None and (
        isinstance(ALARM_HELD_EXPIRE_DAYS, bool)
        or not isinstance(ALARM_HELD_EXPIRE_DAYS, (int, float))
        or not 0 < ALARM_HELD_EXPIRE_DAYS <= 36500
    ):
        raise ValueError(
            "alarm_held_expire_days must be a positive number up to 36500, or null"
        )
    _power_components = _CONFIG.get("power_components", {})
    # A misspelt key (say "exlude") would otherwise be ignored without a word.
    if (
        not isinstance(_power_components, dict)
        or set(_power_components) - {"include", "exclude"}
    ) or any(
        not isinstance(_power_components.get(key, []), list)
        or any(
            not isinstance(s, str) or not s or ":" not in s
            for s in _power_components.get(key, [])
        )
        for key in ("include", "exclude")
    ):
        raise ValueError(
            "power_components include/exclude must be lists of source:selector strings"
        )
    if not isinstance(_CONFIG.get("alarm_latch", []), list) or any(
        not isinstance(p, str)
        or ":" not in p
        or p.split(":", 1)[0]
        not in {"state", "sensors", "dashboard", "plugin_cards", "containers"}
        or not p.split(":", 1)[1]
        for p in _CONFIG.get("alarm_latch", [])
    ):
        raise ValueError(
            "alarm_latch must be a list of source:keyglob patterns for tracked alarm sources"
        )
except ValueError as error:
    sys.exit(f"{CONFIG_FILE}: {error}")

# History recording settings: HISTORY_SETTINGS below is the one list of their
# names, defaults and ranges, for config.json and the settings API alike.
_history_cfg: dict[str, Any] = _CONFIG.get("history", {})
if not isinstance(_history_cfg, dict):
    # `"history": null` or a scalar would otherwise raise in _cfg_int at import.
    logging.getLogger("dashboard").warning(
        "config.json: 'history' is not an object; using defaults"
    )
    _history_cfg = {}
# Per-request read budget; reaching it reports truncation, never deletes data.
# The same key uses a smaller default on Lua routers. Changes require a restart.
# Any positive MiB, fractions included, from about a KiB up to 64 GiB. The
# default holds a day of a busy BMC box's records (about 50 KiB every 29 s,
# some 150 MiB a day), so its 24 h charts are not cut short.
HISTORY_MAX_TAIL_READ: Final[int] = int(
    _cfg_num(_history_cfg, "max_read_mb", 192, 0.001, 65536, "history") * 1024 * 1024
)


class HistorySetting(NamedTuple):
    """One recording setting: its key in config.json's "history" section and in
    /api/history/settings, the core.state attribute holding the running value,
    and its built-in default. Whole-number settings also have an inclusive range
    and a unit for the range error; True/False settings have neither."""

    key: str
    attr: str
    default: int | bool
    lo: int = 0
    hi: int = 0
    unit: str = ""


# In the order /api/history/settings lists them.
HISTORY_SETTINGS: Final[tuple[HistorySetting, ...]] = (
    HistorySetting(
        "record_interval", "history_record_interval", 600, 10, 86400, " seconds"
    ),
    HistorySetting(
        "sample_duration", "history_sample_duration", 10, 1, 300, " seconds"
    ),
    HistorySetting("sample_count", "history_sample_count", 5, 1, 100),
    # Minimum gap between manual "record now" requests; 0 disables the limit.
    HistorySetting(
        "min_record_interval", "manual_record_min_interval", 60, 0, 3600, " seconds"
    ),
    HistorySetting("ping_enabled", "ping_enabled", True),
    # Per-process history: each record then carries the top `process_count`
    # processes by CPU and by RSS plus every process holding GPU memory (see
    # build_process_records).
    HistorySetting("processes_enabled", "history_processes_enabled", False),
    HistorySetting("process_count", "history_process_count", 10, 1, 50),
)


def _cfg_history(setting: HistorySetting) -> int | bool:
    """A setting's startup value from config.json, or its default if invalid."""
    if isinstance(setting.default, bool):
        value: Any = _history_cfg.get(setting.key, setting.default)
        if not isinstance(value, bool):
            logging.getLogger("dashboard").warning(
                "config.json history.%s=%r is not a boolean; using %s",
                setting.key,
                value,
                str(setting.default).lower(),
            )
            return setting.default
        return value
    return _cfg_int(_history_cfg, setting.key, setting.default, setting.lo, setting.hi)


# Startup values; the settings API changes the running ones on core.state, and
# a restart returns to these.
HISTORY_DEFAULTS: Final[dict[str, int | bool]] = {
    setting.key: _cfg_history(setting) for setting in HISTORY_SETTINGS
}
# Upper bound on the window any history read accepts. A long window parses up to
# HISTORY_MAX_TAIL_READ of JSON into memory (hundreds of MB of Python objects),
# and /text keeps that result in _history_cache; a small box can lower it.
HISTORY_MAX_HOURS: Final[float] = _cfg_num(
    _history_cfg, "max_hours", 8760, 0.1, 8760, "history"
)


def _read_limits(cfg: dict[str, Any]) -> tuple[float, float]:
    """(network_mbps, disk_io_mbps) ceilings from config.json's "limits".

    Glances' rates are a counter delta over its own elapsed time and now and then
    come out absurd (counter wrap, interface churn). Each interface's and each
    drive's samples are clamped to these when a record is collected (_RateCaps);
    totals are not capped. Records from before the caps are clamped when served
    (clamp_record_rates). Read once at startup.
    Defaults: 10 Gbit/s ~ 1250 MB/s; a PCIe 5 NVMe ~ 15 GB/s.
    """
    limits: Any = cfg.get("limits", {})
    if not isinstance(limits, dict):
        logging.getLogger("dashboard").warning(
            "config.json: 'limits' is not an object; using defaults"
        )
        limits = {}
    return (
        _cfg_num(limits, "network_mbps", 1250.0, 1, 1e9, "limits"),
        _cfg_num(limits, "disk_io_mbps", 15000.0, 1, 1e9, "limits"),
    )


_LIMITS: Final[tuple[float, float]] = _read_limits(_CONFIG)
MAX_NETWORK_MBPS: Final[float] = _LIMITS[0]
MAX_DISK_IO_MBPS: Final[float] = _LIMITS[1]


# Password hashing
PBKDF2_ITERATIONS: Final[int] = 600_000

logger: logging.Logger = logging.getLogger("dashboard")

# Runtime settings and handles (the Glances URL, the recorder's task, the history
# settings), shared by every file. app.py makes this the FastAPI application's own
# state object, so `APP.state` and `core.state` are the same thing.
state: State = State()

# Persistent clients avoid constructing an SSL context on every poll. Recording
# has its own pool so browser traffic cannot use up its Glances connections.
_glances_client_shared: httpx.AsyncClient | None = None
_glances_client_recording: httpx.AsyncClient | None = None


@asynccontextmanager
async def _glances_client(
    *, recording: bool = False
) -> AsyncIterator[httpx.AsyncClient]:
    """Borrow the selected pool, or own a temporary client outside lifespan."""
    shared: httpx.AsyncClient | None = (
        _glances_client_recording if recording else _glances_client_shared
    )
    if shared is not None:
        yield shared
        return
    client: httpx.AsyncClient
    async with httpx.AsyncClient() as client:
        yield client


@asynccontextmanager
async def _glances_clients() -> AsyncIterator[None]:
    """Own both pools for startup, service operation, and task shutdown."""
    global _glances_client_shared, _glances_client_recording
    limits: httpx.Limits = httpx.Limits(
        max_connections=20, max_keepalive_connections=10
    )
    async with (
        httpx.AsyncClient(limits=limits) as interactive,
        httpx.AsyncClient(limits=limits) as recording,
    ):
        _glances_client_shared = interactive
        _glances_client_recording = recording
        try:
            yield
        finally:
            _glances_client_shared = None
            _glances_client_recording = None


_T = TypeVar("_T")
# Server-side result caches (see _cached): key -> (monotonic time, value).
_cache_values: dict[str, tuple[float, Any]] = {}
_cache_locks: dict[str, asyncio.Lock] = {}


async def _cached(key: str, ttl: float, compute: Callable[[], Awaitable[_T]]) -> _T:
    """``compute()``'s result, reused for ``ttl`` seconds.

    Every open browser polls the same endpoints, and several of them start
    processes (ping, nvidia-smi) or call out (the public-IP lookup): without
    this each extra tab repeats that work. Concurrent callers share one
    computation, and a failure is raised to its caller and not kept. The value
    is shared between callers, so they must not change it.
    """
    hit: tuple[float, Any] | None = _cache_values.get(key)
    if hit is not None and time.monotonic() - hit[0] < ttl:
        return hit[1]
    async with _cache_locks.setdefault(key, asyncio.Lock()):
        hit = _cache_values.get(key)  # filled while this caller waited
        if hit is not None and time.monotonic() - hit[0] < ttl:
            return hit[1]
        value: _T = await compute()
        _cache_values[key] = (time.monotonic(), value)
        return value


def _hash_password(password: str) -> str:
    """Generate salt:hash string for a password using PBKDF2-HMAC-SHA256."""
    salt: bytes = secrets.token_bytes(16)
    hash_bytes: bytes = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"{salt.hex()}:{hash_bytes.hex()}"


def _save_password(password: str, path: Path | None = None) -> None:
    """Store the password's hash in PASSWORD_FILE, readable by its owner only
    from the moment it exists (the hash is an offline brute-force target). It is
    written to a new file and renamed over the old one, so an interrupted write
    keeps the old password and no reader sees a partial hash."""
    _atomic_write(
        path or PASSWORD_FILE, (_hash_password(password) + "\n").encode(), 0o600
    )


def _atomic_write(path: Path, data: bytes, mode: int = 0o666) -> None:
    """Replace ``path`` with ``data`` (sync): written to a new file beside it,
    synced to disk, then renamed over it. A reader sees the old content or the
    new, never part of either; a crash leaves the old file. The new file is
    created with ``mode`` (less the umask), so 0o600 is private from the start.
    The temporary file never outlives a failed write."""
    temporary: Path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor: int = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        try:
            output: BinaryIO = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)  # fdopen owns it only once it returns
            raise
        with output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _verify_password(password: str) -> bool:
    """Verify password against stored PBKDF2 hash. Returns False if no password file."""
    if not PASSWORD_FILE.exists():
        return False
    try:
        stored: str = PASSWORD_FILE.read_text().strip()
        salt_hex: str
        hash_hex: str
        salt_hex, hash_hex = stored.split(":", 1)
        salt: bytes = bytes.fromhex(salt_hex)
        expected_hash: bytes = bytes.fromhex(hash_hex)
    except (ValueError, FileNotFoundError):
        return False
    except OSError as e:  # e.g. written with sudo: root-owned, unreadable here
        logger.error("Cannot read %s: %s", PASSWORD_FILE, e)
        return False

    computed: bytes = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return hmac.compare_digest(computed, expected_hash)


# Throttle the password-verify endpoints. The PBKDF2 check is deliberately
# expensive (PBKDF2_ITERATIONS), so an unauthenticated client must not be able to
# spam it (CPU exhaustion) or brute-force freely. Track consecutive failures per
# client IP and lock that IP out for a spell once it crosses the threshold.
AUTH_MAX_FAILS: Final[int] = 5
AUTH_LOCKOUT_SEC: Final[int] = 60
_auth_failures: dict[
    str, tuple[int, float]
] = {}  # ip -> (consecutive_fails, locked_until)
# One KDF at a time: a burst of guesses must not fill the thread pool that the
# recorder and the threaded cards share.
_kdf_lock: asyncio.Lock = asyncio.Lock()


async def _verify_password_throttled(
    request: Request, password: str
) -> Response | None:
    """Verify ``password`` rate-limited per client IP.

    Returns an error Response to send back — 429 while the IP is locked out, 403 on
    a wrong password — or None when the password is correct. A correct password
    clears the IP's failure streak; the lockout is what makes the costly KDF
    unspammable.
    """
    ip: str = request.client.host if request.client else "unknown"
    now: float = time.time()
    fails: int
    until: float
    fails, until = _auth_failures.get(ip, (0, 0.0))
    if now < until:
        return json_response(
            {"error": "Too many attempts", "retry_after": int(until - now)},
            status_code=429,
        )
    if until:
        fails = 0  # a served lockout resets the streak so a returning user starts fresh
    # Count the attempt before the KDF runs, so concurrent guesses each see the
    # earlier ones and the lockout holds under a burst; a correct one clears it.
    fails += 1
    _auth_failures[ip] = (
        fails,
        now + AUTH_LOCKOUT_SEC if fails >= AUTH_MAX_FAILS else 0.0,
    )
    async with _kdf_lock:
        ok: bool = await asyncio.to_thread(_verify_password, password)
    if not ok:
        return json_response({"error": "Incorrect password"}, status_code=403)
    _auth_failures.pop(ip, None)
    return None


def _round(value: object, ndigits: int) -> float | None:
    """Round a metric, preserving None (unavailable) as None. Never raises."""
    value = _num(value)
    return round(value, ndigits) if value is not None else None


def json_response(
    body: object, status_code: int = 200, headers: dict[str, str] | None = None
) -> Response:
    """`body` as a JSON response, encoded with json.dumps' defaults. FastAPI's
    JSONResponse would change the bytes (compact separators, raw UTF-8) and
    refuse NaN, which clients of these endpoints already see."""
    return Response(
        content=json.dumps(body),
        status_code=status_code,
        headers=headers,
        media_type="application/json",
    )


_history_write_lock: _thread.LockType = threading.Lock()


def _append_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> None:
    """Append records as lines of ``path`` (history, services, events) in one
    write, so a batch is in the file whole or not at all. A tail that cannot be
    read raises rather than risk joining two records."""
    if not records:
        return
    line: bytes = b"".join(json.dumps(r).encode("utf-8") + b"\n" for r in records)
    path.parent.mkdir(exist_ok=True)
    f: BinaryIO
    with _history_write_lock, open(path, "a+b") as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            tail: bytes = f.read(1)
            if not tail:
                raise OSError(f"Cannot read the end of {path.name}")
            # Preserve a failed append's bytes, even an incomplete UTF-8 code
            # point. Separate them so the next valid record stays readable.
            if tail != b"\n":
                line = b"\n" + line
        f.seek(0, os.SEEK_END)
        f.write(line)
        f.flush()


def _clamp_rate(value: float, cap: float) -> float:
    """A rate in MB/s bounded to [0, cap]."""
    return min(max(value, 0.0), cap)


class _RateCaps:
    """Caps one record's rate samples per interface / per drive and remembers
    what went over, for the record's ``rate_capped`` note.

    A series is (metric, interface or disk name). ``sample`` takes Glances'
    bytes/s and returns MB/s. A sample over the cap counts as the cap; it is
    never dropped, since that would hide real traffic if the cap is set too low.
    A missing (None), non-finite or non-numeric rate is not a measurement: it
    remains None, so it can neither invent an idle measurement nor become a
    cap-height spike.
    """

    def __init__(self: _RateCaps) -> None:
        self.seen: dict[tuple[str, str], int] = {}
        self.hits: dict[tuple[str, str], list[float]] = {}

    def sample(
        self: _RateCaps, bytes_per_sec: object, cap: float, series: tuple[str, str]
    ) -> float | None:
        n: float | None = _num(bytes_per_sec)
        if n is None:
            return None  # Glances has no rate yet (its first reading, a new device)
        n /= 1e6
        self.seen[series] = self.seen.get(series, 0) + 1
        if n > cap:
            self.hits.setdefault(series, []).append(n)
        return _clamp_rate(n, cap)

    def note(self: _RateCaps, disk_labels: dict[str, str]) -> list[dict[str, Any]]:
        """``[{metric, interface | device [+ drive], samples, of, raw_max, cap}]``,
        one entry per series that went over its cap. ``samples`` of ``of`` counts
        that interface's or device's own samples in the burst; ``drive`` is the
        display label for a selected device (as in disk_io.drives)."""
        note: list[dict[str, Any]] = []
        metric: str
        name: str
        raw: list[float]
        for (metric, name), raw in sorted(self.hits.items()):
            entry: dict[str, Any] = {"metric": metric}
            if metric.startswith("network."):
                entry["interface"] = name
                cap: float = MAX_NETWORK_MBPS
            else:
                entry["device"] = name
                if name in disk_labels:
                    entry["drive"] = disk_labels[name]
                cap = MAX_DISK_IO_MBPS
            entry.update(
                samples=len(raw),
                of=self.seen.get((metric, name), len(raw)),
                raw_max=_round(max(raw), 2),
                cap=cap,
            )
            note.append(entry)
        return note


def _clamp_stats(stats: Any, cap: float) -> None:
    """Clamp the avg/min/max of one compute_stats block in place; None (an
    empty window) and anything that is not a number are left alone."""
    if not isinstance(stats, dict):
        return
    key: Any
    value: Any
    for key, value in stats.items():
        n: float | None = _num(value)
        if n is not None:
            stats[key] = _clamp_rate(n, cap)


def clamp_record_rates(record: dict[str, Any]) -> None:
    """Clamp a served record's rates to the configured limits, in place, if it
    predates the caps: network.in_mbps/out_mbps, disk_io.read_mbps/write_mbps
    and every disk_io.drives[] entry. A record with ``rate_caps`` was capped per
    interface / per drive when taken and is served as recorded. The file is
    never rewritten.
    """
    if "rate_caps" in record:
        return
    net: Any = record.get("network")
    if isinstance(net, dict):
        key: str
        for key in ("in_mbps", "out_mbps"):
            _clamp_stats(net.get(key), MAX_NETWORK_MBPS)
    dio: Any = record.get("disk_io")
    if isinstance(dio, dict):
        for key in ("read_mbps", "write_mbps"):
            _clamp_stats(dio.get(key), MAX_DISK_IO_MBPS)
        drives: Any = dio.get("drives")
        if isinstance(drives, list):
            drive: Any
            for drive in drives:
                if isinstance(drive, dict):
                    for key in ("read_mbps", "write_mbps"):
                        _clamp_stats(drive.get(key), MAX_DISK_IO_MBPS)


class _HistoryWindow(NamedTuple):
    """The parsed tail of the history file: what one read of it found."""

    stat: tuple[int, int]  # the file's (st_mtime_ns, st_size) when it was read
    size: int  # bytes of the file the window spans
    records: list[tuple[float, dict[str, Any]]]  # (epoch, record), in file order
    skipped: int  # non-empty lines that are not a record
    whole_file: bool  # the window starts at the file's first byte
    hit_cap: bool  # the byte cap stopped it from growing further


def _history_window_covers(
    window: _HistoryWindow, cutoff: float, since: float | None
) -> bool:
    """Whether the window holds every record a (cutoff, since) request can ask for:
    it starts at the file's start, or with a record older than the cutoff, or (with
    ``since``) with one at or before ``since``."""
    if window.whole_file:
        return True
    if not window.records:
        return False
    first_ts: float = window.records[0][0]
    return first_ts < cutoff or (since is not None and first_ts <= since)


def _parse_history_lines(data: bytes) -> tuple[list[tuple[float, dict[str, Any]]], int]:
    """Whole JSONL lines as (epoch, record) pairs with served rates clamped, and
    the count of non-empty lines that are not a record with a valid timestamp."""
    records: list[tuple[float, dict[str, Any]]] = []
    skipped: int = 0
    line: bytes
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            record: dict[str, Any] = json.loads(line)
            ts_str: str = (
                record.get("timestamp", "") if isinstance(record, dict) else ""
            )
            # Handle both formats: with and without Z suffix
            # (empty/missing/non-string timestamp raises ValueError -> skipped)
            if not isinstance(ts_str, str):
                raise ValueError("timestamp is not a string")
            ts_str = ts_str.replace("Z", "+00:00")
            ts: float = datetime.fromisoformat(ts_str).timestamp()
        except (json.JSONDecodeError, ValueError):
            skipped += 1
            continue
        clamp_record_rates(record)
        records.append((ts, record))
    return records, skipped


def _read_history_window(
    cutoff: float,
    since: float | None,
    initial_read_size: int = HISTORY_INITIAL_TAIL_READ,
    max_bytes: int = HISTORY_MAX_TAIL_READ,
    path: Path | None = None,
) -> _HistoryWindow:
    """Parse the tail of the history file (or ``path``, another JSONL file of
    timestamped records), growing the window (doubling) until it covers
    (cutoff, since) or reaches ``max_bytes``. Each doubling reads and
    parses only the part of the file the window did not hold yet. Raises OSError
    when the file cannot be read."""
    f: BinaryIO
    with open(path or HISTORY_FILE, "rb") as f:
        st: os.stat_result = os.fstat(f.fileno())
        size: int = st.st_size
        records: list[tuple[float, dict[str, Any]]] = []
        skipped: int = 0
        # Bytes from here to the end are parsed (it is the start of a line); None
        # until a read finds a line boundary to start from.
        parsed_from: int | None = None
        read_size: int = initial_read_size
        while True:
            capped: int = min(read_size, max_bytes)
            offset: int = max(0, size - capped)
            f.seek(offset)
            data: bytes = f.read(
                (size if parsed_from is None else parsed_from) - offset
            )
            if parsed_from is None:
                # An unterminated last line is a record still being appended,
                # not corruption: leave it for the next read.
                data = data[: data.rfind(b"\n") + 1]
            start: int | None = offset
            if offset > 0:
                # Drop the (likely partial) line the window starts in
                nl: int = data.find(b"\n")
                start = offset + nl + 1 if nl != -1 else None
                data = data[nl + 1 :] if nl != -1 else b""
            if start is not None:
                new_records: list[tuple[float, dict[str, Any]]]
                new_skipped: int
                new_records, new_skipped = _parse_history_lines(data)
                records = new_records + records
                skipped += new_skipped
                parsed_from = start
            window: _HistoryWindow = _HistoryWindow(
                stat=(st.st_mtime_ns, size),
                size=size - offset,
                records=records,
                skipped=skipped,
                whole_file=offset == 0,
                # offset > 0 with a maxed window means we can't grow further.
                hit_cap=offset > 0 and capped >= max_bytes,
            )
            if window.hit_cap or _history_window_covers(window, cutoff, since):
                if skipped:
                    logger.warning(
                        "History read: skipped %d malformed lines in %s",
                        skipped,
                        (path or HISTORY_FILE).name,
                    )
                if window.hit_cap and not _history_window_covers(window, cutoff, since):
                    logger.warning(
                        "History read: hit %d-byte cap before covering the range; "
                        "the window holds the most recent %d records",
                        max_bytes,
                        len(records),
                    )
                return window
            read_size *= 2


def _parse_since(since: str | None) -> float | None | Response:
    """The ``since`` query parameter (any ISO 8601 timestamp; the browser sends
    the previous response's ``now`` minus a few minutes) as epoch seconds; None
    when absent; a 400 Response when it does not parse."""
    if since is None or since == "":
        return None
    # An unencoded "+00:00" pasted into a URL arrives as " 00:00"; put the plus
    # back on the offset only (a space between date and time is valid ISO).
    text: str = re.sub(r"(:\d\d(?:\.\d+)?) (\d\d:\d\d)$", r"\1+\2", since.strip())
    text = text.replace("Z", "+00:00")
    # Python 3.10 accepts only three or six fractional digits. Normalize to
    # microseconds, matching newer fromisoformat's truncation of finer precision.
    text = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), text)
    try:
        dt: datetime = datetime.fromisoformat(text)
    except ValueError:
        return json_response(
            {"error": "since must be an ISO 8601 timestamp"}, status_code=400
        )
    # Records are UTC; a timestamp without an offset is read as UTC too, not as
    # the server's local time.
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def _clamp_hours(hours: float) -> float:
    """A requested history window, clamped to [0.1, history.max_hours]: too large
    a window is served as the largest allowed one, not refused."""
    return max(0.1, min(hours, HISTORY_MAX_HOURS))


def _read_boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


# The boot this server runs on, for the alarms it decides itself.
_BOOT_ID: Final[str | None] = _read_boot_id()


def _str_map(key: str, value_types: tuple[type, ...]) -> dict[str, Any]:
    """A config.json object of name -> value, or {} (with a warning) when it is
    not one. Entries of the wrong type are dropped."""
    raw: Any = _CONFIG.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning("config.json: %s must be an object; ignored", key)
        return {}
    return {
        k: v
        for k, v in raw.items()
        if isinstance(v, value_types) and not isinstance(v, bool) and v != ""
    }


# Display names for sensors ({"loc1": "I350 NIC"}); the dashboard applies them,
# records keep the sensor's own name. Here they let a temp_thresholds entry or a
# fans rule be written under either name.
# config.json sensor_labels names any sensor (temperature, fan, power); temp_labels is
# its older name, still read. sensor_labels wins where both name the same sensor.
TEMP_LABELS: Final[dict[str, str]] = {
    **_str_map("temp_labels", (str,)),
    **_str_map("sensor_labels", (str,)),
}
# A sensor's own limit in °C, for sensors that run hot by design.
TEMP_THRESHOLDS: Final[dict[str, float]] = _str_map("temp_thresholds", (int, float))
