"""Container state, metrics and alarm transitions without a Docker daemon."""

from __future__ import annotations

import asyncio
import configparser
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

A, B = "a" * 64, "b" * 64


def settings(monkeypatch: pytest.MonkeyPatch, **options: Any) -> Any:
    from horatio import containers

    cfg = containers.read_settings(
        {
            "containers": {
                "enabled": True,
                "expected": [{"id": "app", "name": "app"}],
                **options,
            }
        }
    )
    monkeypatch.setattr(containers, "SETTINGS", cfg)
    return cfg


def inspected(
    identity: str = A,
    name: str = "app",
    state: str = "running",
    health: str | None = "healthy",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "Id": identity,
        "Name": "/" + name,
        "Config": {"Env": ["SECRET=hidden"], "Cmd": ["private command"]},
        "State": {
            "Status": state,
            "Running": state in {"running", "paused", "restarting"},
            "Paused": state == "paused",
            "Restarting": state == "restarting",
            "Dead": state == "dead",
        },
    }
    if health is not None:
        state_body: dict[str, Any] = body["State"]
        state_body["Health"] = {
            "Status": health,
            "Log": [{"Output": "private probe"}],
        }
    return body


@pytest.mark.parametrize(
    "options",
    [
        {"enabled": "yes"},
        {"check_interval": True},
        {"check_interval": 0},
        {"typo": True},
        {"docker_host": "http://secret:password@host"},
        {"docker_host": "http://host/path"},
        {"docker_host": "http://host:0"},
        {"docker_host": "http://host\n"},
        {"docker_host": "unix://host/path"},
        {"glances_config": "relative.ini"},
        {"expected": [{"id": "app", "name": "a.*"}]},
        {"expected": [{"id": "app", "name": "app", "engine": "podman"}]},
        {"expected": [{"id": "a", "name": "app"}, {"id": "b", "name": "app"}]},
        {"expected": [{"id": "a", "name": "app"}, {"id": "a", "name": "other"}]},
    ],
)
def test_config_rejects_invalid_expectations(options: dict[str, Any]) -> None:
    from horatio import containers

    with pytest.raises(ValueError):
        containers.read_settings({"containers": options})


@pytest.mark.parametrize(
    ("host", "canonical"),
    [
        ("http://docker-proxy", "http://docker-proxy:80"),
        ("https://docker-proxy/", "https://docker-proxy:443"),
        ("http://docker-proxy:2375", "http://docker-proxy:2375"),
        ("http://[::1]", "http://[::1]:80"),
        ("https://[::1]/", "https://[::1]:443"),
        ("https://[::1]:2376", "https://[::1]:2376"),
    ],
)
def test_http_host_is_accepted_by_both_clients(host: str, canonical: str) -> None:
    from docker.utils import parse_host

    from horatio import containers

    config = containers.read_settings({"containers": {"docker_host": host}})
    assert config.docker_host == canonical
    assert parse_host(config.docker_host) == canonical
    assert httpx.URL(config.docker_host).join("/containers/json") == httpx.URL(
        host
    ).join("/containers/json")


