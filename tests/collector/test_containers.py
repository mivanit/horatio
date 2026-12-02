"""The root container producer: real worker/socket reads, no host Docker access."""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import math
import os
import socketserver
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest

from tests.support import ROOT

SPEC = importlib.util.spec_from_file_location(
    "root_container_collector", ROOT / "collector/health-containers.py"
)
assert SPEC is not None and SPEC.loader is not None
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)
A, B = "a" * 64, "b" * 64
BOOT = "12345678-1234-1234-1234-123456789abc"
STARTED = "2026-12-02T12:00:00.123456789Z"


def inspect(identity: str = A, name: str = "/first", **state: Any) -> dict[str, Any]:
    return {
        "Id": identity,
        "Name": name,
        "RestartCount": 2,
        "State": {
            "Status": "running",
            "Running": True,
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "StartedAt": STARTED,
            "Health": {
                "Status": "healthy",
                "Log": [{"Output": "SECRET health output"}],
            },
            **state,
        },
        "Config": {"Env": ["PASSWORD=SECRET"], "Labels": {"token": "SECRET"}},
        "Mounts": [{"Source": "/SECRET/private/path"}],
    }


def stats(
    identity: str = A,
    *,
    cpu: int = 100,
    system: int = 1000,
    io: int = 1024,
    network: int = 2048,
    v1: bool = False,
) -> dict[str, Any]:
    return {
        "id": identity,
        "cpu_stats": {
            "cpu_usage": {"total_usage": cpu, "percpu_usage": [1, 2, 3, 4]},
            "system_cpu_usage": system,
            "online_cpus": 4,
        },
        "memory_stats": {
            "usage": 256 * 1024 * 1024,
            "limit": 1024 * 1024 * 1024,
            "stats": {
                "total_inactive_file" if v1 else "inactive_file": 64 * 1024 * 1024
            },
        },
        "blkio_stats": {
            "io_service_bytes_recursive": [
                {"major": 8, "minor": 0, "op": "Read", "value": io},
                {"major": 8, "minor": 0, "op": "Write", "value": 2 * io},
                {"major": 8, "minor": 0, "op": "Total", "value": 3 * io},
            ]
        },
        "networks": {"eth0": {"rx_bytes": network, "tx_bytes": 2 * network}},
    }


def reading(identity: str = A) -> dict[str, Any]:
    return collector.inspection(inspect(identity), identity)


@pytest.mark.parametrize("every_s", [10, 60, 300])
def test_config_intervals(tmp_path: Path, every_s: int) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"containers": {"enabled": True, "every_s": every_s}}))
    assert collector.configuration(path) == (True, every_s)


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        True,
        {"enabled": 1},
        {"every_s": True},
        {"every_s": 9},
        {"every_s": 301},
        {"every_s": 60.0},
        {"docker_host": "anything"},
    ],
)
def test_config_refuses_ambiguous_settings(tmp_path: Path, value: Any) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"containers": value}))
    with pytest.raises(collector.ReadError):
        collector.configuration(path)


def test_config_defaults_and_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    assert collector.configuration(path) == (False, 60)
    path.write_text("{}")
    assert collector.configuration(path) == (False, 60)
    path.write_text(" " * (collector.MAX_CONFIG + 1))
    with pytest.raises(collector.ReadError):
        collector.configuration(path)


@pytest.mark.parametrize("v1", [True, False])
def test_metrics_first_read_and_delta(v1: bool) -> None:
    first = reading()
    old = collector.resource_metrics(stats(v1=v1), first, None, 60, now=100, wall=1000)
    assert first["memory_bytes"] == 192 * 1024 * 1024
    assert first["memory_limit_bytes"] == 1024 * 1024 * 1024
    assert first["cpu_percent"] is None and first["rx_bytes_s"] is None
    assert first["metrics_status"] == "partial"
    second = reading()
    collector.resource_metrics(
        stats(cpu=400, system=1600, io=1624, network=3248, v1=v1),
        second,
        old,
        60,
        now=160,
        wall=1060,
    )
    assert second["cpu_percent"] == 200
    assert second["read_bytes_s"] == 10
    assert second["write_bytes_s"] == 20
    assert second["rx_bytes_s"] == 20
    assert second["tx_bytes_s"] == 40
    assert second["metrics_status"] == "ok"
    assert second["metrics_observed_at"] == 1060
    assert second["metrics_observed_mono"] == 160


