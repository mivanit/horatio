#!/usr/bin/env python3
"""Run the collector's real backup-timer capture against a fake systemctl."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from tests.support import ROOT

SOURCE: str = (ROOT / "collector/health-collect.sh").read_text()
# From truncating the sidecars to the end of the `if [ -n "$BACKUP_TIMER" ]` block.
START: int = SOURCE.index(': > "$tmp/backup-timer.txt"')
BOUNDS = SOURCE[
    SOURCE.index("bounded_timeout() {") : SOURCE.index(
        "\n}\n", SOURCE.index("bounded_timeout() {")
    )
    + 3
]
CAPTURE: str = SOURCE[START : SOURCE.index("\nfi\n", START) + len("\nfi\n")]


def capture(
    reply: str,
    timer: str | None = "system-backup.timer",
    load: str = "loaded",
    load_exit: int = 0,
) -> tuple[str, str, list[str]]:
    """Return (backup-timer.txt, backup-timer.err, systemctl argv) for one run
    where `systemctl show` prints `reply`."""
    folder: str
    with tempfile.TemporaryDirectory(prefix="horatio-backup-test-") as folder:
        stage: Path = Path(folder)
        (stage / "config.json").write_text(json.dumps({"backup_timer": timer}))
        fake_bin: Path = stage / "bin"
        fake_bin.mkdir()
        systemctl: Path = fake_bin / "systemctl"
        systemctl.write_text(
            f'#!/bin/bash\necho "$@" > "{stage}/argv"\n'
            'case "$*" in *LoadState*) [ "$FAKE_LOAD_EXIT" = 0 ] '
            '|| { echo "Failed to connect to bus" >&2; exit "$FAKE_LOAD_EXIT"; }; '
            'printf "%s\\n" "$FAKE_LOAD" ;; '
            '*) printf "%s\\n" "$FAKE_REPLY" ;; esac\n'
        )
        systemctl.chmod(0o755)
        env: dict[str, str] = dict(
            os.environ,
            PATH=f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            HEALTH_CONFIG=str(stage / "config.json"),
            FAKE_REPLY=reply,
            FAKE_LOAD=load,
            FAKE_LOAD_EXIT=str(load_exit),
            TZ="UTC",
        )
        subprocess.run(
            [
                "bash",
                "-c",
                'set -uo pipefail\ntmp="$1"\ncapture_deadline=$((SECONDS + 110))\n'
                + BOUNDS
                + CAPTURE,
                "bash",
                str(stage),
            ],
            env=env,
            check=True,
            capture_output=True,
            timeout=10,
        )
        argv_file: Path = stage / "argv"
        argv: list[str] = argv_file.read_text().split() if argv_file.exists() else []
        return (
            (stage / "backup-timer.txt").read_text().strip(),
            (stage / "backup-timer.err").read_text().strip(),
            argv,
        )


def test_unix_timestamp_is_epoch_seconds() -> None:
    last: str
    err: str
    argv: list[str]
    last, err, argv = capture("@1794910001")
    assert (last, err) == ("1794910001", "")
    assert argv[:2] == ["show", "system-backup.timer"]


def test_date_from_systemd_that_ignores_the_unix_flag_is_epoch_seconds() -> None:
    # systemd 255 prints this for `show --timestamp=unix`; the python stage
    # used to crash on int() of it and never wrote state.json.
    assert capture("Tue 2026-11-17 03:10:05 UTC")[:2] == ("1794885005", "")


def test_never_fired_stays_empty_without_an_error() -> None:
    assert capture("")[:2] == ("", "")


def test_a_timer_that_does_not_exist_is_an_error() -> None:
    # `systemctl show` on a missing unit prints an empty value and exits 0.
    assert capture("", load="not-found")[:2] == (
        "",
        "no such timer: system-backup.timer",
    )


def test_a_failed_load_state_call_is_an_error() -> None:
    # Before: stderr discarded and the failure read as "not fired since boot".
    assert capture("", load_exit=1)[:2] == (
        "",
        "Failed to connect to bus\nexit 1 (LoadState)",
    )


def test_unparsable_value_is_an_error_not_a_number() -> None:
    last: str
    err: str
    last, err, _ = capture("not a time")
    assert last == ""
    assert "exit" in err


def test_no_timer_configured_does_not_ask_systemctl() -> None:
    assert capture("@1794910001", timer=None) == ("", "", [])


def test_masked_and_broken_timers_are_not_never_fired() -> None:
    for load in ("masked", "error", "bad-setting"):
        assert capture("", load=load)[:2] == ("", f"timer system-backup.timer: {load}")


def test_exhausted_budget_does_not_start_command() -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            "capture_deadline=0\n"
            + BOUNDS
            + "\nbounded_timeout 60 printf should-not-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 124
    assert result.stdout == ""
    assert "check skipped" in result.stderr
