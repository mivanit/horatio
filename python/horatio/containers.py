"""Docker lifecycle observations with Glances resource metrics. May import core.

Only the scheduled observer talks to the engines; HTTP, history and alarms share
its sanitized snapshot. Docker inspection fields never leave this module.
"""

from __future__ import annotations

import asyncio
import configparser
import copy
import json
import math
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter
from fastapi.responses import Response

from horatio import core

router = APIRouter()
FULL_ID = re.compile(r"[a-f0-9]{64}")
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
MAX_CONTAINERS = 512
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# A crash loop: Docker restarts a container that runs over 10 s with almost no
# delay, so it reads "running" in nearly every sample. Its RestartCount (restart
# policy only, not `docker restart`) going up this much within the window is a
# fault; one automatic restart (a single OOM kill) is not.
RESTART_WINDOW_SEC = 600
RESTART_LOOP = 2
# container ID -> (time, RestartCount) samples within the window.
_restarts: dict[str, list[tuple[float, int]]] = {}
# IDs in a crash loop: entered at RESTART_LOOP restarts in the window, left only
# after a whole window with none, so a loop slower than the window cannot flap.
_looping: set[str] = set()
# Start of the observed unchanged-count interval, independent of window pruning.
_restart_quiet_since: dict[str, float] = {}
# Only old state files lack the full IDs needed to restore a known loop.
_legacy_loop_names: set[str] = set()


@dataclass(frozen=True)
class Expected:
    id: str
    name: str
    engine: str = "docker"


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    check_interval: int = 15
    docker_host: str = "unix:///var/run/docker.sock"
    glances_config: str | None = None
    expected: tuple[Expected, ...] = ()
    source: str = "docker"


def read_settings(config: dict[str, Any]) -> Settings:
    value = config.get("containers", {})
    if not isinstance(value, dict) or set(value) - {
        "enabled",
        "check_interval",
        "docker_host",
        "glances_config",
        "expected",
        "source",
    }:
        raise ValueError(
            "containers must contain only enabled, check_interval, docker_host, glances_config, expected and source"
        )
    source = value.get("source", "docker")
    if source not in ("docker", "collector"):
        raise ValueError("containers.source must be docker or collector")
    enabled = value.get("enabled", False)
    interval = value.get("check_interval", 15)
    if (
        not isinstance(enabled, bool)
        or type(interval) is not int
        or not 10 <= interval <= 300
    ):
        raise ValueError(
            "containers.enabled must be boolean; check_interval must be 10–300 seconds"
        )
    host = value.get("docker_host", "unix:///var/run/docker.sock")
    if not isinstance(host, str):
        raise ValueError("containers.docker_host must be a socket or HTTP(S) URL")
    parsed = urlsplit(host)
    # Accessing port validates it; otherwise an invalid port would kill the
    # background observer before it can publish an unavailable observation.
    if parsed.scheme in {"http", "https"}:
        try:
            _ = parsed.port
        except ValueError as error:
            raise ValueError(f"containers.docker_host: {error}") from None
        if parsed.port == 0 or any(ord(c) <= 32 or ord(c) == 127 for c in host):
            raise ValueError("containers.docker_host requires a valid HTTP(S) origin")
    if (
        parsed.scheme not in {"unix", "http", "https"}
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or (
            parsed.scheme == "unix"
            and (parsed.netloc or not parsed.path.startswith("/"))
        )
        or (
            parsed.scheme != "unix"
            and (not parsed.hostname or parsed.path not in {"", "/"})
        )
    ):
        raise ValueError(
            "containers.docker_host must be unix:///absolute/socket or a credential-free HTTP(S) origin"
        )
    if parsed.scheme in {"http", "https"}:
        # Docker SDK requires an explicit port, whereas HTTPX accepts the
        # scheme default. Give both clients the same canonical endpoint.
        hostname = parsed.hostname
        if hostname and ":" in hostname:
            hostname = f"[{hostname}]"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = f"{parsed.scheme}://{hostname}:{port}"
    cfg = value.get("glances_config")
    if cfg is not None and (not isinstance(cfg, str) or not Path(cfg).is_absolute()):
        raise ValueError("containers.glances_config must be an absolute path")
    raw = value.get("expected", [])
    if not isinstance(raw, list) or len(raw) > MAX_CONTAINERS:
        raise ValueError(
            "containers.expected must be a list of at most 512 expectations"
        )
    expected: list[Expected] = []
    for row in raw:
        if not isinstance(row, dict) or set(row) - {"id", "name", "engine"}:
            raise ValueError("container expectations accept only id, name and engine")
        identity, name, engine = (
            row.get("id"),
            row.get("name"),
            row.get("engine", "docker"),
        )
        if not isinstance(identity, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,63}", identity
        ):
            raise ValueError(
                "container expectation id must be 1–64 lowercase letters, digits, underscores or hyphens"
            )
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", name)
            or engine != "docker"
        ):
            raise ValueError(
                "container expectations require an exact Docker name; only engine docker is supported"
            )
        if any(e.id == identity or e.name == name for e in expected):
            raise ValueError("duplicate container expectation id or Docker name")
        expected.append(Expected(identity, name))
    if expected and not enabled:
        # Allowed (switching monitoring off for a while), but never silent.
        core.logger.warning(
            "containers.expected lists %d container(s) but containers.enabled is"
            " false: none of them is watched",
            len(expected),
        )
    return Settings(
        enabled,
        interval,
        host.rstrip("/") if parsed.scheme != "unix" else host,
        cfg,
        tuple(expected),
        source,
    )


