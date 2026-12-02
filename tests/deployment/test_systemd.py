"""Real installers on a disposable systemd host; never part of the default suite.

HORATIO_SYSTEMD_TEST=1 uv run --locked pytest tests/deployment/test_systemd.py -k python
HORATIO_SYSTEMD_TEST=1 uv run --locked pytest tests/deployment/test_systemd.py -k lua

Needs passwordless sudo and the documented installation prerequisites. Refuses
hosts with an existing Horatio installation. Services use their shipped sandbox
and timer settings; no commands, metrics, or native modules are mocked.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from tests.support import ROOT

BASELINE = "v0.2.1"
PASSWORD = "deployment-test-password"
UNITS = (
    "horatio.service",
    "horatio-collect.service",
    "horatio-collect.timer",
    "horatio-sensors.service",
    "horatio-sensors.timer",
    "horatio-containers.service",
    "horatio-lua.service",
    "horatio-lua-history.service",
    "horatio-lua-history.timer",
)
NEW_IMPLEMENTATION_FILES = (
    "collector/health-containers.py",
    "collector/horatio-containers.service",
    "python/horatio/container_snapshot.py",
    "python/horatio/drive_presence.py",
)
pytestmark = pytest.mark.skipif(
    os.environ.get("HORATIO_SYSTEMD_TEST") != "1",
    reason="requires an explicitly opted-in disposable systemd host",
)


def run(*args: str, cwd: Path = ROOT, input: str | None = None) -> str:
    result = subprocess.run(
        args,
        cwd=cwd,
        input=input,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=900,
        start_new_session=True,  # password CLI reads the supplied stdin, not a TTY
    )
    assert result.returncode == 0, f"{args}:\n{result.stdout}"
    return result.stdout.strip()


def eventually(check: Callable[[], Any], timeout: float = 90) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = check()
            assert result
            return result
        except (AssertionError, OSError, URLError, ValueError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def request(path: str, *, password: bool = False) -> bytes:
    headers = {"X-Dashboard-Password": PASSWORD} if password else {}
    opener = build_opener(ProxyHandler({}))
    with opener.open(
        Request("http://127.0.0.1:8080" + path, headers=headers), timeout=15
    ) as response:
        return response.read()


def api(path: str) -> Any:
    return json.loads(request(path))


def records(app: Path) -> list[dict[str, Any]]:
    # Ignore a concurrently appended, incomplete last line.
    data = (app / "logs/history.jsonl").read_bytes()
    return [json.loads(line) for line in data.split(b"\n")[:-1] if line]


def checkout(app: Path, ref: str) -> None:
    if not (app / ".git").exists():
        run("git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(app))
    run("git", "checkout", "--quiet", "--detach", ref, cwd=app)
    if ref == "HEAD":
        # Include tracked working-tree edits in local runs, without copying any
        # personal config, credentials, history, or runtime from the source.
        names = set(run("git", "ls-files", "-z").split("\0"))
        # Explicit new source files are safe to exercise before the implementation
        # is committed. Never broaden this to personal untracked configuration.
        names.update(
            name for name in NEW_IMPLEMENTATION_FILES if (ROOT / name).is_file()
        )
        for name in names:
            if not name:
                continue
            source, target = ROOT / name, app / name
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            elif target.exists():
                target.unlink()


def configure(app: Path) -> None:
    config = json.loads((app / "config.example.json").read_text())
    config.update(title="preserved deployment config", ping_targets=[], http_targets=[])
    config["history"].update(record_interval=10, sample_duration=1, sample_count=1)
    (app / "config.json").write_text(json.dumps(config) + "\n")


# A plugin of the machine's own (untracked, at the top of plugins/), next to two
# shipped examples: a shell script and a .py run under the venv's Python.
USER_PLUGIN = """#!/bin/sh
set -eu
# /tmp is the service's only writable scratch space (PrivateTmp).
echo probe > /tmp/horatio-plugin-probe
read -r one _ < /tmp/horatio-plugin-probe
printf '{"schema": 1, "cards": [{"id": "probe", "summary": "%s", "series": {"n": {"value": 1}}}]}\\n' "$one"
"""


def add_plugins(app: Path) -> None:
    """A user plugin and two examples in plugin_cards, before the install."""
    (app / "plugins").mkdir(exist_ok=True)
    script = app / "plugins/ci-probe.sh"
    script.write_text(USER_PLUGIN)
    script.chmod(0o755)
    config = json.loads((app / "config.json").read_text())
    config["plugin_cards"] = [
        {"id": "mine", "plugin": "ci-probe.sh", "interval": 10},
        {"id": "load", "plugin": "examples/load.sh", "interval": 10},
        {
            "id": "self",
            "plugin": "examples/http-json.py",
            "interval": 10,
            "options": {
                "url": "http://127.0.0.1:8080/api/version",
                "values": [{"path": "version", "label": "Version"}],
            },
        },
    ]
    (app / "config.json").write_text(json.dumps(config) + "\n")


def plugins_ready() -> None:
    """Every plugin entry runs under the real service sandbox."""

    def all_ok() -> bool:
        body = api("/api/plugin-cards")
        states = {eid: e["status"] for eid, e in body["entries"].items()}
        assert states == {"mine": "ok", "load": "ok", "self": "ok"}, body["entries"]
        return True

    eventually(all_ok)
    cards = {c["id"]: c for c in api("/api/plugin-cards")["cards"]}
    assert cards["mine.probe"]["summary"] == "probe"
    assert set(cards["load.load"]["series"]) == {"1m", "5m", "15m"}
    rows = [w for w in cards["self.main"]["widgets"] if w["type"] == "rows"]
    assert rows and rows[0]["rows"][0]["label"] == "Version"


@pytest.fixture
def installed_host() -> Iterator[Path]:
    assert os.geteuid() != 0, "run as an ordinary user with passwordless sudo"
    assert Path("/run/systemd/system").is_dir(), "requires booted systemd"
    run("sudo", "-n", "true")
    # A filtered list-unit-files exits 1 when it finds nothing on Ubuntu's
    # systemd. List everything and filter here, keeping command errors fatal.
    for command in ("list-unit-files", "list-units"):
        listing = run("systemctl", command, "--all", "--no-legend", "--no-pager")
        assert not any(
            line.lstrip().startswith("horatio") for line in listing.splitlines()
        ), f"refusing existing Horatio units: {listing}"
    for path in (
        "/etc/horatio",
        "/var/lib/horatio",
        "/usr/local/bin/health-collect.sh",
        "/usr/local/bin/health-sensors.sh",
        "/usr/local/bin/health-containers.py",
        *[f"/etc/systemd/system/{unit}.d" for unit in UNITS],
    ):
        assert not Path(path).exists(), f"refusing existing installation: {path}"
    for port in (8080, 61208):
        with socket.socket() as probe:
            # A stopped server can leave connections in TIME_WAIT. Match the
            # servers' reuse setting while still rejecting an active listener.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            probe.listen()
    # A /tmp checkout would evade the ProtectHome/managed-interpreter regression.
    with tempfile.TemporaryDirectory(
        prefix="horatio-deployment-", dir=Path.home()
    ) as directory:
        app = Path(directory) / "checkout"
        try:
            yield app
        finally:
            try:
                # Capture diagnostics without making cleanup depend on them.
                print(
                    run(
                        "sudo",
                        "journalctl",
                        "--no-pager",
                        "-n",
                        "150",
                        *[arg for unit in UNITS for arg in ("-u", unit)],
                    )
                )
                for log in (app / "logs").glob("*.log"):
                    print(f"{log}:\n{log.read_text(errors='replace')[-12000:]}")
            finally:
                # Stop timers first so they cannot restart services during cleanup.
                for unit in sorted(UNITS, key=lambda name: not name.endswith(".timer")):
                    if Path("/etc/systemd/system", unit).exists():
                        run("sudo", "systemctl", "disable", "--now", unit)
                        run("sudo", "rm", "-f", "/etc/systemd/system/" + unit)
                    run("sudo", "rm", "-rf", f"/etc/systemd/system/{unit}.d")
                run("sudo", "systemctl", "daemon-reload")
                run("sudo", "rm", "-rf", "/etc/horatio", "/var/lib/horatio")
                run(
                    "sudo",
                    "rm",
                    "-f",
                    "/usr/local/bin/health-collect.sh",
                    "/usr/local/bin/health-sensors.sh",
                    "/usr/local/bin/health-containers.py",
                )


def python_ready(app: Path) -> None:
    assert (app / ".venv/bin/python").resolve().is_relative_to(Path.home()), (
        "use a managed Python under home to exercise the service's interpreter bind"
    )
    eventually(lambda: api("/api/4/mem")["total"] > 0)
    assert api("/api/version")["version"] == (app / "VERSION").read_text().strip()
    assert b"static/app.js" in request("/")
    eventually(lambda: len(records(app)) >= 2)
    assert records(app)[-1]["memory"]["total_gb"] > 0
    assert api("/api/history?hours=1")["count"] >= 2
    assert (
        run("systemctl", "show", "horatio.service", "-p", "NRestarts", "--value") == "0"
    )


def test_python_fresh_install(installed_host: Path) -> None:
    app = installed_host
    checkout(app, "HEAD")
    configure(app)
    add_plugins(app)
    run("bash", "install.sh", "--no-optional", cwd=app)
    python_ready(app)
    plugins_ready()
    before = records(app)
    run("sudo", "systemctl", "restart", "horatio.service")
    after_restart = records(app)
    python_ready(app)
    eventually(lambda: len(records(app)) > len(after_restart))
    assert records(app)[: len(before)] == before


def test_python_upgrade_from_published_release(installed_host: Path) -> None:
    app = installed_host
    candidate = run("git", "rev-parse", "HEAD")
    checkout(app, BASELINE)
    configure(app)
    run("bash", "install.sh", "--no-optional", "--collector", cwd=app)
    python_ready(app)
    # Exercise the real password CLI and then use the credential over HTTP.
    run(
        str(app / ".venv/bin/python"),
        "server.py",
        "--set-password",
        cwd=app,
        input=f"{PASSWORD}\n{PASSWORD}\n",
    )
    assert request("/api/history/raw", password=True)
    collector_config = json.loads(Path("/etc/horatio/config.json").read_text())
    # Keep runner noise from pushing our later fault past the displayed limit.
    collector_config["journal_ignore"] = [
        "deployment-preserved-marker",
        "^(?!.*horatio-deployment-alarm)",
    ]
    run(
        "sudo",
        "tee",
        "/etc/horatio/config.json",
        input=json.dumps(collector_config) + "\n",
    )
    saved = {
        path: path.read_bytes()
        for path in (
            app / "config.json",
            app / ".password",
            Path("/etc/horatio/config.json"),
        )
    }
    # The machine's own plugin, added on the old release: the upgrade must keep it.
    add_plugins(app)
    user_plugin = (app / "plugins/ci-probe.sh").read_bytes()
    saved[app / "config.json"] = (app / "config.json").read_bytes()
    before = records(app)
    run("git", "checkout", "--quiet", "--detach", candidate, cwd=app)
    checkout(app, "HEAD")
    # No --collector here: reinstall must detect and refresh the existing setup.
    run("bash", "install.sh", "--no-optional", cwd=app)
    python_ready(app)
    assert (app / "plugins/ci-probe.sh").read_bytes() == user_plugin
    plugins_ready()
    assert "python/server.py" in run(
        "systemctl", "show", "horatio.service", "-p", "ExecStart", "--value"
    )
    for path, content in saved.items():
        assert path.read_bytes() == content, path
    assert records(app)[: len(before)] == before
    assert request("/api/history/raw", password=True)
    for name in ("collect", "sensors"):
        run("systemctl", "is-active", "--quiet", f"horatio-{name}.timer")
        run("systemctl", "is-enabled", "--quiet", f"horatio-{name}.timer")
        script = Path(f"/usr/local/bin/health-{name}.sh")
        assert script.stat().st_uid == 0
        assert script.read_bytes() == (app / "collector" / script.name).read_bytes()
    assert api("/api/storage-health")["status"] == "ok"
    assert api("/api/sensors")["status"] == "ok"
    run("sudo", "systemctl", "restart", "horatio.service")
    after_restart = records(app)
    python_ready(app)
    eventually(lambda: len(records(app)) > len(after_restart))
    assert records(app)[: len(before)] == before
    assert request("/api/history/raw", password=True)

    # A real journal fault gives the tracker something to preserve through
    # removal, rather than letting an empty alarm map satisfy this test.
    message = "horatio-deployment-alarm"
    run("systemd-cat", "--priority=err", input=message + "\n")
    run("sudo", "journalctl", "--sync")
    run("sudo", "systemctl", "start", "horatio-collect.service")
    memory_path = app / "logs/alarms-state.json"

    def remembered_fault() -> dict[str, Any]:
        memory = json.loads(memory_path.read_text())
        return next(
            (
                entry
                for entry in memory.get("state", {}).get("alarms", {}).values()
                if message in entry["text"]
            ),
            {},
        )

    fault = eventually(remembered_fault)
    before = records(app)
    events_path = app / "logs/events.jsonl"
    events_before = events_path.read_bytes()
    pid = run("systemctl", "show", "horatio.service", "-p", "MainPID", "--value")
    run("sudo", "bash", "collector/install.sh", "--uninstall", cwd=app)

    def collectors_removed() -> bool:
        for endpoint in ("/api/storage-health", "/api/sensors"):
            snapshot = api(endpoint)
            assert snapshot["status"] == "missing"
            assert snapshot["expected"] is False
        return True

    eventually(collectors_removed)
    assert (
        run("systemctl", "show", "horatio.service", "-p", "MainPID", "--value") == pid
    )
    assert remembered_fault() == fault
    run("sudo", "systemctl", "restart", "horatio.service")
    after_restart = records(app)
    python_ready(app)
    eventually(collectors_removed)
    eventually(lambda: len(records(app)) > len(after_restart))
    assert remembered_fault() == fault
    assert records(app)[: len(before)] == before
    assert events_path.read_bytes().startswith(events_before)

    # Reinstall the collector while the restarted dashboard stays running.
    pid = run("systemctl", "show", "horatio.service", "-p", "MainPID", "--value")
    run("sudo", "bash", "collector/install.sh", cwd=app)
    assert not Path("/etc/horatio/collectors-disabled").exists()
    for endpoint in ("/api/storage-health", "/api/sensors"):
        eventually(lambda: api(endpoint)["status"] == "ok")
        assert api(endpoint)["expected"] is True
    eventually(
        lambda: any(
            row["source"] == "state"
            and row["key"] == fault["key"]
            and row["since"] == fault["since"]
            for row in api("/api/alarms")["active"]
        )
    )
    assert (
        run("systemctl", "show", "horatio.service", "-p", "MainPID", "--value") == pid
    )
    for path, content in saved.items():
        assert path.read_bytes() == content, path
    assert records(app)[: len(before)] == before
    assert events_path.read_bytes().startswith(events_before)


def test_python_container_collector_without_dashboard_socket(
    installed_host: Path,
) -> None:
    """Real lifecycle, resources and upgrades through a root-owned snapshot.

    Docker is required, never silently skipped. All workloads are disposable.
    """
    app = installed_host
    run("sudo", "docker", "info")
    image = os.environ.get("HORATIO_DOCKER_TEST_IMAGE", "horatio-collector-test:local")
    run("sudo", "docker", "image", "inspect", image)
    # Fail immediately for a custom image missing the workload's HTTP server.
    run(
        "sudo",
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        image,
        "sh",
        "-c",
        "command -v httpd",
    )
    prefix = "horatio-ci-" + app.parent.name.removeprefix("horatio-deployment-")
    server_name, client_name = prefix + "-server", prefix + "-client"
    created: list[str] = []
    network: str | None = None
    root_config = Path("/etc/horatio/config.json")
    snapshot_path = Path("/var/lib/horatio/containers.json")

    def docker(*args: str) -> str:
        return run("sudo", "docker", *args)

    def start(name: str, script: str, *options: str) -> str:
        identity = docker(
            "create",
            "--name",
            name,
            "--network",
            str(network),
            "--memory",
            "96m",
            "--cpus",
            "0.5",
            *options,
            image,
            "sh",
            "-c",
            script,
        )
        created.append(identity)
        docker("start", identity)
        return identity

    def write_collector(enabled: bool, interval: int) -> bytes:
        value = {
            "containers": {"enabled": enabled, "every_s": interval},
            "backup_timer": None,
            "journal_ignore": ["container-install-preserved-marker"],
        }
        data = json.dumps(value) + "\n"
        run("sudo", "tee", str(root_config), input=data)
        return data.encode()

    def source_snapshot() -> dict[str, Any]:
        return json.loads(snapshot_path.read_text())

    def observation() -> dict[str, Any]:
        result = api("/api/containers")
        assert result.get("source") == "collector", result
        assert result["status"] == "ok", result
        assert {e["name"] for e in result["expected"]} == {server_name, client_name}
        return result

    def resource_readings() -> dict[str, Any]:
        result = observation()
        rows = {row["name"]: row for row in result["rows"]}
        for name in (server_name, client_name):
            row = rows[name]
            assert row["state"] == "running", row
            for key in (
                "cpu_percent",
                "memory_bytes",
                "memory_limit_bytes",
                "rx_bytes_s",
                "tx_bytes_s",
            ):
                value = row[key]
                assert (
                    type(value) in (int, float) and math.isfinite(value) and value >= 0
                ), (key, row)
            assert 0 < row["memory_bytes"] <= row["memory_limit_bytes"] == 96 * 1024**2
            assert row["metrics_observed_at"] > 0 and row["metrics_observed_mono"] > 0
            assert row["rx_bytes_s"] > 0 and row["tx_bytes_s"] > 0, row
        server = rows[server_name]
        assert server["cpu_percent"] > 0, server
        # Only the server deliberately exercises block I/O. The client downloads
        # to /dev/null, so Docker may not expose disk counters for it at all.
        for key in ("read_bytes_s", "write_bytes_s"):
            value = server[key]
            assert type(value) in (int, float) and math.isfinite(value) and value > 0, (
                key,
                server,
            )
        assert all(e["outcome"] == "satisfied" for e in result["expected"]), result
        return result

    def alarm_present(key: str, bucket: str = "active") -> bool:
        return any(
            row["source"] == "containers" and row["key"] == key
            for row in api("/api/alarms")[bucket]
        )

    def unavailable() -> bool:
        result = api("/api/containers")
        assert result["enabled"] and result["status"] != "ok", result
        assert all(e["outcome"] == "unknown" for e in result["expected"]), result
        assert alarm_present("collection"), api("/api/alarms")
        # Unverifiable, not cleared: shown as last known while collection is down.
        assert alarm_present("expected/server", "last_known"), api("/api/alarms")
        return True

    try:
        network = docker("network", "create", "--internal", prefix)
        server = start(
            server_name,
            """set -eu
