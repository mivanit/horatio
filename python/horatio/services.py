"""Service checks (config.json http_targets): the checker loop, services.jsonl,
uptime and bucket maths, and the /api/services endpoints.

May import: core, notify.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sys
import time
from collections import deque
from collections.abc import Iterable, Reversible, Sequence
from datetime import datetime, timezone
from typing import Any, Final, NamedTuple, NoReturn, TypeAlias

import httpx
from fastapi import APIRouter
from fastapi.responses import Response

from horatio import core, notify

router: APIRouter = APIRouter()


# ============================================================================
# Service checks: is each http_targets URL answering, and how often has it been
# ============================================================================


class HttpTarget(NamedTuple):
    """One http_targets entry."""

    name: str
    url: str
    status: int | None  # the exact status required; None = anything below 400
    insecure: bool  # skip TLS certificate verification
    alarm: bool = True  # a failed check is listed in /api/alarms


def _read_http_targets(cfg: dict[str, Any]) -> list[HttpTarget]:
    """The http_targets entries, in config order; absent or null means none
    (the feature is off). A wrong shape is fatal, like ping_targets: the
    frontend reads the same raw list."""
    raw: Any = cfg.get("http_targets")
    if raw is None:
        return []

    def bad(why: str) -> NoReturn:
        sys.exit(
            f'{core.CONFIG_FILE}: http_targets must be a list of {{"name": "<label>", '
            f'"url": "http(s)://..."}} objects (optional "status": <code>, '
            f'"insecure": true, "alarm": false): {why}'
        )

    if not isinstance(raw, list):
        bad(f"got {json.dumps(raw)}")
    targets: list[HttpTarget] = []
    entry: Any
    for entry in raw:
        if not isinstance(entry, dict):
            bad(f"got entry {json.dumps(entry)}")
        name: Any = entry.get("name")
        url: Any = entry.get("url")
        status: Any = entry.get("status")
        insecure: Any = entry.get("insecure", False)
        alarm: Any = entry.get("alarm", True)
        if not isinstance(name, str) or not name.strip():
            bad(f"entry without a name: {json.dumps(entry)}")
        if not isinstance(url, str) or not re.match(r"https?://[^/\s]", url):
            bad(f"{name!r} has no http:// or https:// url")
        if status is not None and (
            isinstance(status, bool)
            or not isinstance(status, int)
            or not 100 <= status <= 599
        ):
            bad(f"{name!r} status must be an HTTP status code, got {status!r}")
        if not isinstance(insecure, bool):
            bad(f"{name!r} insecure must be true or false, got {insecure!r}")
        if not isinstance(alarm, bool):
            bad(f"{name!r} alarm must be true or false, got {alarm!r}")
        if any(t.name == name for t in targets):
            bad(f"two entries are named {name!r}")
        targets.append(HttpTarget(name, url, status, insecure, alarm))
    return targets


HTTP_TARGETS: Final[list[HttpTarget]] = _read_http_targets(core._CONFIG)
_services_cfg: dict[str, Any] = core._CONFIG.get("services", {})
if not isinstance(_services_cfg, dict):
    logging.getLogger("dashboard").warning(
        "config.json: 'services' is not an object; using defaults"
    )
    _services_cfg = {}
# Seconds between rounds of checks, and the total time one request may take.
SERVICES_CHECK_INTERVAL: Final[int] = core._cfg_int(
    _services_cfg, "check_interval", 60, 10, 3600, "services"
)
SERVICES_TIMEOUT: Final[float] = core._cfg_num(
    _services_cfg, "timeout", 5, 1, 30, "services"
)
# A failed check is repeated once after this long before it counts as down, so
# a service that is mid-restart is not recorded as an outage.
SERVICES_RETRY_DELAY: Final[float] = 2.0
# The Services card's uptime windows (hours); the longest is what is kept in memory.
SERVICES_UPTIME_HOURS: Final[tuple[int, ...]] = (1, 24, 168)
# Most columns /api/services/history returns: about one per few pixels of a card.
SERVICES_MAX_BUCKETS: Final[int] = 300

# A round of checks reduced to what uptime needs: (epoch, {target name: passed}).
ServiceRound: TypeAlias = tuple[float, dict[str, bool]]
# The rounds of the last SERVICES_UPTIME_HOURS[-1] hours, oldest first: filled
# from the file's tail at startup, then by the checker. Only the event loop
# touches these two.
_services_rounds: deque[ServiceRound] = deque()
# Target name -> its newest result ({ok, status, ms?, error?}) plus "checked".
_services_latest: dict[str, dict[str, Any]] = {}
# When the checker started (epoch), None until it first runs: with no round on
# record yet, staleness counts from here. Never reset, so a checker that has
# died reads as stale.
_services_started: float | None = None
_services_uncertain_before: float | None = None


async def _check_http_target(
    client: httpx.AsyncClient, target: HttpTarget, timeout: float
) -> dict[str, Any]:
    """One GET of a target: {ok, status, ms} or {ok: False, status, error}.
    Only the status line and headers are read, never the body, and ``timeout``
    bounds the whole request including redirects (httpx's own timeout is per
    phase)."""

    async def fetch() -> int:
        resp: httpx.Response
        # An expected 3xx is the target's own answer: following it would
        # never see that status.
        follow: bool = not (target.status is not None and 300 <= target.status < 400)
        async with client.stream(
            "GET", target.url, timeout=timeout, follow_redirects=follow
        ) as resp:
            return resp.status_code

    started: float = time.monotonic()
    e: Exception
    try:
        status: int = await asyncio.wait_for(fetch(), timeout)
    # asyncio.TimeoutError is not builtin TimeoutError before Python 3.11.
    except (asyncio.TimeoutError, TimeoutError):
        return {"ok": False, "status": None, "error": "timeout"}
    # Any exception is this target's failure: one escaping here would fail the
    # whole round's gather and freeze every target at its last result.
    except Exception as e:
        if not isinstance(e, (httpx.HTTPError, httpx.InvalidURL, OSError)):
            core.logger.exception(
                "Service check of %s failed unexpectedly", target.name
            )
        return {"ok": False, "status": None, "error": type(e).__name__}
    ms: int = round((time.monotonic() - started) * 1000)
    ok: bool = status == target.status if target.status is not None else status < 400
    if ok:
        return {"ok": True, "status": status, "ms": ms}
    return {"ok": False, "status": status, "error": f"status {status}"}


async def check_http_targets(
    targets: Sequence[HttpTarget],
    client: httpx.AsyncClient,
    insecure_client: httpx.AsyncClient,
    timeout: float,
    retry_delay: float = SERVICES_RETRY_DELAY,
) -> dict[str, dict[str, Any]]:
    """One round: every target at once, a failure retried once. Name -> result."""

    async def one(target: HttpTarget) -> dict[str, Any]:
        chosen: httpx.AsyncClient = insecure_client if target.insecure else client
        result: dict[str, Any] = await _check_http_target(chosen, target, timeout)
        if not result["ok"]:
            await asyncio.sleep(retry_delay)
            result = await _check_http_target(chosen, target, timeout)
        return result

    results: list[dict[str, Any]] = await asyncio.gather(*(one(t) for t in targets))
    return {t.name: r for t, r in zip(targets, results)}


def _service_round(ts: float, record: dict[str, Any]) -> ServiceRound | None:
    """A services.jsonl record as a ServiceRound; None when it is not one."""
    targets: Any = record.get("targets")
    if not isinstance(targets, dict):
        return None
    return ts, {
        name: r.get("ok") is True for name, r in targets.items() if isinstance(r, dict)
    }


def _note_service_round(record: dict[str, Any], ts: float) -> None:
    """Add a just-finished round to the in-memory window and drop what has aged
    out of the longest uptime window."""
    parsed: ServiceRound | None = _service_round(ts, record)
    if parsed is None:
        return
    _services_rounds.append(parsed)
    cutoff: float = ts - SERVICES_UPTIME_HOURS[-1] * 3600
    while _services_rounds and _services_rounds[0][0] < cutoff:
        _services_rounds.popleft()
    name: str
    result: dict[str, Any]
    for name, result in record["targets"].items():
        _services_latest[name] = {**result, "checked": record["timestamp"]}


def services_uptime(
    rounds: Iterable[ServiceRound],
    names: Sequence[str],
    now: float,
    windows: Sequence[int] = SERVICES_UPTIME_HOURS,
) -> dict[str, dict[str, dict[str, int]]]:
    """Per target and window (hours, as a string key): {"up": passed rounds,
    "checks": rounds that checked it}. Time with no rounds (Horatio down, or the
    target not configured yet) counts as neither up nor down."""
    out: dict[str, dict[str, dict[str, int]]] = {
        name: {str(w): {"up": 0, "checks": 0} for w in windows} for name in names
    }
    ts: float
    oks: dict[str, bool]
    for ts, oks in rounds:
        age: float = now - ts
        live: list[str] = [str(w) for w in windows if 0 <= age <= w * 3600]
        if not live:
            continue
        name: str
        for name in names:
            ok: bool | None = oks.get(name)
            if ok is None:
                continue
            key: str
            for key in live:
                out[name][key]["checks"] += 1
                out[name][key]["up"] += ok
    return out


def services_down_since(
    rounds: Reversible[ServiceRound], names: Sequence[str]
) -> dict[str, float | None]:
    """For each target whose newest check failed, the time (epoch) of the first
    round of its current unbroken run of failures; None for a target that is up
    or was never checked. Rounds that did not check a target are skipped. Only
    what is in memory counts, so the answer is at most SERVICES_UPTIME_HOURS[-1]
    hours back."""
    out: dict[str, float | None] = {name: None for name in names}
    undecided: set[str] = set(names)
    ts: float
    oks: dict[str, bool]
    for ts, oks in reversed(rounds):
        name: str
        for name in list(undecided):
            ok: bool | None = oks.get(name)
            if ok is None:
                continue
            if ok:
                undecided.discard(name)
            else:
                out[name] = ts
        if not undecided:
            break
    return out


def service_alarm_events(
    rounds: Reversible[ServiceRound],
    results: dict[str, dict[str, Any]],
    now: float,
    targets: Sequence[HttpTarget],
) -> list[dict[str, Any]]:
    """What a finished round changed for the targets that raise alarms, shaped
    as alarm events for notify.py: down after up, up after down. Service checks
    are not in the alarm tracker's event log (alarm_state.py), so this is how a
    down service reaches a phone. ``rounds`` are the earlier rounds; a target
    none of them checked is not news, so a restart sends nothing new."""
    alarming: list[str] = [t.name for t in targets if t.alarm and t.name in results]
    previous: dict[str, bool] = {}
    for _, oks in reversed(rounds):
        for name in alarming:
            if name not in previous and name in oks:
                previous[name] = oks[name]
        if len(previous) == len(alarming):
            break
    down_since: dict[str, float | None] = services_down_since(rounds, alarming)
    events: list[dict[str, Any]] = []
    for name in alarming:
        ok: bool = results[name].get("ok") is True
        was: bool | None = previous.get(name)
        key: str = f"service/{name}"
        if was is True and not ok:
            error: str = str(results[name].get("error") or "no answer")
            events.append(
                {"event": "raised", "key": key, "text": f"{name}: down ({error})"}
            )
        elif was is False and ok:
            since: float | None = down_since[name]
            events.append(
                {"event": "cleared", "key": key, "text": f"{name}: down"}
                | ({"active_for_s": max(0, int(now - since))} if since else {})
            )
    return events


def services_bucket_plan(
    hours: float, now: float, interval: int
) -> tuple[float, int, int]:
    """(start epoch, bucket seconds, bucket count) for a history grid of the last
    ``hours``: at most SERVICES_MAX_BUCKETS buckets, each a whole number of check
    intervals, on boundaries that do not move between requests."""
    span: float = hours * 3600
    bucket: int = max(1, math.ceil(span / SERVICES_MAX_BUCKETS / interval)) * interval
    count: int = max(1, math.ceil(span / bucket))
    end: float = (math.floor(now / bucket) + 1) * bucket
    return end - count * bucket, bucket, count


def bucket_services(
    rounds: Iterable[ServiceRound],
    names: Sequence[str],
    start: float,
    bucket: int,
    count: int,
) -> dict[str, list[list[int]]]:
    """Per target, ``count`` [passed, failed] pairs, one per ``bucket`` seconds
    from ``start``. [0, 0] is a bucket with no checks."""
    out: dict[str, list[list[int]]] = {
        name: [[0, 0] for _ in range(count)] for name in names
    }
    ts: float
    oks: dict[str, bool]
    for ts, oks in rounds:
        i: int = int((ts - start) // bucket)
        if not 0 <= i < count:
            continue
        name: str
        ok: bool
        for name, ok in oks.items():
            if name in out:
                out[name][i][0 if ok else 1] += 1
    return out


def _read_service_rounds(cutoff: float) -> tuple[list[ServiceRound], bool]:
    """The rounds in services.jsonl from ``cutoff`` on (sync), and whether the
    read stopped at the byte cap before reaching it. No file yet is no rounds;
    raises OSError when the file cannot be read."""
    if not core.SERVICES_FILE.exists():
        return [], False
    window: core._HistoryWindow = core._read_history_window(
        cutoff, None, path=core.SERVICES_FILE
    )
    rounds: list[ServiceRound] = []
    ts: float
    record: dict[str, Any]
    for ts, record in window.records:
        parsed: ServiceRound | None = _service_round(ts, record)
        if parsed is not None and ts >= cutoff:
            rounds.append(parsed)
    return rounds, window.hit_cap and not core._history_window_covers(
        window, cutoff, None
    )


async def run_service_round(
    client: httpx.AsyncClient, insecure_client: httpx.AsyncClient
) -> dict[str, Any]:
    """Check every target once, append the round to services.jsonl and add it
    to the in-memory window. Returns the record written."""
    now: datetime = datetime.now(timezone.utc)
    record: dict[str, Any] = {
        "timestamp": now.isoformat(),
        "interval": SERVICES_CHECK_INTERVAL,
        "targets": await check_http_targets(
            HTTP_TARGETS,
            client,
            insecure_client,
            SERVICES_TIMEOUT,
            SERVICES_RETRY_DELAY,
        ),
    }
    events: list[dict[str, Any]] = service_alarm_events(
        _services_rounds, record["targets"], now.timestamp(), HTTP_TARGETS
    )
    # In memory first: a full disk must not blank the card's current state.
    _note_service_round(record, now.timestamp())
    notify.alarm_events(events)
    await asyncio.to_thread(core._append_jsonl, core.SERVICES_FILE, [record])
    return record


async def services_checker() -> None:
    """Background task: a round of service checks every services.check_interval
    seconds, the first one at once. Started only when http_targets is not empty."""
    global _services_started, _services_uncertain_before
    _services_started = time.time()
    e: Exception
    try:
        cutoff: float = time.time() - SERVICES_UPTIME_HOURS[-1] * 3600
        loaded, truncated = await asyncio.to_thread(_read_service_rounds, cutoff)
        _services_uncertain_before = (
            (min(row[0] for row in loaded) if loaded else _services_started)
            if truncated
            else None
        )
        _services_rounds.clear()
        _services_rounds.extend(loaded)
    except Exception as e:
        # Uptime then counts from this start; the checks themselves still run.
        _services_uncertain_before = _services_started
        core.logger.error("Service checks: cannot read %s: %s", core.SERVICES_FILE, e)
    limits: httpx.Limits = httpx.Limits(max_keepalive_connections=0)
    client: httpx.AsyncClient
    insecure_client: httpx.AsyncClient
    # Their own clients, so a slow target never queues behind the page's Glances
    # requests; no keep-alive, so every round proves a new connection is accepted.
    async with (
        httpx.AsyncClient(follow_redirects=True, limits=limits) as client,
        httpx.AsyncClient(
            follow_redirects=True, limits=limits, verify=False
        ) as insecure_client,
    ):
        while True:
            started: float = time.monotonic()
            try:
                await run_service_round(client, insecure_client)
            except Exception:
                # An unhandled exception would end this task and every later check.
                core.logger.exception("service check round failed")
            await asyncio.sleep(
                max(1.0, SERVICES_CHECK_INTERVAL - (time.monotonic() - started))
            )


async def services_snapshot(now: float) -> dict[str, Any]:
    """Capture state on the loop, then count successful checks in a worker.

    Round dictionaries are never mutated after publication by _note_service_round;
    copying the deque is enough to isolate append/prune operations. Latest results
    are small and copied too, so the worker never reads changing service state.
    """
    return await asyncio.to_thread(
        _services_snapshot,
        now,
        tuple(HTTP_TARGETS),
        tuple(_services_rounds),
        {name: dict(latest) for name, latest in _services_latest.items()},
        _services_started,
        SERVICES_CHECK_INTERVAL,
        SERVICES_TIMEOUT,
        tuple(SERVICES_UPTIME_HOURS),
    )


def _services_snapshot(
    now: float,
    configured: tuple[HttpTarget, ...],
    rounds: tuple[ServiceRound, ...],
    latest_by_name: dict[str, dict[str, Any]],
    started: float | None,
    interval: int,
    timeout: float,
    windows: Sequence[int],
) -> dict[str, Any]:
    """The Services card's data: each configured target's newest result and its
    uptime counts over SERVICES_UPTIME_HOURS. A target not checked yet has
    ``ok: null``."""
    names: list[str] = [t.name for t in configured]
    uptime: dict[str, dict[str, dict[str, int]]] = services_uptime(
        rounds, names, now, windows
    )
    down_since: dict[str, float | None] = services_down_since(rounds, names)
    targets: list[dict[str, Any]] = []
    target: HttpTarget
    for target in configured:
        latest: dict[str, Any] = latest_by_name.get(target.name, {})
        targets.append(
            {
                "name": target.name,
                "url": target.url,
                "alarm": target.alarm,
                "ok": latest.get("ok"),
                "status": latest.get("status"),
                "ms": latest.get("ms"),
                "error": latest.get("error"),
                "checked": latest.get("checked"),
                # Epoch of the first failed check of the current outage, or null.
                "down_since": down_since[target.name],
                "uptime": uptime[target.name],
            }
        )
    # The checker died or hung: the newest results are old news, and a reader
    # must not take the last "up" for the present. The clock runs from the
    # newest round or the checker's start, whichever is later: a first round
    # that never ends is not "pending" forever, and a restart after downtime is
    # not stale on account of the rounds read back from before it. Rounds are
    # stamped at their start, and one with a hanging target lasts two timeouts
    # (the retry): hence four timeouts of allowance, not two.
    marks: list[float] = [
        t
        for t in (
            rounds[-1][0] if rounds else None,
            started,
        )
        if t is not None
    ]
    stale: bool = bool(marks) and (now - max(marks) > 3 * interval + 4 * timeout)
    return {
        "interval": interval,
        "now": now,
        "stale": stale,
        "targets": targets,
    }


@router.get("/api/services")
async def services() -> Response:
    """Each http_targets service: up or down at the last check, and uptime over
    the last hour, day and week."""
    return core.json_response(await services_snapshot(time.time()))


@router.get("/api/services/history")
async def services_history(hours: float = 24) -> Response:
    """Passed and failed checks per target in equal time buckets over the last
    ``hours``, for the outage grid. ``truncated`` means the log could not be
    read back that far, so the oldest buckets are empty."""
    hours = core._clamp_hours(hours)
    now: float = time.time()
    start: float
    bucket: int
    count: int
    start, bucket, count = services_bucket_plan(hours, now, SERVICES_CHECK_INTERVAL)
    # Published round dictionaries are immutable (see services_snapshot). Capture
    # the deque and target names before yielding, including the fallback on a
    # failed disk read, so the worker never traverses changing live state.
    rounds: Iterable[ServiceRound] = tuple(_services_rounds)
    names: tuple[str, ...] = tuple(t.name for t in HTTP_TARGETS)
    truncated: bool = (
        _services_uncertain_before is not None and start < _services_uncertain_before
    )
    if names and hours > SERVICES_UPTIME_HOURS[-1]:
        e: Exception
        try:
            rounds, truncated = await asyncio.to_thread(_read_service_rounds, start)
        except Exception as e:
            core.logger.error(
                "Service history: cannot read %s: %s", core.SERVICES_FILE, e
            )
            truncated = True

    def encode() -> str:
        return json.dumps(
            {
                "start": start,
                "bucket_sec": bucket,
                "count": count,
                "now": now,
                "cutoff": now - hours * 3600,
                "truncated": truncated,
                "targets": bucket_services(rounds, names, start, bucket, count),
            }
        )

    return Response(
        content=await asyncio.to_thread(encode), media_type="application/json"
    )