@pytest.mark.parametrize("elapsed", [-1, 0, 181])
def test_invalid_sample_intervals_drop_rates(elapsed: float) -> None:
    old = collector.resource_metrics(stats(), reading(), None, 60, now=100)
    current = reading()
    collector.resource_metrics(
        stats(cpu=400, system=1600), current, old, 60, now=100 + elapsed
    )
    assert current["cpu_percent"] is None
    assert current["read_bytes_s"] is None
    assert current["memory_bytes"] is not None


def test_execution_generation_change_resets_even_increasing_counters() -> None:
    old = collector.resource_metrics(stats(), reading(), None, 60, now=100)
    current = collector.inspection(inspect(StartedAt="2026-12-02T12:01:00Z"), A)
    collector.resource_metrics(
        stats(cpu=10000, system=50000), current, old, 60, now=160
    )
    assert current["cpu_percent"] is None and current["read_bytes_s"] is None
    assert current["memory_bytes"] is not None


def test_counter_regression_and_interface_changes_are_independent() -> None:
    old = collector.resource_metrics(stats(), reading(), None, 60, now=100)
    current = reading()
    payload = stats(cpu=50, system=1600, io=1624, network=4096)
    payload["networks"]["veth-new"] = {"rx_bytes": 1, "tx_bytes": 2}
    collector.resource_metrics(payload, current, old, 60, now=160)
    assert current["cpu_percent"] is None
    assert current["read_bytes_s"] == 10
    assert current["rx_bytes_s"] is None and current["tx_bytes_s"] is None


def test_missing_and_invalid_fields_do_not_destroy_valid_memory() -> None:
    current = reading()
    payload = stats()
    payload["cpu_stats"]["cpu_usage"]["total_usage"] = math.nan
    payload["blkio_stats"] = {}
    payload["networks"]["eth0"]["rx_bytes"] = -1
    baseline = collector.resource_metrics(payload, current, None, 60, now=100)
    assert baseline["cpu"] is None
    assert baseline["io"] is None and baseline["network"] is None
    assert current["memory_bytes"] == 192 * 1024 * 1024
    assert current["read_bytes_s"] is None
    assert current["metrics_status"] == "partial"


def test_memory_without_cache_evidence_is_unknown() -> None:
    payload = stats()
    payload["memory_stats"]["stats"] = {}
    current = reading()
    collector.resource_metrics(payload, current, None, 60, now=100)
    assert current["memory_bytes"] is None
    assert current["memory_limit_bytes"] is not None


def test_unsupported_cpu_count_and_counter_shapes() -> None:
    payload = stats()
    payload["cpu_stats"]["online_cpus"] = None
    current = reading()
    old = collector.resource_metrics(payload, current, None, 60, now=100)
    assert old["online_cpus"] == 4
    assert collector.device_counters({}) is None
    assert collector.device_counters({"io_service_bytes_recursive": []}) == {
        "read": {},
        "write": {},
    }
    bad = stats()["blkio_stats"]
    bad["io_service_bytes_recursive"].append(bad["io_service_bytes_recursive"][0])
    assert collector.device_counters(bad) is None


@pytest.mark.parametrize(
    ("state", "wanted"),
    [
        ({"Paused": True}, "paused"),
        ({"Restarting": True}, "restarting"),
        ({"Dead": True}, "dead"),
        ({"Status": "exited", "Running": False}, "exited"),
    ],
)
def test_lifecycle_flags_precede_health(state: dict[str, Any], wanted: str) -> None:
    assert collector.inspection(inspect(**state), A)["state"] == wanted


def test_inspection_allowlist_and_validation() -> None:
    row = reading()
    assert "SECRET" not in json.dumps(row)
    assert row["restart_count"] == 2 and row["started_at"] == STARTED
    assert collector.inspection(inspect(Health={}), A)["health"] == "unknown"
    with pytest.raises(collector.ReadError):
        collector.inspection(inspect(Running=False), A)
    with pytest.raises(collector.ReadError):
        collector.inspection(inspect(), B)
    with pytest.raises(collector.ReadError):
        collector.inspection(inspect(name="/bad\nname"), A)


