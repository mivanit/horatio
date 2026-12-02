"""Exercise the real bounded shell capture, parser and alarm lifecycle together."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.collector.test_collect import SOURCE, collect
from tests.support import forget_application, load_application

CAPTURE = SOURCE.split("echo 'journal capture did not finish'", 1)[1].split(
    "\nJOURNAL_CAPTURE\n", 1
)[0]
CAPTURE = "echo 'journal capture did not finish'" + CAPTURE + "\nJOURNAL_CAPTURE\n"
PREFIX = b"2026-12-02T10:00:00.000001+0000 host "


def capture(stage: Path, raw: bytes, exit_code: int = 0) -> dict[str, str]:
    stage.mkdir(parents=True)
    source = stage / "input"
    source.write_bytes(raw)
    subprocess.run(
        [
            "bash",
            "-c",
            """
bounded_timeout() { shift; "$@"; }
journalctl() {
    [[ " $* " == *" --lines 20001 "* ]] || return 2
    cat "$JOURNAL_INPUT"
    return "$JOURNAL_EXIT"
}
"""
            + CAPTURE,
        ],
        env={
            **os.environ,
            "tmp": str(stage),
            "JOURNAL_INPUT": str(source),
            "JOURNAL_EXIT": str(exit_code),
        },
        check=True,
        capture_output=True,
        timeout=10,
    )
    return {
        f"tmp/{name}": (stage / name).read_text()
        for name in ("journal-err.txt", "journal-err.err", "journal-err.partial")
    }


@pytest.mark.parametrize("entries", [20000, 20001])
def test_entry_limit_distinguishes_complete_capture(
    tmp_path: Path, entries: int
) -> None:
    files = capture(tmp_path / "capture", (PREFIX + b"kernel: ACPI Error\n") * entries)
    state = collect(tmp_path / "parse", files)[0]
    complete = entries == 20000
    assert state["journal_errors"]["complete"] is complete
    assert ("journal" in state["checked"]) is complete
    assert state["journal_errors"]["distinct_truncated"] is not complete
    assert (
        any(i["key"] == "capture/journal-err" for i in state["alarm_items"])
        is not complete
    )


@pytest.mark.parametrize("length", [4096, 4097])
def test_line_limit_withholds_clipped_review_evidence(
    tmp_path: Path, length: int
) -> None:
    start = PREFIX + b"sudo[42]: alice : user NOT in sudoers ; COMMAND="
    files = capture(tmp_path / "capture", start + b"x" * (length - len(start)) + b"\n")
    state = collect(tmp_path / "parse", files)[0]
    alarm = next(i for i in state["alarm_items"] if i["key"].startswith("journal/"))
    assert ("evidence" in alarm) is (length == 4096)
    assert state["journal_errors"]["complete"] is (length == 4096)
    if length > 4096:
        assert "at least 1 in partial 24h capture" in alarm["text"]
        assert "4 KiB" in files["tmp/journal-err.partial"]


def test_total_byte_limit_bounds_multiline_entry(tmp_path: Path) -> None:
    raw = PREFIX + b"worker: failure\n" + (b" " + b"x" * 3998 + b"\n") * 2200
    files = capture(tmp_path / "capture", raw)
    assert len(files["tmp/journal-err.txt"].encode()) <= 8 * 1024 * 1024
    assert "8 MiB" in files["tmp/journal-err.partial"]
    state = collect(tmp_path / "parse", files)[0]
    assert not state["journal_errors"]["complete"]
    assert "journal" not in state["checked"]
    assert all("evidence" not in item for item in state["alarm_items"])


def test_failed_command_remains_incomplete(tmp_path: Path) -> None:
    files = capture(tmp_path / "capture", b"", exit_code=124)
    state = collect(tmp_path / "parse", files)[0]
    assert not state["journal_errors"]["complete"]
    assert "journal" not in state["checked"]
    assert any("exit 124" in item["text"] for item in state["alarm_items"])


def test_journal_flood_holds_existing_alarm_until_complete_captures(
    tmp_path: Path, app_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_application(app_dir, monkeypatch)
    try:
        from horatio import alarm_state

        fault = PREFIX + b"serverus-fans: failsafe: ipmitool timed out\n"
        first = collect(tmp_path / "first", capture(tmp_path / "first-raw", fault))[0]
        known, _ = alarm_state.track_alarms(
            {}, first["alarm_items"], first["checked"], 1000, 3
        )
        key = next(k for k in known if k.startswith("journal/"))
        noise = (PREFIX + b"kernel: ACPI Error\n") * 20001
        partial = collect(tmp_path / "partial", capture(tmp_path / "tail-raw", noise))[
            0
        ]
        assert partial["journal_errors"]["count"] == 0
        for n in range(1, 4):
            known, events = alarm_state.track_alarms(
                known, partial["alarm_items"], partial["checked"], 1000 + 60 * n, 3
            )
            assert key in known
            assert not any(e["key"] == key and e["event"] == "cleared" for e in events)
        complete = collect(tmp_path / "complete", capture(tmp_path / "empty-raw", b""))[
            0
        ]
        events: list[dict[str, Any]]
        for n in range(4, 7):
            known, events = alarm_state.track_alarms(
                known, complete["alarm_items"], complete["checked"], 1000 + 60 * n, 3
            )
        assert key not in known
        assert any(e["key"] == key and e["event"] == "cleared" for e in events)
    finally:
        forget_application()
