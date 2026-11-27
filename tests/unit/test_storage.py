"""Storage accounting fixtures never read the host's disks, config, or logs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest


def block(root: Path, name: str, *, partition: bool = False, wwid: str = "") -> Path:
    path = root / name
    (path / "slaves").mkdir(parents=True)
    if partition:
        (path / "partition").write_text("1")
    if wwid:
        (path / "wwid").write_text(wwid)
    return path


def row(name: str, read: Any = 0, write: Any = 0) -> dict[str, Any]:
    return {
        "disk_name": name,
        "read_bytes_rate_per_sec": read,
        "write_bytes_rate_per_sec": write,
    }


def test_whole_device_inventory_and_bodel_accounting(tmp_path: Path) -> None:
    import server
    import storage

    root = tmp_path / "block"
    for name in (
        "sda",
        "sdb",
        "sdc",
        "nvme0n1",
        "vda",
        "md0",
        "dm-0",
        "loop0",
        "ram0",
        "zram0",
        "sr0",
    ):
        block(root, name)
    for name in ("sda2", "sdc1", "sdc2", "nvme0n1p1", "nvme0n1p9"):
        block(root, name, partition=True)
    # A stack without a familiar name still must not be counted above its slaves.
    stack = block(root, "other-stack")
    (stack / "slaves/sdc").touch()
    boot = tmp_path / "boot"
    boot.write_text("one-boot")
    inventory = storage.read_inventory(root, boot)
    assert set(inventory.devices) == {"sda", "sdb", "sdc", "nvme0n1", "vda"}
    assert inventory.devices["sdc"]["id"] == "boot:one-boot:sdc"
    with patch.object(server, "_disk_inventory", return_value=inventory):
        sample = server._disk_sample(
            [
                row("sda", write=44291),
                row("sda2", write=44291),
                row("sdc", write=81444),
                row("sdc1", write=40722),
                row("sdc2", write=40722),
                row("sdb", write=1e6),
                row("nvme0n1"),
                row("vda"),
                row("md0", write=9e9),
                row("dm-0", write=9e9),
            ],
            server._RateCaps(),
        )
    assert sample["write_complete"]
    assert sample["write_mbps"] == pytest.approx(1.125735)
    assert {d["device"] for d in sample["drives"]} == set(inventory.devices)
    # No filesystem response is involved: unmounted disks and ZFS members count.


def test_hardware_identity_and_ambiguous_fallback(tmp_path: Path) -> None:
    import storage

    root = tmp_path / "block"
    first = block(root, "sda", wwid="unique")
    block(root, "sdb", wwid="duplicate")
    block(root, "sdc", wwid="duplicate")
    boot = tmp_path / "boot"
    boot.write_text("boot1")
    before = storage.read_inventory(root, boot)
    first.rename(root / "sdd")
    after = storage.read_inventory(root, boot)
    assert before.devices["sda"]["id"] == after.devices["sdd"]["id"] == "wwid:unique"
    assert after.devices["sdb"]["identity_scope"] == "boot"
    assert after.devices["sdb"]["id"] != after.devices["sdc"]["id"]
    boot.write_text("boot2")
    assert (
        storage.read_inventory(root, boot).devices["sdb"]["id"]
        != after.devices["sdb"]["id"]
    )


def inventory() -> Any:
    import storage

    return storage.Inventory(
        {
            n: {"device": n, "id": "wwid:" + n, "identity_scope": "hardware"}
            for n in ("sda", "sdb")
        },
        {"sda", "sdb", "sda1", "md0", "dm-0"},
        [],
    )


def test_partial_unknown_duplicate_and_zero_are_distinct() -> None:
    import server

    with patch.object(server, "_disk_inventory", return_value=inventory()):

        def sample(rows: Any) -> dict[str, Any]:
            return server._disk_sample(rows, server._RateCaps())

        idle = sample([row("sda"), row("sdb")])
        assert idle["status"] == "ok" and idle["read_mbps"] == 0
        partial = sample([row("sda", read=None, write=2e6), row("sdb", read=3e6)])
        assert partial["status"] == "partial"
        assert partial["read_mbps"] is None and partial["known_read_mbps"] == 3
        assert partial["write_mbps"] == 2
        assert sample([row("sda"), row("sda"), row("sdb")])["read_mbps"] is None
        assert sample([row("sda"), row("sdb"), row("new-device")])["read_mbps"] is None
        assert sample(None)["status"] == "unavailable"
        assert sample([row("sda"), row("sdb"), row("md0", read=9e9)])["read_mbps"] == 0


def test_inventory_failure_never_sums_every_row(tmp_path: Path) -> None:
    import server
    import storage

    missing = storage.read_inventory(tmp_path / "missing", tmp_path / "boot")
    with patch.object(server, "_disk_inventory", return_value=missing):
        sample = server._disk_sample(
            [row("sda", read=1e6), row("sda1", read=1e6)], server._RateCaps()
        )
    assert sample["drives"] == [] and sample["read_mbps"] is None
    assert sample["issues"] and sample["status"] == "unavailable"


@pytest.mark.parametrize(
    "config",
    [
        None,
        [],
        {"include": "sd*"},
        {"exclude": [4]},
        {"labels": {"sda": ""}},
        {"unknown": True},
    ],
)
def test_invalid_configuration(config: Any) -> None:
    import storage

    with pytest.raises(ValueError):
        storage.settings(config)


def test_selection_and_labels_cannot_change_accounting_layer() -> None:
    import server
    import storage

    with patch.object(server, "_disk_inventory", return_value=inventory()):
        with patch.object(
            server,
            "DISK_IO_CONFIG",
            storage.settings(
                {
                    "include": ["wwid:*"],
                    "exclude": ["sdb"],
                    "labels": {"wwid:sda": "Root"},
                }
            ),
        ):
            sample = server._disk_sample(
                [row("sda", read=1e6), row("sda1", read=1e6), row("sdb", read=9e6)],
                server._RateCaps(),
            )
            assert sample["read_mbps"] == 1
            assert sample["drives"][0]["id"] == "wwid:sda"
            assert sample["drives"][0]["name"] == "Root"
        with patch.object(
            server, "DISK_IO_CONFIG", storage.settings({"include": ["sda1"]})
        ):
            sample = server._disk_sample([row("sda1", read=1e6)], server._RateCaps())
            assert sample["read_mbps"] is None and sample["issues"]


def test_same_iteration_totals_coverage_and_topology_changes() -> None:
    import server
    import storage

    with patch.object(server, "_disk_inventory", return_value=inventory()):
        samples = [
            server._disk_sample(rows, server._RateCaps())
            for rows in (
                [row("sda", read=10e6), row("sdb")],
                [row("sda"), row("sdb", read=10e6)],
                [row("sda", read=None), row("sdb", read=20e6)],
            )
        ]
    result = storage.aggregate(samples, server.compute_stats)
    assert result["read_mbps"] == {"avg": 10, "min": 10, "max": 10}
    assert result["read_samples"] == 2 and result["samples"] == 3
    assert not result["read_complete"]
    assert result["drives"][1]["read_samples"] == 3
    samples[-1]["drives"].pop()
    changed = storage.aggregate(samples, server.compute_stats)
    assert changed["topology_changed"] and changed["read_mbps"]["avg"] is None


def test_live_endpoint_and_recorder_share_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import server

    rows = [
        row("sda", read=1e6, write=2e6),
        row("sdb", write=2e6),
        row("md0", write=2e6),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/4/cpu":
            raise httpx.ReadTimeout("unrelated CPU failure", request=request)
        if request.url.path == "/api/4/diskio":
            return httpx.Response(200, json=rows)
        return httpx.Response(404, json={})

    class FakeClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(**kwargs)

    monkeypatch.setattr(server, "_disk_inventory", inventory)
    monkeypatch.setattr(server.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(server, "get_gpu_stats", lambda: [])
    monkeypatch.setattr(server, "_get_ip_info", lambda: {})
    for key, value in {
        "glances_url": "http://glances.invalid",
        "history_sample_duration": 0,
        "history_sample_count": 1,
        "history_processes_enabled": False,
        "history_process_count": 10,
        "ping_enabled": False,
    }.items():
        monkeypatch.setattr(server.APP.state, key, value, raising=False)
    live = json.loads(bytes(asyncio.run(server.disk_io_snapshot()).body))
    recorded = asyncio.run(server.collect_history_sample("http://glances.invalid"))[
        "disk_io"
    ]
    assert recorded["write_mbps"]["avg"] == live["write_mbps"] == 4
    assert recorded["read_mbps"]["avg"] == live["read_mbps"] == 1
    assert recorded["accounting_basis"] == live["accounting_basis"]
    assert {d["id"] for d in recorded["drives"]} == {d["id"] for d in live["drives"]}


def test_filesystem_sources_preserve_zfs_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server

    for name in ("tank", "tank/immich/library"):
        assert (
            server._filesystem_source({"device_name": name, "fs_type": "zfs"}) == name
        )
    assert (
        server._filesystem_source({"device_name": "server:share", "fs_type": "nfs"})
        == "server:share"
    )
    target = tmp_path / "device"
    target.touch()
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    assert server._filesystem_source(
        {"device_name": str(alias), "fs_type": "ext4"}
    ) == str(target)

    monkeypatch.setattr(server, "_drop_hidden_mounts", lambda rows: rows)
    monkeypatch.setattr(server, "_add_inode_usage", lambda rows: None)
    filesystems = [
        {
            "device_name": "tank",
            "fs_type": "zfs",
            "mnt_point": "/tank",
            "size": 100,
            "used": 1,
        },
        {
            "device_name": "tank/library",
            "fs_type": "zfs",
            "mnt_point": "/tank/library",
            "size": 100,
            "used": 1,
        },
    ]
    assert [d["device_name"] for d in server._shape_fs(filesystems, True)] == [
        "tank",
        "tank/library",
    ]