class FakeDocker:
    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[str] = []
        self.lock = threading.Lock()

    def negotiate(self) -> None:
        pass

    def get(self, path: str) -> Any:
        with self.lock:
            self.calls.append(path)
            result = self.replies[path]
            if callable(result):
                result = result(self.calls.count(path))
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)


def replies() -> dict[str, Any]:
    return {
        "/containers/json?all=1": [{"Id": A}, {"Id": B}],
        f"/containers/{A}/json": inspect(),
        f"/containers/{B}/json": inspect(B, "/second"),
        f"/containers/{A}/stats?stream=false&one-shot=true": stats(),
        f"/containers/{B}/stats?stream=false&one-shot=true": stats(B),
    }


def test_partial_stats_preserve_lifecycle_and_other_memory() -> None:
    responses = replies()
    responses[f"/containers/{B}/stats?stream=false&one-shot=true"] = (
        collector.ReadError("stats timeout")
    )
    rows, baselines = collector.collect(FakeDocker(responses), {}, 60)
    assert [row["state"] for row in rows] == ["running", "running"]
    assert rows[0]["memory_bytes"] is not None
    assert rows[1]["memory_bytes"] is None
    assert rows[1]["metrics_status"] == "error"
    assert set(baselines) == {A}
    assert collector.outcome(rows) == "partial"


def test_stopped_containers_are_listed_without_stats_reads() -> None:
    responses = replies()
    responses[f"/containers/{B}/json"] = inspect(
        B, "/second", Status="exited", Running=False
    )
    client = FakeDocker(responses)
    rows, baselines = collector.collect(client, {}, 60)
    assert rows[1]["metrics_status"] == "unavailable"
    assert rows[1]["cpu_percent"] is None and B not in baselines
    assert not any(f"/{B}/stats" in path for path in client.calls)


def test_disappearance_during_inspect_is_reconciled_once() -> None:
    responses = replies()
    responses[f"/containers/{A}/json"] = collector.Missing("gone")
    responses["/containers/json?all=1"] = lambda n: (
        [{"Id": A}, {"Id": B}] if n == 1 else [{"Id": B}]
    )
    client = FakeDocker(responses)
    rows, _ = collector.collect(client, {}, 60)
    assert [row["container_id"] for row in rows] == [B]
    assert client.calls.count("/containers/json?all=1") == 2


def test_unresolved_inspection_is_not_empty_success() -> None:
    responses = replies()
    responses[f"/containers/{A}/json"] = collector.Missing("gone")
    with pytest.raises(collector.ReadError):
        collector.collect(FakeDocker(responses), {}, 60)


def test_new_container_during_relist_is_inspected() -> None:
    responses = replies()
    responses["/containers/json?all=1"] = lambda n: (
        [{"Id": A}] if n == 1 else [{"Id": B}]
    )
    responses[f"/containers/{A}/json"] = collector.Missing("gone")
    rows, _ = collector.collect(FakeDocker(responses), {}, 60)
    assert [row["container_id"] for row in rows] == [B]


def test_restart_during_stats_invalidates_rate_baseline() -> None:
    responses = replies()
    responses[f"/containers/{A}/json"] = lambda n: inspect(
        StartedAt=STARTED if n == 1 else "2026-12-02T12:01:00Z"
    )
    rows, baselines = collector.collect(FakeDocker(responses), {}, 60)
    assert rows[0]["metrics_status"] == "unavailable"
    assert A not in baselines


@pytest.mark.parametrize("value", [None, {}, [{"Id": A}, {"Id": A}], [{"Id": "short"}]])
def test_inventory_validation(value: Any) -> None:
    with pytest.raises(collector.ReadError):
        collector.inventory(value)


def test_api_version_negotiation(monkeypatch: pytest.MonkeyPatch) -> None:
    client = collector.Docker("/unused", 100)
    monkeypatch.setattr(
        client, "get", lambda _: {"ApiVersion": "1.57", "MinAPIVersion": "1.44"}
    )
    client.negotiate()
    assert client.prefix == "/v1.51"
    for payload in (
        {"ApiVersion": "1.40"},
        {"ApiVersion": "1.57", "MinAPIVersion": "1.52"},
        {"ApiVersion": "SECRET"},
        [],
    ):
        monkeypatch.setattr(client, "get", lambda _, value=payload: value)
        with pytest.raises(collector.ReadError):
            client.negotiate()


