"""Load fresh application modules from disposable files for each unit test."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support import forget_application, load_application


def _guard_host_programs(
    monkeypatch: pytest.MonkeyPatch, allowed: list[Path]
) -> list[str]:
    """Fail a test that starts a program from this machine (zpool, lsblk,
    smartctl, ...). Fakes under `allowed` and Python itself may run. The code
    under test often catches errors from a failed tool, so the guard raises
    pytest's own failure, which `except Exception` does not catch, and also
    returns the list of offenders for the fixture to check at teardown."""
    python = Path(sys.executable).resolve()
    started: list[str] = []

    def may_run(program: str, search: str | None) -> bool:
        if os.sep in program:
            path = Path(program)
        else:
            found = shutil.which(program, path=search)
            if found is None:
                return False  # a host program this machine happens to lack
            path = Path(found)
        path = path.resolve()
        return path == python or any(path.is_relative_to(a) for a in allowed)

    class GuardedPopen(subprocess.Popen[Any]):
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            argv = shlex.split(args) if isinstance(args, str) else list(args)
            program = os.fspath(kwargs.get("executable") or argv[0])
            env = kwargs.get("env") or os.environ
            if not may_run(program, env.get("PATH")):
                started.append(program)
                pytest.fail(f"unit test started a host program: {program}")
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    return started


@pytest.fixture(autouse=True)
def isolated_app(
    app_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    # Tests write their fake tools under pytest's or tempfile's temporary folder.
    temporary = [tmp_path_factory.getbasetemp(), Path(tempfile.gettempdir())]
    started = _guard_host_programs(monkeypatch, [p.resolve() for p in temporary])
    load_application(app_dir, monkeypatch)
    from horatio import hostcheck, storage, system

    # The host checks read this machine's /run and NVIDIA driver; tests that want
    # them call hostcheck's functions with a fake tree instead.
    monkeypatch.setattr(hostcheck, "host_findings", hostcheck.Findings)

    async def no_filesystem_probe(raised: dict[str, str] | None = None) -> None:
        pass

    monkeypatch.setattr(system, "refresh_filesystem_capacity", no_filesystem_probe)
    monkeypatch.setattr(system, "filesystem_capacity_findings", hostcheck.Findings)
    # Likewise zpool and lsblk; tests/unit/test_zfs.py calls zfs.zfs_findings itself.
    monkeypatch.setattr(
        system,
        "get_zfs",
        lambda: (hostcheck.Findings(), {"status": "absent", "pools": []}),
    )

    # Unit tests must never discover the developer host's block devices.
    monkeypatch.setattr(
        system,
        "_disk_inventory",
        lambda: storage.Inventory({}, set(), []),
    )

    # Nor its network interfaces: a test names the hardware ones it wants counted.
    monkeypatch.setattr(system, "_network_hardware", set)

    # Nor its root collectors: snapshots, installed units, the uninstall marker.
    from horatio import alarm_state

    monkeypatch.setattr(system, "STATE_PATH", str(app_dir / "state.json"))
    monkeypatch.setattr(system, "SENSORS_PATH", str(app_dir / "sensors.json"))
    monkeypatch.setattr(alarm_state, "COLLECTOR_UNIT_DIRS", (app_dir / "units",))
    monkeypatch.setattr(
        alarm_state, "COLLECTORS_DISABLED_FILE", app_dir / "collectors-disabled"
    )

    monkeypatch.setattr(storage, "UUID_ROOT", app_dir / "uuid")
    monkeypatch.setattr(storage, "BOOT_PATH", app_dir / "boot-id")
    monkeypatch.setattr(storage, "MOUNTINFO_PATH", app_dir / "mountinfo")
    monkeypatch.setattr(storage, "UDEV_DATA", app_dir / "udev")
    monkeypatch.setattr(system, "ZFS_KSTAT_ROOT", app_dir / "kstats")

    (app_dir / "mountinfo").write_text("")
    yield
    forget_application()
    assert not started, f"unit test started host programs: {started}"