try:
    SETTINGS = read_settings(core._CONFIG)
except ValueError as error:
    # One clear line, like every other setting (core.py), not a traceback.
    sys.exit(f"{core.CONFIG_FILE}: {error}")
_latest: dict[str, Any] | None = None
_completed_mono: float | None = None
_sequence = 0


def glances_options() -> tuple[list[str], dict[str, str] | None]:
    """Copy Glances' selected effective config; never mutate the original.

    Follow Glances' Linux search order. Importing glances.config in this process
    would replace json.dumps and reconfigure global logging. Read INI with the
    standard library instead; Glances supplies its defaults in its own process.
    """
    if not SETTINGS.enabled or SETTINGS.source == "collector":
        return [], None
    if SETTINGS.glances_config and not Path(SETTINGS.glances_config).is_file():
        raise ValueError("containers.glances_config does not exist")
    paths = (
        [Path(SETTINGS.glances_config)]
        if SETTINGS.glances_config
        else [
            Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            / "glances/glances.conf",
            Path("/etc/glances/glances.conf"),
            Path(sys.prefix) / "share/doc/glances/glances.conf",
            Path(sys.base_prefix) / "share/doc/glances/glances.conf",
        ]
    )
    parser = configparser.ConfigParser(interpolation=None)
    for candidate in paths:
        if candidate.exists():
            with candidate.open(encoding="utf-8") as stream:
                parser.read_file(stream)
            break
    if not parser.has_section("containers"):
        parser.add_section("containers")
    for key, value in {
        "disable": "false",
        "all": "false",
        "show": "",
        "hide": "",
        "refresh": str(SETTINGS.check_interval),
    }.items():
        parser.set("containers", key, value)
    core.LOGS_DIR.mkdir(exist_ok=True)
    path = core.LOGS_DIR / "glances-containers.conf"
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        parser.write(stream)
    os.replace(temporary, path)
    env = dict(os.environ, DOCKER_HOST=SETTINGS.docker_host)
    # This first version supports sockets and credential-free HTTP(S) origins;
    # client-certificate Docker endpoints are not supported by the observer.
    # The SDK otherwise reads these independently of DOCKER_HOST and can fail
    # even a Unix-socket connection while trying to load unrelated certificates.
    for key in ("DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        env.pop(key, None)
    host = urlsplit(SETTINGS.docker_host)
    if host.scheme in {"http", "https"}:
        # The observer connects directly. Bypass ambient proxies for this host
        # in the SDK too, preserving proxies used by other Glances plugins.
        # Requests gives lowercase no_proxy precedence; set both consistently.
        bypass = env.get("no_proxy") or env.get("NO_PROXY", "")
        if bypass.strip() != "*":
            hostname = (host.hostname or "").encode("idna").decode("ascii")
            bypass = ",".join(filter(None, (bypass, hostname)))
        env["no_proxy"] = env["NO_PROXY"] = bypass
    return ["-C", str(path)], env


def number(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def metric_rows(payload: Any) -> dict[str, dict[str, float | None]]:
    if not isinstance(payload, list):
        raise ValueError("invalid Glances inventory")
    result = {}
    for raw in payload:
        if not isinstance(raw, dict):
            raise ValueError("invalid Glances row")
        if raw.get("engine") != "docker":
            continue
        identity = raw.get("id")
        if (
            not isinstance(identity, str)
            or not FULL_ID.fullmatch(identity)
            or identity in result
        ):
            raise ValueError("invalid or duplicate Glances container ID")
        memory = number(raw.get("memory_usage"))
        inactive = number(raw.get("memory_inactive_file"))
        result[identity] = {
            "cpu_percent": number(raw.get("cpu_percent")),
            "memory_bytes": max(0, memory - (inactive or 0))
            if memory is not None
            else None,
            "memory_limit_bytes": number(raw.get("memory_limit")),
            **{
                dst: number(raw.get(src))
                for src, dst in (
                    ("io_rx", "read_bytes_s"),
                    ("io_wx", "write_bytes_s"),
                    ("network_rx", "rx_bytes_s"),
                    ("network_tx", "tx_bytes_s"),
                )
            },
        }
    return result


def inspect_row(payload: Any, identity: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("Id") != identity:
        raise ValueError("invalid Docker inspection identity")
    name = payload.get("Name")
    state = payload.get("State")
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", name)
        or not isinstance(state, dict)
    ):
        raise ValueError("invalid Docker inspection")
    status = state.get("Status")
    if (
        not isinstance(status, str)
        or status not in STATES
        or any(
            type(state.get(k)) is not bool
            for k in ("Running", "Paused", "Restarting", "Dead")
        )
    ):
        raise ValueError("invalid Docker lifecycle")
    # Never allow retained Health.Status to override the lifecycle flags.
    if state["Dead"]:
        status = "dead"
    elif state["Paused"]:
        status = "paused"
    elif state["Restarting"]:
        status = "restarting"
    elif status == "running" and not state["Running"]:
        raise ValueError("contradictory Docker lifecycle")
    health = "none"
    if "Health" in state:
        health = (
            state["Health"].get("Status")
            if isinstance(state["Health"], dict)
            else "unknown"
        )
        if not isinstance(health, str) or health not in {
            "healthy",
            "unhealthy",
            "starting",
        }:
            health = "unknown"
    count = payload.get("RestartCount")
    return {
        "id": "docker:" + identity,
        "container_id": identity,
        "engine": "docker",
        "name": name[1:],
        "state": status,
        "health": health,
        "restart_count": count if type(count) is int and count >= 0 else None,
        "recent_restarts": None,
        "crash_loop": False,
        **dict.fromkeys(METRICS),
    }


def restore_restart_state(saved: dict[str, Any]) -> None:
    """Restore faults by instance, requiring a new observed quiet window.

    A modern empty ID list is evidence too: a held alarm by name must never
    attach to a replacement instance. Legacy state has no such list at all.
    """
    _looping.clear()
    _looping.update(saved.get("looping_ids", []))
    _restarts.clear()
    _restart_quiet_since.clear()
    _legacy_loop_names.clear()
    if "looping_ids" not in saved:
        for identity, matcher in saved.get("matchers", {}).items():
            entry = saved.get("alarms", {}).get("expected/" + identity, {})
            if (
                isinstance(matcher, list)
                and len(matcher) == 2
                and matcher[0] == "docker"
                and isinstance(matcher[1], str)
                and entry.get("value") == "restarting repeatedly (crash loop)"
                and "cleared_at" not in entry
            ):
                _legacy_loop_names.add(matcher[1])


def count_recent_restarts(rows: list[dict[str, Any]], now: float) -> None:
    """Set each row's recent_restarts: RestartCount growth within the window."""
    _looping.update(
        row["container_id"] for row in rows if row["name"] in _legacy_loop_names
    )
    _legacy_loop_names.clear()
    seen = set()
    for row in rows:
        identity, count = row["container_id"], row.get("restart_count")
        seen.add(identity)
        previous = _restarts.get(identity, [])
        if count is None:
            _restarts.pop(identity, None)
            _restart_quiet_since.pop(identity, None)
            row["crash_loop"] = identity in _looping
            continue
        if not previous or previous[-1][1] != count or now < previous[-1][0]:
            _restart_quiet_since[identity] = now
        samples = [
            s for s in previous if now - s[0] <= RESTART_WINDOW_SEC and s[1] <= count
        ]
        samples.append((now, count))
        _restarts[identity] = samples
        recent = row["recent_restarts"] = count - samples[0][1]
        if recent >= RESTART_LOOP:
            _looping.add(identity)
        elif now - _restart_quiet_since[identity] >= RESTART_WINDOW_SEC:
            _looping.discard(identity)
        row["crash_loop"] = identity in _looping
    for identity in set(_restarts) - seen:
        del _restarts[identity]
    for identity in set(_restart_quiet_since) - seen:
        del _restart_quiet_since[identity]
    _looping.intersection_update(seen)


def restart_fault_state() -> dict[str, Any]:
    # Until a complete inventory resolves legacy names, an unavailable check
    # cannot establish that no instances are looping. Keep the legacy marker
    # (the absent field) across saves and another dashboard restart.
    return {} if _legacy_loop_names else {"looping_ids": sorted(_looping)}


async def _json(client: httpx.AsyncClient, path: str) -> Any:
    async with client.stream("GET", path) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("container response too large")
            body.extend(chunk)
        return json.loads(body)


async def docker_rows(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    inventory = await _json(client, "/containers/json?all=1")
    if not isinstance(inventory, list) or len(inventory) > MAX_CONTAINERS:
        raise ValueError("invalid or oversized Docker inventory")
    identities: set[str] = set()
    # Listed names per ID: a gone container that was not expected is skipped.
    expected_ids: set[str] = set()
    expected_names = {"/" + e.name for e in SETTINGS.expected}
    for item in inventory:
        identity = item.get("Id") if isinstance(item, dict) else None
        if (
            not isinstance(identity, str)
            or not FULL_ID.fullmatch(identity)
            or identity in identities
        ):
            raise ValueError("invalid or duplicate Docker identity")
        identities.add(identity)
        names = item.get("Names")
        if not isinstance(names, list) or expected_names & set(map(str, names)):
            expected_ids.add(identity)
    semaphore = asyncio.Semaphore(8)

    async def inspect(identity: str) -> dict[str, Any] | None:
        async with semaphore:
            try:
                payload = await _json(client, f"/containers/{identity}/json")
            except httpx.HTTPStatusError as error:
                # Removed since the list (a `docker run --rm` job): skip it,
                # unless it may be an expected one, which makes the round unknown.
                if error.response.status_code == 404 and identity not in expected_ids:
                    return None
                raise
            return inspect_row(payload, identity)

    # A failed inspect of a possibly expected container makes the round unknown.
    # Do not drop its row and then manufacture an expected-container absence.
    tasks = [asyncio.create_task(inspect(identity)) for identity in sorted(identities)]
    try:
        found = await asyncio.gather(*tasks)
    finally:
        # gather does not cancel siblings on failure. Drain them before the next
        # round so a partial inventory cannot leave background inspection jobs.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    rows = [row for row in found if row is not None]
    if len({r["name"] for r in rows}) != len(rows):
        raise ValueError("ambiguous Docker names")
    return rows


def expectations(rows: list[dict[str, Any]], status: str) -> list[dict[str, Any]]:
    by_name = {r["name"]: r for r in rows}
    results = []
    for expected in SETTINGS.expected:
        row = by_name.get(expected.name)
        outcome, reason = "unknown", "collection unavailable"
        if status == "ok":
            if row is None:
                outcome, reason = "violated", "expected container not observed"
            elif row["state"] != "running":
                outcome, reason = "violated", row["state"]
            elif row.get("crash_loop"):
                # Fixed text: a count would change the alarm every round.
                outcome, reason = "violated", "restarting repeatedly (crash loop)"
            elif row["health"] in {"none", "healthy"}:
                outcome, reason = "satisfied", "running"
            elif row["health"] == "unhealthy":
                outcome, reason = "violated", "health unhealthy"
            elif row["health"] == "starting":
                # Docker reports this itself and always ends it: healthy once a
                # check passes, unhealthy once they keep failing after the start
                # period. Neither good nor bad until then; a bad count already
                # running is kept (unknown), so a failing restart still alarms.
                reason = "starting up"
            else:
                reason = "health unavailable"
        results.append(
            {
                "id": expected.id,
                "name": expected.name,
                "engine": expected.engine,
                "container_id": row["container_id"] if row else None,
                "outcome": outcome,
                "reason": reason,
            }
        )
    return results


async def collect(client: httpx.AsyncClient) -> dict[str, Any]:
    status, metrics_status, error = "ok", "ok", None
    try:
        rows = await asyncio.wait_for(docker_rows(client), timeout=10)
    except Exception as failure:
        # Any failure is a failed round (and, twice, the collection alarm), never
        # a skipped one. Logged when the reason changes, not every round.
        error = f"{type(failure).__name__}: {failure}".rstrip(": ")
        if error != (_latest or {}).get("error"):
            core.logger.warning("Docker container collection failed: %s", error)
        rows = copy.deepcopy((_latest or {}).get("rows", []))
        status = "error"
    metrics: dict[str, dict[str, float | None]] = {}
    if status == "ok":
        try:
            async with core._glances_client() as glances:
                payload = await asyncio.wait_for(
                    _json(glances, f"{core.state.glances_url}/api/4/containers"),
                    timeout=3,
                )
            metrics = metric_rows(payload)
        except (httpx.HTTPError, ValueError, asyncio.TimeoutError, AttributeError):
            metrics_status = "error"
    else:
        metrics_status = "error"
    if status == "ok":
        count_recent_restarts(rows, time.time())
    for row in rows:
        row.update(dict.fromkeys(METRICS))
        if status == "ok" and row["state"] == "running":
            row.update(metrics.get(row["container_id"], {}))
    return {
        "enabled": True,
        "status": status,
        "error": error,
        "metrics_status": metrics_status,
        "fetched_at": time.time(),
        "rows": rows,
        "expected": expectations(rows, status),
        **restart_fault_state(),
    }


def snapshot() -> dict[str, Any]:
    if not SETTINGS.enabled:
        return {
            "enabled": False,
            "status": "disabled",
            "metrics_status": "disabled",
            "fetched_at": None,
            "age_sec": None,
            "rows": [],
            "expected": [],
        }
    result: dict[str, Any] = (
        copy.deepcopy(_latest)
        if _latest
        else {
            "enabled": True,
            "status": "pending",
            "metrics_status": "pending",
            "fetched_at": None,
            "rows": [],
        }
    )
    age = (
        max(0, time.monotonic() - _completed_mono)
        if _completed_mono is not None
        else None
    )
    result["age_sec"] = age
    interval = result.get("every_s", SETTINGS.check_interval)
    result["every_s"] = interval
    if age is not None and age > 3 * interval:
        result["status"] = result["metrics_status"] = "stale"
    if result["status"] != "ok":
        for row in result["rows"]:
            row.update(dict.fromkeys(METRICS))
    result["expected"] = expectations(result["rows"], result["status"])
    return result


def findings() -> dict[str, Any]:
    result = snapshot()
    items = [
        {
            "key": "expected/" + e["id"],
            "text": f"{e['name']}: {e['reason']}",
            "value": e["reason"],
            "severity": "critical",
        }
        for e in result["expected"]
        if e["outcome"] == "violated"
    ]
    if result["status"] in {"error", "stale"}:
        items.append(
            {
                "key": "collection",
                "text": "Container state collection unavailable",
                "severity": "warning",
            }
        )
    return {**result, "alarm_items": items}


async def runner(
    on_observation: Callable[[dict[str, Any], int, bool], Awaitable[None]],
    *,
    saved: dict[str, Any] | None = None,
) -> None:
    global _latest, _completed_mono, _sequence
    restore_restart_state(saved or {})
    started = time.monotonic()
    host = urlsplit(SETTINGS.docker_host)
    transport = (
        httpx.AsyncHTTPTransport(uds=host.path, trust_env=False)
        if host.scheme == "unix"
        else None
    )
    async with httpx.AsyncClient(
        base_url="http://docker" if transport else SETTINGS.docker_host,
        transport=transport,
        timeout=3,
        trust_env=False,
    ) as client:
        while True:
            began = time.monotonic()
            try:
                result = await collect(client)
                _sequence += 1
                # Apply the observation before making it current. The alarm
                # callback queues unwritten events without blocking collection;
                # other callback failures retry without counting this round twice.
                while True:
                    try:
                        await on_observation(result, _sequence, began - started < 60)
                        break
                    except Exception:
                        core.logger.exception("Container alarm observation failed")
                        await asyncio.sleep(SETTINGS.check_interval)
                _latest, _completed_mono = result, began
            except Exception:
                core.logger.exception("Container observation failed")
            await asyncio.sleep(
                max(0, SETTINGS.check_interval - (time.monotonic() - began))
            )


@router.get("/api/containers")
async def api_containers() -> Response:
    return core.json_response(snapshot())