@pytest.mark.parametrize(
    ("status", "length", "body"),
    [
        (500, "12", b"SECRET error"),
        (200, "99999999", b"SECRET"),
        (200, None, b"SECRET too much data"),
        (200, None, b"not json"),
    ],
)
def test_http_errors_and_bounds_do_not_publish_response_body(
    monkeypatch: pytest.MonkeyPatch, status: int, length: str | None, body: bytes
) -> None:
    class Response(io.BytesIO):
        status: int

        def getheader(self, _: str) -> str | None:
            return length

    response = Response(body)
    response.status = status

    class Connection:
        sock = None

        def request(self, method: str, path: str) -> None:
            assert method == "GET"

        def getresponse(self) -> Any:
            return response

        def close(self) -> None:
            response.close()

    monkeypatch.setattr(collector, "MAX_RESPONSE", 16)
    monkeypatch.setattr(collector, "UnixHTTP", lambda *_: Connection())
    with pytest.raises(collector.ReadError) as error:
        collector.Docker("/unused", time.monotonic() + 2).get("/test")
    assert "SECRET" not in str(error.value)
    assert response.closed


def test_bad_config_keeps_a_stable_error_run_without_docker(tmp_path: Path) -> None:
    config, boot, output = tmp_path / "config", tmp_path / "boot", tmp_path / "out"
    config.write_text('{"containers":{"every_s":1}}')
    boot.write_text(BOOT)
    clock = FakeClock()

    def forbidden(*_: Any) -> Any:
        raise AssertionError("Docker must not be contacted")

    collector.run(
        config, output, "/unused", boot, stop=clock, clock=clock, acquire=forbidden
    )
    snapshot = json.loads(output.read_text())
    assert snapshot["status"] == "error"
    assert snapshot["sequence"] == 3
    assert clock.waits == [60, 60, 60]


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def is_set(self) -> bool:
        return len(self.waits) == 3

    def wait(self, amount: float) -> None:
        self.waits.append(amount)
        self.now += amount


