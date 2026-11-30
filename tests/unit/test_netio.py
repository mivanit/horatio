"""Network accounting fixtures never read the host's interfaces, config, or logs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

M = 1e6  # MB/s -> bytes/s


def row(name: Any, recv: Any = 0, sent: Any = 0) -> dict[str, Any]:
    return {
        "interface_name": name,
        "bytes_recv_rate_per_sec": recv,
        "bytes_sent_rate_per_sec": sent,
    }


def megabytes(value: object, _interface: str, _field: str) -> float | None:
    return value / M if isinstance(value, (int, float)) else None


def sysfs(tmp_path: Path, hardware: list[str], virtual: list[str]) -> Path:
    """/sys/class/net as the kernel lays it out: links into /sys/devices, with
    virtual interfaces under devices/virtual/net."""
    root = tmp_path / "class" / "net"
    root.mkdir(parents=True)
    for names, parent in (
        (hardware, "devices/pci0000:00/0000:04:00.0/net"),
        (virtual, "devices/virtual/net"),
    ):
        for name in names:
            target = tmp_path / parent / name
            target.mkdir(parents=True)
            (root / name).symlink_to(target)
    return root


# bodel, 2026-11-27, 10 s of an Immich upload (MB/s here; the ratios are what matter).
BODEL = [
    row("enp4s0", 69.7 * M, 3.6 * M),
    row("lo", 63.3 * M, 63.3 * M),
    row("br-f834e14e1ccb", 0.2 * M, 63.1 * M),
    row("veth613289d", 0.7 * M, 63.2 * M),
    row("veth7f02a65", 0, 0.3 * M),
]


def test_hardware_resolves_outside_virtual(tmp_path: Path) -> None:
    from horatio import netio

    root = sysfs(
        tmp_path,
        ["enp4s0"],
        ["lo", "br-f834e14e1ccb", "veth613289d", "veth7f02a65", "tailscale0"],
    )
    (root / "gone0").symlink_to(tmp_path / "devices/pci0000:00/removed/net/gone0")
    assert netio.read_hardware(root) == {"enp4s0"}
    assert netio.read_hardware(tmp_path / "absent") == set()


def test_bodel_upload_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import core, netio, system

    root = sysfs(
        tmp_path, ["enp4s0"], ["lo", "br-f834e14e1ccb", "veth613289d", "veth7f02a65"]
    )
    monkeypatch.setattr(system, "_network_hardware", lambda: netio.read_hardware(root))
    sample = system._network_sample(BODEL, core._RateCaps())
    assert sample["in_mbps"] == pytest.approx(69.7)
    assert sample["out_mbps"] == pytest.approx(3.6)
    assert sample["in_complete"] and sample["out_complete"] and not sample["issues"]
    assert {i["interface"]: i["counted"] for i in sample["interfaces"]} == {
        "enp4s0": True,
        "br-f834e14e1ccb": False,
        "veth613289d": False,
        "veth7f02a65": False,
    }
    bridge = sample["interfaces"][1]
    assert bridge["out_mbps"] == pytest.approx(63.1), "still visible on its own"


def test_include_exclude_and_labels() -> None:
    from horatio import netio

    rows = [row("eth0", 1 * M), row("eth1", 2 * M), row("ppp0", 4 * M), row("docker0")]
    config = netio.settings(
        {"include": ["eth*", "ppp0"], "exclude": ["eth1"], "labels": {"ppp0": "WAN"}}
    )
    # `include` replaces the hardware default: ppp0 has no device of its own.
    sample = netio.sample(rows, {"eth0", "eth1"}, config, megabytes)
    assert sample["in_mbps"] == 5
    assert [(i["name"], i["counted"]) for i in sample["interfaces"]] == [
        ("eth0", True),
        ("eth1", False),
        ("WAN", True),
        ("docker0", False),
    ]
    only_exclude = netio.settings({"exclude": ["eth1"]})
    assert netio.sample(rows, {"eth0", "eth1"}, only_exclude, megabytes)["in_mbps"] == 1
    # `hide` belongs to the page: accepted here, and no interface leaves the data.
    hidden = netio.sample(
        rows, {"eth0"}, netio.settings({"hide": ["docker0", "eth*"]}), megabytes
    )
    assert hidden["in_mbps"] == 1 and len(hidden["interfaces"]) == 4


@pytest.mark.parametrize(
    "config",
    [[], {"include": "eth*"}, {"exclude": [4]}, {"labels": {"eth0": ""}}, {"x": 1}],
)
def test_invalid_configuration_names_its_section(config: Any) -> None:
    from horatio import netio

    with pytest.raises(ValueError, match="network_io"):
        netio.settings(config)


def test_nothing_selected_is_unavailable_never_a_sum() -> None:
    from horatio import netio

    rows = [row("eth0", 1 * M, 1 * M), row("docker0", 1 * M, 1 * M)]
    automatic = netio.sample(rows, set(), netio.settings({}), megabytes)
    assert automatic["in_mbps"] is None and automatic["out_mbps"] is None
    assert not automatic["in_complete"]
    assert automatic["issues"] == [
        "No hardware network interface; set network_io.include"
    ]
    assert len(automatic["interfaces"]) == 2, "per-interface rates stay available"

    explicit = netio.settings({"include": ["wan"]})
    assert netio.sample(rows, {"eth0"}, explicit, megabytes)["issues"] == [
        "No interface matches network_io.include"
    ]
    for unread in (None, [], {"error": "x"}):
        failed = netio.sample(unread, {"eth0"}, netio.settings({}), megabytes)
        assert failed["issues"] == ["Network readings unavailable"]
        assert failed["in_mbps"] is None and failed["interfaces"] == []


def test_partial_and_malformed_readings_are_incomplete() -> None:
    from horatio import netio

    config = netio.settings({})
    missing = netio.sample(
        [row("eth0", None, 2 * M), row("eth1", 1 * M, 1 * M)],
        {"eth0", "eth1"},
        config,
        megabytes,
    )
    assert missing["in_mbps"] is None and not missing["in_complete"]
    assert missing["out_mbps"] == 3 and missing["out_complete"]

    for bad in (None, {}, row(12), row("")):
        malformed = netio.sample([bad, row("eth0", 2 * M)], {"eth0"}, config, megabytes)
        assert malformed["issues"] == [netio.MALFORMED]
        assert malformed["in_mbps"] is None and malformed["out_mbps"] is None
        assert malformed["interfaces"][0]["in_mbps"] == 2, "the valid row is kept"

    # An unreadable rate on an interface outside the total does not affect it.
    other = netio.sample(
        [row("eth0", 2 * M), row("veth1", None, "x")], {"eth0"}, config, megabytes
    )
    assert other["in_mbps"] == 2 and other["in_complete"]


def test_aggregate_totals_interfaces_and_changes() -> None:
    from horatio import app as server
    from horatio import netio

    config = netio.settings({})

    def observe(rows: Any, hardware: set[str]) -> dict[str, Any]:
        return netio.sample(rows, hardware, config, megabytes)

    samples = [
        observe([row("eth0", 1 * M), row("eth1"), row("docker0")], {"eth0", "eth1"}),
        # A veth appears and carries traffic; the counted set is unchanged.
        observe(
            [row("eth0", 3 * M), row("eth1"), row("docker0"), row("veth9", 7 * M)],
            {"eth0", "eth1"},
        ),
        observe(None, {"eth0", "eth1"}),  # one failed read is a gap, not a change
    ]
    result = netio.aggregate(samples, server.compute_stats)
    assert result["accounting_basis"] == "physical_interfaces_v1"
    assert result["in_mbps"] == {"avg": 2, "min": 1, "max": 3}
    assert result["issues"] == ["Network readings unavailable"]
    assert [(i["interface"], i["counted"]) for i in result["interfaces"]] == [
        ("eth0", True),
        ("eth1", True),  # idle, but counted: always listed
        ("veth9", False),  # carried traffic; idle docker0 is left out
    ]
    assert result["interfaces"][2]["in_mbps"] == {"avg": 7, "min": 7, "max": 7}
    assert "issues" not in netio.aggregate(samples[:2], server.compute_stats)

    samples.append(observe([row("eth0", 1 * M), row("eth1")], {"eth0"}))
    changed = netio.aggregate(samples, server.compute_stats)
    assert changed["in_mbps"] == {"avg": None, "min": None, "max": None}
    assert "Counted interfaces changed during the sample" in changed["issues"]
    assert changed["interfaces"][0]["in_mbps"]["max"] == 3, "interfaces keep theirs"


def test_live_endpoint_and_recorder_share_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import app as server
    from horatio import system

    rows = [
        row("eth0", 2 * M, 1 * M),
        row("docker0", 5 * M, 5 * M),
        row("lo", 9 * M, 9 * M),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/4/network":
            return httpx.Response(200, json=rows)
        return httpx.Response(404, json={})

    class FakeClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(**kwargs)

    monkeypatch.setattr(system, "_network_hardware", lambda: {"eth0"})
    monkeypatch.setattr(server.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(system, "get_gpu_stats", lambda: [])
    monkeypatch.setattr(system, "_get_ip_info", lambda: {})
    for key, value in {
        "glances_url": "http://glances.invalid",
        "history_sample_duration": 0,
        "history_sample_count": 2,
        "history_processes_enabled": False,
        "history_process_count": 10,
        "ping_enabled": False,
    }.items():
        monkeypatch.setattr(server.APP.state, key, value, raising=False)
    live = json.loads(bytes(asyncio.run(system.network_io_snapshot()).body))
    record = asyncio.run(server.collect_history_sample("http://glances.invalid"))
    recorded = record["network"]
    assert recorded["in_mbps"]["avg"] == live["in_mbps"] == 2
    assert recorded["out_mbps"]["avg"] == live["out_mbps"] == 1
    assert recorded["accounting_basis"] == live["accounting_basis"]
    assert (
        {i["interface"]: i["counted"] for i in recorded["interfaces"]}
        == {i["interface"]: i["counted"] for i in live["interfaces"]}
        == {"eth0": True, "docker0": False}
    )
    assert live["rate_capped"] == []
    assert record["collection"]["network_complete"] == {"in": 2, "out": 2}
    assert record["collection"]["network_in_samples"] == 2
    assert "network" not in record["collection"]["failed"]
