#!/usr/bin/env python3
"""Run the collector's real python stage on staged captures and fake sysfs trees."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.support import ROOT

SOURCE: str = (ROOT / "collector/health-collect.sh").read_text()
PYTHON: str = SOURCE.split("<<'PY'\n", 1)[1].rsplit("\nPY\n", 1)[0]

# What the bash stage writes for a quiet box with no drives and no backup timer.
CAPTURES: dict[str, str] = {
    "tmp/sel.txt": "",
    "tmp/sel.err": "",
    "tmp/lsblk.json": '{"blockdevices": []}',
    "tmp/lsblk.err": "",
    "tmp/failed.txt": "",
    "tmp/failed.err": "",
    "tmp/journal-err.txt": "",
    "tmp/journal-err.err": "",
    "tmp/journal-err.partial": "",
    "tmp/backup-timer.name": "\n",
    "tmp/backup-timer.txt": "",
    "tmp/backup-timer.err": "",
    "tmp/prev-boot.txt": "",
    "tmp/prev-boot-kernel.txt": "",
    "uptime": "3600.25 7200.50\n",
    "boot_id": "boot-1\n",
    # One healthy DIMM: the default box has ECC reporting (tests about a box
    # without it pass None to drop this file).
    "edac/mc0/dimm0/dimm_label": "DIMM#0\n",
    "edac/mc0/dimm0/dimm_ce_count": "0\n",
    "edac/mc0/dimm0/dimm_ue_count": "0\n",
    "config.json": "{}",
    "out/sensors.json": "{}",
}
TODAY: str = time.strftime("%m/%d/%y")


def collect(
    stage: Path, files: Mapping[str, str | None] | None = None
) -> tuple[dict[str, Any], int, str]:
    """Stage CAPTURES updated by `files` (None deletes one), run the python stage,
    and return (state.json, exit status, stderr)."""
    path: str
    text: str | None
    # The bash stage stamps every capture; the snapshot's `ts` is read from it.
    stamp: dict[str, str] = {"tmp/capture-start": f"{int(time.time())}\n"}
    for path, text in {**CAPTURES, **stamp, **(files or {})}.items():
        if text is None:
            continue
        (stage / path).parent.mkdir(parents=True, exist_ok=True)
        (stage / path).write_text(text)
    # Bash always creates these sidecars, even on kernels without diskseq.
    for rc_path in (stage / "tmp").glob("smart_*.rc"):
        for suffix in (".diskseq-before", ".diskseq-after", ".read-at"):
            sidecar = rc_path.with_suffix(suffix)
            if not sidecar.exists():
                sidecar.write_text("")
    (stage / "out").mkdir(exist_ok=True)
    (stage / "edac").mkdir(exist_ok=True)
    (stage / "block").mkdir(exist_ok=True)
    out: Path = stage / "out/state.json"
    env: dict[str, str] = dict(
        os.environ,
        HEALTH_CONFIG=str(stage / "config.json"),
        HEALTH_EDAC=str(stage / "edac"),
        HEALTH_UPTIME=str(stage / "uptime"),
        HEALTH_BOOT_ID=str(stage / "boot_id"),
        HEALTH_SYSBLOCK=str(stage / "block"),
    )
    done: subprocess.CompletedProcess[str] = subprocess.run(
        [sys.executable, "-", str(stage / "tmp"), str(out)],
        input=PYTHON,
        text=True,
        env=env,
        capture_output=True,
        timeout=30,
    )
    state: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if state:
        # Every run: alarm_items is `alarms` with a unique key on each line.
        items: list[dict[str, Any]] = state["alarm_items"]
        assert [i["text"] for i in items] == state["alarms"], done.stderr
        assert len({i["key"] for i in items}) == len(items), items
    return state, done.returncode, done.stderr


def covered(state: dict[str, Any], key: str) -> bool:
    """True when `checked` says this run really evaluated the key."""
    return any(
        key == prefix or key.startswith(prefix + "/") for prefix in state["checked"]
    )


def keys(state: dict[str, Any]) -> list[str]:
    return [i["key"] for i in state["alarm_items"]]


def sel_line(id_: str, sensor: str, event: str, direction: str = "Asserted") -> str:
    return f"  {id_} | {TODAY} | 03:04:05 UTC | {sensor} | {event} | {direction}\n"


def smart(stage: Path, name: str, rc: int, report: dict[str, Any]) -> dict[str, str]:
    return {
        f"tmp/smart_{name}.rc": f"{rc}\n",
        f"tmp/smart_{name}.json": json.dumps(report),
        f"tmp/smart_{name}.err": "",
    }


# ---- every section, one finding each -----------------------------------------


def test_quiet_box_has_no_alarms(tmp_path: Path) -> None:
    state: dict[str, Any]
    rc: int
    state, rc, _ = collect(tmp_path)
    assert rc == 0
    assert (state["alarms"], state["info"]) == ([], [])
    assert state["backup"] is None
    assert state["edac"]["uptime_seconds"] == 3600
    assert (state["edac"]["ce_total"], state["edac"]["ue_total"]) == (0, 0)
    # A BMC is present (no marker) and its log is empty: real zeros.
    assert state["sel_memory"] == {"count": 0, "recent": []}
    assert state["sel_hardware"] == {"count": 0, "recent": []}


def test_markers_for_missing_tools(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path, {"tmp/no-smartctl": "", "tmp/no-bmc": ""}
    )[0]
    assert state["alarms"] == ["smartmontools not installed: drives are not monitored"]
    assert state["info"] == ["no BMC (ipmitool or /dev/ipmi0 missing): no event log"]
    # No BMC: no event-log counts at all, not "0 lifetime".
    assert (state["sel_memory"], state["sel_hardware"]) == (None, None)


def test_sel_memory_hardware_and_undated_lines(tmp_path: Path) -> None:
    sel: str = (
        sel_line("1a", "Memory #0x02", "Correctable ECC | DIMMA1")
        + sel_line("1b", "Power Supply #0x63", "Redundancy Lost")
        + sel_line("1c", "Power Supply #0x63", "Redundancy Lost", "Deasserted")
        + "  1d | 2024-01-02 | 03:04:05 UTC | Fan #0x30 | failed | Asserted\n"
    )
    state: dict[str, Any] = collect(tmp_path, {"tmp/sel.txt": sel})[0]
    assert state["sel_memory"]["count"] == 1
    # The undated line counts toward the lifetime total, never as recent.
    assert state["sel_hardware"]["count"] == 2
    assert len(state["sel_hardware"]["recent"]) == 1
    assert [a.split(" in 7d")[0] for a in state["alarms"]] == [
        "SEL: 1 memory events",
        "SEL: 1 hardware events",
        "collector: 1 SEL lines with unrecognised date format, e.g. 1d | 2024-01-02 | 03:04:05 UTC | Fan #0x30 | failed | Asserted",
    ]


def test_sel_fault_phrases_come_from_config(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path,
        {
            "tmp/sel.txt": sel_line("1b", "Power Supply #0x63", "Redundancy Lost"),
            "config.json": '{"sel_fault_patterns": ["AC lost"]}',
        },
    )[0]
    assert state["alarms"] == []


def test_sel_review_evidence_tracks_entries_not_rolling_counts(tmp_path: Path) -> None:
    for sensor, event, key in (
        ("Memory #0x02", "Correctable ECC | DIMMA1", "sel/memory"),
        ("Power Supply #0x63", "Redundancy Lost", "sel/hardware"),
    ):
        lines = [sel_line(id_, sensor, event) for id_ in ("1a", "1b", "1c")]

        def evidence(name: str, text: str, error: str = "") -> dict[str, Any]:
            state = collect(
                tmp_path / key.replace("/", "-") / name,
                {"tmp/sel.txt": text, "tmp/sel.err": error},
            )[0]
            return next(item for item in state["alarm_items"] if item["key"] == key)

        old = set(evidence("old", "".join(lines[:2]))["evidence"])
        aged = set(evidence("aged", lines[1])["evidence"])
        replacement = set(evidence("new", "".join(lines[1:]))["evidence"])
        assert aged < old
        assert replacement - old, "same count with a new SEL entry needs review again"
        assert "evidence" not in evidence("failed", lines[1], "exit 124")


def test_journal_review_evidence_preserves_repeats_and_precision(
    tmp_path: Path,
) -> None:
    lines = [
        f"2026-11-24T01:00:00.{fraction}+0000 host worker[42]: disk read failed\n"
        for fraction in ("000001", "000002", "000003")
    ]

    def alarm(name: str, text: str, error: str = "") -> dict[str, Any]:
        state = collect(
            tmp_path / name,
            {"tmp/journal-err.txt": text, "tmp/journal-err.err": error},
        )[0]
        return next(i for i in state["alarm_items"] if i["key"].startswith("journal/"))

    old = alarm("old", "".join(lines[:2]))
    aged = alarm("aged", lines[1])
    new = alarm("new", "".join(lines[1:]))
    assert old["key"] == aged["key"] == new["key"]
    assert set(aged["evidence"]) < set(old["evidence"])
    assert set(new["evidence"]) - set(old["evidence"])
    assert len(alarm("duplicates", lines[0] * 2)["evidence"]) == 2
    assert "evidence" not in alarm("failed", lines[0], "exit 124")
    assert "evidence" not in alarm("oversized", lines[0] * 257)


def test_edac_uncorrectable(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path,
        {
            "edac/mc0/dimm0/dimm_label": "CPU_SrcID#0_Ha#0_Chan#0_DIMM#0\n",
            "edac/mc0/dimm0/dimm_ce_count": "3\n",
            "edac/mc0/dimm0/dimm_ue_count": "1\n",
        },
    )[0]
    assert (state["edac"]["ce_total"], state["edac"]["ue_total"]) == (3, 1)
    assert state["alarms"] == [
        "ECC CPU_SrcID#0_Ha#0_Chan#0_DIMM#0: 1 uncorrectable errors since boot"
    ]


def test_no_bmc_and_no_ecc_is_two_notes_and_no_counts(tmp_path: Path) -> None:
    # A desktop: neither source exists, so the Hardware card gets no "0 events" rows.
    state: dict[str, Any] = collect(
        tmp_path, {"tmp/no-bmc": "", "edac/mc0/dimm0/dimm_label": None}
    )[0]
    assert (state["sel_memory"], state["sel_hardware"], state["edac"]) == (
        None,
        None,
        None,
    )
    assert state["alarms"] == []
    assert state["info"] == [
        "no BMC (ipmitool or /dev/ipmi0 missing): no event log",
        "no ECC reporting (no DIMMs under EDAC): memory errors are not monitored",
    ]


def test_edac_controller_without_dimms_is_not_monitored(tmp_path: Path) -> None:
    # an AMD desktop: /sys/devices/system/edac/mc exists (edac_mce_amd) but holds no DIMMs.
    state: dict[str, Any] = collect(
        tmp_path, {"edac/mc0/dimm0/dimm_label": None, "edac/mc0/ce_count": "0\n"}
    )[0]
    assert state["edac"] is None
    assert state["alarms"] == []
    assert state["info"] == [
        "no ECC reporting (no DIMMs under EDAC): memory errors are not monitored"
    ]


def test_drives_health_standby_baseline_and_holds(tmp_path: Path) -> None:
    lsblk: dict[str, Any] = {
        "blockdevices": [
            {
                "name": "sda",
                "type": "disk",
                "mountpoints": [None],
                "children": [{"name": "sda1", "type": "part", "mountpoints": ["/"]}],
            }
        ]
    }
    files: dict[str, str | None] = {
        "tmp/lsblk.json": json.dumps(lsblk),
        "config.json": '{"grown_defect_baseline": {"S2": 4}}',
        **smart(
            tmp_path,
            "sda",
            0,
            {"serial_number": "S1", "smart_status": {"passed": False}},
        ),
        **smart(
            tmp_path,
            "sdb",
            0,
            {
                "serial_number": "S2",
                "smart_status": {"passed": True},
                "scsi_grown_defect_list": 4,
                "scsi_self_test_0": {},
            },
        ),
        **smart(tmp_path, "sdc", 3, {}),
    }
    state: dict[str, Any] = collect(tmp_path, files)[0]
    assert [d["device"] for d in state["drives"]] == ["sda", "sdb", "sdc"]
    assert state["drives"][0]["holds"] == ["/"]
    assert state["drives"][1]["grown_defect_baseline"] == 4
    assert state["alarms"] == ["sda: SMART health FAILED"]
    assert state["info"] == []
    assert state["drives"][2]["standby"] is True


def test_sleeping_drive_retains_last_read_without_rechecking(tmp_path: Path) -> None:
    capture = {
        "tmp/smart_sda.diskseq-before": "42",
        "tmp/smart_sda.diskseq-after": "42",
    }
    report = {
        "serial_number": "S1",
        "smart_status": {"passed": False},
        "temperature": {"current": 40},
        "power_on_time": {"hours": 250},
        "power_mode": {"ata_value": 255, "name": "ACTIVE or IDLE"},
        "ata_smart_attributes": {
            "table": [
                {"id": 4, "name": "Start_Stop_Count", "raw": {"value": 10}},
                {"id": 12, "name": "Power_Cycle_Count", "raw": {"value": 0}},
                {"id": 193, "name": "Load_Cycle_Count", "raw": {"value": 30}},
            ]
        },
    }
    awake, rc, _ = collect(
        tmp_path,
        {
            **capture,
            "tmp/smart_sda.read-at": "1000",
            **smart(tmp_path, "sda", 0, report),
        },
    )
    assert rc == 0
    first = awake["drives"][0]
    assert (
        first["start_stop_count"],
        first["power_cycle_count"],
        first["load_cycle_count"],
    ) == (10, 0, 30)
    assert first["power_mode"] == "ACTIVE or IDLE"
    for stamp in (2000, 3000):
        asleep, rc, _ = collect(
            tmp_path,
            {
                **capture,
                "tmp/capture-start": str(stamp),
                **smart(tmp_path, "sda", 3, {"power_mode": {"name": "STANDBY"}}),
            },
        )
        assert rc == 0
        d = asleep["drives"][0]
        assert d["standby"] and d["smart_retained"] and d["passed"] is False
        assert d["smart_observed_at"] == 1000 and d["power_on_hours"] == 250
        assert d["start_stop_count"] == 10 and d["self_tests"] == first["self_tests"]
        assert d["temperature_c"] is None and d["power_mode"] == "STANDBY"
        assert not any(key.startswith("smart/") for key in asleep["checked"])
        assert not asleep["alarm_items"] and "sda: standby" not in asleep["info"]
    report["smart_status"]["passed"] = True
    report["ata_smart_attributes"]["table"][0]["raw"]["value"] = 11
    recovered = collect(
        tmp_path,
        {
            **capture,
            "tmp/smart_sda.read-at": "4000",
            **smart(tmp_path, "sda", 0, report),
        },
    )[0]["drives"][0]
    assert recovered["passed"] and not recovered["smart_retained"]
    assert (
        recovered["smart_observed_at"] == 4000 and recovered["start_stop_count"] == 11
    )


@pytest.mark.parametrize(
    "boot,before,after",
    [
        ("boot-2", "42", "42"),
        ("", "42", "42"),
        ("boot-1", "43", "43"),
        ("boot-1", "42", "43"),
        ("boot-1", "", ""),
        ("boot-1", "bad", "bad"),
    ],
)
def test_sleeping_drive_never_inherits_another_instance(
    tmp_path: Path, boot: str, before: str, after: str
) -> None:
    previous = {
        "boot_id": "boot-1",
        "drives": [
            {
                "device": "sda",
                "diskseq": 42,
                "smart_observed_at": 1000,
                "passed": False,
                "serial": "OLD",
            }
        ],
    }
    state = collect(
        tmp_path,
        {
            "out/state.json": json.dumps(previous),
            "boot_id": boot,
            "tmp/smart_sda.diskseq-before": before,
            "tmp/smart_sda.diskseq-after": after,
            **smart(tmp_path, "sda", 3, {}),
        },
    )[0]
    drive = state["drives"][0]
    assert drive["standby"] and not drive["smart_retained"]
    assert (
        "serial" not in drive
        and "passed" not in drive
        and "smart_observed_at" not in drive
    )


def test_spin_counters_do_not_invent_meanings_or_values(tmp_path: Path) -> None:
    report = {
        "smart_status": {"passed": True},
        "ata_smart_attributes": {
            "table": [
                {"id": 4, "name": "Start_Stop_Count", "raw": {"value": -1}},
                {"id": 12, "name": "Power_Cycle_Count", "raw": {"value": True}},
                {"id": 193, "name": "Dynamic_Remaps", "raw": {"value": 300}},
            ]
        },
    }
    state = collect(tmp_path, smart(tmp_path, "sda", 0, report))[0]
    assert not any(
        key in state["drives"][0]
        for key in ("start_stop_count", "power_cycle_count", "load_cycle_count")
    )
    assert not any("cycle" in key or "stop" in key for key in state["checked"])
    assert state["alarm_items"] == []


def test_md_degraded(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path,
        {
            "block/md0/md/degraded": "1\n",
            "block/md0/md/sync_action": "idle\n",
            "block/md0/md/array_state": "clean\n",
            "block/md0/md/dev-sda1/state": "in_sync\n",
        },
    )[0]
    assert state["md"][0]["members"] == [
        {"name": "sda1", "state": ["in_sync"], "errors": None}
    ]
    assert state["alarms"] == ["md0: DEGRADED (1 missing)"]


def test_backup_late_and_never_fired(tmp_path: Path) -> None:
    late: str = str(int(time.time()) - 40 * 3600)
    state: dict[str, Any] = collect(
        tmp_path,
        {"tmp/backup-timer.name": "b.timer\n", "tmp/backup-timer.txt": late},
    )[0]
    assert state["backup"]["timer"] == "b.timer"
    assert state["alarms"] == ["backup: last trigger 40h ago"]
    never: dict[str, str | None] = {
        "tmp/backup-timer.name": "b.timer\n",
        "tmp/backup-timer.txt": "",
    }
    # Up for an hour: only a Persistent=true timer would know its last trigger.
    state = collect(tmp_path / "new", never)[0]
    assert state["alarms"] == []
    assert state["info"] == ["backup: b.timer has no trigger since first observation"]
    state = collect(tmp_path / "old", {**never, "uptime": "180000.0 1.0\n"})[0]
    assert state["alarms"] == [], (
        "installation on an old host starts its own grace period"
    )


def test_missing_sensors_snapshot(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(tmp_path, {"out/sensors.json": None})[0]
    assert state["alarms"] == [
        "collector: no sensors snapshot (horatio-sensors.timer never ran?)"
    ]


def test_failed_units_and_journal_errors(tmp_path: Path) -> None:
    journal: str = (
        "2026-11-17T19:57:38+0000 host chassis-fans[1]: service exit signal\n"
        "2026-11-17T19:58:00+0000 host sudo[2]:   alice : a password is required\n"
    )
    state: dict[str, Any] = collect(
        tmp_path,
        {
            "tmp/failed.txt": "x.service loaded failed failed X\n",
            "tmp/journal-err.txt": journal,
        },
    )[0]
    assert state["failed_units"] == ["x.service"]
    assert state["alarms"] == [
        "unit failed: x.service",
        "journal: chassis-fans: service exit signal (1 in 24h, at 2026-11-17 19:57)",
    ]
    assert state["journal_errors"] == {
        "hours": 24,
        "count": 1,
        "complete": True,
        "distinct": ["service exit signal"],
        "distinct_count": 1,
        "distinct_truncated": False,
    }


def test_journal_sudo_lines_drop_the_command(tmp_path: Path) -> None:
    fields: str = " ; TTY=pts/0 ; PWD=/home/alice ; USER=root ; COMMAND=/usr/bin/"
    journal: str = (
        journal_line(
            "24T01:00:00",
            "sudo[2]",
            "  alice : 3 incorrect password attempts" + fields + "mysql -phunter2",
        )
        + journal_line(
            "24T02:00:00",
            "sudo[3]",
            "  alice : 2 incorrect password attempts" + fields + "mysql -psecret",
        )
        + journal_line(
            "24T03:00:00", "sudo[4]", "     bob : user NOT in sudoers" + fields + "id"
        )
        # Only sudo's own lines are cut.
        + journal_line("24T04:00:00", "app[5]", "a ; b")
    )
    state: dict[str, Any] = collect(tmp_path, {"tmp/journal-err.txt": journal})[0]
    assert state["alarms"] == [
        "journal: sudo: alice : 2 incorrect password attempts"
        " (2 in 24h, first 2026-11-24 01:00, last 2026-11-24 02:00)",
        "journal: sudo: bob : user NOT in sudoers (1 in 24h, at 2026-11-24 03:00)",
        "journal: app: a ; b (1 in 24h, at 2026-11-24 04:00)",
    ]
    assert state["journal_errors"]["distinct"] == [
        "a ; b",
        "alice : 2 incorrect password attempts",
        "alice : 3 incorrect password attempts",
        "bob : user NOT in sudoers",
    ]
    assert "hunter2" not in json.dumps(state) and "COMMAND" not in json.dumps(state)


def test_err_sidecars_alarm_except_empty_sel(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path,
        {"tmp/sel.err": "SEL has no entries\n", "tmp/lsblk.err": "exit 124\n"},
    )[0]
    assert state["alarms"] == ["collector: lsblk: exit 124"]


# ---- one crashing section costs only itself -----------------------------------


def test_unconverted_backup_date_crashes_only_the_backup_section(
    tmp_path: Path,
) -> None:
    # 2026-11-17 on host: systemd 255's date reached int() and no state.json
    # was written for hours, hiding every other alarm with it.
    state: dict[str, Any]
    rc: int
    err: str
    state, rc, err = collect(
        tmp_path,
        {
            "tmp/backup-timer.name": "b.timer\n",
            "tmp/backup-timer.txt": "Tue 2026-11-17 03:10:05 UTC\n",
            "tmp/failed.txt": "x.service loaded failed failed X\n",
        },
    )
    assert rc == 1
    assert "Traceback" in err
    assert state["alarms"] == [
        "collector: backup crashed: ValueError: invalid literal for int() with base 10: 'Tue 2026-11-17 03:10:05 UTC'",
        "unit failed: x.service",
    ]
    assert "backup" not in state
    assert state["failed_units"] == ["x.service"]


def test_impossible_sel_date_crashes_only_the_sel_sections(tmp_path: Path) -> None:
    state: dict[str, Any]
    rc: int
    state, rc, _ = collect(
        tmp_path,
        {
            "tmp/sel.txt": "  1d | 13/45/24 | 03:04:05 UTC | Fan #0x30 | failed | Asserted\n",
            "tmp/failed.txt": "x.service loaded failed failed X\n",
        },
    )
    assert rc == 1
    assert [a.split(": ")[:2] for a in state["alarms"]] == [
        ["collector", "sel_hardware crashed"],
        ["unit failed", "x.service"],
    ]
    assert state["sel_memory"]["count"] == 0


def test_malformed_config_crashes_only_what_needs_it(tmp_path: Path) -> None:
    state: dict[str, Any]
    rc: int
    state, rc, _ = collect(
        tmp_path,
        {
            "config.json": "{not json",
            **smart(
                tmp_path,
                "sda",
                0,
                {
                    "serial_number": "S1",
                    "smart_status": {"passed": True},
                    "scsi_grown_defect_list": 0,
                },
            ),
            "edac/mc0/dimm0/dimm_label": "DIMM#0\n",
            "edac/mc0/dimm0/dimm_ue_count": "1\n",
        },
    )
    assert rc == 1
    assert [a.split(": ")[:2] for a in state["alarms"]] == [
        ["collector", "load_config crashed"],
        ["ECC DIMM#0", "1 uncorrectable errors since boot"],
        ["collector", "smart crashed"],
    ]
    assert [(d["device"], "error" in d) for d in state["drives"]] == [("sda", True)]
    assert state["edac"]["ue_total"] == 1


def test_a_drive_that_crashes_the_check_costs_only_itself(tmp_path: Path) -> None:
    ok: dict[str, Any] = {"serial_number": "S", "smart_status": {"passed": True}}
    state: dict[str, Any]
    rc: int
    state, rc, _ = collect(
        tmp_path,
        {
            **smart(tmp_path, "sda", 0, ok),
            **smart(
                tmp_path, "sdb", 0, {**ok, "ata_smart_attributes": {"table": [None]}}
            ),
            **smart(tmp_path, "sdc", 0, {**ok, "smart_status": {"passed": False}}),
        },
    )
    assert rc == 1
    assert [(d["device"], "error" in d) for d in state["drives"]] == [
        ("sda", False),
        ("sdb", True),
        ("sdc", False),
    ]
    assert [a.split(": ")[:3] for a in state["alarms"]] == [
        ["collector", "smart crashed", "sdb"],
        ["sdc", "SMART health FAILED"],
    ]


# ---- identity: a stable key per alarm, and what was really checked -----------


def test_each_alarm_has_a_stable_key_and_counters_a_value(tmp_path: Path) -> None:
    state: dict[str, Any] = collect(
        tmp_path,
        {
            "tmp/failed.txt": "x.service loaded failed failed X\n" * 2,
            "tmp/lsblk.err": "exit 124\n",
            "edac/mc0/dimm0/dimm_label": "DIMM#0\n",
            "edac/mc0/dimm0/dimm_ue_count": "2\n",
            **smart(
                tmp_path,
                "sda",
                0,
                {"serial_number": "S1", "smart_status": {"passed": False}},
            ),
        },
    )[0]
    assert (state["schema"], state["boot_id"]) == (1, "boot-1")
    assert state["alarm_items"] == [
        {
            "key": "ecc/dimm/mc0/dimm0/uncorrectable",
            "text": "ECC DIMM#0: 2 uncorrectable errors since boot",
            "value": 2,
        },
        {"key": "smart/S1/health", "text": "sda: SMART health FAILED"},
        {"key": "unit/x.service", "text": "unit failed: x.service"},
        # The same key twice in one run stays unique.
        {"key": "unit/x.service#2", "text": "unit failed: x.service"},
        {"key": "capture/lsblk", "text": "collector: lsblk: exit 124"},
    ]


def test_a_drive_keeps_its_key_when_its_letter_moves(tmp_path: Path) -> None:
    report: dict[str, Any] = {"serial_number": "S1", "smart_status": {"passed": False}}
    first: dict[str, Any] = collect(
        tmp_path / "a", {**smart(tmp_path, "sda", 0, report)}
    )[0]
    second: dict[str, Any] = collect(
        tmp_path / "b", {**smart(tmp_path, "sdb", 0, report)}
    )[0]
    assert keys(first) == keys(second) == ["smart/S1/health"]
    assert (first["alarms"], second["alarms"]) == (
        ["sda: SMART health FAILED"],
        ["sdb: SMART health FAILED"],
    )


def test_only_what_was_really_evaluated_is_checked(tmp_path: Path) -> None:
    ok: dict[str, Any] = {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "ata_smart_self_test_log": {"standard": {"count": 0}},
    }
    quiet: dict[str, Any] = collect(
        tmp_path / "quiet", {**smart(tmp_path, "sda", 0, ok)}
    )[0]
    key: str
    for key in (
        "sel/memory",
        "sel/hardware",
        "ecc/dimm/mc0/dimm0/correctable",
        "smart/S1/health",
        "smart/S1/selftest",
        "smart/dev:sda/unreadable",
        "smart/dev:sda/crash",
        "backup/overdue",
        "unit/x.service",
        "journal",
        "capture/sel",
        "collector/backup",
        "smart-tools",
    ):
        assert covered(quiet, key), key

    # A drive left asleep, a BMC that timed out, a missing BMC, a section that
    # crashed: none of them proves an earlier alarm is gone.
    state: dict[str, Any] = collect(
        tmp_path / "partial",
        {
            **smart(tmp_path, "sda", 0, ok),
            **smart(tmp_path, "sdc", 3, {}),
            "tmp/sel.err": "exit 124\n",
            "tmp/backup-timer.name": "b.timer\n",
            "tmp/backup-timer.txt": "Tue 2026-11-17 03:10:05 UTC\n",
            "tmp/journal-err.err": "exit 1\n",
        },
    )[0]
    assert covered(state, "smart/S1/health")
    for key in (
        "smart/dev:sdc/unreadable",
        "sel/memory",
        "sel/hardware",
        "backup/overdue",
        "collector/backup",
        "journal",
    ):
        assert not covered(state, key), key
    no_bmc: dict[str, Any] = collect(tmp_path / "no-bmc", {"tmp/no-bmc": ""})[0]
    assert not covered(no_bmc, "sel/memory")
    # An uncorrectable count hides the correctable rule; a resync hides mismatch_cnt.
    hidden: dict[str, Any] = collect(
        tmp_path / "hidden",
        {
            "edac/mc0/dimm0/dimm_label": "DIMM#0\n",
            "edac/mc0/dimm0/dimm_ue_count": "1\n",
            "block/md0/md/sync_action": "resync\n",
            "block/md0/md/mismatch_cnt": "8\n",
        },
    )[0]
    assert covered(hidden, "ecc/dimm/mc0/dimm0/uncorrectable") and not covered(
        hidden, "ecc/correctable"
    )
    assert not covered(hidden, "md/md0/degraded") and not covered(
        hidden, "md/md0/mismatch"
    )


# ---- how the previous boot ended ----------------------------------------------


def test_boot_record_says_how_the_previous_boot_ended(tmp_path: Path) -> None:
    # A power cut: the previous boot's journal stops mid-sentence.
    state: dict[str, Any] = collect(
        tmp_path / "cut",
        {
            "boot_id": "boot-2\n",
            "tmp/prev-boot.txt": (
                "2026-11-24T01:21:24+00:00 host tailscaled[2068]: open-conn-track: timeout\n"
                "2026-11-24T01:21:26+00:00 host tailscaled[2068]: wg: handshake failed\n"
            ),
            "tmp/prev-boot-kernel.txt": "Linux version 6.8.0-147-generic (buildd@x) (gcc)\n",
        },
    )[0]
    assert state["boot"]["id"] == state["boot_id"] == "boot-2"
    assert state["boot"]["previous"] == {
        "clean": False,
        "ended": "2026-11-24T01:21:26+00:00",
        "kernel": "6.8.0-147-generic",
    }
    assert state["info"] == [
        "boot: the previous boot ended without a shutdown, last log line 2026-11-24T01:21:26+00:00"
    ]


def test_previous_boot_clean_old_or_unknown(tmp_path: Path) -> None:
    clean: str = (
        "2026-10-22T03:19:17+00:00 host systemd-shutdown[1]: Sending SIGTERM to remaining processes...\n"
        "2026-10-22T03:19:17+00:00 host systemd-journald[2875594]: Journal stopped\n"
    )
    state: dict[str, Any] = collect(tmp_path / "clean", {"tmp/prev-boot.txt": clean})[0]
    assert state["boot"]["previous"] == {
        "clean": True,
        "ended": "2026-10-22T03:19:17+00:00",
        "kernel": None,
    }
    assert state["info"] == []
    # Unclean, but the box has been up for more than a day: no longer worth a note.
    state = collect(
        tmp_path / "old",
        {
            "tmp/prev-boot.txt": "2026-11-24T01:21:26+00:00 host x[1]: last words\n",
            "uptime": "90000.0 1.0\n",
        },
    )[0]
    assert (state["boot"]["previous"]["clean"], state["info"]) == (False, [])
    # A journal that holds only this boot.
    assert collect(tmp_path / "none")[0]["boot"]["previous"] is None


# ---- journal: one alarm per message; drives: one per attribute, with a baseline ----


def journal_line(when: str, unit: str, message: str) -> str:
    return f"2026-11-{when}+00:00 host {unit}: {message}\n"


def test_journal_gives_each_distinct_message_its_own_alarm(tmp_path: Path) -> None:
    failsafe: str = (
        "chassis-fans: failsafe, requesting 100 %: ipmitool timed out after {} s"
    )
    journal: str = (
        journal_line("23T15:28:18", "chassis-fans[1275534]", failsafe.format(10))
        + journal_line(
            "24T01:24:03",
            "kernel",
            "NVRM: loading NVIDIA UNIX x86_64 Kernel Module  580.196.07",
        )
        + journal_line(
            "24T01:24:03",
            "kernel",
            "ACPI Error: AE_NOT_EXIST, Returned by Handler for [IPMI]",
        )
        # The same message from another process, with another number in it.
        + journal_line("24T03:00:00", "chassis-fans[2190]", failsafe.format(12))
        + "    a continuation line\n"
    )
    state: dict[str, Any] = collect(tmp_path, {"tmp/journal-err.txt": journal})[0]
    assert state["alarms"] == [
        "journal: chassis-fans: failsafe, requesting 100 %: ipmitool timed out after 12 s (2 in 24h, first 2026-11-23 15:28, last 2026-11-24 03:00)",
        "journal: kernel: NVRM: loading NVIDIA UNIX x86_64 Kernel Module  580.196.07 (1 in 24h, at 2026-11-24 01:24)",
    ]
    assert all(k.startswith("journal/") and len(k) == 16 for k in keys(state))
    assert covered(state, keys(state)[0])
    assert state["journal_errors"]["count"] == 3

    # What is noise on this box only is ignored from the config; a pattern that
    # does not compile is skipped and said so, and the section still runs.
    ignoring: dict[str, Any] = collect(
        tmp_path / "ignore",
        {
            "tmp/journal-err.txt": journal,
            "config.json": json.dumps(
                {"journal_ignore": ["NVRM: loading NVIDIA", "(unclosed"]}
            ),
        },
    )[0]
    assert keys(ignoring) == keys(state)[:1]
    assert ignoring["info"] == [
        "journal_ignore: skipped '(unclosed': missing ), unterminated subpattern at position 0"
    ]
    # The key does not depend on what else is in the journal that day.
    assert (
        keys(
            collect(
                tmp_path / "one", {"tmp/journal-err.txt": journal.splitlines(True)[0]}
            )[0]
        )
        == keys(state)[:1]
    )


def test_journal_ignores_only_login_missing_lastlog_module(tmp_path: Path) -> None:
    module = "pam_lastlog.so"
    library = "/usr/lib/x86_64-linux-gnu/security/" + module
    missing = "cannot open shared object file: No such file or directory"
    journal = ""
    for reference, resolved in (
        (module, library),
        (library, library),
        (module, "/lib/security/" + module),
    ):
        for message in (
            f"PAM unable to dlopen({reference}): {resolved}: {missing}",
            f"PAM adding faulty module: {reference}",
        ):
            journal += journal_line("24T01:00:00", "login[123]", message)
    # The removed module warning is not a blanket exemption for login/PAM:
    # other services, dependencies, modules and load/authentication failures stay.
    retained = [
        ("sshd[123]", f"PAM unable to dlopen({module}): {library}: {missing}"),
        ("login[123]", "PAM adding faulty module: pam_lastlog2.so"),
        ("login[123]", "PAM adding faulty module: pam_lastlog.so.backup"),
        ("login[123]", f"PAM unable to dlopen({module}): {library}: Permission denied"),
        ("login[123]", f"PAM unable to dlopen({module}): libdependency.so: {missing}"),
        (
            "login[123]",
            f"PAM unable to dlopen({module}): {library}: wrong ELF class: ELFCLASS32",
        ),
        ("login[123]", "pam_unix(login:auth): authentication failure"),
        ("login[123]", "User reported: PAM adding faulty module: pam_lastlog.so"),
    ]
    for unit, message in retained:
        journal += journal_line("24T01:01:00", unit, message)
    state = collect(tmp_path, {"tmp/journal-err.txt": journal})[0]
    assert state["journal_errors"]["count"] == len(retained)
    assert set(state["journal_errors"]["distinct"]) == {
        message for _, message in retained
    }
    assert len(state["alarms"]) == len(retained)


def test_journal_transport_bound_preserves_overflow_identity(tmp_path: Path) -> None:
    journal: str = "".join(
        journal_line(
            "24T01:00:00", "app[1]", f"error {chr(97 + n // 26)}{chr(97 + n % 26)}"
        )
        for n in range(131)
    )
    state: dict[str, Any] = collect(tmp_path, {"tmp/journal-err.txt": journal})[0]
    assert len(state["alarms"]) == 129
    assert state["alarms"][0].startswith("journal: app: error aa (1 in 24h")
    assert state["alarms"][-1] == "journal: 3 more distinct error-level messages in 24h"
    assert keys(state)[-1] == "journal-more"
    # The three that are not printed are still there, and say so by key: a reader
    # that knew one of them must not take it for gone. Anything else under
    # journal/ that is absent really is gone.
    assert len(state["alarm_hidden"]) == 3
    assert all(
        k.startswith("journal/") and k not in keys(state) for k in state["alarm_hidden"]
    )
    assert covered(state, keys(state)[0]) and covered(state, "journal-more")
    fewer: dict[str, Any] = collect(tmp_path, {"tmp/journal-err.txt": journal[:200]})[0]
    assert fewer["alarm_hidden"] == [] and "journal-more" not in keys(fewer)
    # The journal could not be read: nothing about it is known, the count included.
    failed: dict[str, Any] = collect(
        tmp_path, {"tmp/journal-err.txt": "", "tmp/journal-err.err": "exit 1\n"}
    )[0]
    assert not covered(failed, keys(state)[0]) and not covered(failed, "journal-more")


def test_journal_aging_can_hide_then_restore_existing_evidence(tmp_path: Path) -> None:
    oldest = journal_line("23T00:00:00.000001", "app[1]", "error a")
    others = [
        journal_line(
            f"23T00:{n // 60:02d}:{n % 60:02d}.000001",
            "app[1]",
            f"error {chr(97 + n // 26)}{chr(97 + n % 26)}",
        )
        for n in range(128)
    ]
    newest = journal_line("23T00:09:00.000001", "app[1]", "error a")
    # Captures span successive 24-hour windows: first A's oldest line ages
    # out, moving A behind 128 other groups; then B ages out, revealing A.
    captures = [
        oldest + "".join(others) + newest,
        "".join(others) + newest,
        "".join(others[1:]) + newest,
    ]
    first, hidden, returned = [
        collect(tmp_path / str(n), {"tmp/journal-err.txt": capture})[0]
        for n, capture in enumerate(captures)
    ]
    original = next(
        item for item in first["alarm_items"] if "error a (" in item["text"]
    )
    key = original["key"]
    assert len(original["evidence"]) == 2
    assert key in hidden["alarm_hidden"] and key not in keys(hidden)
    current = next(item for item in returned["alarm_items"] if item["key"] == key)
    assert key not in returned["alarm_hidden"]
    assert len(current["evidence"]) == 1
    assert set(current["evidence"]) < set(original["evidence"])


def ata(reallocated: int, pending: int = 0) -> dict[str, Any]:
    return {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "ata_smart_attributes": {
            "table": [
                {"id": 5, "raw": {"value": reallocated}},
                {"id": 197, "raw": {"value": pending}},
                {"id": 199, "raw": {"value": 4}},
            ]
        },
    }


def test_each_ata_attribute_is_its_own_alarm_with_its_own_baseline(
    tmp_path: Path,
) -> None:
    state: dict[str, Any] = collect(tmp_path, {**smart(tmp_path, "sde", 0, ata(8, 2))})[
        0
    ]
    assert state["alarm_items"] == [
        {"key": "smart/S1/reallocated", "text": "sde: reallocated=8", "value": 8},
        {"key": "smart/S1/pending", "text": "sde: pending=2", "value": 2},
    ]
    assert state["drives"][0]["attrs"] == {
        "reallocated": 8,
        "pending": 2,
        "udma_crc": 4,
    }

    def with_baseline(report: dict[str, Any], baseline: Any) -> dict[str, Any]:
        return collect(
            tmp_path,
            {
                **smart(tmp_path, "sde", 0, report),
                "config.json": json.dumps({"smart_baseline": baseline}),
            },
        )[0]

    # Eight remapped sectors accepted for this drive: quiet.
    state = with_baseline(ata(8), {"S1": {"reallocated": 8}})
    assert state["alarms"] == []
    assert state["drives"][0]["attrs_baseline"] == {"reallocated": 8}
    # One more, and it is back, saying what it is measured against.
    state = with_baseline(ata(9), {"S1": {"reallocated": 8}})
    assert state["alarms"] == ["sde: reallocated=9 (baseline 8)"]
    # A baseline for another drive, or one that is not a number, accepts nothing.
    assert with_baseline(ata(8), {"S2": {"reallocated": 8}})["alarms"] == [
        "sde: reallocated=8"
    ]
    assert with_baseline(ata(8), {"S1": {"reallocated": "8"}})["alarms"] == [
        "sde: reallocated=8"
    ]
    assert with_baseline(ata(8), {"S1": 8})["alarms"] == ["sde: reallocated=8"]


def test_a_drive_is_checked_only_for_what_its_report_contained(tmp_path: Path) -> None:
    # The drive answered with its health but, this once, not its attribute table
    # (an optional SMART command failed): the reallocated-sectors alarm from the
    # run before is not known to be gone.
    partial: dict[str, Any] = {"serial_number": "S1", "smart_status": {"passed": True}}
    state: dict[str, Any] = collect(tmp_path, {**smart(tmp_path, "sde", 4, partial)})[0]
    assert state["alarms"] == []
    assert covered(state, "smart/S1/health")
    for key in (
        "smart/S1/selftest",
        "smart/S1/reallocated",
        "smart/S1/pending",
        "smart/S1/grown_defects",
    ):
        assert not covered(state, key), key
    full: dict[str, Any] = collect(tmp_path, {**smart(tmp_path, "sde", 0, ata(8))})[0]
    assert covered(full, "smart/S1/reallocated") and covered(full, "smart/S1/pending")
    # A SAS drive is checked for its defect list, an NVMe one for its health log.
    sas: dict[str, Any] = collect(
        tmp_path / "sas",
        {**smart(tmp_path, "sdb", 0, {**partial, "scsi_grown_defect_list": 0})},
    )[0]
    assert covered(sas, "smart/S1/grown_defects") and not covered(
        sas, "smart/S1/media_errors"
    )
    nvme: dict[str, Any] = collect(
        tmp_path / "nvme",
        {
            **smart(
                tmp_path,
                "nvme0n1",
                0,
                {**partial, "nvme_smart_health_information_log": {"media_errors": 0}},
            )
        },
    )[0]
    assert covered(nvme, "smart/S1/media_errors") and not covered(
        nvme, "smart/S1/reallocated"
    )


def test_a_drive_that_crashes_the_check_is_keyed_and_cleared_by_its_letter(
    tmp_path: Path,
) -> None:
    ok: dict[str, Any] = {"serial_number": "S", "smart_status": {"passed": True}}
    state: dict[str, Any] = collect(
        tmp_path,
        {
            **smart(tmp_path, "sda", 0, ok),
            **smart(
                tmp_path, "sdb", 0, {**ok, "ata_smart_attributes": {"table": [None]}}
            ),
        },
    )[0]
    assert keys(state) == ["smart/dev:sdb/crash"]
    # sda answered, sdb did not: only sda's earlier crash may count as gone.
    assert covered(state, "smart/dev:sda/crash") and not covered(
        state, "smart/dev:sdb/crash"
    )


def test_a_baseline_of_the_wrong_type_accepts_nothing_and_crashes_nothing(
    tmp_path: Path,
) -> None:
    bad: Any
    for bad in (None, [], "x", 8):
        state: dict[str, Any]
        rc: int
        state, rc, _ = collect(
            tmp_path,
            {
                **smart(tmp_path, "sde", 0, ata(8)),
                "config.json": json.dumps({"smart_baseline": bad}),
            },
        )
        assert (rc, state["alarms"]) == (0, ["sde: reallocated=8"]), bad


@pytest.mark.parametrize(
    ("current", "logged", "expected"),
    [
        (249, 0, True),
        (249, None, True),
        (0, 249, False),
        (None, 249, True),
        (None, 0, False),
        ("unreadable", 0, False),
    ],
)
def test_ata_current_test_progress(
    tmp_path: Path, current: Any, logged: int | None, expected: bool
) -> None:
    report = {
        "serial_number": "ATA1",
        "smart_status": {"passed": True},
        "ata_smart_self_test_log": {
            "standard": {
                "count": 1,
                "table": [
                    {
                        "type": {"value": 2},
                        "status": {"value": logged},
                        "lifetime_hours": 10,
                    },
                ],
            }
        },
    }
    if current is not None:
        report["ata_smart_data"] = {"self_test": {"status": {"value": current}}}
    if logged is None:
        del report["ata_smart_self_test_log"]
    state, rc, error = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})
    assert rc == 0, error
    assert state["drives"][0]["self_tests"]["in_progress"] is expected


def test_selftest_age_preserves_last_successful_long(tmp_path: Path) -> None:
    report = {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 1000},
        "ata_smart_self_test_log": {
            "standard": {
                "count": 3,
                "table": [
                    {
                        "type": {"value": 2},
                        "status": {"value": 16},
                        "lifetime_hours": 990,
                    },
                    {
                        "type": {"value": 1},
                        "status": {"value": 0},
                        "lifetime_hours": 980,
                    },
                    {
                        "type": {"value": 2},
                        "status": {"value": 0},
                        "lifetime_hours": 700,
                    },
                ],
            }
        },
    }
    state = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})[0]
    test = state["drives"][0]["self_tests"]
    assert test["last_long"]["result"] == "aborted"
    assert test["last_successful_long"]["lifetime_hours"] == 700
    assert test["age_powered_hours"] == 300 and test["overdue"]
    assert test["completed_at"] is None
    assert "smart/S1/long-test-overdue" in keys(state)
    override = collect(
        tmp_path / "override",
        {
            **smart(tmp_path, "sda", 0, report),
            "config.json": '{"smart_selftests":{"drives":{"S1":14}}}',
        },
    )[0]
    assert not override["drives"][0]["self_tests"]["overdue"]
    # ATA logs keep the low 16 bits of the hours: 700 at 70000 hours is 66236.
    report["power_on_time"]["hours"] = 70000
    wrapped = collect(tmp_path / "wrapped", {**smart(tmp_path, "sda", 0, report)})[0]
    assert wrapped["drives"][0]["self_tests"]["age_powered_hours"] == 3764
    assert covered(wrapped, "smart/S1/long-test-overdue")
    # A logged 65535 may be a saturated counter: the age is unknown, and says so.
    report["ata_smart_self_test_log"]["standard"]["table"][2]["lifetime_hours"] = 65535
    stuck = collect(tmp_path / "stuck", {**smart(tmp_path, "sda", 0, report)})[0]
    assert stuck["drives"][0]["self_tests"]["age_powered_hours"] is None
    assert not covered(stuck, "smart/S1/long-test-overdue")
    assert (
        "sda: self-test log hours stop at 65535; long-test age unknown" in stuck["info"]
    )


def test_nvme_failure_without_exit_bit_and_unreadable_scsi(tmp_path: Path) -> None:
    report = {
        "serial_number": "N1",
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 300},
        "nvme_self_test_log": {
            "current_self_test_operation": {"value": 0},
            "table": [
                {
                    "self_test_code": {"value": 2},
                    "self_test_result": {"value": 7},
                    "power_on_hours": 290,
                },
                {
                    "self_test_code": {"value": 2},
                    "self_test_result": {"value": 0},
                    "power_on_hours": 280,
                },
            ],
        },
    }
    state = collect(tmp_path / "nvme", {**smart(tmp_path, "nvme0n1", 0, report)})[0]
    assert "smart/N1/selftest" in keys(state)
    assert state["drives"][0]["self_tests"]["age_powered_hours"] == 20
    report["nvme_self_test_log"]["table"][0]["self_test_result"] = {}
    state = collect(
        tmp_path / "nvme-partial", {**smart(tmp_path, "nvme0n1", 0, report)}
    )[0]
    assert not covered(state, "smart/N1/selftest")
    assert not covered(state, "smart/N1/long-test-overdue")
    assert state["drives"][0]["self_tests"]["status"] == "unavailable"
    scsi = {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "scsi_grown_defect_list": 0,
    }
    state = collect(tmp_path / "scsi", {**smart(tmp_path, "sda", 0, scsi)})[0]
    assert not covered(state, "smart/S1/selftest")
    assert not state["drives"][0]["self_tests"]["empty"]
    scsi.update(
        power_on_time={"hours": 100},
        scsi_self_test_0={
            "code": {"value": 2},
            "result": {"value": 0},
            "power_on_time": {"hours": 80},
        },
    )
    state = collect(tmp_path / "scsi-valid", {**smart(tmp_path, "sda", 0, scsi)})[0]
    assert state["drives"][0]["self_tests"]["age_powered_hours"] == 20
    # SCSI logs saturate at 65535 instead of wrapping: a smaller value is exact.
    scsi.update(
        power_on_time={"hours": 66000},
        scsi_self_test_0={
            "code": {"value": 2},
            "result": {"value": 0},
            "power_on_time": {"hours": 65400},
        },
    )
    state = collect(tmp_path / "scsi-past", {**smart(tmp_path, "sda", 0, scsi)})[0]
    assert state["drives"][0]["self_tests"]["age_powered_hours"] == 600


@pytest.mark.parametrize(
    "policy",
    [None, False, 0]
    + [{"max_days": value} for value in (None, False, 0)]
    + [{"drives": {"S1": value}} for value in (None, False, 0)],
)
def test_disabling_overdue_keeps_test_results_and_failures(
    tmp_path: Path, policy: Any
) -> None:
    report = {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 1000},
        "ata_smart_self_test_log": {
            "standard": {
                "count": 2,
                "table": [
                    {
                        "type": {"value": 1},
                        "status": {"value": 80},
                        "lifetime_hours": 990,
                    },
                    {
                        "type": {"value": 2},
                        "status": {"value": 0},
                        "lifetime_hours": 700,
                    },
                ],
            }
        },
    }
    state, _, _ = collect(
        tmp_path,
        {
            **smart(tmp_path, "sda", 128, report),
            "config.json": json.dumps({"smart_selftests": policy}),
        },
    )
    tests = state["drives"][0]["self_tests"]
    assert tests["latest"]["result"] == "failed"
    assert tests["last_successful_long"]["lifetime_hours"] == 700
    assert tests["age_powered_hours"] == 300
    assert tests["max_days"] is None and tests["overdue"] is False
    assert keys(state) == ["smart/S1/selftest"]
    assert covered(state, "smart/S1/long-test-overdue")


def test_disabled_overdue_is_checked_even_without_a_readable_test_log(
    tmp_path: Path,
) -> None:
    report = {"serial_number": "S1", "smart_status": {"passed": True}}
    state = collect(
        tmp_path,
        {
            **smart(tmp_path, "sda", 4, report),
            "config.json": '{"smart_selftests":false}',
        },
    )[0]
    assert covered(state, "smart/S1/long-test-overdue")
    assert not covered(state, "smart/S1/selftest")
    tests = state["drives"][0]["self_tests"]
    assert tests["status"] == "unavailable"
    assert tests["age_powered_hours"] is None and tests["overdue"] is False


def test_serial_override_enables_overdue_with_disabled_default(tmp_path: Path) -> None:
    report = {
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 1000},
        "scsi_self_test_0": {
            "code": {"value": 2},
            "result": {"value": 0},
            "power_on_time": {"hours": 600},
        },
    }
    state = collect(
        tmp_path,
        {
            **smart(tmp_path, "sda", 0, {**report, "serial_number": "S1"}),
            **smart(tmp_path, "sdb", 0, {**report, "serial_number": "S2"}),
            "config.json": '{"smart_selftests":{"max_days":null,"drives":{"S1":14}}}',
        },
    )[0]
    assert keys(state) == ["smart/S1/long-test-overdue"]
    tests = {d["serial"]: d["self_tests"] for d in state["drives"]}
    assert tests["S1"]["max_days"] == 14 and tests["S1"]["overdue"]
    assert tests["S2"]["max_days"] is None and tests["S2"]["overdue"] is False


def test_default_limit_leaves_a_day_past_a_weekly_schedule(tmp_path: Path) -> None:
    def ata_long(age: int) -> dict[str, Any]:
        return {
            "serial_number": "S1",
            "smart_status": {"passed": True},
            "power_on_time": {"hours": 1000},
            "ata_smart_self_test_log": {
                "standard": {
                    "count": 1,
                    "table": [
                        {
                            "type": {"value": 2},
                            "status": {"value": 0},
                            "lifetime_hours": 1000 - age,
                        }
                    ],
                }
            },
        }

    # A weekly test that finished an hour later than the week before.
    late = collect(tmp_path / "late", smart(tmp_path, "sda", 0, ata_long(7 * 24 + 1)))[
        0
    ]
    assert late["drives"][0]["self_tests"]["max_days"] == 8
    assert late["alarms"] == []
    assert covered(late, "smart/S1/long-test-overdue")
    missed = collect(
        tmp_path / "missed", smart(tmp_path, "sda", 0, ata_long(8 * 24 + 1))
    )[0]
    assert keys(missed) == ["smart/S1/long-test-overdue"]


def test_short_tests_only_note_that_no_long_test_is_on_record(tmp_path: Path) -> None:
    report = {
        "serial_number": "S1",
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 1000},
        "ata_smart_self_test_log": {
            "standard": {
                "count": 1,
                "table": [
                    {
                        "type": {"value": 1},
                        "status": {"value": 0},
                        "lifetime_hours": 990,
                    }
                ],
            }
        },
    }
    state = collect(tmp_path / "short", smart(tmp_path, "sda", 0, report))[0]
    assert state["alarms"] == []
    assert state["info"] == ["sda: no successful long test on record"]
    assert state["drives"][0]["self_tests"]["age_powered_hours"] is None
    off = collect(
        tmp_path / "off",
        {
            **smart(tmp_path, "sda", 0, report),
            "config.json": '{"smart_selftests": false}',
        },
    )[0]
    assert off["info"] == []
    # An empty log already says so, once.
    report["ata_smart_self_test_log"]["standard"] = {"count": 0}
    empty = collect(tmp_path / "empty", smart(tmp_path, "sda", 0, report))[0]
    assert empty["info"] == ["sda: no self-test on record"]
    # An unreadable log says nothing about which tests ran.
    del report["ata_smart_self_test_log"]
    unread = collect(tmp_path / "unread", smart(tmp_path, "sda", 0, report))[0]
    assert unread["info"] == []


SMART_LOOP: str = SOURCE[
    SOURCE.index("if command -v smartctl > /dev/null; then") : SOURCE.index(
        "\nfi\n", SOURCE.index("if command -v smartctl > /dev/null; then")
    )
    + len("\nfi\n")
]


def test_removable_media_are_not_queried(tmp_path: Path) -> None:
    # Regular files under a fake /dev stand in for the block devices.
    loop: str = SMART_LOOP.replace(
        "/dev/sd* /dev/nvme*n*", '"$FAKE_DEV"/sd* "$FAKE_DEV"/nvme*n*'
    ).replace('[ -b "$dev" ]', '[ -e "$dev" ]')
    assert loop != SMART_LOOP
    dev: Path = tmp_path / "dev"
    block: Path = tmp_path / "block"
    out: Path = tmp_path / "tmp"
    for path in (dev, block, out):
        path.mkdir()
    name: str
    removable: str
    for name, removable in (("sda", "0"), ("sdb", "1"), ("nvme0n1", "0")):
        (dev / name).write_text("")
        (block / name).mkdir()
        (block / name / "removable").write_text(f"{removable}\n")
    (block / "sda" / "diskseq").write_text("42\n")
    (dev / "sda1").write_text("")
    fake_bin: Path = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "smartctl").write_text(
        '#!/bin/bash\n[[ "$1 $2 $3 $4" == "--nocheck=standby,3 --all --log=selftest --json" ]] || exit 99\necho "{}"\n'
    )
    (fake_bin / "smartctl").chmod(0o755)
    subprocess.run(
        [
            "bash",
            "-c",
            'set -uo pipefail\ntmp="$1"\nSMART_TIMEOUT=60\n'
            'bounded_timeout() { shift; "$@"; }\n' + loop,
            "bash",
            str(out),
        ],
        env=dict(
            os.environ,
            PATH=f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            FAKE_DEV=str(dev),
            HEALTH_SYSBLOCK=str(block),
        ),
        check=True,
        capture_output=True,
        timeout=10,
    )
    assert sorted(p.name for p in out.glob("smart_*.rc")) == [
        "smart_nvme0n1.rc",
        "smart_sda.rc",
    ]
    assert [p.name for p in out.glob("removable_*")] == ["removable_sdb"]
    assert (out / "smart_sda.rc").read_text().strip() == "0"
    assert (out / "smart_sda.diskseq-before").read_text().strip() == "42"
    assert (out / "smart_sda.diskseq-after").read_text().strip() == "42"
    assert (out / "smart_nvme0n1.diskseq-before").read_text() == ""
    assert int((out / "smart_sda.read-at").read_text()) > 0


def test_removable_media_get_an_info_note(tmp_path: Path) -> None:
    # A bay that wrongly says removable must not hide a real disk silently.
    state: dict[str, Any] = collect(tmp_path, {"tmp/removable_sdb": ""})[0]
    assert "sdb: removable media, not SMART-checked" in state["info"]
    assert state["alarms"] == []


def test_zfs_member_holds_are_pool_membership(tmp_path: Path) -> None:
    tree = {
        "blockdevices": [
            {
                "name": "sdc",
                "type": "disk",
                "children": [
                    {
                        "name": "sdc1",
                        "type": "part",
                        "fstype": "zfs_member",
                        "label": "tank",
                    },
                    {
                        "name": "sdc2",
                        "type": "part",
                        "fstype": "zfs_member",
                        "label": "tank",
                    },
                ],
            }
        ]
    }
    state = collect(
        tmp_path, {**smart(tmp_path, "sdc", 3, {}), "tmp/lsblk.json": json.dumps(tree)}
    )[0]
    assert state["drives"][0]["holds"] == ["ZFS pool tank"]
    assert state["drives"][0]["zfs_pools"] == ["tank"]


def test_backup_observation_survives_reboot(tmp_path: Path) -> None:
    stamp = int(time.time())
    files: dict[str, str | None] = {
        "tmp/backup-timer.name": "b.timer",
        "tmp/backup-timer.txt": "",
        "tmp/capture-start": str(stamp),
        "uptime": "60 60",
    }
    first = collect(tmp_path, files)[0]
    assert not first["alarms"]
    # Advance persisted observation evidence, without changing the process clock.
    first["backup"]["first_observed"] -= 31 * 3600
    later = collect(
        tmp_path,
        {
            **files,
            "out/state.json": json.dumps(first),
            "boot_id": "boot-2",
            "uptime": "60 60",
        },
    )[0]
    assert "backup/never" in keys(later)
    assert later["backup"]["first_observed"] == first["backup"]["first_observed"]


def test_journal_evidence_beyond_initial_ui_limit(tmp_path: Path) -> None:
    journal = "".join(
        journal_line("24T01:00:00", "app", f"error {letter}")
        for letter in "abcdefghijkl"
    )
    state = collect(tmp_path, {"tmp/journal-err.txt": journal})[0]
    assert len(state["alarm_items"]) == 12
    assert all(item.get("evidence") for item in state["alarm_items"])
    assert not state["alarm_hidden"]


def test_successful_long_test_survives_rollover_and_sleep(tmp_path: Path) -> None:
    report = {
        "serial_number": "S1",
        "model_name": "drive",
        "smart_status": {"passed": True},
        "power_on_time": {"hours": 200},
        "ata_smart_self_test_log": {
            "standard": {
                "count": 1,
                "table": [
                    {
                        "type": {"value": 2},
                        "status": {"value": 0},
                        "lifetime_hours": 100,
                    }
                ],
            }
        },
    }
    first = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})[0]
    success = first["drives"][0]["self_tests"]["last_successful_long"]
    assert success["observed_at"] == first["ts"]
    for rc in (3, 2):
        sleeping = collect(tmp_path, {**smart(tmp_path, "sda", rc, {})})[0]
        assert sleeping["smart_long_tests"] == first["smart_long_tests"]
    report["ata_smart_self_test_log"]["standard"] = {"count": 0}
    report["power_on_time"]["hours"] = 500
    rolled = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})[0]
    tests = rolled["drives"][0]["self_tests"]
    assert tests["last_successful_long"] == success
    assert tests["age_powered_hours"] == 400 and tests["overdue"]
    assert covered(rolled, "smart/S1/long-test-overdue")
    # A reset must not start producing a plausible age when the counter catches up.
    for hours in (20, 600):
        report["power_on_time"]["hours"] = hours
        reset = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})[0]
        assert reset["drives"][0]["self_tests"]["age_powered_hours"] is None
    # Neither a different model with a reused serial nor duplicate serials can inherit.
    report["model_name"] = "replacement"
    changed = collect(tmp_path, {**smart(tmp_path, "sda", 0, report)})[0]
    assert changed["drives"][0]["self_tests"]["last_successful_long"] is None
    report["model_name"] = "drive"
    duplicate = collect(
        tmp_path,
        {**smart(tmp_path, "sda", 0, report), **smart(tmp_path, "sdb", 0, report)},
    )[0]
    assert all(
        d["self_tests"]["last_successful_long"] is None for d in duplicate["drives"]
    )


def test_backup_trigger_during_capture_is_not_future(tmp_path: Path) -> None:
    now = int(time.time())
    files = {
        "tmp/capture-start": str(now - 90),
        "tmp/backup-timer.name": "b.timer",
        "tmp/backup-timer.txt": str(now - 5),
    }
    state = collect(tmp_path, {**files})[0]
    assert state["backup"]["age_hours"] == 0
    assert covered(state, "backup/overdue")
    future = collect(tmp_path, {**files, "tmp/backup-timer.txt": str(now + 10)})[0]
    assert future["backup"]["age_hours"] is None
    assert not covered(future, "backup/overdue")


def test_journal_diagnostics_are_bounded_without_losing_overflow_keys(
    tmp_path: Path,
) -> None:
    messages = [
        f"error {chr(65 + i // 26)}{chr(65 + i % 26)} " + "x" * 3000 for i in range(140)
    ]
    state = collect(
        tmp_path,
        {
            "tmp/journal-err.txt": "".join(
                journal_line("24T01:00:00", "app", m) for m in messages
            )
        },
    )[0]
    assert state["journal_errors"]["distinct_count"] == 140
    assert state["journal_errors"]["distinct_truncated"]
    assert len(state["journal_errors"]["distinct"]) == 128
    assert all(len(m) <= 2000 for m in state["journal_errors"]["distinct"])
    assert len(state["alarm_hidden"]) == 12
