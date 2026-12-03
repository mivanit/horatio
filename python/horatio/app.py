"""Horatio's server: serves the static frontend, spawns Glances as a subprocess and
proxies /api/4/* to it, and wires together the feature files of this package.

This file owns the FastAPI application: Glances start/stop and its watchdog,
lifespan, middleware, logging, the routes that belong to no feature (version,
endpoint list, the Glances proxy, index, config, themes) and the command line.
It may import every other file; none of them may import it.

Run: uv run python python/server.py   (config.json must exist; ./install.sh creates it)
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import math
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from horatio import (
    alarm_state,
    alarms,
    container_snapshot,
    containers,
    core,
    history,
    measurements,
    notify,
    plugincards,
    processes,
    services,
    system,
    text,
)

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


def start_glances(port: int) -> subprocess.Popen[bytes]:
    """Start the Glances web server subprocess."""
    extra, environment = containers.glances_options()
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
            "sensors"
            if containers.SETTINGS.enabled and containers.SETTINGS.source == "docker"
            else "sensors,containers",
            *extra,
        ],
        stdout=subprocess.DEVNULL,
        # Its crash reason, if it ever dies (the watchdog in
        # check_disconnected_clients restarts it and points here).
        stderr=(core.LOGS_DIR / "glances.log").open("ab"),
        env=environment,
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
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Stuck in the kernel (a dead mount): SIGKILL lands when the call
                # returns. Waiting would hold every service stop until systemd's
                # stop timeout.
                core.logger.error(
                    "Glances (pid %d) ignores SIGKILL; not waiting for it", process.pid
                )
                return
        core.logger.info("Glances process stopped")


class ArchivingLogHandler(RotatingFileHandler):
    """Rolls server.log over by renaming it to server.log.<time>; never deletes,
    rewrites or compresses a log.

    A rename needs no free space, so a full disk cannot make it fail. If it fails
    anyway (a read-only or foreign-owned logs/), the live file keeps growing, the
    log/rollover alarm is raised, and the rename is retried at most once a minute
    instead of on every line.
    """

    RETRY_SEC: Final[float] = 60.0
    _retry_at: float = -math.inf

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if time.monotonic() < self._retry_at:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = Path(f"{self.baseFilename}.{stamp}")
        n = 0
        while target.exists():
            n += 1
            target = Path(f"{self.baseFilename}.{stamp}.{n}")
        try:
            os.rename(self.baseFilename, target)
        except OSError as error:
            self._retry_at = time.monotonic() + self.RETRY_SEC
            alarm_state.log_rollover_error = (
                f"server.log could not be rolled over at 5 MiB ({error}); it keeps"
                " growing until logs/ is writable again"
            )
        else:
            self._retry_at = -math.inf
            alarm_state.log_rollover_error = None
        self.stream = self._open()


GLANCES_MAX_MISSES: Final[int] = (
    3  # failed 5 s probes in a row (~30 s) before a restart
)


async def _container_observer() -> None:
    await alarms._alarm_ready.wait()
    saved = alarm_state._alarm_memory.get("containers", {})
    if containers.SETTINGS.source == "collector":
        await container_snapshot.run_collector_reader(
            alarms.observe_container_alarms,
            saved=saved,
        )
    else:
        await containers.runner(alarms.observe_container_alarms, saved=saved)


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
                if alarm_state.glances_stuck is None:
                    core.logger.error(
                        "Glances %s; restarting (see logs/glances.log)", why
                    )
                if glances.poll() is None:
                    glances.kill()
                    try:
                        await asyncio.to_thread(glances.wait, 5)
                    except subprocess.TimeoutExpired:
                        # SIGKILL waits for an uninterruptible kernel call (a
                        # dead NFS mount, a hung driver); until it returns the
                        # process keeps its port, so no replacement can start.
                        if alarm_state.glances_stuck is None:
                            alarm_state.glances_stuck = (
                                f"Glances (pid {glances.pid}) is stuck in the kernel"
                                " and ignores SIGKILL, likely on a dead mount; cards"
                                " that use it are unavailable until it exits"
                            )
                            # The glances/stuck alarm pages; no push of its own here.
                            core.logger.error(
                                "%s (see /proc/%d/stack)",
                                alarm_state.glances_stuck,
                                glances.pid,
                            )
                        why = None
                if why:
                    alarm_state.glances_stuck = None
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
    # A notify.json that cannot be used fails the start (its ValueError names the
    # file and the problem), as a broken config.json does: running without the
    # notifications it asks for is the silent failure.
    notify_settings: notify.Settings | None = notify.load_settings()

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

            # History recording settings start from config.json on every start.
            for setting in core.HISTORY_SETTINGS:
                setattr(app.state, setting.attr, core.HISTORY_DEFAULTS[setting.key])
            # Recorder health, surfaced via /api/history so a stalled recorder is visible.
            app.state.history_last_success = None
            app.state.history_last_error = None

            # Start background task for client disconnect detection
            disconnect_task: asyncio.Task[None] = asyncio.create_task(
                check_disconnected_clients()
            )

            tasks.append(disconnect_task)

            # Start background task for history recording
            app.state.history_task = asyncio.create_task(history.history_recorder())
            tasks.append(app.state.history_task)
            core.logger.info(
                "History recording enabled (every %d seconds)",
                core.HISTORY_DEFAULTS["record_interval"],
            )

            # Before the tracker, so its first pass already has somewhere to go.
            if notify_settings is not None:
                tasks.append(asyncio.create_task(notify.notifier(notify_settings)))
                core.logger.info(
                    "Notifications to %s (watching %d dashboards)",
                    notify_settings.url,
                    len(notify_settings.watch),
                )

            # Always on: the server's own fan rules need no collector to be installed.
            alarms._alarm_ready.clear()
            alarm_task: asyncio.Task[None] = asyncio.create_task(alarms.alarm_tracker())

            tasks.append(alarm_task)
            if containers.SETTINGS.enabled:
                tasks.append(asyncio.create_task(_container_observer()))

            services_task: asyncio.Task[None] | None = None
            if services.HTTP_TARGETS:
                services_task = asyncio.create_task(services.services_checker())
                tasks.append(services_task)
                core.logger.info(
                    "Service checks enabled (%d targets every %d seconds)",
                    len(services.HTTP_TARGETS),
                    services.SERVICES_CHECK_INTERVAL,
                )

            if plugincards.ENTRIES:
                tasks.append(
                    asyncio.create_task(
                        plugincards.plugin_cards_runner(
                            on_observation=alarms.observe_plugin_alarms
                        )
                    )
                )
                core.logger.info(
                    "Plugin cards enabled (%d entries)", len(plugincards.ENTRIES)
                )

            # Give Glances time to start
            await asyncio.sleep(2)

            # Record initial sample in background (non-blocking, last step of startup)
            initial_sample_task: asyncio.Task[None] = asyncio.create_task(
                history.record_initial_sample(app.state.glances_url)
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

    # File handler. A noisy failure can burst thousands of lines a minute, so the
    # live file rolls over at 5 MiB, renamed into archives that are never deleted.
    file_handler: logging.Handler = ArchivingLogHandler(
        log_file, maxBytes=5 * 1024 * 1024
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

    # Warnings from loading (config.json) went to stderr when they happened;
    # server.log gets them too, with their own times.
    core.logger.removeHandler(core.startup_warnings)
    for record in core.startup_warnings.kept:
        file_handler.handle(record)
    core.startup_warnings.kept.clear()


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
    return core.json_response(
        {"version": core.VERSION, "build": core.BUILD},
        headers={"Cache-Control": "no-cache"},
    )


@APP.get("/api/list-endpoints")
async def list_endpoints() -> Response:
    """Return list of all API endpoints this server implements. Written out by
    hand: it names each history field rather than the field route's pattern.
    tests/unit/test_layout.py checks it against the registered routes."""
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
        "/history/raw",
        "/history/field/temps",
        "/history/field/processes",
        "/history/field/plugin_cards",
        "/history/field/containers",
        "/containers",
        "/mail",
        "/storage-health",
        "/sensors",
        "/alarms",
        "/alarms/history",
        "/alarms/retire",
        "/alarms/review",
        "/services",
        "/services/history",
        "/plugin-cards",
        "/version",
        "/list-endpoints",
    ]
    return core.json_response({"endpoints": endpoints, "backend": "python"})


# Each feature file registers its own routes on a router. They are included
# here, above the proxy, because the proxy matches every other /api/ path.
APP.include_router(processes.router)
APP.include_router(containers.router)
APP.include_router(system.router)
APP.include_router(services.router)
APP.include_router(plugincards.router)
APP.include_router(alarm_state.router)
APP.include_router(alarms.router)
APP.include_router(history.router)
APP.include_router(text.router)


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
            return core.json_response(
                {"error": "Glances API unavailable", "detail": str(error)},
                status_code=502,
            )


@APP.get("/")
async def index() -> FileResponse:
    """Serve index.html, revalidated on every load (see _RevalidatedStaticFiles)."""
    return FileResponse(core.INDEX_FILE, headers={"Cache-Control": "no-cache"})


@APP.get("/config.json")
async def config_json() -> FileResponse:
    """Serve dashboard configuration."""
    return FileResponse(core.CONFIG_FILE)


# Theme names as the page's loader (index.html) and lua/install-openwrt.sh accept them;
# "default" is the picker's no-theme entry, so a default.css could never be chosen.
THEME_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]+")


def _theme_names() -> list[str]:
    """Stems of themes/*.css that the page can load, sorted; [] without the dir."""
    return sorted(
        path.stem
        for path in core.THEMES_DIR.glob("*.css")
        if THEME_NAME_RE.fullmatch(path.stem) and path.stem != "default"
    )


@APP.get("/themes/index.json")
async def theme_index() -> Response:
    """The theme picker's options. Not cached, so a newly added theme shows up."""
    return core.json_response(_theme_names(), headers={"Cache-Control": "no-cache"})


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
    return core.json_response({"error": "Internal server error"}, status_code=500)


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
    setup_notify: bool
    test_notify: bool


def cli(prog: str | None = None) -> None:
    """The command line: set the history password, or start the server. `prog` is
    the name --help shows; argparse's default is the script's file name."""
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog=prog,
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
        help=(
            "Set the history settings password and exit. Run it as the user the "
            "dashboard runs as, not with sudo: a root-owned .password cannot be "
            "read by the dashboard."
        ),
    )
    parser.add_argument(
        "--setup-notify",
        action="store_true",
        help=(
            "Choose where alarm notifications go (ntfy.sh, your own ntfy server, or "
            "off) and which other dashboards to watch, then send a test and exit. "
            "Run it as the user the dashboard runs as (docs/notifications.md)."
        ),
    )
    parser.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test notification with the saved settings and exit.",
    )
    args: Arguments = parser.parse_args(namespace=Arguments())

    if args.setup_notify:
        notify.setup()
        sys.exit(0)
    if args.test_notify:
        notify.test()
        sys.exit(0)

    if args.set_password:
        pw: str = getpass.getpass("Enter new password: ")
        pw2: str = getpass.getpass("Confirm password: ")
        if pw != pw2:
            print("Passwords do not match.")
            sys.exit(1)
        core._save_password(pw)
        print(f"Password saved to {core.PASSWORD_FILE}")
        sys.exit(0)

    main(port=args.port, glances_port=args.glances_port, host=args.host)
