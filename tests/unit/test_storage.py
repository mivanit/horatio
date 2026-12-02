"""Storage accounting fixtures never read the host's disks, config, or logs."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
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


def test_whole_device_inventory_and_accounting(tmp_path: Path) -> None:
    from horatio import core, storage, system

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
    with patch.object(system, "_disk_inventory", return_value=inventory):
        sample = system._disk_sample(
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
            core._RateCaps(),
        )
    assert sample["write_complete"]
    assert sample["write_mbps"] == pytest.approx(1.125735)
    assert {d["device"] for d in sample["drives"]} == set(inventory.devices)
    # No filesystem response is involved: unmounted disks and ZFS members count.


def test_hardware_identity_and_ambiguous_fallback(tmp_path: Path) -> None:
    from horatio import storage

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


def test_udev_serial_identity_survives_reboot(tmp_path: Path) -> None:
    """A disk with no WWID and no sysfs serial (a cheap SATA SSD) keeps one ID
    across boots from udev's model_serial; a serial two disks share, a bridge's
    serial, or a model with a blank serial does not."""
    from horatio import storage

    root = tmp_path / "block"
    udev = tmp_path / "udev"
    udev.mkdir()
    for name, number, bus, serial, short in (
        ("sda", "8:0", "ata", "SSD_HB2024", "HB2024"),
        ("sdb", "8:16", "ata", "Clone_0000", "0000"),
        ("sdc", "8:32", "ata", "Clone_0000", "0000"),
        ("sdd", "8:48", "ata", "", ""),
        # udev could not read the disk through the enclosure (usb_id): the
        # serial is the bridge's, which stays with the enclosure.
        ("sde", "8:64", "usb", "USB_Bridge_1234", "1234"),
        # A blank serial: ata_id gives the model alone, which a replacement
        # of the same model would share.
        ("sdf", "8:80", "ata", "SSD", ""),
    ):
        (block(root, name) / "dev").write_text(number)
        record = f"S:disk/by-id/{bus}-{serial}\nE:ID_BUS={bus}\n"
        record += f"E:ID_SERIAL={serial}\n" if serial else ""
        record += f"E:ID_SERIAL_SHORT={short}\n" if short else ""
        (udev / f"b{number}").write_text(record)
    boot = tmp_path / "boot"
    boot.write_text("boot1")
    first = storage.read_inventory(root, boot, udev).devices
    boot.write_text("boot2")
    second = storage.read_inventory(root, boot, udev).devices
    assert first["sda"]["id"] == second["sda"]["id"] == "udev:SSD_HB2024"
    assert first["sda"]["identity_scope"] == "hardware"
    for name in ("sdb", "sdc", "sdd", "sde", "sdf"):
        assert first[name]["identity_scope"] == "boot"
        assert first[name]["id"] != second[name]["id"]
    # A VM disk (virtio) with a serial set keeps it, from sysfs; udev gives it no
    # ID_SERIAL_SHORT.
    (block(root, "vda") / "serial").write_text("vm-disk-1\n")
    assert (
        storage.read_inventory(root, boot, udev).devices["vda"]["identity_scope"]
        == "hardware"
    )
    # Without udev's records nothing changes: boot-scoped, as before.
    missing = storage.read_inventory(root, boot, tmp_path / "no-udev").devices
    assert missing["sda"]["identity_scope"] == "boot"


@pytest.mark.parametrize("bus", ["ata", "usb"])
@pytest.mark.parametrize("serial_first", [True, False])
def test_long_udev_record(tmp_path: Path, bus: str, serial_first: bool) -> None:
    """Read both identity fields even when either lies beyond the old 4 KiB limit."""
    from horatio import storage

    root = tmp_path / "block"
    (block(root, "sda") / "dev").write_text("8:0")
    udev = tmp_path / "udev"
    udev.mkdir()
    fields = ["E:ID_SERIAL=SSD_123\nE:ID_SERIAL_SHORT=123\n", f"E:ID_BUS={bus}\n"]
    if not serial_first:
        fields.reverse()
    padding = "".join(f"S:disk/by-id/alias-{i:04d}\n" for i in range(300))
    assert len(padding) > 4096
    (udev / "b8:0").write_text(fields[0] + padding + fields[1])
    boot = tmp_path / "boot"
    boot.write_text("boot1")

    device = storage.read_inventory(root, boot, udev).devices["sda"]
    assert device["id"] == ("udev:SSD_123" if bus == "ata" else "boot:boot1:sda")
    assert device["identity_scope"] == ("hardware" if bus == "ata" else "boot")


def inventory() -> Any:
    from horatio import storage

    return storage.Inventory(
        {
            n: {"device": n, "id": "wwid:" + n, "identity_scope": "hardware"}
            for n in ("sda", "sdb")
        },
        {"sda", "sdb", "sda1", "md0", "dm-0"},
        [],
    )


def test_partial_unknown_duplicate_and_zero_are_distinct() -> None:
    from horatio import core, system

    with patch.object(system, "_disk_inventory", return_value=inventory()):

        def sample(rows: Any) -> dict[str, Any]:
            return system._disk_sample(rows, core._RateCaps())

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
    from horatio import core, storage, system

    missing = storage.read_inventory(tmp_path / "missing", tmp_path / "boot")
    with patch.object(system, "_disk_inventory", return_value=missing):
        sample = system._disk_sample(
            [row("sda", read=1e6), row("sda1", read=1e6)], core._RateCaps()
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
    from horatio import storage

    with pytest.raises(ValueError):
        storage.settings(config)


def test_selection_and_labels_cannot_change_accounting_layer() -> None:
    from horatio import core, storage, system

    with patch.object(system, "_disk_inventory", return_value=inventory()):
        with patch.object(
            core,
            "DISK_IO_CONFIG",
            storage.settings(
                {
                    "include": ["wwid:*"],
                    "exclude": ["sdb"],
                    "labels": {"wwid:sda": "Root"},
                }
            ),
        ):
            sample = system._disk_sample(
                [row("sda", read=1e6), row("sda1", read=1e6), row("sdb", read=9e6)],
                core._RateCaps(),
            )
            assert sample["read_mbps"] == 1
            assert sample["drives"][0]["id"] == "wwid:sda"
            assert sample["drives"][0]["name"] == "Root"
        with patch.object(
            core, "DISK_IO_CONFIG", storage.settings({"include": ["sda1"]})
        ):
            sample = system._disk_sample([row("sda1", read=1e6)], core._RateCaps())
            assert sample["read_mbps"] is None and sample["issues"]


def test_same_iteration_totals_coverage_and_topology_changes() -> None:
    from horatio import core, history, storage, system

    with patch.object(system, "_disk_inventory", return_value=inventory()):
        samples = [
            system._disk_sample(rows, core._RateCaps())
            for rows in (
                [row("sda", read=10e6), row("sdb")],
                [row("sda"), row("sdb", read=10e6)],
                [row("sda", read=None), row("sdb", read=20e6)],
            )
        ]
    result = storage.aggregate(samples, history.compute_stats)
    assert result["read_mbps"] == {"avg": 10, "min": 10, "max": 10}
    assert result["read_samples"] == 2 and result["samples"] == 3
    assert not result["read_complete"]
    assert result["drives"][1]["read_samples"] == 3
    samples[-1]["drives"].pop()
    changed = storage.aggregate(samples, history.compute_stats)
    assert changed["topology_changed"] and changed["read_mbps"]["avg"] is None


def test_live_endpoint_and_recorder_share_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from horatio import app, history, system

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

    monkeypatch.setattr(system, "_disk_inventory", inventory)
    monkeypatch.setattr(app.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(system, "get_gpu_stats", lambda: [])
    monkeypatch.setattr(system, "_get_ip_info", lambda: {})
    for key, value in {
        "glances_url": "http://glances.invalid",
        "history_sample_duration": 0,
        "history_sample_count": 1,
        "history_processes_enabled": False,
        "history_process_count": 10,
        "ping_enabled": False,
    }.items():
        monkeypatch.setattr(app.APP.state, key, value, raising=False)
    live = json.loads(bytes(asyncio.run(system.disk_io_snapshot()).body))
    recorded = asyncio.run(history.collect_history_sample("http://glances.invalid"))[
        "disk_io"
    ]
    assert recorded["write_mbps"]["avg"] == live["write_mbps"] == 4
    assert recorded["read_mbps"]["avg"] == live["read_mbps"] == 1
    assert recorded["accounting_basis"] == live["accounting_basis"]
    assert {d["id"] for d in recorded["drives"]} == {d["id"] for d in live["drives"]}


def test_excluded_filesystems_are_not_probed_for_inodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, storage, system

    monkeypatch.setattr(system, "_drop_hidden_mounts", lambda rows, mountinfo: rows)
    monkeypatch.setattr(
        core, "FILESYSTEM_CONFIG", storage.settings({"exclude": ["/stuck"]})
    )
    probed = []

    def statvfs(mount: str) -> Any:
        probed.append(mount)
        return SimpleNamespace(f_files=100, f_ffree=25)

    monkeypatch.setattr(system.os, "statvfs", statvfs)
    rows = system._shape_fs(
        [
            {"device_name": "host:/share", "fs_type": "nfs", "mnt_point": mount}
            for mount in ("/healthy", "/stuck")
        ],
        storage.DatasetRates(),
    )
    assert probed == ["/healthy"]
    assert rows[0]["inodes_percent"] == 75


def test_filesystem_sources_preserve_zfs_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import core, system

    for name in ("tank", "tank/immich/library"):
        assert (
            core.storage.filesystem_source({"device_name": name, "fs_type": "zfs"})
            == name
        )
    assert (
        core.storage.filesystem_source(
            {"device_name": "server:share", "fs_type": "nfs"}
        )
        == "server:share"
    )
    target = tmp_path / "device"
    target.touch()
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    assert core.storage.filesystem_source(
        {"device_name": str(alias), "fs_type": "ext4"}
    ) == str(target)

    monkeypatch.setattr(system, "_drop_hidden_mounts", lambda rows, mountinfo: rows)
    monkeypatch.setattr(system, "_add_inode_usage", lambda rows: None)
    monkeypatch.setattr(system, "ZFS_KSTAT_ROOT", tmp_path / "zfs")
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
    assert [
        d["device_name"]
        for d in system._shape_fs(filesystems, core.storage.DatasetRates())
    ] == [
        "tank",
        "tank/library",
    ]


def test_filesystem_identity_aliases_and_separate_space(tmp_path: Path) -> None:
    from horatio import storage

    root = tmp_path / "uuid"
    root.mkdir()
    disk = tmp_path / "disk"
    disk.touch()
    (root / "stable-uuid").symlink_to(disk)
    rows = [
        {
            "device_name": str(disk),
            "mnt_point": "/alias",
            "fs_type": "ext4",
            "size": 100,
            "used": 30,
        },
        {
            "device_name": str(disk),
            "mnt_point": "/",
            "fs_type": "ext4",
            "size": 100,
            "used": 31,
        },
        {
            "device_name": "tank/library",
            "mnt_point": "/library",
            "fs_type": "zfs",
            "size": 900,
            "used": 1,
            "percent": 0,
        },
    ]
    ds = {
        "name": "tank/library",
        "id": "zfs:12",
        "referenced_bytes": 20,
        "available_bytes": 80,
        "used_bytes": 40,
        "quota_bytes": 0,
        "refquota_bytes": 0,
    }
    shaped = storage.filesystem_rows(
        rows, storage.settings({}), [ds], "", root, tmp_path / "boot"
    )
    assert len(shaped) == 2
    assert shaped[0]["mounts"] == ["/", "/alias"]
    assert shaped[0]["id"] == "fs:uuid:stable-uuid" and shaped[0]["used"] == 31
    assert shaped[1]["id"] == "zfs:12"
    assert shaped[1]["size"] is None and shaped[1]["percent"] is None
    assert shaped[1]["used"] == 20 and shaped[1]["free"] == 80
    assert all(r["read_mbps"] is None for r in shaped)
    renamed = storage.filesystem_rows(
        [{**rows[1], "mnt_point": "/renamed"}],
        storage.settings({}),
        [],
        "",
        root,
        tmp_path / "boot",
    )
    assert renamed[0]["id"] == shaped[0]["id"]
    selected = storage.filesystem_rows(
        rows,
        storage.settings({"exclude": ["tank/*"]}),
        [ds],
        "",
        root,
        tmp_path / "boot",
    )
    assert len(selected) == 1


def test_btrfs_subvolumes_remain_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import storage

    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 0 8:1 /a /a rw - btrfs /dev/test rw\n2 0 8:1 /b /b rw - btrfs /dev/test rw\n3 0 8:1 /a /alias rw - btrfs /dev/test rw\n"
    )
    monkeypatch.setattr(storage, "MOUNTINFO_PATH", mountinfo)
    rows = [
        {
            "device_name": "/dev/test",
            "mnt_point": m,
            "fs_type": "btrfs",
            "size": 10,
            "used": 1,
        }
        for m in ("/a", "/b", "/alias")
    ]
    result = storage.filesystem_rows(
        rows, storage.settings({}), [], mountinfo.read_text()
    )
    assert len(result) == 2
    assert result[0]["mounts"] == ["/a", "/alias"]


def test_dataset_rates_warm_reset_missing_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import storage

    path = tmp_path / "tank/objset-0x1"
    path.parent.mkdir()

    def write(read: int, written: int) -> None:
        path.write_text(
            f"name type data\ndataset_name 7 tank/library\nnread 4 {read}\nnwritten 4 {written}\n"
        )

    rates = storage.DatasetRates()
    clock = iter([10, 20, 21, 30, 40, 50])
    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    write(0, 0)
    assert rates.read(tmp_path)["tank/library"]["read_mbps"] is None
    write(10_000_000, 20_000_000)
    measured = rates.read(tmp_path)["tank/library"]
    assert (measured["read_mbps"], measured["write_mbps"]) == (1, 2)
    assert rates.read(tmp_path)["tank/library"] == measured
    write(1, 1)
    assert rates.read(tmp_path)["tank/library"]["io_status"] == "warming"
    path.unlink()
    assert rates.read(tmp_path) == {}
    write(1_000_000, 1_000_000)
    assert rates.read(tmp_path)["tank/library"]["read_mbps"] is None


def test_dataset_rate_clock_waits_for_counter_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import storage

    path = tmp_path / "tank/objset-1"
    path.parent.mkdir()
    path.write_text("dataset_name 7 tank/data\nnread 4 0\nnwritten 4 0\n")
    now = 10
    ticks: list[int] = []

    def clock() -> int:
        ticks.append(now)
        return now

    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=clock))
    rates = storage.DatasetRates()
    rates.read(tmp_path)
    ticks.clear()
    waiting = threading.Event()
    lock = threading.Lock()

    class ObservedLock:
        def __enter__(self) -> None:
            waiting.set()
            lock.acquire()

        def __exit__(self, *args: Any) -> None:
            lock.release()

    monkeypatch.setattr(rates, "lock", ObservedLock())
    with ThreadPoolExecutor(max_workers=1) as worker:
        with lock:
            pending = worker.submit(rates.read, tmp_path)
            assert waiting.wait(5)
            assert ticks == [], (
                "a waiting request must not timestamp its future observation"
            )
            now = 20
            path.write_text(
                "dataset_name 7 tank/data\nnread 4 10000000\nnwritten 4 20000000\n"
            )
        result = pending.result(timeout=5)["tank/data"]
    assert ticks == [20]
    assert (result["read_mbps"], result["write_mbps"]) == (1, 2)


def test_physical_capacity_is_never_filesystem_usage() -> None:
    from horatio import storage

    inv = inventory()
    inv.devices["sda"].update(serial="new", size_bytes=8000, model="drive")
    health = {
        "status": "ok",
        "drives": [
            {"device": "sda", "serial": "old", "passed": True, "size_bytes": 99}
        ],
    }
    result = storage.physical_rows(inv, storage.settings({}), health)
    assert result[0]["size_bytes"] == 8000
    assert result[0]["passed"] is None and result[0]["health_status"] == "missing"
    assert "percent" not in result[0]


@pytest.mark.parametrize("serial", ["serial-a", ""])
def test_io_exclusion_does_not_hide_health_or_temperature(serial: str) -> None:
    from horatio import measurements, storage

    inv = inventory()
    inv.devices["sda"]["serial"] = serial
    health = {
        "status": "ok",
        "boot_id": "current",
        "ts": 123,
        "drives": [
            {
                "device": "sda",
                "serial": "serial-a",
                "passed": False,
                "temperature_c": 48,
                "drive_trip_c": 70,
                "power_on_hours": 56431,
            }
        ],
    }
    rows = storage.physical_rows(
        inv, storage.settings({"exclude": ["sda"]}), health, boot="current"
    )
    assert {d["device"] for d in rows} == set(inv.devices)
    assert rows[0]["passed"] is False
    assert rows[0]["power_on_hours"] == 56431
    readings = measurements.drives(rows, "current")
    assert len(readings) == 1
    assert (readings[0]["value"], readings[0]["warning"], readings[0]["critical"]) == (
        48,
        65,
        70,
    )
    assert readings[0]["observed_at"] == 123
    assert measurements.record(readings, "capture")["temps"] == {readings[0]["id"]: 48}


def test_sleeping_health_keeps_old_evidence_but_no_current_temperature() -> None:
    from horatio import measurements, storage

    inv = inventory()
    inv.devices["sda"]["diskseq"] = 42
    report = {
        "device": "sda",
        "diskseq": 42,
        "standby": True,
        "smart_retained": True,
        "smart_observed_at": 100,
        "temperature_c": 40,
        "passed": False,
        "start_stop_count": 12,
        "power_cycle_count": 0,
        "load_cycle_count": 80,
        "power_mode": "STANDBY",
        "holds": ["/"],
    }
    health = {"status": "ok", "boot_id": "current", "ts": 1000, "drives": [report]}
    rows = storage.physical_rows(inv, storage.settings({}), health, boot="current")
    d = rows[0]
    assert d["passed"] is False and d["smart_observed_at"] == 100
    assert (
        d["health_status"] == "ok" and d["observed_at"] == 1000 and d["holds"] == ["/"]
    )
    assert d["temperature_c"] is None and measurements.drives(rows, "current") == []
    assert (d["start_stop_count"], d["power_cycle_count"], d["load_cycle_count"]) == (
        12,
        0,
        80,
    )
    # A replacement since collection cannot inherit old readings, even in this boot.
    inv.devices["sda"]["diskseq"] = 43
    rows = storage.physical_rows(inv, storage.settings({}), health, boot="current")
    assert rows[0]["passed"] is None
    assert rows[-1]["collector_only"] and rows[-1]["passed"] is False
    assert measurements.drives(rows, "current") == []


@pytest.mark.parametrize(
    ("live_serial", "snapshot_boot", "empty_inventory"),
    [
        ("replacement", "current", False),
        ("serial-a", "previous", False),
        ("", "previous", False),
        ("", None, False),
        ("", "current", True),
    ],
)
def test_unassociated_smart_evidence_is_preserved_without_current_readings(
    live_serial: str, snapshot_boot: str | None, empty_inventory: bool
) -> None:
    from horatio import measurements, storage

    inv = (
        storage.Inventory({}, set(), ["Unavailable"])
        if empty_inventory
        else inventory()
    )
    if not empty_inventory:
        inv.devices["sda"]["serial"] = live_serial
    report = {
        "device": "sda",
        "serial": "serial-a",
        "passed": False,
        "temperature_c": 48,
    }
    health = {"status": "ok", "boot_id": snapshot_boot, "drives": [report]}
    rows = storage.physical_rows(inv, storage.settings({}), health, boot="current")
    evidence = [d for d in rows if d.get("collector_only")]
    assert len(evidence) == 1
    assert evidence[0]["serial"] == "serial-a"
    assert evidence[0]["name"] == "Collector report"
    assert evidence[0]["id"] not in {d["id"] for d in inv.devices.values()}
    assert evidence[0]["temperature_c"] is None
    if snapshot_boot == "previous":
        assert evidence[0]["health_status"] == "stale"
    else:
        assert evidence[0]["passed"] is False
    assert not measurements.drives(rows, "current")
    assert health["drives"] == [report] and report["temperature_c"] == 48


def test_matching_serial_can_associate_legacy_snapshot_without_boot() -> None:
    from horatio import storage

    inv = inventory()
    inv.devices["sda"]["serial"] = "serial-a"
    rows = storage.physical_rows(
        inv,
        storage.settings({}),
        {
            "status": "ok",
            "drives": [{"device": "sda", "serial": "serial-a", "passed": True}],
        },
        boot="current",
    )
    assert rows[0]["passed"] is True
    assert not any(d.get("collector_only") for d in rows)


def test_filesystem_selectors_and_labels_accept_reported_and_canonical_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import storage

    source = tmp_path / "mapper/data"
    source.parent.mkdir()
    target = tmp_path / "dm-0"
    target.touch()
    source.symlink_to(target)
    boot = tmp_path / "boot"
    boot.write_text("fixture")
    monkeypatch.setattr(storage, "MOUNTINFO_PATH", tmp_path / "missing-mountinfo")
    rows = [{"device_name": str(source), "mnt_point": "/data", "fs_type": "ext4"}]
    for selector in (str(source), str(target)):
        config = storage.settings({"include": [selector], "labels": {selector: "Data"}})
        result = storage.filesystem_rows(rows, config, [], "", tmp_path / "uuid", boot)
        assert len(result) == 1 and result[0]["name"] == "Data"
        assert result[0]["device_name"] == str(source)
        config["exclude"] = [selector]
        assert (
            storage.filesystem_rows(rows, config, [], "", tmp_path / "uuid", boot) == []
        )


@pytest.mark.parametrize("live_polls", [[], [20], [14, 20, 26]])
def test_live_dataset_reads_do_not_change_recorder_interval(
    tmp_path: Path, live_polls: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import storage

    path = tmp_path / "tank/objset-0x1"
    path.parent.mkdir()

    def write(value: int) -> None:
        path.write_text(
            f"dataset_name 7 tank/library\nnread 4 {value}\nnwritten 4 {2 * value}\n"
        )

    recorder, live = storage.DatasetRates(), storage.DatasetRates()
    now = 10
    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=lambda: now))
    write(0)
    recorder.read(tmp_path)
    live.read(tmp_path)
    # A burst followed by idle time must remain in the recorded average even
    # when a dashboard samples it between recorder observations.
    write(20_000_000)
    for now in live_polls:
        live.read(tmp_path)
    now = 30
    rates = recorder.read(tmp_path)["tank/library"]
    assert (rates["read_mbps"], rates["write_mbps"]) == (1, 2)


def test_same_type_overmount_uses_source_identity() -> None:
    from horatio import system

    mounts = "1 0 8:1 / / rw - ext4 /dev/sda rw\n2 1 8:2 / /mnt rw - ext4 /dev/sdb rw\n3 2 8:3 / /mnt rw - ext4 /dev/sdc rw\n"
    assert system._visible_mounts(mounts, sources=True)["/mnt"] == ("ext4", "/dev/sdc")


@pytest.mark.parametrize("alias", ["/dev/root", "rootfs"])
def test_kernel_root_alias_does_not_hide_filesystem(alias: str) -> None:
    from horatio import system

    row = {"mnt_point": "/", "device_name": "/dev/sda1", "fs_type": "ext4"}
    mounts = f"1 0 8:1 / / rw - ext4 {alias} rw\n"
    assert system._drop_hidden_mounts([row], mounts) == [row]
    assert system._drop_hidden_mounts([{**row, "fs_type": "xfs"}], mounts) == []
    # The exception is root-only and never weakens ordinary source matching.
    assert (
        system._drop_hidden_mounts(
            [{**row, "mnt_point": "/mnt"}], mounts.replace(" / rw", " /mnt rw")
        )
        == []
    )
    overmount = mounts + "2 1 8:2 / / rw - ext4 /dev/sdb1 rw\n"
    assert system._drop_hidden_mounts([row], overmount) == []


def test_filesystem_shaping_uses_one_mount_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import storage, system

    mounts = "1 0 8:1 /sub /data rw - btrfs /dev/test rw\n"
    reads = []

    class Mounts:
        def read_text(self) -> str:
            reads.append(True)
            return mounts

    monkeypatch.setattr(storage, "MOUNTINFO_PATH", Mounts())
    monkeypatch.setattr(system, "_add_inode_usage", lambda rows: None)
    rows = system._shape_fs(
        [{"mnt_point": "/data", "device_name": "/dev/test", "fs_type": "btrfs"}],
        storage.DatasetRates(),
    )
    assert len(reads) == 1
    assert len(rows) == 1 and rows[0]["id"].endswith(":subvolume:/sub")


def test_stale_health_keeps_verdict_but_not_temperature() -> None:
    from horatio import measurements, storage

    health = {
        "status": "stale",
        "boot_id": "current",
        "ts": 100,
        "drives": [
            {
                "device": "sda",
                "serial": "serial-a",
                "passed": False,
                "temperature_c": 48,
                "self_tests": {"failed": True, "age_powered_hours": 200},
            }
        ],
    }
    rows = storage.physical_rows(
        inventory(), storage.settings({}), health, boot="current"
    )
    row = next(d for d in rows if d["device"] == "sda")
    assert row["passed"] is False and row["self_tests"]["failed"]
    assert row["health_status"] == "stale" and row["observed_at"] == 100
    assert row["temperature_c"] is None and measurements.drives(rows, "current") == []


def test_hba_ssd_with_zero_wwn_is_identified_by_its_scsi_serial(
    tmp_path: Path,
) -> None:
    """A SATA SSD behind a SAS HBA: the kernel has no WWID for it (EINVAL), sysfs
    no serial, and udev's ID_SERIAL comes from an all-zero WWN. Its real serial
    is udev's ID_SCSI_SERIAL (VPD page 80)."""
    import errno

    from horatio import storage

    root, udev = tmp_path / "block", tmp_path / "udev"
    udev.mkdir()
    disk = block(root, "sda")
    (disk / "dev").write_text("8:0")
    (disk / "device").mkdir()
    (disk / "device/model").write_text("SSD")
    (udev / "b8:0").write_text(
        "E:ID_BUS=scsi\nE:ID_WWN=0x0000000000000000\n"
        "E:ID_SERIAL=30000000000000000\nE:ID_SERIAL_SHORT=0000000000000000\n"
        "E:ID_SCSI_SERIAL=HB202408140207797\n"
        "E:ID_PATH=pci-0000:02:00.0-scsi-0:0:0:0\n"
    )
    real_open = Path.open

    def einval_wwid(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "wwid":
            raise OSError(errno.EINVAL, "Invalid argument")
        return real_open(self, *args, **kwargs)

    (disk / "wwid").write_text("")  # exists, but reading it fails
    with patch.object(Path, "open", einval_wwid):
        device = storage.read_inventory(root, tmp_path / "boot", udev).devices["sda"]
    assert device["identity_errors"] == []
    assert device["id"] == "serial:SSD:HB202408140207797"
    assert device["identity_candidates"] == ["serial:SSD:HB202408140207797"]


def test_other_identity_read_errors_still_count(tmp_path: Path) -> None:
    import errno

    from horatio import storage

    wwid = tmp_path / "wwid"
    wwid.write_text("naa.5000")

    def eio(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.EIO, "I/O error")

    errors: list[str] = []
    with patch.object(Path, "open", eio):
        assert storage._identity_read(wwid, errors) == ""
    assert errors == ["Cannot read identity field wwid"]
