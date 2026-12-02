#!/usr/bin/python3
"""Root Docker reader, independently scheduled; Python 3.10+ standard library.

Only the service parent writes the public snapshot. Each read runs in a bounded
child process: a stuck response or worker thread cannot accumulate across rounds.
Counter baselines live only in that parent's memory and reset on service restart.
No imports from the dashboard, checkout or user virtual environment are needed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import http.client
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA = 1
MAX_CONTAINERS = 512
MAX_RESPONSE = 8 * 1024 * 1024
MAX_WORKER_RESULT = 16 * 1024 * 1024
MAX_CONFIG = 1024 * 1024
FULL_ID = re.compile(r"[a-f0-9]{64}")
NAME = re.compile(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
METRICS = (
    "cpu_percent",
    "memory_bytes",
    "memory_limit_bytes",
    "read_bytes_s",
    "write_bytes_s",
    "rx_bytes_s",
    "tx_bytes_s",
)
API_MIN = (1, 41)  # non-streaming, one-shot stats supported
API_MAX = (1, 51)
CONCURRENCY = 8
REQUEST_TIMEOUT = 3.0


class ReadError(Exception):
    """A public, bounded error; never include Docker's response body."""


class Missing(ReadError):
    pass


def finite(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if value >= 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def configuration(path: Path) -> tuple[bool, int]:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_CONFIG + 1)
    except FileNotFoundError:
        return False, 60
    except OSError:
        raise ReadError("Cannot read root collector configuration") from None
    try:
        if len(data) > MAX_CONFIG:
            raise ValueError
        root = json.loads(data)
        if not isinstance(root, dict):
            raise ValueError
        value = root.get("containers", {})
        if not isinstance(value, dict) or set(value) - {"enabled", "every_s"}:
            raise ValueError
        enabled, every_s = value.get("enabled", False), value.get("every_s", 60)
        if type(enabled) is not bool or type(every_s) is not int:
            raise ValueError
        if not 10 <= every_s <= 300:
            raise ValueError
    except (ValueError, UnicodeError):
        raise ReadError(
            "Invalid containers configuration: enabled must be boolean and "
            "every_s an integer from 10 to 300"
        ) from None
    return enabled, every_s


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Docker:
    def __init__(self, path: str, deadline: float) -> None:
        self.path = path
        self.deadline = deadline
        self.prefix = ""

    def get(self, path: str) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ReadError("Docker collection deadline exceeded")
        connection = UnixHTTP(self.path, min(REQUEST_TIMEOUT, remaining))
        try:
            connection.request("GET", self.prefix + path)
            response = connection.getresponse()
            if response.status == 404:
                raise Missing("Docker object disappeared during collection")
            if response.status != 200:
                raise ReadError(f"Docker read failed (HTTP {response.status})")
            length = response.getheader("Content-Length")
            if length is not None and (
                not length.isdigit() or int(length) > MAX_RESPONSE
            ):
                raise ReadError("Docker response too large or malformed")
            body = bytearray()
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise ReadError("Docker collection deadline exceeded")
                if connection.sock is not None:
                    connection.sock.settimeout(min(REQUEST_TIMEOUT, remaining))
                chunk = response.read(min(65536, MAX_RESPONSE + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > MAX_RESPONSE:
                    raise ReadError("Docker response too large")
            return json.loads(body)
        except (OSError, http.client.HTTPException, ValueError):
            raise ReadError(
                "Docker socket read failed or returned invalid JSON"
            ) from None
        finally:
            connection.close()

    def negotiate(self) -> None:
        version = self.get("/version")
        if not isinstance(version, dict):
            raise ReadError("Invalid Docker API version response")

        def parse(value: Any) -> tuple[int, int]:
            if not isinstance(value, str) or not re.fullmatch(r"1\.\d{1,3}", value):
                raise ReadError("Invalid Docker API version")
            major, minor = value.split(".")
            return int(major), int(minor)

        maximum = parse(version.get("ApiVersion"))
        minimum = parse(version.get("MinAPIVersion", "1.12"))
        chosen = min(maximum, API_MAX)
        if chosen < max(minimum, API_MIN):
            raise ReadError("Docker API has no supported version (requires 1.41–1.51)")
        self.prefix = f"/v{chosen[0]}.{chosen[1]}"


def inventory(payload: Any) -> set[str]:
    if not isinstance(payload, list) or len(payload) > MAX_CONTAINERS:
        raise ReadError("Invalid or oversized Docker inventory")
    identities: set[str] = set()
    for item in payload:
        identity = mapping(item).get("Id")
        if (
            not isinstance(identity, str)
            or not FULL_ID.fullmatch(identity)
            or identity in identities
        ):
            raise ReadError("Invalid or duplicate Docker inventory identity")
        identities.add(identity)
    return identities


def inspection(payload: Any, identity: str) -> dict[str, Any]:
    raw = mapping(payload)
    state = mapping(raw.get("State"))
    name, status = raw.get("Name"), state.get("Status")
    if (
        raw.get("Id") != identity
        or not isinstance(name, str)
        or not NAME.fullmatch(name)
        or not isinstance(status, str)
        or status not in STATES
        or any(
            type(state.get(key)) is not bool
            for key in ("Running", "Paused", "Restarting", "Dead")
        )
    ):
        raise ReadError("Invalid Docker inspection identity or lifecycle")
    if state["Dead"]:
        status = "dead"
    elif state["Paused"]:
        status = "paused"
    elif state["Restarting"]:
        status = "restarting"
    elif status == "running" and not state["Running"]:
        raise ReadError("Contradictory Docker lifecycle")
    health = "none"
    if "Health" in state:
        health = mapping(state["Health"]).get("Status")
        if health not in ("healthy", "unhealthy", "starting"):
            health = "unknown"
    started_at = state.get("StartedAt")
    # Keep the exact bounded generation token; it need not be converted to epoch.
    if (
        not isinstance(started_at, str)
        or len(started_at) > 64
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT[0-9:.+-]+Z?", started_at)
    ):
        started_at = None
    count = raw.get("RestartCount")
    return {
        "id": "docker:" + identity,
        "container_id": identity,
        "engine": "docker",
        "name": name[1:],
        "state": status,
        "health": health,
        "restart_count": count if type(count) is int and count >= 0 else None,
        "started_at": started_at,
        "observed_at": time.time(),
        "observed_mono": time.monotonic(),
        "metrics_observed_at": None,
        "metrics_observed_mono": None,
        "metrics_status": "unavailable",
        **dict.fromkeys(METRICS),
    }


def device_counters(payload: Any) -> dict[str, dict[str, int | float]] | None:
    rows = mapping(payload).get("io_service_bytes_recursive")
    if not isinstance(rows, list):
        return None
    result: dict[str, dict[str, int | float]] = {"read": {}, "write": {}}
    for raw in rows:
        row = mapping(raw)
        operation = row.get("op")
        if not isinstance(operation, str) or operation.lower() not in result:
            continue
        major, minor, value = (
            row.get("major"),
            row.get("minor"),
            finite(row.get("value")),
        )
        if (
            type(major) is not int
            or type(minor) is not int
            or major < 0
            or minor < 0
            or value is None
        ):
            return None
        key = f"{major}:{minor}"
        counters = result[operation.lower()]
        if key in counters:
            return None
        counters[key] = value
    return result


def network_counters(payload: Any) -> dict[str, dict[str, int | float]] | None:
    if not isinstance(payload, dict):
        return None
    result: dict[str, dict[str, int | float]] = {"rx": {}, "tx": {}}
    for interface, raw in payload.items():
        if not isinstance(interface, str):
            return None
        row = mapping(raw)
        for direction in result:
            value = finite(row.get(direction + "_bytes"))
            if value is None:
                return None
            result[direction][interface] = value
    return result


def counter_rate(now: Any, before: Any, elapsed: float) -> float | None:
    if (
        not isinstance(now, dict)
        or not isinstance(before, dict)
        or now.keys() != before.keys()
    ):
        return None
    differences = []
    for key, value in now.items():
        old = finite(before.get(key))
        current = finite(value)
        if old is None or current is None or current < old:
            return None
        differences.append(current - old)
    value = sum(differences) / elapsed
    return value if finite(value) is not None else None


def resource_metrics(
    payload: Any,
    row: dict[str, Any],
    previous: dict[str, Any] | None,
    every_s: int,
    *,
    now: float | None = None,
    wall: float | None = None,
) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or payload.get("id", row["container_id"]) != row["container_id"]
    ):
        raise ReadError("Invalid Docker resource identity")
    now = time.monotonic() if now is None else now
    wall = time.time() if wall is None else wall
    cpu = mapping(payload.get("cpu_stats"))
    usage = mapping(cpu.get("cpu_usage"))
    memory = mapping(payload.get("memory_stats"))
    memory_details = mapping(memory.get("stats"))
    count = finite(cpu.get("online_cpus"))
    if count is None or count == 0:
        per_cpu = usage.get("percpu_usage")
        count = len(per_cpu) if isinstance(per_cpu, list) and per_cpu else None
    counters = {
        "started_at": row["started_at"],
        "at": now,
        "cpu": finite(usage.get("total_usage")),
        "system_cpu": finite(cpu.get("system_cpu_usage")),
        "online_cpus": count,
        "io": device_counters(payload.get("blkio_stats")),
        "network": network_counters(payload.get("networks")),
    }
    used = finite(memory.get("usage"))
    # Docker CLI's Linux definitions: total_inactive_file on cgroup v1,
    # inactive_file on v2. No usable cache field means adjusted RAM is unknown.
    cache = finite(memory_details.get("total_inactive_file"))
    if cache is None:
        cache = finite(memory_details.get("inactive_file"))
    if used is not None and cache is not None:
        row["memory_bytes"] = max(0, used - cache)
    row["memory_limit_bytes"] = finite(memory.get("limit"))
    row["metrics_observed_at"] = wall
    row["metrics_observed_mono"] = now
    old = previous or {}
    old_at = finite(old.get("at"))
    elapsed = now - old_at if old_at is not None else 0
    compatible = (
        row["started_at"] is not None
        and row["started_at"] == old.get("started_at")
        and 0 < elapsed <= 3 * every_s
    )
    if compatible:
        previous_cpu, previous_system = (
            finite(old.get("cpu")),
            finite(old.get("system_cpu")),
        )
        current_cpu, current_system = counters["cpu"], counters["system_cpu"]
        if (
            previous_cpu is not None
            and previous_system is not None
            and current_cpu is not None
            and current_system is not None
            and current_cpu >= previous_cpu
            and current_system > previous_system
            and count is not None
            and count == old.get("online_cpus")
        ):
            percent = (
                (current_cpu - previous_cpu)
                / (current_system - previous_system)
                * count
                * 100
            )
            row["cpu_percent"] = finite(percent)
        for group, fields in (
            ("io", (("read", "read_bytes_s"), ("write", "write_bytes_s"))),
            ("network", (("rx", "rx_bytes_s"), ("tx", "tx_bytes_s"))),
        ):
            current = mapping(counters[group])
            before = mapping(old.get(group))
            for source, destination in fields:
                row[destination] = counter_rate(
                    current.get(source), before.get(source), elapsed
                )
    present = sum(row[key] is not None for key in METRICS)
    row["metrics_status"] = (
        "ok" if present == len(METRICS) else "partial" if present else "error"
    )
    return counters


def collect(
    client: Docker, previous: dict[str, Any], every_s: int
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    client.negotiate()
    identities = inventory(client.get("/containers/json?all=1"))

    def inspect_one(identity: str) -> dict[str, Any] | None:
        try:
            return inspection(client.get(f"/containers/{identity}/json"), identity)
        except Missing:
            return None

    def inspect_many(ids: set[str]) -> dict[str, dict[str, Any] | None]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            return dict(zip(sorted(ids), pool.map(inspect_one, sorted(ids))))

    found = inspect_many(identities)
    if any(row is None for row in found.values()):
        # One relist resolves removals without trusting incomplete inspections.
        latest = inventory(client.get("/containers/json?all=1"))
        found = {key: value for key, value in found.items() if key in latest}
        retry = {key for key in latest if found.get(key) is None}
        found.update(inspect_many(retry))
        if any(row is None for row in found.values()):
            raise ReadError(
                "Docker inventory changed during inspection; retry next sample"
            )
    rows = [row for row in found.values() if row is not None]
    if len({row["name"] for row in rows}) != len(rows):
        raise ReadError("Ambiguous Docker container names")
    baselines: dict[str, Any] = {}

    def stats_one(row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        identity = row["container_id"]
        if row["state"] != "running":
            return identity, None
        try:
            raw = client.get(f"/containers/{identity}/stats?stream=false&one-shot=true")
            sampled_mono, sampled_at = time.monotonic(), time.time()
            # A restart during stats would mix generations. A second inspect is
            # required only to establish the counter sample's execution identity.
            after = inspection(client.get(f"/containers/{identity}/json"), identity)
            if after["state"] != "running" or after["started_at"] != row["started_at"]:
                row["metrics_status"] = "unavailable"
                return identity, None
            baseline = resource_metrics(
                raw,
                row,
                previous.get(identity),
                every_s,
                now=sampled_mono,
                wall=sampled_at,
            )
            return identity, baseline
        except ReadError:
            row["metrics_status"] = "error"
            return identity, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        for identity, baseline in pool.map(stats_one, rows):
            if baseline is not None:
                baselines[identity] = baseline
    return sorted(rows, key=lambda row: row["container_id"]), baselines


def outcome(rows: list[dict[str, Any]]) -> str:
    active = [row for row in rows if row["state"] == "running"]
    if all(row["metrics_status"] == "ok" for row in active):
        return "ok"
    return (
        "partial"
        if any(row[key] is not None for row in active for key in METRICS)
        else "error"
    )


def worker(socket_path: str, every_s: int, budget: float) -> int:
    try:
        data = sys.stdin.buffer.read(MAX_WORKER_RESULT + 1)
        if len(data) > MAX_WORKER_RESULT:
            raise ReadError("Counter baseline exceeds limit")
        previous = json.loads(data)
        if not isinstance(previous, dict) or len(previous) > MAX_CONTAINERS:
            raise ReadError("Invalid counter baseline")
        rows, baselines = collect(
            Docker(socket_path, time.monotonic() + budget), previous, every_s
        )
        result = {
            "status": "ok",
            "error": None,
            "metrics_status": outcome(rows),
            "rows": rows,
            "baselines": baselines,
        }
    except ReadError as error:
        result = {
            "status": "error",
            "error": str(error),
            "metrics_status": "error",
            "rows": [],
            "baselines": {},
        }
    except Exception:
        # No raw exception message: malformed Docker fields can contain secrets.
        result = {
            "status": "error",
            "error": "Docker collection failed",
            "metrics_status": "error",
            "rows": [],
            "baselines": {},
        }
    encoded = json.dumps(result, allow_nan=False).encode()
    if len(encoded) > MAX_WORKER_RESULT:
        return 1
    sys.stdout.buffer.write(encoded)
    return 0


def sample(
    socket_path: str, every_s: int, previous: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Reserve time for termination/publication before the next nominal deadline.
    budget = min(20.0, every_s * 0.75)
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--worker",
        "--socket",
        socket_path,
        "--every-s",
        str(every_s),
        # The worker's own deadline ends first: its stats calls then give up per
        # container and the lifecycle rows survive. The parent's kill is only for
        # a worker that hangs anyway (startup, or stuck past its deadline).
        "--budget",
        str(budget - 2),
    ]
    failure = {
        "status": "error",
        "metrics_status": "error",
        "error": "Docker collection failed",
        "rows": [],
    }
    # Temporary files bound parent memory even if a future worker regresses and
    # emits too much output. They are private and never expose raw Docker data.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
        source.write(json.dumps(previous, allow_nan=False).encode())
        source.seek(0)
        process = subprocess.Popen(
            command, stdin=source, stdout=target, stderr=subprocess.DEVNULL
        )
        try:
            process.wait(timeout=budget)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
            failure["error"] = "Docker collection deadline exceeded"
            return failure, {}
        if process.returncode != 0:
            return failure, {}
        target.seek(0)
        encoded = target.read(MAX_WORKER_RESULT + 1)
    try:
        if len(encoded) > MAX_WORKER_RESULT:
            raise ValueError
        result = json.loads(encoded)
        baselines = result.pop("baselines")
        return result, baselines
    except (ValueError, TypeError, KeyError):
        return failure, {}


def publish(path: Path, snapshot: dict[str, Any]) -> None:
    encoded = json.dumps(snapshot, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_RESPONSE:
        raise ReadError("Container snapshot exceeds limit")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".containers-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def run(
    config_path: Path,
    output: Path,
    socket_path: str,
    boot_path: Path,
    *,
    once: bool = False,
    stop: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    acquire: Callable[
        [str, int, dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]
    ] = sample,
) -> int:
    stop = stop if stop is not None else threading.Event()
    try:
        enabled, every_s = configuration(config_path)
        config_error = None
    except ReadError as error:
        enabled, every_s, config_error = False, 60, str(error)
    try:
        boot_id = str(uuid.UUID(boot_path.read_text().strip()))
    except (ValueError, OSError):
        raise ReadError("Cannot establish host boot identity") from None
    run_id = str(uuid.uuid4())
    previous: dict[str, Any] = {}
    sequence = 0
    if config_error:
        print(config_error, file=sys.stderr)
    while not stop.is_set():
        began = clock()
        sequence += 1
        snapshot: dict[str, Any] = {
            "schema": SCHEMA,
            "source": "collector",
            "boot_id": boot_id,
            "run_id": run_id,
            "sequence": sequence,
            "every_s": every_s,
            "observed_at": wall(),
            "observed_mono": began,
        }
        if enabled:
            result, previous = acquire(socket_path, every_s, previous)
        else:
            state = "error" if config_error else "disabled"
            result = {
                "status": state,
                "metrics_status": state,
                "error": config_error,
                "rows": [],
            }
        snapshot.update(result, completed_at=wall())
        publish(output, snapshot)
        if once:
            return 1 if config_error else 0
        if not enabled and not config_error:
            return 0
        remaining = began + every_s - clock()
        # If an exceptional OS delay overran the slot, wait a full interval.
        # Never create a burst or immediately repeat a failed long-running read.
        stop.wait(remaining if remaining > 0 else every_s)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/horatio/config.json"))
    parser.add_argument(
        "--output", type=Path, default=Path("/var/lib/horatio/containers.json")
    )
    parser.add_argument("--socket", default="/var/run/docker.sock")
    parser.add_argument(
        "--boot-id", type=Path, default=Path("/proc/sys/kernel/random/boot_id")
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--every-s", type=int, default=60, help=argparse.SUPPRESS)
    parser.add_argument("--budget", type=float, default=20, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker(args.socket, args.every_s, args.budget)
    if os.geteuid() != 0:
        parser.error("must run as root")
    # Serialize even a direct manual invocation with the service.
    args.output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    lock = args.output.with_suffix(".lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Container collector is already running", file=sys.stderr)
        return 1
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    try:
        return run(
            args.config,
            args.output,
            args.socket,
            args.boot_id,
            once=args.once,
            stop=stop,
        )
    except (ReadError, OSError) as error:
        print(f"Container collector failed: {error}", file=sys.stderr)
        return 1
    finally:
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