@pytest.mark.parametrize("every_s", [10, 60, 300])
def test_schedule_controls_real_acquisition_and_never_overlaps(
    tmp_path: Path, every_s: int
) -> None:
    config, boot, output = tmp_path / "config", tmp_path / "boot", tmp_path / "out"
    config.write_text(json.dumps({"containers": {"enabled": True, "every_s": every_s}}))
    boot.write_text(BOOT)
    clock = FakeClock()
    starts: list[float] = []

    def acquire(
        _: str, interval: int, previous: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        assert interval == every_s
        starts.append(clock())
        clock.now += 2
        return {"status": "ok", "metrics_status": "ok", "error": None, "rows": []}, {}

    assert (
        collector.run(
            config, output, "/unused", boot, stop=clock, clock=clock, acquire=acquire
        )
        == 0
    )
    assert starts == [100, 100 + every_s, 100 + 2 * every_s]
    result = json.loads(output.read_text())
    assert result["sequence"] == 3 and result["every_s"] == every_s
    assert result["observed_mono"] == starts[-1]
    assert stat.S_IMODE(output.stat().st_mode) == 0o644


def test_overrun_waits_instead_of_catchup_and_config_changes_need_restart(
    tmp_path: Path,
) -> None:
    config, boot, output = tmp_path / "config", tmp_path / "boot", tmp_path / "out"
    config.write_text('{"containers":{"enabled":true,"every_s":10}}')
    boot.write_text(BOOT)
    clock = FakeClock()
    intervals: list[int] = []

    def acquire(
        _: str, interval: int, previous: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        intervals.append(interval)
        config.write_text('{"containers":{"enabled":true,"every_s":300}}')
        clock.now += 11
        return {
            "status": "error",
            "metrics_status": "error",
            "error": "timeout",
            "rows": [],
        }, {}

    collector.run(
        config, output, "/unused", boot, stop=clock, clock=clock, acquire=acquire
    )
    assert intervals == [10, 10, 10]
    assert clock.waits == [10, 10, 10]
    collector.run(config, output, "/unused", boot, once=True, acquire=acquire)
    assert intervals[-1] == 300


@pytest.mark.parametrize(
    ("content", "status"),
    [("{}", "disabled"), ('{"containers":{"every_s":1}}', "error")],
)
def test_disabled_or_invalid_config_never_reads_docker(
    tmp_path: Path, content: str, status: str
) -> None:
    config, boot, output = tmp_path / "config", tmp_path / "boot", tmp_path / "out"
    config.write_text(content)
    boot.write_text(BOOT)

    def forbidden(*_: Any) -> Any:
        raise AssertionError("Docker must not be contacted")

    result = collector.run(
        config, output, "/unused", boot, once=True, acquire=forbidden
    )
    assert result == (1 if status == "error" else 0)
    assert json.loads(output.read_text())["status"] == status


@pytest.fixture
def docker_socket(tmp_path: Path) -> Iterator[tuple[Path, list[str]]]:
    path = tmp_path / "docker.sock"
    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            calls.append(self.path)
            if self.path == "/version":
                payload: Any = {"ApiVersion": "1.51", "MinAPIVersion": "1.24"}
            elif self.path == "/v1.51/containers/json?all=1":
                payload = [{"Id": A}]
            elif self.path == f"/v1.51/containers/{A}/json":
                payload = inspect()
            elif self.path == f"/v1.51/containers/{A}/stats?stream=false&one-shot=true":
                count = calls.count(self.path)
                payload = stats(
                    cpu=100 * count,
                    system=1000 * count,
                    io=1024 * count,
                    network=2048 * count,
                )
            else:
                self.send_error(404)
                return
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    server = Server(str(path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield path, calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_isolated_worker_and_allowlisted_public_snapshot(
    tmp_path: Path, docker_socket: tuple[Path, list[str]]
) -> None:
    path, calls = docker_socket
    first, baseline = collector.sample(str(path), 10, {})
    assert first["status"] == "ok"
    assert first["rows"][0]["memory_bytes"] == 192 * 1024 * 1024
    assert first["rows"][0]["cpu_percent"] is None
    second, _ = collector.sample(str(path), 10, baseline)
    assert second["rows"][0]["cpu_percent"] == 40
    assert second["rows"][0]["read_bytes_s"] > 0
    assert "SECRET" not in json.dumps(second)
    assert all(
        not request.startswith("/v1.51/containers/")
        or A in request
        or "json?" in request
        for request in calls
    )
    config, boot, output = tmp_path / "config", tmp_path / "boot", tmp_path / "out"
    config.write_text('{"containers":{"enabled":true,"every_s":10}}')
    boot.write_text(BOOT)
    collector.run(config, output, str(path), boot, once=True)
    snapshot = json.loads(output.read_text())
    assert snapshot["boot_id"] == BOOT and snapshot["sequence"] == 1
    assert snapshot["status"] == "ok"
    assert "baselines" not in snapshot and "SECRET" not in output.read_text()


def test_unavailable_socket_is_explicit_failure(tmp_path: Path) -> None:
    result, baselines = collector.sample(str(tmp_path / "absent.sock"), 10, {})
    assert result["status"] == "error" and result["rows"] == []
    assert result["error"] and baselines == {}


def test_parent_kills_worker_that_exceeds_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = tmp_path / "stuck.py"
    worker.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(collector, "__file__", str(worker))
    started = time.monotonic()
    # Production accepts >=10s; this calls the internal runner with a short test
    # interval to exercise its real kill/wait without spending seven seconds.
    result, baseline = collector.sample("/unused", 0.2, {})
    assert time.monotonic() - started < 3
    assert result["error"] == "Docker collection deadline exceeded"
    assert baseline == {}


def test_worker_never_imports_dashboard(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(ROOT / "collector/health-containers.py"),
            "--worker",
            "--socket",
            str(tmp_path / "missing"),
            "--every-s",
            "10",
        ],
        input="{}",
        capture_output=True,
        text=True,
        timeout=3,
        env={**os.environ, "PYTHONPATH": "/does/not/exist", "DOCKER_HOST": "SECRET"},
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "error"
    assert "SECRET" not in result.stdout
