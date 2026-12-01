"""Exercise the real scheduled observer against an isolated Unix HTTP socket."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest


def test_unix_observer_publishes_once_and_api_reads_do_not_collect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers, core

    identity = "a" * 64
    requests: list[bytes] = []
    metrics_requests: list[str] = []
    observations: list[tuple[int, bool]] = []

    def metrics(request: httpx.Request) -> httpx.Response:
        metrics_requests.append(request.url.path)
        return httpx.Response(
            200,
            json=[
                {
                    "id": identity,
                    "engine": "docker",
                    "cpu_percent": 25,
                    "memory_usage": 1024,
                    "memory_inactive_file": 256,
                }
            ],
        )

    monkeypatch.setattr(core.state, "glances_url", "http://glances", raising=False)
    monkeypatch.setattr(
        core,
        "_glances_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(metrics)),
    )

    async def run(socket_path: Path) -> None:
        ready = asyncio.Event()
        handlers: set[asyncio.Task[None]] = set()

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            task = asyncio.current_task()
            assert task is not None
            handlers.add(task)
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                line = request.split(b"\r\n")[0]
                requests.append(line)
                payload: Any = (
                    [{"Id": identity}]
                    if b"/containers/json?all=1 " in line
                    else {
                        "Id": identity,
                        "Name": "/app",
                        "State": {
                            "Status": "running",
                            "Running": True,
                            "Paused": False,
                            "Restarting": False,
                            "Dead": False,
                        },
                    }
                )
                body = json.dumps(payload).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.discard(task)

        async def observed(
            snapshot: dict[str, Any], sequence: int, grace: bool
        ) -> None:
            assert snapshot["expected"][0]["outcome"] == "satisfied"
            observations.append((sequence, grace))
            ready.set()

        monkeypatch.setattr(
            containers,
            "SETTINGS",
            containers.read_settings(
                {
                    "containers": {
                        "enabled": True,
                        "docker_host": "unix://" + str(socket_path),
                        "expected": [{"id": "app", "name": "app"}],
                    }
                }
            ),
        )
        listener = await asyncio.start_unix_server(handle, path=socket_path)
        async with listener:
            runner = asyncio.create_task(containers.runner(observed))
            try:
                await asyncio.wait_for(ready.wait(), 3)
                for _ in range(5):
                    response = await containers.api_containers()
                    body = json.loads(bytes(response.body))
                    assert body["status"] == "ok"
                    assert body["rows"][0]["cpu_percent"] == 25
                    assert body["rows"][0]["memory_bytes"] == 768
                assert observations == [(1, True)]
                assert requests == [
                    b"GET /containers/json?all=1 HTTP/1.1",
                    f"GET /containers/{identity}/json HTTP/1.1".encode(),
                ]
                assert metrics_requests == ["/api/4/containers"]
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                if handlers:
                    await asyncio.gather(*handlers)

    # Keep the path below Linux's Unix-domain socket path limit.
    with tempfile.TemporaryDirectory(prefix="horatio-docker-") as directory:
        asyncio.run(run(Path(directory) / "docker.sock"))
