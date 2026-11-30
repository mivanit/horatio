"""Load fresh application modules from disposable files for each unit test."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture(autouse=True)
def isolated_app(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name: str
    # hwmon first: server imports it, and must get the copy, not the checkout's.
    for name in (
        "hwmon",
        "hostcheck",
        "measurements",
        "storage",
        "netio",
        "zfs",
        "server",
        "tui",
    ):
        spec: importlib.machinery.ModuleSpec | None = (
            importlib.util.spec_from_file_location(
                name, app_dir / "python" / f"{name}.py"
            )
        )
        assert spec is not None and spec.loader is not None
        module: ModuleType = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    # The host checks read this machine's /run and NVIDIA driver; tests that want
    # them call hostcheck's functions with a fake tree instead.
    hostcheck: ModuleType = sys.modules["hostcheck"]
    monkeypatch.setattr(hostcheck, "host_findings", hostcheck.Findings)
    # Likewise zpool and lsblk; tests/unit/test_zfs.py calls zfs.zfs_findings itself.
    monkeypatch.setattr(
        sys.modules["server"],
        "get_zfs",
        lambda: (hostcheck.Findings(), {"status": "absent", "pools": []}),
    )

    # Unit tests must never discover the developer host's block devices.
    storage: ModuleType = sys.modules["storage"]
    monkeypatch.setattr(
        sys.modules["server"],
        "_disk_inventory",
        lambda: storage.Inventory({}, set(), []),
    )

    # Nor its network interfaces: a test names the hardware ones it wants counted.
    monkeypatch.setattr(sys.modules["server"], "_network_hardware", set)

    monkeypatch.setattr(storage, "UUID_ROOT", app_dir / "uuid")
    monkeypatch.setattr(storage, "BOOT_PATH", app_dir / "boot-id")
    monkeypatch.setattr(storage, "MOUNTINFO_PATH", app_dir / "mountinfo")
    monkeypatch.setattr(sys.modules["server"], "ZFS_KSTAT_ROOT", app_dir / "kstats")

    (app_dir / "mountinfo").write_text("")