def test_crash_loop_is_a_fault_but_one_restart_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A container that crashes after running >10 s is restarted at once, so
    it reads "running" in nearly every sample; its RestartCount gives it away."""
    from horatio import containers

    settings(monkeypatch)
    monkeypatch.setattr(containers, "_restarts", {})
    monkeypatch.setattr(containers, "_looping", set())

    def outcome(count: int, at: float) -> tuple[str, str]:
        body = inspected(health=None)
        body["RestartCount"] = count
        rows = [containers.inspect_row(body, A)]
        containers.count_recent_restarts(rows, at)
        result = containers.expectations(rows, "ok")[0]
        return result["outcome"], result["reason"]

    assert outcome(5, 0) == ("satisfied", "running")  # history before Horatio
    assert outcome(6, 15) == ("satisfied", "running")  # one restart (an OOM kill)
    assert outcome(7, 75) == ("violated", "restarting repeatedly (crash loop)")
    assert outcome(7, 90)[0] == "violated"  # still within the window
    # Quiet for the whole window: the loop is over.
    assert outcome(7, 90 + containers.RESTART_WINDOW_SEC)[0] == "satisfied"
    # Gone containers are forgotten.
    containers.count_recent_restarts([], 1000)
    assert containers._restarts == {} and containers._looping == set()

    # A crash every 7 minutes leaves only one restart in the 10-minute window
    # at times; once it is a loop it must stay failing, not flap. Rounds are a
    # minute apart; the count rises at minutes 7, 14, 21 and 28, then stops.
    results = {}
    for minute in range(0, 40):
        count = 20 + min(minute // 7, 4)
        results[minute] = outcome(count, 5000 + minute * 60)[0]
    assert {results[m] for m in range(0, 14)} == {"satisfied"}
    assert {results[m] for m in range(14, 38)} == {"violated"}  # 2 in 10 min
    assert results[38] == "satisfied"  # 10 minutes after the last restart


@pytest.mark.parametrize("after_gap", [20, None, 0])
def test_crash_loop_needs_unchanged_count_evidence_after_a_gap(
    after_gap: int | None,
) -> None:
    from horatio import containers

    def sample(at: float, count: int | None) -> dict[str, Any]:
        row = containers.inspect_row(inspected(), A)
        row["restart_count"] = count
        containers.count_recent_restarts([row], at)
        return row

    sample(0, 0)
    sample(15, 1)
    assert sample(30, 2)["crash_loop"]
    # Old samples expire during an outage. More restarts, an unreadable count,
    # or a reset counter cannot establish a quiet recovery window.
    assert sample(700, after_gap)["crash_loop"]
    assert sample(715, 20)["crash_loop"]
    assert sample(1299, 20)["crash_loop"]
    assert not sample(1315, 20)["crash_loop"]
    containers.count_recent_restarts([], 1400)
    assert not containers._restart_quiet_since


@pytest.mark.parametrize("state", ["paused", "exited", "dead", "restarting", "created"])
def test_retained_healthy_does_not_mask_lifecycle(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import containers

    settings(monkeypatch)
    row = containers.inspect_row(inspected(state=state), A)
    outcome = containers.expectations([row], "ok")[0]
    assert row["health"] == "healthy"
    assert row["state"] == state
    assert outcome["outcome"] == "violated"
    assert outcome["reason"] == state


def test_secrets_missing_health_and_exact_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers

    settings(monkeypatch)
    row = containers.inspect_row(inspected(health=None), A)
    assert row["health"] == "none"
    assert containers.expectations([row], "ok")[0]["outcome"] == "satisfied"
    assert "SECRET" not in json.dumps(row) and "command" not in json.dumps(row)
    row["name"] = "app-copy"
    assert (
        containers.expectations([row], "ok")[0]["reason"]
        == "expected container not observed"
    )
    assert containers.expectations([], "error")[0]["outcome"] == "unknown"
    assert containers.expectations([], "ok")[0]["outcome"] == "violated"


def test_glances_metrics_are_sanitized_and_units_preserved() -> None:
    from horatio import containers

    raw = {
        "id": A,
        "engine": "docker",
        "cpu_percent": 250,
        "memory_usage": 1024,
        "memory_inactive_file": 256,
        "memory_limit": 2048,
        "network_rx": 1200,
        "io_rx": 0,
        "command": ["secret"],
        "network_tx": None,
        "io_wx": -1,
    }
    metric = containers.metric_rows([raw])[A]
    assert metric["cpu_percent"] == 250
    assert metric["memory_bytes"] == 768
    assert metric["rx_bytes_s"] == 1200
    assert metric["read_bytes_s"] == 0
    assert metric["write_bytes_s"] is None and metric["tx_bytes_s"] is None
    assert "secret" not in json.dumps(metric)
    with pytest.raises(ValueError):
        containers.metric_rows([raw, raw])
    with pytest.raises(ValueError):
        containers.metric_rows({})


def test_docker_inventory_uses_get_and_rejects_partial_round() -> None:
    from horatio import containers

    paths = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        paths.append(str(request.url))
        if request.url.path == "/containers/json":
            assert request.url.params["all"] == "1"
            return httpx.Response(200, json=[{"Id": A}, {"Id": B}])
        if B in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json=inspected())

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="http://docker", transport=httpx.MockTransport(respond)
        ) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await containers.docker_rows(client)

    asyncio.run(run())
    assert len(paths) == 3


@pytest.mark.parametrize(("gone", "skipped"), [("/job", True), ("/app", False)])
def test_container_removed_mid_round(
    monkeypatch: pytest.MonkeyPatch, gone: str, skipped: bool
) -> None:
    """A `docker run --rm` job gone between list and inspect is skipped; an
    expected name that disappears makes the round unknown instead."""
    from horatio import containers

    settings(monkeypatch)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(
                200, json=[{"Id": A, "Names": ["/web"]}, {"Id": B, "Names": [gone]}]
            )
        if B in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json=inspected(name="web"))

    async def run() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(
            base_url="http://docker", transport=httpx.MockTransport(respond)
        ) as client:
            return await containers.docker_rows(client)

    if skipped:
        assert [row["name"] for row in asyncio.run(run())] == ["web"]
    else:
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(run())


def test_failed_collection_keeps_identity_but_not_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers

    settings(monkeypatch)
    prior = containers.inspect_row(inspected(), A)
    prior["cpu_percent"] = 8
    containers._latest = {"rows": [prior]}

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(
            base_url="http://docker",
            transport=httpx.MockTransport(lambda r: httpx.Response(503)),
        ) as client:
            return await containers.collect(client)

    result = asyncio.run(run())
    assert result["status"] == "error"
    assert result["rows"][0]["id"] == "docker:" + A
    assert result["rows"][0]["cpu_percent"] is None
    assert result["expected"][0]["outcome"] == "unknown"
    assert prior["cpu_percent"] == 8


def test_stopped_observer_does_not_become_fresh_on_api_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers

    settings(monkeypatch)
    row = containers.inspect_row(inspected(), A)
    row["cpu_percent"] = 0
    containers._latest = {
        "enabled": True,
        "fetched_at": 1000,
        "status": "ok",
        "metrics_status": "ok",
        "rows": [row],
    }
    containers._completed_mono = 100
    monkeypatch.setattr(containers.time, "monotonic", lambda: 146)
    for _ in range(3):
        snapshot = containers.snapshot()
        assert snapshot["status"] == "stale"
        assert snapshot["rows"][0]["cpu_percent"] is None
        assert snapshot["fetched_at"] == 1000
    assert containers._latest["rows"][0]["cpu_percent"] == 0


def test_glances_effective_config_preserves_other_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import containers

    original = tmp_path / "original.conf"
    content = "[global]\nrefresh=7\n[containers]\nall=true\nhide=app\nshow=other\nrefresh=300\n[cpu]\nuser_warning=89\n"
    original.write_text(content)
    settings(monkeypatch, glances_config=str(original))
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/unrelated/docker/certificates")
    original_encoder = json.dumps
    arguments, environment = containers.glances_options()
    assert json.dumps is original_encoder
    parser = configparser.ConfigParser()
    parser.read(arguments[1])
    assert parser["cpu"]["user_warning"] == "89"
    assert parser["global"]["refresh"] == "7"
    assert parser["containers"]["hide"] == parser["containers"]["show"] == ""
    assert parser["containers"]["refresh"] == "15"
    assert parser["containers"]["all"] == "false"
    assert original.read_text() == content
    assert environment and environment["DOCKER_HOST"] == containers.SETTINGS.docker_host
    assert "DOCKER_TLS_VERIFY" not in environment
    assert "DOCKER_CERT_PATH" not in environment
    assert containers.os.environ["DOCKER_TLS_VERIFY"] == "1"


@pytest.mark.parametrize(
    "host",
    [
        "http://docker.example:2375",
        "http://127.0.0.1:2375",
        "http://[::1]:2375",
        "https://döcker.example",
    ],
)
@pytest.mark.parametrize("bypass", ["existing.example", "*"])
def test_docker_proxy_bypass_preserves_other_glances_connections(
    monkeypatch: pytest.MonkeyPatch, host: str, bypass: str
) -> None:
    import requests

    from horatio import containers

    settings(monkeypatch, docker_host=host)
    for key in ("http_proxy", "https_proxy", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("NO_PROXY", "ignored.example")
    monkeypatch.setenv("no_proxy", bypass)
    _, environment = containers.glances_options()
    assert environment is not None
    assert containers.os.environ["no_proxy"] == bypass
    assert environment["HTTP_PROXY"] == "http://proxy.example:8080"
    with monkeypatch.context() as child:
        for key, value in environment.items():
            child.setenv(key, value)
        # Exercise Requests' actual routing policy, used by the Docker SDK,
        # including URL normalization (IDNA/IPv6); no network requests.
        with requests.Session() as session:

            def proxies(url: str) -> Any:
                prepared = session.prepare_request(requests.Request("GET", url))
                assert prepared.url is not None
                return session.merge_environment_settings(
                    prepared.url, {}, None, None, None
                )["proxies"]

            assert not proxies(host + "/version")
            assert not proxies("http://existing.example/")
            other = proxies("https://other.example/")
            if bypass == "*":
                assert not other
            else:
                assert other["https"] == "http://proxy.example:8080"


def observation(outcome: str, at: float, reason: str = "paused") -> dict[str, Any]:
    return {
        "status": "error" if outcome == "unknown" else "ok",
        "fetched_at": at,
        "expected": [
            {"id": "app", "name": "app", "outcome": outcome, "reason": reason}
        ],
    }


def test_alarm_streaks_duplicates_unknown_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    settings(monkeypatch)
    memory: dict[str, Any] = {}
    outcomes = [
        "violated",
        "satisfied",
        "violated",
        "violated",
        "satisfied",
        "unknown",
        "satisfied",
        "satisfied",
    ]
    events = []
    for sequence, outcome in enumerate(outcomes, 1):
        snapshot = observation(outcome, 1000 + sequence * 15)
        changes = alarms._apply_container_observation(memory, snapshot, sequence, False)
        events += changes
        assert (
            alarms._apply_container_observation(memory, snapshot, sequence, False) == []
        )
        if sequence < 4:
            assert "expected/app" not in memory["containers"]["alarms"]
        if 4 <= sequence < 8:
            assert "expected/app" in memory["containers"]["alarms"]
    assert [(e["event"], e["key"]) for e in events] == [
        ("raised", "expected/app"),
        ("cleared", "expected/app"),
    ]


def test_restart_and_grace_preserve_fault_and_reset_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from horatio import alarm_state, alarms

    settings(monkeypatch)
    memory: dict[str, Any] = {}
    assert (
        alarms._apply_container_observation(
            memory, observation("violated", 1000), 1, True
        )
        == []
    )
    alarms._apply_container_observation(memory, observation("violated", 1015), 2, False)
    alarms._apply_container_observation(
        memory, observation("satisfied", 1030), 3, False
    )
    path = tmp_path / "memory.json"
    path.write_text(json.dumps(memory))
    memory = alarm_state._load_alarm_memory(path)
    assert "absent" not in memory["containers"]["alarms"]["expected/app"]
    alarms._apply_container_observation(memory, observation("violated", 1045), 1, True)
    assert memory["containers"]["alarms"]["expected/app"]["since"] == 1015
    alarms._apply_container_observation(memory, observation("satisfied", 1060), 2, True)
    assert "expected/app" in memory["containers"]["alarms"]
    alarms._apply_container_observation(memory, observation("satisfied", 1075), 3, True)
    assert "expected/app" not in memory["containers"]["alarms"]


def test_changed_matcher_resets_pending_and_removal_retires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    settings(monkeypatch)
    memory: dict[str, Any] = {}
    alarms._apply_container_observation(memory, observation("violated", 1000), 1, False)
    settings(monkeypatch, expected=[{"id": "app", "name": "replacement"}])
    alarms._apply_container_observation(memory, observation("violated", 1015), 2, False)
    assert not memory["containers"]["alarms"]
    alarms._apply_container_observation(memory, observation("violated", 1030), 3, False)
    settings(monkeypatch, enabled=False)
    events = alarms._apply_container_observation(
        memory, {"status": "disabled", "fetched_at": 1045, "expected": []}, 4, True
    )
    assert (
        events[0]["event"] == "retired" and events[0]["reason"] == "monitoring_disabled"
    )
    assert not memory["containers"]["alarms"]


@pytest.mark.parametrize("metrics_fail", [False, True])
def test_collection_joins_full_ids_and_keeps_docker_authority(
    monkeypatch: pytest.MonkeyPatch, metrics_fail: bool
) -> None:
    from horatio import containers, core

    settings(monkeypatch)

    def docker(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": A}, {"Id": B}])
        return httpx.Response(
            200,
            json=inspected()
            if A in request.url.path
            else inspected(B, "worker", "paused"),
        )

    def metrics(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/4/containers"
        return httpx.Response(
            503 if metrics_fail else 200,
            json=[
                {"engine": "docker", "id": B, "name": "app", "cpu_percent": 99},
                {"engine": "docker", "id": A, "name": "old-name", "cpu_percent": 0},
            ],
        )

    monkeypatch.setattr(core.state, "glances_url", "http://glances", raising=False)
    monkeypatch.setattr(
        core,
        "_glances_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(metrics)),
    )

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(
            base_url="http://docker", transport=httpx.MockTransport(docker)
        ) as client:
            return await containers.collect(client)

    snapshot = asyncio.run(run())
    rows = {r["container_id"]: r for r in snapshot["rows"]}
    assert snapshot["status"] == "ok"
    assert snapshot["metrics_status"] == ("error" if metrics_fail else "ok")
    assert rows[A]["cpu_percent"] == (None if metrics_fail else 0)
    assert rows[B]["state"] == "paused" and rows[B]["cpu_percent"] is None
    assert snapshot["expected"][0]["outcome"] == "satisfied"


def test_container_observation_persistence_projection_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarm_state, alarms, containers, notify

    settings(monkeypatch)
    notifications: list[dict[str, Any]] = []
    monkeypatch.setattr(notify, "alarm_events", notifications.extend)
    alarms._alarm_ready.set()
    first, second = observation("violated", 1000), observation("violated", 1015)
    asyncio.run(alarms.observe_container_alarms(first, 1, False))
    save = alarm_state._save_alarm_memory

    def fail(*args: Any) -> None:
        raise OSError("full disk")

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", fail)
    with pytest.raises(OSError):
        asyncio.run(alarms.observe_container_alarms(second, 2, False))
    monkeypatch.setattr(alarm_state, "_save_alarm_memory", save)
    asyncio.run(alarms.observe_container_alarms(second, 2, False))
    assert [e["event"] for e in alarm_state._read_events()] == ["raised"]
    assert len(notifications) == 1
    line = notify._event_line(notifications[0])
    assert line is not None and line[1] == 4
    saved = alarm_state._load_alarm_memory()["containers"]["alarms"]["expected/app"]
    assert saved["since"] == 1015

    def presentation(status: str) -> dict[str, Any]:
        monkeypatch.setattr(
            containers,
            "snapshot",
            lambda: {
                "enabled": True,
                "status": status,
                "fetched_at": 1015,
                "age_sec": 0,
            },
        )
        body: dict[str, Any] = {
            "sources": {},
            "active": [],
            "held": [],
            "last_known": [],
        }
        alarms._append_container_presentation(body)
        return body

    assert presentation("ok")["active"][0]["key"] == "expected/app"
    assert presentation("stale")["last_known"][0]["key"] == "expected/app"
    assert not presentation("stale")["active"]
    asyncio.run(alarms.observe_container_alarms(observation("unknown", 1030), 3, False))
    assert presentation("stale")["last_known"][0]["last_observed"] == 1015


def test_container_history_survives_disabling(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import containers, core, history
    from tests.support import history_line

    settings(monkeypatch, enabled=False)
    snapshot = {"status": "ok", "rows": [{"id": "docker:" + A, "cpu_percent": 3}]}
    core.HISTORY_FILE.parent.mkdir(exist_ok=True)
    core.HISTORY_FILE.write_text(history_line(0.1, containers=snapshot))
    main = json.loads(bytes(asyncio.run(history.get_history()).body))
    side = json.loads(bytes(asyncio.run(history.get_history_field("containers")).body))
    assert "containers" not in main["records"][0]
    assert side["records"][0]["containers"] == snapshot
    assert containers.snapshot()["status"] == "disabled"


def test_collection_alarm_grace_and_independent_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms

    settings(monkeypatch)
    memory: dict[str, Any] = {}
    for seq in (1, 2):
        assert (
            alarms._apply_container_observation(
                memory, observation("unknown", 1000 + seq * 15), seq, True
            )
            == []
        )
    events = alarms._apply_container_observation(
        memory, observation("unknown", 1045), 3, False
    )
    assert [(e["key"], e["severity"]) for e in events] == [("collection", "warning")]
    # A healthy collection can still establish that an expected container is absent.
    alarms._apply_container_observation(memory, observation("violated", 1060), 4, False)
    events = alarms._apply_container_observation(
        memory, observation("violated", 1075), 5, False
    )
    assert {(e["event"], e["key"]) for e in events} == {
        ("raised", "expected/app"),
        ("cleared", "collection"),
    }


@pytest.mark.parametrize("health", ["starting", "unhealthy", {}, None])
def test_health_is_strict_and_malformed_health_is_unknown(
    monkeypatch: pytest.MonkeyPatch, health: Any
) -> None:
    from horatio import containers

    settings(monkeypatch)
    body = inspected()
    body["State"]["Health"]["Status"] = health
    row = containers.inspect_row(body, A)
    outcome = containers.expectations([row], "ok")[0]
    assert outcome["outcome"] == ("violated" if health == "unhealthy" else "unknown")
    if health == "starting":
        assert outcome["reason"] == "starting up"
    body["State"]["Status"] = []
    with pytest.raises(ValueError):
        containers.inspect_row(body, A)


def test_starting_up_is_quiet_until_docker_calls_it_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import alarms, containers

    settings(monkeypatch)
    memory: dict[str, Any] = {}
    # A routine restart: starting up for several rounds raises nothing. If the
    # checks keep failing, Docker says unhealthy and that alarms; recovery
    # still needs two consecutive healthy checks.
    events = []
    for sequence, (health, grace) in enumerate(
        [
            ("starting", False),
            ("starting", False),
            ("starting", False),
            ("healthy", False),
            ("starting", False),
            ("unhealthy", False),
            ("unhealthy", False),
            ("healthy", False),
            (None, False),
            ("healthy", False),
            ("healthy", False),
        ],
        1,
    ):
        body = inspected()
        body["State"]["Health"]["Status"] = health
        row = containers.inspect_row(body, A)
        snapshot = {
            "status": "ok",
            "fetched_at": 1000 + sequence * 15,
            "expected": containers.expectations([row], "ok"),
        }
        changes = alarms._apply_container_observation(memory, snapshot, sequence, grace)
        events.extend((sequence, event["event"]) for event in changes)
    assert events == [(7, "raised"), (11, "cleared")]


def test_scheduler_retries_one_observation_before_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import containers

    settings(monkeypatch)
    # An explicit transport must share the client's environment policy. A
    # broken ambient CA path must not stop Unix-socket monitoring at startup.
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/horatio-review-ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent/horatio-review-certs")
    at = [100.0]
    collected: list[dict[str, Any]] = []
    callbacks: list[tuple[int, bool]] = []

    async def collect(client: httpx.AsyncClient) -> dict[str, Any]:
        value = {"status": "ok", "fetched_at": at[0], "rows": []}
        collected.append(value)
        return value

    async def callback(snapshot: dict[str, Any], sequence: int, grace: bool) -> None:
        callbacks.append((sequence, grace))
        assert snapshot is collected[-1]
        if len(callbacks) == 1:
            assert containers._latest is None
            raise OSError("temporary persistence failure")
        if len(callbacks) == 2:
            assert containers._latest is None
        if len(callbacks) == 3:
            assert containers._latest is collected[0]
            raise asyncio.CancelledError

    async def sleep(delay: float) -> None:
        at[0] += delay

    monkeypatch.setattr(containers, "collect", collect)
    monkeypatch.setattr(containers.time, "monotonic", lambda: at[0])
    monkeypatch.setattr(containers.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(containers.runner(callback))
    assert callbacks == [(1, True), (1, True), (2, True)]
    assert len(collected) == 2


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (asyncio.TimeoutError(), "TimeoutError"),
        # Anything unexpected is a failed round too, so it reaches the alarm.
        (RecursionError("too deep"), "RecursionError: too deep"),
    ],
)
def test_docker_failure_is_unknown_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, reason: str
) -> None:
    from horatio import containers

    settings(monkeypatch)

    async def fail(client: httpx.AsyncClient) -> list[dict[str, Any]]:
        raise failure

    monkeypatch.setattr(containers, "docker_rows", fail)

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient() as client:
            return await containers.collect(client)

    result = asyncio.run(run())
    assert result["status"] == "error"
    assert result["error"] == reason
    assert result["expected"][0]["outcome"] == "unknown"


def test_response_limit_stops_reading_and_closes_stream() -> None:
    from horatio import containers

    class Body(httpx.AsyncByteStream):
        consumed = 0
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(20):
                self.consumed += 1
                yield b" " * (1024 * 1024)

        async def aclose(self) -> None:
            self.closed = True

    body = Body()

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="http://docker",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=body)),
        ) as client:
            with pytest.raises(ValueError, match="response too large"):
                await containers._json(client, "/containers/json")

    asyncio.run(run())
    assert body.consumed == 9, (
        "reject the first excess chunk rather than buffering the full response"
    )
    assert body.closed
