from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT: Path = Path(__file__).resolve().parents[1]

# What a test may import from the application: the package, and the standalone TUI.
APP_MODULES: tuple[str, ...] = ("horatio", "tui")


def forget_application() -> None:
    """Drop the application's modules, so the next import reads them afresh."""
    name: str
    for name in [n for n in sys.modules if n.split(".")[0] in APP_MODULES]:
        del sys.modules[name]


def load_application(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `horatio` and `tui` import from a disposable copy, fresh for one test.
    The caller forgets them again afterwards (forget_application)."""
    forget_application()
    monkeypatch.syspath_prepend(str(app_dir / "python"))
    import horatio

    # The copy, never the checkout: its config, logs and password are the test's.
    assert Path(horatio.__file__).is_relative_to(app_dir), horatio.__file__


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