mkdir -p /data
dd if=/dev/urandom of=/data/payload bs=1M count=4
httpd -f -p 8081 -h /data &
while :; do
    dd if=/data/payload of=/data/probe bs=1M count=4 conv=fsync
    dd if=/data/probe of=/dev/null bs=1M iflag=direct
    sha256sum /data/probe >/dev/null
    rm /data/probe
    sleep 1
done
""",
            "--health-cmd",
            "test ! -e /tmp/unhealthy && wget -q -O /dev/null http://127.0.0.1:8081/payload",
            "--health-interval",
            "1s",
            "--health-timeout",
            "2s",
            "--health-retries",
            "1",
        )
        eventually(
            lambda: (
                docker("inspect", "--format", "{{.State.Health.Status}}", server)
                == "healthy"
            )
        )
        start(
            client_name,
            f"""set -eu
while :; do
    wget -q -O /dev/null http://{server_name}:8081/payload || true
    sleep 1
done
""",
        )

        checkout(app, "HEAD")
        configure(app)
        config = json.loads((app / "config.json").read_text())
        config["containers"] = {
            "enabled": True,
            "source": "collector",
            "check_interval": 15,
            "expected": [
                {"id": "server", "name": server_name},
                {"id": "client", "name": client_name},
            ],
        }
        (app / "config.json").write_text(json.dumps(config) + "\n")
        dashboard_config = (app / "config.json").read_bytes()
        run(
            "sudo",
            "install",
            "-d",
            "-m",
            "0755",
            "/etc/horatio",
        )
        write_collector(True, 10)
        # No drop-in here: install.sh --container-collector must hide the socket.
        run("bash", "install.sh", "--no-optional", "--container-collector", cwd=app)
        python_ready(app)
        for name in ("collect", "sensors"):
            assert not Path(f"/etc/systemd/system/horatio-{name}.timer").exists(), (
                "container-only install must not enable hardware collectors"
            )
        run("systemctl", "is-active", "--quiet", "horatio-containers.service")
        installed = Path("/usr/local/bin/health-containers.py")
        assert installed.stat().st_uid == 0 and not installed.stat().st_mode & 0o022
        assert (
            installed.read_bytes()
            == (app / "collector/health-containers.py").read_bytes()
        )
        pid = run("systemctl", "show", "horatio.service", "-p", "MainPID", "--value")
        # Enter the service's actual mount namespace; even a root probe cannot
        # connect to its masked sockets. Child Glances inherits the same mask.
        run(
            "sudo",
            "nsenter",
            "--target",
            pid,
            "--mount",
            "--",
            "/usr/bin/python3",
            "-c",
            """import socket
