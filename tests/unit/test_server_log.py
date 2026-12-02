"""server.log rolls over by renaming: never deleted, never compressed."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path

import pytest


def test_server_log_rolls_over_by_rename_and_alarms_when_it_cannot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state, app

    monkeypatch.setattr(alarm_state, "log_rollover_error", None)
    log = tmp_path / "server.log"
    handler = app.ArchivingLogHandler(log, maxBytes=200)
    handler.setFormatter(logging.Formatter("%(message)s"))

    def emit(n: int) -> None:
        handler.handle(logging.makeLogRecord({"msg": f"line {n} " + "x" * 50}))

    def kept() -> str:
        names = [p for p in tmp_path.iterdir() if p.name.startswith("server.log")]
        assert not any(p.suffix == ".gz" for p in names)
        return "".join(p.read_text() for p in names)

    try:
        for n in range(6):
            emit(n)
        assert any(p.name.startswith("server.log.") for p in tmp_path.iterdir())
        assert all(f"line {n} " in kept() for n in range(6))

        # A rename that fails (read-only logs/): the warning is raised, nothing
        # is lost, and the rename is not retried on every following line.
        calls: list[tuple[object, ...]] = []
        rename = os.rename

        def refuse(*args: object) -> None:
            calls.append(args)
            raise PermissionError("Read-only file system")

        monkeypatch.setattr(app.os, "rename", refuse)
        for n in range(6, 14):
            emit(n)
        assert len(calls) == 1
        assert "Read-only file system" in str(alarm_state.log_rollover_error)

        # A minute later the rename works again and the warning clears.
        monkeypatch.setattr(app.os, "rename", rename)
        handler._retry_at = -math.inf
        emit(14)
        assert alarm_state.log_rollover_error is None
        assert all(f"line {n} " in kept() for n in range(15))
    finally:
        handler.close()
