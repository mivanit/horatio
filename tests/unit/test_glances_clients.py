"""Recording connections stay independent of interactive Glances traffic."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest


@pytest.fixture
def sampler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recorder settings and host probes that keep a sample off this machine."""
    from horatio import alarm_state, app, system

    for name, value in {
        "history_sample_duration": 1,
        "history_sample_count": 1,
        "history_processes_enabled": False,
        "history_process_count": 10,
        "ping_enabled": False,
        "manual_record_min_interval": 0,
        "glances_url": "http://glances.invalid",
    }.items():
        monkeypatch.setattr(app.APP.state, name, value, raising=False)
    monkeypatch.setattr(system, "_read_cpu_freqs", lambda: [])
    monkeypatch.setattr(system, "get_gpu_stats", lambda: [])
    monkeypatch.setattr(alarm_state, "get_hw_sensors", lambda: {"rows": []})
    monkeypatch.setattr(system, "_network_hardware", lambda: {"eth0"})
    monkeypatch.setattr(
        system, "_get_storage_health", lambda *args: {"status": "missing"}
    )

    async def no_ip() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(system, "_ip_info_cached", no_ip)


@pytest.mark.parametrize("recording", [False, True])
def test_temporary_glances_client_closes(recording: bool) -> None:
    from horatio import core

    async def run() -> None:
        with pytest.raises(RuntimeError, match="sample failed"):
            async with core._glances_client(recording=recording) as client:
                assert not client.is_closed
                raise RuntimeError("sample failed")
        assert client.is_closed

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "shape", "status"])
def test_failed_cpu_does_not_hide_independent_samples(
    sampler: None, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from horatio import core, history

    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        plugin = request.url.path.rsplit("/", 1)[-1]
        seen.append(plugin)
        if plugin == "cpu":
            if failure == "timeout":
                raise httpx.ReadTimeout("CPU stalled")
            return httpx.Response(503 if failure == "status" else 200, json=[])
        data: Any = {
            "mem": {"percent": 40},
            "percpu": [{"total": 23}],
            "network": [
                {
                    "interface_name": "eth0",
                    "bytes_recv_rate_per_sec": 2e6,
                    "bytes_sent_rate_per_sec": 0,
                }
            ],
        }.get(plugin, {})
        if plugin in ("fs", "diskio", "gpu"):
            data = []
        return httpx.Response(200, json=data)

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            monkeypatch.setattr(core, "_glances_client_recording", client)
            return await history.collect_history_sample("http://glances.invalid")

    record = asyncio.run(run())
    assert record["cpu"]["avg"] is None
    assert record["cpu_cores"]["max"] == 23
    assert record["network"]["in_mbps"]["avg"] == 2
    assert record["memory"]["percent"] == 40
    assert "diskio" in seen
    assert record["collection"]["failed"] == {"cpu": 1}
    assert record["collection"]["cpu_samples"] == 0
    assert record["collection"]["network_in_samples"] == 1


def collect_reply(
    monkeypatch: pytest.MonkeyPatch,
    reply: Callable[[str], Any],
) -> dict[str, Any]:
    from horatio import core, history

    async def run() -> dict[str, Any]:
        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=reply(request.url.path.rsplit("/", 1)[-1]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            monkeypatch.setattr(core, "_glances_client_recording", client)
            return await history.collect_history_sample("http://glances.invalid")

    return asyncio.run(run())


def healthy_reply(plugin: str) -> Any:
    return {
        "cpu": {"total": 10},
        "mem": {"percent": 40},
        "memswap": {},
        "load": {},
        "network": [
            {
                "interface_name": "eth0",
                "bytes_recv_rate_per_sec": 2e6,
                "bytes_sent_rate_per_sec": 0,
            }
        ],
    }.get(plugin, [])


@pytest.mark.parametrize("native", [False, True])
def test_gpu_history_keeps_vendors_separate(
    sampler: None, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    from horatio import system, text

    glances = [
        {"gpu_id": "nvidia0", "proc": 20, "temperature": 45},
        {"gpu_id": "amd0", "proc": 30, "temperature": 50},
        {"gpu_id": "amd1", "proc": 90, "temperature": 60},
        {"gpu_id": "intel0", "proc": 10, "temperature": 55},
        {"proc": 99, "temperature": 99},
    ]
    monkeypatch.setattr(
        system,
        "get_gpu_stats",
        lambda: (
            [{"index": 0, "uuid": "GPU-native", "temperature": 46}] if native else []
        ),
    )
    record = collect_reply(
        monkeypatch,
        lambda plugin: glances if plugin == "gpu" else healthy_reply(plugin),
    )
    gpus = {gpu["index"]: gpu for gpu in record["gpus"]}
    assert {index: gpu["util_percent"] for index, gpu in gpus.items()} == {
        0: 20,
        "amd0": 30,
        "amd1": 90,
        "intel0": 10,
    }
    assert len({gpu["id"] for gpu in gpus.values()}) == 4
    if native:
        assert gpus[0]["id"] == "GPU-native"
        # An AMD-only Glances response cannot fill missing NVIDIA utilization.
        assert (
            system.build_gpu_records([{"index": 0}], glances[1:])[0]["util_percent"]
            is None
        )
    readings = {
        meta["gpu_index"]: (record["temps"][key], meta["source"])
        for key, meta in record["sensor_meta"]["temps"].items()
        if meta.get("kind") == "gpu_core"
    }
    assert readings == {
        0: (46, "nvidia") if native else (45, "glances"),
        "amd0": (50, "glances"),
        "amd1": (60, "glances"),
        "intel0": (55, "glances"),
    }
    rendered = text._render_latest(record, False, datetime.now(timezone.utc))
    for label, temp in (("GPU amd0", "50"), ("GPU amd1", "60"), ("GPU intel0", "55")):
        assert any(label in line and temp in line for _, line in rendered)


def test_filesystem_history_is_stored_once(
    sampler: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import history, system

    filesystems = [{"mnt_point": "/", "used": 1024**3, "size": 2 * 1024**3}]
    monkeypatch.setattr(system, "_shape_fs", lambda *args: filesystems)
    record = collect_reply(monkeypatch, healthy_reply)
    assert record["filesystems"] == filesystems
    assert "drives" not in record
    assert history._history_view(record)["drives"][0]["used_gb"] == 1.0


@pytest.mark.parametrize(
    "rows", [[], [None], [{"device_name": None}], [{"mnt_point": []}]]
)
def test_bad_filesystem_rows_preserve_other_metrics(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[Any],
) -> None:
    record = collect_reply(
        monkeypatch,
        lambda plugin: rows if plugin == "fs" else healthy_reply(plugin),
    )
    assert record["cpu"]["avg"] == 10
    assert record["memory"]["percent"] == 40
    assert record["network"]["in_mbps"]["avg"] == 2
    assert record["collection"]["failed"] == ({"fs": 1} if rows else {})


def test_live_filesystem_rejects_malformed_upstream_as_unavailable(
    sampler: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import app, core, system

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=[None])
            )
        ) as client:
            monkeypatch.setattr(core, "_glances_client_shared", client)
            response = await system.proxy_fs(
                app.Request({"type": "http", "app": app.APP})
            )
        assert response.status_code == 502
        assert response.body == b"[]"

    asyncio.run(run())


@pytest.mark.parametrize("boot", ["boot", None])
def test_replaced_drive_has_same_evidence_live_and_recorded(
    sampler: None, monkeypatch: pytest.MonkeyPatch, boot: str | None
) -> None:
    import json

    from horatio import alarm_state, core, storage, system

    health = {
        "status": "ok",
        "boot_id": "boot",
        "ts": 1000,
        "drives": [
            {"device": "sda", "serial": "old", "temperature_c": 75, "passed": False},
        ],
    }
    inventory = storage.Inventory(
        {
            "sda": {
                "device": "sda",
                "id": "serial:new",
                "serial": "new",
                "size_bytes": 1000,
                "identity_scope": "hardware",
            }
        },
        {"sda"},
        [],
    )
    monkeypatch.setattr(core, "_BOOT_ID", boot)
    monkeypatch.setattr(system, "_disk_inventory", lambda: inventory)
    monkeypatch.setattr(system, "_get_storage_health", lambda *args: health)
    monkeypatch.setattr(alarm_state, "_collector_expected", lambda *args: True)
    monkeypatch.setattr(
        alarm_state,
        "server_findings",
        lambda *args: {
            "alarms": [],
            "alarm_items": [],
            "notes": [],
            "zfs": {},
        },
    )
    record = collect_reply(monkeypatch, healthy_reply)
    live = json.loads(bytes(asyncio.run(alarm_state.storage_health()).body))
    assert not record.get("temps") and live["measurements"] == []
    for rows in (record["physical_drives"], live["physical_drives"]):
        current, evidence = rows
        assert current["serial"] == "new" and current["passed"] is None
        assert evidence["collector_only"] and evidence["serial"] == "old"
        assert evidence["passed"] is False
        assert evidence["health_status"] == "ok", (
            "unknown host boot is not evidence of an old snapshot"
        )


@pytest.mark.parametrize("source", ["hwmon", "fs"])
@pytest.mark.parametrize("error", [KeyError("label"), TypeError("row"), OSError("io")])
def test_local_reader_failure_costs_only_its_own_source(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    error: Exception,
) -> None:
    from horatio import alarm_state, system

    def broken(*args: Any) -> Any:
        raise error

    if source == "hwmon":
        monkeypatch.setattr(alarm_state, "get_hw_sensors", broken)
    else:
        monkeypatch.setattr(system, "_shape_fs", broken)
    record = collect_reply(monkeypatch, healthy_reply)
    assert record["cpu"]["avg"] == 10
    assert record["memory"]["percent"] == 40
    assert record["network"]["in_mbps"]["avg"] == 2
    assert record["collection"]["failed"] == {source: 1}


@pytest.mark.parametrize(
    "source, module, name",
    [
        ("nvidia", "system", "get_gpu_stats"),
        ("sensors", "system", "_get_storage_health"),
        ("storage_health", "system", "_get_storage_health"),
        ("disk_inventory", "system", "_disk_inventory"),
        ("zfs", "alarm_state", "_cached_host_checks"),
        ("cpu_freq", "system", "_cpu_freq_limits"),
        ("diskio", "system", "_disk_sample"),
        ("network", "system", "_network_sample"),
    ],
)
def test_late_local_reader_failure_costs_only_its_own_source(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    module: str,
    name: str,
) -> None:
    """Each local read after the Glances burst is its own failure boundary."""
    from horatio import alarm_state, system

    target: Any = {"system": system, "alarm_state": alarm_state}[module]
    real = getattr(target, name)
    # The two collector snapshots share one reader; break only the one asked for.
    sensors_call = source == "sensors"
    calls = [0]

    def broken(*args: Any) -> Any:
        calls[0] += 1
        if name == "_get_storage_health" and bool(args) != sensors_call:
            return real(*args)
        # The burst's disk sample reads the inventory first; break the late read.
        if name == "_disk_inventory" and calls[0] == 1:
            return real(*args)
        raise TypeError("reader bug")

    monkeypatch.setattr(target, name, broken)
    # cpu_freq limits are only read when there are clock samples to bound.
    monkeypatch.setattr(system, "_read_cpu_freqs", lambda: [1000.0, 2000.0])
    record = collect_reply(monkeypatch, healthy_reply)
    assert record["cpu"]["avg"] == 10
    assert record["memory"]["percent"] == 40
    assert record["collection"]["failed"] == {source: 1}
    if source != "network":
        assert record["network"]["in_mbps"]["avg"] == 2
    if source == "zfs":
        assert record["zfs"]["status"] == "error"
        assert record["zfs"]["pools"] == []
    if source == "cpu_freq":
        assert record["cpu_freq"]["max_mhz"] is None


def test_healthy_record_keys_keep_their_order(
    sampler: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guarding the local reads must not move or add keys to a healthy record."""
    record = collect_reply(monkeypatch, healthy_reply)
    assert record["collection"]["failed"] == {}
    keys = list(record)
    assert keys[:3] == ["timestamp", "duration_sec", "collection"]
    for earlier, later in [
        ("disk_io", "rate_caps"),
        ("rate_caps", "filesystems"),
        ("filesystems", "physical_drives"),
        ("physical_drives", "zfs"),
    ]:
        assert keys.index(earlier) < keys.index(later)


@pytest.mark.parametrize("bad", [None, {}, {"interface_name": 12}])
def test_network_completeness_is_per_sample_and_direction(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
    bad: Any,
) -> None:
    from horatio import app

    # Assigned, not monkeypatched: the fixture already patched these, and a second
    # patch of a Starlette State attribute is undone as a second delete.
    app.APP.state.history_sample_count = 3
    app.APP.state.history_sample_duration = 0
    valid = healthy_reply("network")[0]
    rounds = iter([[bad, valid], [valid], [{**valid, "bytes_recv_rate_per_sec": None}]])
    record = collect_reply(
        monkeypatch,
        lambda plugin: next(rounds) if plugin == "network" else healthy_reply(plugin),
    )
    assert record["network"]["in_mbps"]["avg"] == 2
    assert record["network"]["out_mbps"]["avg"] == 0
    assert record["collection"]["network_complete"] == {"in": 1, "out": 2}
    assert record["collection"]["failed"] == {"network": 1}


def test_elapsed_includes_late_collection_without_moving_burst(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import history, system

    clock = [100.0]
    # Replace only the recorder's module reference; asyncio keeps its real clock.
    monkeypatch.setattr(
        history,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=history.time.time),
    )

    async def slow_ip() -> dict[str, Any]:
        clock[0] += 3
        return {}

    def slow_gpu() -> list[Any]:
        clock[0] += 5
        return []

    monkeypatch.setattr(system, "_ip_info_cached", slow_ip)
    monkeypatch.setattr(system, "get_gpu_stats", slow_gpu)
    record = collect_reply(monkeypatch, healthy_reply)
    assert record["collection"]["burst_elapsed_sec"] == 0
    assert record["collection"]["elapsed_sec"] == 8


def test_recording_and_live_samples_use_separate_persistent_clients(
    sampler: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import app, core, history

    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(history, "append_history_record", captured.append)
    real_client = httpx.AsyncClient
    clients: list[httpx.AsyncClient] = []
    requests: list[list[str]] = [[], []]

    def make_client(**kwargs: Any) -> httpx.AsyncClient:
        index = len(clients)

        def handle(request: httpx.Request) -> httpx.Response:
            requests[index].append(request.url.path)
            if request.url.path == "/api/4/cpu":
                return httpx.Response(200, json={"total": 10 + index})
            return httpx.Response(404)

        client = real_client(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(app.httpx, "AsyncClient", make_client)

    async def run() -> None:
        async with core._glances_clients():
            async with core._glances_client() as interactive:
                async with core._glances_client(recording=True) as recording:
                    assert interactive is not recording
            assert not interactive.is_closed and not recording.is_closed
            live = await history.collect_history_sample(
                app.APP.state.glances_url, live=True
            )
            assert live["cpu"]["avg"] == 10
            interactive_count = len(requests[0])
            recorded = await history.collect_history_sample(app.APP.state.glances_url)
            assert recorded["cpu"]["avg"] == 11
            response = await history.trigger_history_record()
            assert response.status_code == 200 and captured[-1]["cpu"]["avg"] == 11
            # The warm-up's first CPU/percpu pair must also bypass the browser pool.
            warming = asyncio.create_task(
                history.wait_for_glances_warm(app.APP.state.glances_url)
            )
            await asyncio.sleep(0)
            assert requests[1][-2:] == ["/api/4/cpu", "/api/4/percpu"]
            warming.cancel()
            await asyncio.gather(warming, return_exceptions=True)
            assert len(requests[0]) == interactive_count
            assert len(clients) == 2, "sampling must reuse clients"
        assert all(client.is_closed for client in clients)
        assert core._glances_client_shared is None
        assert core._glances_client_recording is None

    asyncio.run(run())


def test_recording_works_with_interactive_pool_exhausted(sampler: None) -> None:
    """Real sockets exercise HTTPX pooling, which MockTransport bypasses."""
    from horatio import core, history

    async def run() -> None:
        all_held = asyncio.Event()
        release = asyncio.Event()
        held = 0
        handlers: set[asyncio.Task[None]] = set()

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            nonlocal held
            task = asyncio.current_task()
            assert task is not None
            handlers.add(task)
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                path = request.split(b" ")[1]
                if path == b"/hold":
                    held += 1
                    if held == 20:
                        all_held.set()
                    await release.wait()
                body = b'{"total":23}'
                status = (
                    b"200 OK" if path in (b"/hold", b"/api/4/cpu") else b"404 Not Found"
                )
                writer.write(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.discard(task)

        listener = await asyncio.start_server(handle, "127.0.0.1", 0)
        address = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
        async with listener, core._glances_clients():
            async with core._glances_client() as interactive:
                blocked = [
                    asyncio.create_task(interactive.get(address + "/hold", timeout=10))
                    for _ in range(20)
                ]
                try:
                    await asyncio.wait_for(all_held.wait(), 5)
                    with pytest.raises(httpx.PoolTimeout):
                        await interactive.get(
                            address + "/api/4/cpu", timeout=httpx.Timeout(2, pool=0.05)
                        )
                    record = await asyncio.wait_for(
                        history.collect_history_sample(address), 3
                    )
                    assert record["cpu"]["avg"] == 23
                    assert all(not task.done() for task in blocked)
                finally:
                    release.set()
                    await asyncio.gather(*blocked, return_exceptions=True)
                    await asyncio.gather(*handlers, return_exceptions=True)

    asyncio.run(run())


def test_lifespan_cleans_up_clients_when_glances_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import app, core

    clients: list[httpx.AsyncClient] = []
    monkeypatch.setattr(app.APP.state, "glances_port", 12345, raising=False)

    def fail_start(port: int) -> None:
        assert core._glances_client_shared is not None
        assert core._glances_client_recording is not None
        clients.extend([core._glances_client_shared, core._glances_client_recording])
        raise RuntimeError("cannot start Glances")

    monkeypatch.setattr(app, "start_glances", fail_start)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="cannot start Glances"):
            async with app.lifespan(app.APP):
                pytest.fail("startup should have failed")
        assert len(clients) == 2 and all(client.is_closed for client in clients)
        assert core._glances_client_shared is None
        assert core._glances_client_recording is None

    asyncio.run(run())


def test_lifespan_drains_replaced_recorder_before_closing_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms, app, core, history, services

    clients: list[httpx.AsyncClient] = []
    drained: list[bool] = []
    stopped: list[object] = []
    process = object()
    monkeypatch.setattr(app.APP.state, "glances_port", 12345, raising=False)
    monkeypatch.setattr(
        app.APP.state, "glances_url", "http://glances.invalid", raising=False
    )
    monkeypatch.setattr(app, "start_glances", lambda port: process)
    monkeypatch.setattr(app, "stop_glances", stopped.append)

    async def background(*args: Any) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            drained.append(all(not client.is_closed for client in clients))

    monkeypatch.setattr(app, "check_disconnected_clients", background)
    monkeypatch.setattr(history, "history_recorder", background)
    monkeypatch.setattr(alarms, "alarm_tracker", background)
    monkeypatch.setattr(history, "record_initial_sample", background)
    monkeypatch.setattr(services, "services_checker", background)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="application failed"):
            async with app.lifespan(app.APP):
                assert core._glances_client_shared is not None
                assert core._glances_client_recording is not None
                clients.extend(
                    [core._glances_client_shared, core._glances_client_recording]
                )
                original = app.APP.state.history_task
                original.cancel()
                await asyncio.gather(original, return_exceptions=True)
                # Same replacement performed when the recording interval changes.
                replacement = asyncio.create_task(background())
                app.APP.state.history_task = replacement
                await asyncio.sleep(0)
                raise RuntimeError("application failed")
        assert replacement.cancelled()
        assert len(drained) == 5 and all(drained)
        assert all(client.is_closed for client in clients)
        assert core._glances_client_shared is None
        assert core._glances_client_recording is None
        assert stopped == [process]

    asyncio.run(run())


def test_stop_glances_does_not_wait_on_a_process_stuck_in_the_kernel() -> None:
    """SIGKILL waits for an uninterruptible call; stopping must not wait with it."""
    import subprocess
    from typing import cast

    from horatio import app

    calls: list[str] = []

    class Stuck:
        pid = 4242

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            calls.append("terminate")

        def kill(self) -> None:
            calls.append("kill")

        def wait(self, timeout: float | None = None) -> None:
            calls.append(f"wait {timeout}")
            raise subprocess.TimeoutExpired("glances", timeout or 0)

    app.stop_glances(cast(Any, Stuck()))
    assert calls == ["terminate", "wait 5", "kill", "wait 5"]