for path in ('/run/docker.sock', '/var/run/docker.sock'):
    with socket.socket(socket.AF_UNIX) as client:
        try:
            client.connect(path)
        except OSError:
            pass
        else:
            raise AssertionError('dashboard socket is accessible: ' + path)
""",
        )

        def glances_command() -> list[bytes]:
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
            for child in children:
                try:
                    command = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")
                except (FileNotFoundError, ProcessLookupError):
                    continue  # A short-lived ping or process probe exited.
                if b"glances" in command:
                    return command
            return []

        glances = eventually(glances_command)
        option = glances.index(b"--disable-plugin")
        assert b"containers" in glances[option + 1].split(b","), glances
        ready = eventually(resource_readings)
        assert ready["every_s"] == 10
        assert (
            snapshot_path.stat().st_uid == 0
            and not snapshot_path.stat().st_mode & 0o022
        )

        def recorded_resources() -> bool:
            history = api("/api/history/field/containers?hours=1")["records"]
            for record in history:
                sample = record.get("containers", {})
                for row in sample.get("rows", []):
                    if row["container_id"] == server and row.get("write_bytes_s", 0):
                        assert sample["source"] == "collector" and sample["sample_id"]
                        assert row["metrics_observed_at"] > 0
                        assert all(
                            row.get(key) is not None
                            for key in (
                                "cpu_percent",
                                "memory_bytes",
                                "rx_bytes_s",
                                "tx_bytes_s",
                                "read_bytes_s",
                            )
                        )
                        return True
            return False

        eventually(recorded_resources)
        # Upgrade detection must work with no horatio-collect.timer. The interval
        # is applied on restart and survives reinstall byte-for-byte.
        previous_run = source_snapshot()["run_id"]
        saved_root = write_collector(True, 15)
        run("bash", "install.sh", "--no-optional", cwd=app)
        python_ready(app)
        assert root_config.read_bytes() == saved_root
        assert (app / "config.json").read_bytes() == dashboard_config

        def changed_interval() -> dict[str, Any]:
            sample = source_snapshot()
            assert sample["run_id"] != previous_run and sample["every_s"] == 15, sample
            return sample

        first = eventually(changed_interval)

        def next_interval() -> dict[str, Any]:
            sample = source_snapshot()
            assert (
                sample["run_id"] == first["run_id"]
                and sample["sequence"] > first["sequence"]
            )
            return sample

        second = eventually(next_interval, timeout=40)
        elapsed = (second["observed_mono"] - first["observed_mono"]) / (
            second["sequence"] - first["sequence"]
        )
        assert 14.5 <= elapsed < 30, f"effective interval is {elapsed}, configured 15"
        eventually(resource_readings)

        docker("exec", server, "touch", "/tmp/unhealthy")
        eventually(lambda: alarm_present("expected/server"), timeout=120)
        assert (
            next(e for e in api("/api/containers")["expected"] if e["id"] == "server")[
                "reason"
            ]
            == "health unhealthy"
        )
        docker("exec", server, "rm", "/tmp/unhealthy")
        eventually(lambda: not alarm_present("expected/server"), timeout=90)
        docker("stop", "--time", "3", server)
        eventually(lambda: alarm_present("expected/server"), timeout=90)
        assert (
            next(e for e in api("/api/containers")["expected"] if e["id"] == "server")[
                "reason"
            ]
            == "exited"
        )

        write_collector(False, 15)
        run("sudo", "systemctl", "restart", "horatio-containers.service")
        eventually(unavailable)
        write_collector(True, 15)
        run("sudo", "systemctl", "restart", "horatio-containers.service")
        eventually(observation)

        # Scoped hardware removal must leave independent container collection.
        run("sudo", "bash", "collector/install.sh", "--hardware", cwd=app)
        run(
            "sudo", "bash", "collector/install.sh", "--uninstall", "--hardware", cwd=app
        )
        run("systemctl", "is-active", "--quiet", "horatio-containers.service")
        eventually(observation)
        run(
            "sudo",
            "bash",
            "collector/install.sh",
            "--uninstall",
            "--containers",
            cwd=app,
        )
        assert not snapshot_path.exists() and not installed.exists()
        eventually(unavailable)
        run("sudo", "bash", "collector/install.sh", "--containers", cwd=app)
        eventually(observation)
        before = records(app)
        run("bash", "install.sh", "--uninstall", cwd=app)
        assert not Path("/etc/systemd/system/horatio-containers.service").exists()
        assert not snapshot_path.exists() and not installed.exists()
        assert root_config.read_bytes() == saved_root
        assert (app / "config.json").read_bytes() == dashboard_config
        assert records(app)[: len(before)] == before
    except Exception:
        # Capture fixture evidence before cleanup; a failed prerequisite must not
        # look like a collector failure with only an uninformative assert False.
        for identity in created:
            try:
                print(
                    run(
                        "sudo",
                        "curl",
                        "--fail",
                        "--silent",
                        "--show-error",
                        "--max-time",
                        "10",
                        "--unix-socket",
                        "/var/run/docker.sock",
                        f"http://localhost/containers/{identity}/stats?stream=false&one-shot=true",
                    )
                )
            except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
                print(f"Could not read raw container stats for {identity}: {error}")
            for args in (
                ("inspect", "--format", "{{json .State}}", identity),
                ("logs", "--tail", "50", identity),
            ):
                try:
                    print(docker(*args))
                except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
                    print(f"Could not read container diagnostics: {error}")
        raise
    finally:
        try:
            if created:
                docker("rm", "--force", "--volumes", *reversed(created))
        finally:
            if network is not None:
                docker("network", "rm", network)


def test_lua_installed_service_and_unattended_timer(installed_host: Path) -> None:
    app = installed_host
    checkout(app, "HEAD")
    configure(app)
    saved_config = (app / "config.json").read_bytes()
    run("sh", "lua/install-linux.sh", cwd=app)
    assert api("/api/4/mem")["total"] > 0
    assert api("/api/version")["version"] == (app / "VERSION").read_text().strip()
    assert b"static/app.js?v=" in request("/")
    run("systemctl", "is-enabled", "--quiet", "horatio-lua-history.timer")
    run("systemctl", "is-active", "--quiet", "horatio-lua-history.timer")
    # Readiness can finish while the first timer-triggered write is still running.
    before = eventually(lambda: records(app))
    trigger = run(
        "systemctl",
        "show",
        "horatio-lua-history.timer",
        "-p",
        "LastTriggerUSecMonotonic",
        "--value",
    )

    def timer_recorded() -> bool:
        # No HTTP requests here: piggyback recording must not satisfy this check.
        fired = run(
            "systemctl",
            "show",
            "horatio-lua-history.timer",
            "-p",
            "LastTriggerUSecMonotonic",
            "--value",
        )
        return fired != trigger and len(records(app)) > len(before)

    eventually(timer_recorded, timeout=390)  # the shipped five-minute timer
    assert (
        run(
            "systemctl",
            "show",
            "horatio-lua-history.service",
            "-p",
            "Result",
            "--value",
        )
        == "success"
    )
    before = records(app)
    assert before[-1]["memory"]["total_gb"] > 0
    run("sudo", "systemctl", "restart", "horatio-lua.service")
    eventually(lambda: api("/api/history?hours=1")["count"] >= len(before))
    assert records(app)[: len(before)] == before
    assert (app / "www/config.json").read_bytes() == saved_config
    assert (
        run("systemctl", "show", "horatio-lua.service", "-p", "NRestarts", "--value")
        == "0"
    )
