"""Load fresh application modules from disposable files for each unit test."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support import forget_application, load_application


@pytest.fixture(autouse=True)
def isolated_app(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    load_application(app_dir, monkeypatch)
    from horatio import app as server
    from horatio import hostcheck, storage

    # The host checks read this machine's /run and NVIDIA driver; tests that want
    # them call hostcheck's functions with a fake tree instead.
    monkeypatch.setattr(hostcheck, "host_findings", hostcheck.Findings)
    # Likewise zpool and lsblk; tests/unit/test_zfs.py calls zfs.zfs_findings itself.
    monkeypatch.setattr(
        server,
        "get_zfs",
        lambda: (hostcheck.Findings(), {"status": "absent", "pools": []}),
    )

    # Unit tests must never discover the developer host's block devices.
    monkeypatch.setattr(
        server,
        "_disk_inventory",
        lambda: storage.Inventory({}, set(), []),
    )

    # Nor its network interfaces: a test names the hardware ones it wants counted.
    monkeypatch.setattr(server, "_network_hardware", set)

    monkeypatch.setattr(storage, "UUID_ROOT", app_dir / "uuid")
    monkeypatch.setattr(storage, "BOOT_PATH", app_dir / "boot-id")
    monkeypatch.setattr(storage, "MOUNTINFO_PATH", app_dir / "mountinfo")
    monkeypatch.setattr(server, "ZFS_KSTAT_ROOT", app_dir / "kstats")

    (app_dir / "mountinfo").write_text("")
    yield
    forget_application()
