from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import pytest

ROOT: Path = Path(__file__).resolve().parents[1]

# In import order: server imports the ones before it, and must get these copies,
# not the checkout's.
APP_MODULES: tuple[str, ...] = (
    "hwmon",
    "hostcheck",
    "measurements",
    "storage",
    "netio",
    "zfs",
    "server",
    "tui",
)


def load_application(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Load fresh application modules from a disposable copy, for one test."""
    name: str
    for name in APP_MODULES:
        spec: importlib.machinery.ModuleSpec | None = (
            importlib.util.spec_from_file_location(
                name, app_dir / "python" / f"{name}.py"
            )
        )
        assert spec is not None and spec.loader is not None
        module: ModuleType = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)


def describe(data: object) -> str:
    """One-line summary of a response body for diagnostics."""
    if isinstance(data, list):
        return f"list[{len(data)}]"
    if isinstance(data, dict):
        keys: str = ", ".join(sorted(data.keys())[:6])
        if len(data.keys()) > 6:
            keys += ", ..."
        return f"dict{{{keys}}}"
    return repr(data)[:80]


def history_line(age_hours: float, pad: int = 0, **fields: object) -> str:
    """Build a history JSONL line with a timestamp age_hours in the past; extra
    keyword arguments become record fields (e.g. a network block)."""
    ts: datetime = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    record: dict[str, object] = {"timestamp": ts.isoformat(), "cpu": {"avg": 1.0}}
    if pad:
        record["pad"] = "x" * pad
    record.update(fields)
    return json.dumps(record) + "\n"
