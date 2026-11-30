"""ZFS pool alarms. Fixtures model OpenZFS 2.4.1 `zpool status -j --json-int`
output; they are synthetic, not captures from a live pool."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import ROOT

FIXTURES: Path = ROOT / "tests" / "fixtures" / "zfs"
DAY: float = 86400.0
# healthy.json's last scrub ended at this epoch.
SCRUBBED: float = 1795162800.0


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.json").read_text()


class zpool:  # noqa: N801 - reads as the fake command it is
    """A fake run_zpool that answers one way and records its calls."""

    def __init__(self, stdout: str = "", rc: int = 0, stderr: str = "") -> None:
        self.reply: tuple[int, str, str] = (rc, stdout, stderr)
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        return self.reply


def check(
    run: Any,
    *,
    now: float = SCRUBBED + DAY,
    pools: Any = None,
    seen: Path | None = None,
    labels: set[str] | None = None,
    installed: bool = True,
    loaded: bool = True,
    max_days: Any = None,
) -> tuple[Any, dict[str, Any]]:
    from unittest.mock import patch

    from horatio import zfs

    # zpool=None means "look it up", which would find this machine's own zpool;
    # "not installed" has to hide it from that lookup too.
    with patch.object(zfs.shutil, "which", lambda name: None):
        return zfs.zfs_findings(
            pools,
            max_days,
            seen,
            now=now,
            run=run,
            labels=lambda: labels or set(),
            zpool="/usr/sbin/zpool" if installed else None,
            module_loaded=loaded,
        )


def keys(found: Any) -> list[str]:
    return [a["key"] for a in found.alarms]


def test_no_zfs_anywhere_is_nothing_at_all() -> None:
    found, summary = check(zpool(), installed=False, loaded=False)
    assert (found.alarms, found.notes, found.checked) == ([], [], [])
    assert summary == {
        "status": "absent",
        "pools": [],
        "expected": False,
        "observed_at": SCRUBBED + DAY,
    }


def test_a_healthy_recently_scrubbed_pool_is_quiet(tmp_path: Path) -> None:
    run = zpool(fixture("healthy"))
    found, summary = check(run, seen=tmp_path / "seen.json")
    assert found.alarms == [] and found.notes == []
    assert run.calls == [["/usr/sbin/zpool", "status", "-j", "--json-int"]]
    assert {"zfs/unreadable", "zfs/tank/state", "zfs/tank/errors"} <= set(found.checked)
    assert summary["status"] == "ok" and summary["pools"][0]["name"] == "tank"
    assert summary["expected"] is True
    # The pool is remembered, so if it later disappears that is an alarm.
    assert json.loads((tmp_path / "seen.json").read_text()) == ["tank"]
    found, _ = check(zpool(fixture("no-pools")), seen=tmp_path / "seen.json")
    assert keys(found) == ["zfs/tank/missing"]


def test_degraded_with_errors_alarms_on_state_and_errors() -> None:
    found, _ = check(zpool(fixture("degraded-errors")), now=SCRUBBED)
    assert keys(found)[:2] == ["zfs/tank/state", "zfs/tank/errors"]
    assert found.alarms[0]["text"] == "zfs tank: pool is DEGRADED"
    assert found.alarms[1]["value"] > 0


@pytest.mark.parametrize(
    "state", ["FAULTED", "UNAVAIL", "OFFLINE", "DEGRADED", "REMOVED", "CANT_OPEN"]
)
def test_unhealthy_idle_spare_alarms_without_io_counters(state: str) -> None:
    raw = json.loads(fixture("healthy"))
    raw["pools"]["tank"]["spares"] = {"spare-disk": {"guid": 333, "state": state}}
    found, summary = check(zpool(json.dumps(raw)))
    assert keys(found) == ["zfs/tank/spare/333/state"]
    assert found.alarms[0]["value"] == state
    assert "spare-disk" in found.alarms[0]["text"]
    assert "zfs/tank/errors" in found.checked
    assert summary["pools"][0]["state"] == "ONLINE"
    assert summary["pools"][0]["errors"] == 0
    assert found.notes == []


@pytest.mark.parametrize("healthy_state", ["AVAIL", "INUSE"])
def test_spare_fault_holds_without_evidence_and_clears_for_same_guid(
    healthy_state: str,
) -> None:
    from horatio import alarm_state

    raw = json.loads(fixture("healthy"))
    pool = raw["pools"]["tank"]
    pool["spares"] = {"old-path": {"guid": 333, "state": "FAULTED"}}
    first, _ = check(zpool(json.dumps(raw)))
    key = "zfs/tank/spare/333/state"
    now = SCRUBBED + DAY
    known, _ = alarm_state.track_alarms({}, first.alarms, first.checked, now, 3)

    for inventory in (
        {},
        {"old-path": {"guid": 444, "state": healthy_state}},
        {"new-path": {"guid": 333}},
        {"new-path": {"guid": 333, "state": "UNKNOWN"}},
        {"new-path": {"guid": 333, "state": None}},
        {"new-path": {"state": healthy_state}},
        None,
    ):
        pool["spares"] = inventory
        unknown, _ = check(zpool(json.dumps(raw)))
        assert key not in unknown.checked
        for _ in range(3):
            now += 60
            known, events = alarm_state.track_alarms(
                known, unknown.alarms, unknown.checked, now, 3
            )
            assert events == []
            assert known[key]["since"] == SCRUBBED + DAY

    # A changed path and string-form GUID still identify the original spare.
    pool["spares"] = {"new-path": {"guid": "333", "state": healthy_state}}
    healthy, summary = check(zpool(json.dumps(raw)))
    assert healthy.alarms == [] and healthy.notes == []
    assert key in healthy.checked and "zfs/tank/errors" in healthy.checked
    assert summary["pools"][0]["errors"] == 0
    for step in range(3):
        now += 60
        known, events = alarm_state.track_alarms(
            known, healthy.alarms, healthy.checked, now, 3
        )
        if step < 2:
            assert key in known and events == []
    assert key not in known
    assert [(event["event"], event["key"]) for event in events] == [("cleared", key)]


def test_never_scrubbed_and_overdue_are_alarms_a_scrub_running_is_a_note() -> None:
    found, _ = check(zpool(fixture("never-scrubbed")))
    assert keys(found) == ["zfs/tank/never-scrubbed"]
    # 38 days by default (Ubuntu scrubs monthly: gaps of up to 35 days).
    found, _ = check(zpool(fixture("healthy")), now=SCRUBBED + 37 * DAY)
    assert found.alarms == []
    found, _ = check(zpool(fixture("healthy")), now=SCRUBBED + 39 * DAY)
    assert keys(found) == ["zfs/tank/scrub-overdue"]
    found, _ = check(zpool(fixture("healthy")), now=SCRUBBED + 11 * DAY, max_days=10)
    assert keys(found) == ["zfs/tank/scrub-overdue"]
    found, _ = check(zpool(fixture("scrubbing")))
    assert found.alarms == []
    assert len(found.notes) == 1 and "scrub in progress" in found.notes[0]


def test_errors_in_log_special_and_cache_vdevs_count_too() -> None:
    from horatio import zfs

    pool: dict[str, Any] = json.loads(fixture("healthy"))["pools"]["tank"]
    pool["logs"] = {"slog": {"read_errors": 0, "write_errors": 2, "checksum_errors": 0}}
    pool["l2cache"] = {"cache": {"checksum_errors": 1}}
    assert zfs.vdev_errors(pool) == (3, False)


def test_expected_pools_that_cannot_be_read_alarm_loudly() -> None:
    # zpool missing although the config names a pool.
    found, summary = check(zpool(), installed=False, pools=["tank"])
    assert keys(found) == ["zfs/unreadable"]
    assert summary["status"] == "error"
    # zpool fails (/dev/zfs not readable) and a disk says it belongs to a pool.
    denied = zpool(
        rc=1, stderr="Permission denied the ZFS utilities must be run as root.\n"
    )
    found, _ = check(denied, labels={"tank"})
    assert keys(found) == ["zfs/unreadable"]
    assert "Permission denied" in found.alarms[0]["text"]
    # The pools' own alarms are held, not cleared: zfs/tank is not checked.
    assert "zfs/tank" not in found.checked
    # Garbage on stdout.
    found, _ = check(zpool("not json"), pools=["tank"])
    assert keys(found) == ["zfs/unreadable"]


def test_unreadable_without_any_expected_pool_is_only_a_note() -> None:
    denied = zpool(rc=1, stderr="Permission denied\n")
    found, _ = check(denied)
    assert found.alarms == [] and found.notes == [
        "zfs: cannot read pool state (Permission denied)"
    ]


@pytest.mark.parametrize(
    "source", ["none", "config", "remembered", "member", "snapshot"]
)
def test_capacity_failure_uses_pool_expectation_evidence(
    tmp_path: Path, source: str
) -> None:
    from horatio import zfs

    seen = tmp_path / "seen.json"
    if source == "remembered":
        seen.write_text('["tank"]')
    denied = zpool(rc=1, stderr="Permission denied\n")
    _, summary = check(
        denied,
        pools=["tank"] if source == "config" else [],
        seen=seen,
        labels={"tank"} if source == "member" else set(),
    )
    assert summary["expected"] is (source in {"config", "remembered", "member"})
    config = zfs.storage_settings(
        {"snapshots": {"tank/library": {}}} if source == "snapshot" else {}
    )
    found, details = zfs.storage_details(
        summary, config, now=SCRUBBED + 2 * DAY, run=denied, zpool="zpool", zfs="zfs"
    )
    assert ("zfs/capacity-unreadable" in keys(found)) is (source != "none")
    assert details["observed_at"] == summary["observed_at"]


def test_a_hung_zpool_is_an_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import zfs

    def hung(args: list[str]) -> tuple[int, str, str]:
        raise zfs.Hung("zpool did not answer within 10 s (a suspended pool?)")

    found, _ = check(hung, pools=["tank"])
    assert keys(found) == ["zfs/unreadable"] and "suspended" in found.alarms[0]["text"]


def test_run_zpool_kills_a_hang_and_never_starts_a_second() -> None:
    from horatio import zfs

    sleeper: list[str] = [sys.executable, "-c", "import time; time.sleep(30)"]
    started: float = time.monotonic()
    with pytest.raises(zfs.Hung):
        zfs.run_zpool(sleeper, timeout=0.5)
    assert time.monotonic() - started < 5
    assert zfs.run_zpool([sys.executable, "-c", "print('ok')"]) == (0, "ok\n", "")


def test_old_zpool_without_json_watches_health_and_says_so() -> None:
    replies: list[tuple[int, str, str]] = [
        (2, "", "invalid option 'j'\nusage:\n"),
        (0, "tank\tDEGRADED\nbackup\tONLINE\n", ""),
    ]
    found, _ = check(lambda args: replies.pop(0), pools=["tank", "gone"])
    assert keys(found) == ["zfs/json-unsupported", "zfs/tank/state", "zfs/gone/missing"]


def test_no_pools_and_none_expected_is_a_note() -> None:
    found, _ = check(zpool(fixture("no-pools")))
    assert found.alarms == [] and found.notes == ["zfs: installed, no pools imported"]


def test_lsblk_labels_name_the_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import zfs

    tree: dict[str, Any] = {
        "blockdevices": [
            {
                "name": "sda",
                "fstype": None,
                "label": None,
                "children": [
                    {"name": "sda1", "fstype": "zfs_member", "label": "tank"},
                ],
            },
            {"name": "sdb", "fstype": "ext4", "label": "data"},
        ]
    }

    class Result:
        returncode = 0
        stdout: str = json.dumps(tree)

    assert zfs.zfs_member_labels(lambda *a, **k: Result()) == {"tank"}
    assert (
        zfs.zfs_member_labels(lambda *a, **k: (_ for _ in ()).throw(OSError())) == set()
    )


def test_zfs_joins_the_servers_own_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import alarm_state, hostcheck, system

    monkeypatch.setattr(
        alarm_state,
        "get_hw_sensors",
        lambda: {"alarm_items": [], "checked": [], "notes": []},
    )
    alarm: dict[str, Any] = {
        "key": "zfs/tank/state",
        "text": "zfs tank: pool is DEGRADED",
    }
    monkeypatch.setattr(
        system,
        "get_zfs",
        lambda: (hostcheck.Findings([alarm], [], ["zfs/tank"]), {"status": "ok"}),
    )
    found: dict[str, Any] = alarm_state.server_findings()
    assert found["alarm_items"] == [alarm] and "zfs/tank" in found["checked"]


@pytest.mark.parametrize("initial", ["healthy", "never-scrubbed"])
@pytest.mark.parametrize(
    ("function", "scan_state"),
    [("SCRUB", "SCANNING"), ("SCRUB", "CANCELED"), ("RESILVER", "FINISHED")],
)
def test_unfinished_scrubs_hold_previous_alarms_until_a_scrub_finishes(
    initial: str, function: str, scan_state: str
) -> None:
    from horatio import alarm_state

    now = SCRUBBED + 50 * DAY
    first, _ = check(zpool(fixture(initial)), now=now)
    key = "zfs/tank/" + ("scrub-overdue" if initial == "healthy" else "never-scrubbed")
    known, _ = alarm_state.track_alarms({}, first.alarms, first.checked, now, 3)
    pool = json.loads(fixture("healthy"))
    pool["pools"]["tank"]["scan_stats"].update(function=function, state=scan_state)
    unknown, _ = check(zpool(json.dumps(pool)), now=now)
    for step in range(1, 4):
        known, events = alarm_state.track_alarms(
            known, unknown.alarms, unknown.checked, now + step * 60, 3
        )
        assert events == []
    assert known[key]["since"] == now
    assert "unchecked_since" in known[key]
    assert "zfs/tank/state" in unknown.checked
    assert "zfs/tank/errors" in unknown.checked

    pool["pools"]["tank"]["scan_stats"].update(
        function="SCRUB", state="FINISHED", end_time=int(now + 240)
    )
    recovered, _ = check(zpool(json.dumps(pool)), now=now + 240)
    for step in range(4, 7):
        known, events = alarm_state.track_alarms(
            known, recovered.alarms, recovered.checked, now + step * 60, 3
        )
    assert key not in known
    assert [(event["event"], event["key"]) for event in events] == [("cleared", key)]


def test_finished_scrub_without_a_completion_time_is_not_checked() -> None:
    pool = json.loads(fixture("healthy"))
    del pool["pools"]["tank"]["scan_stats"]["end_time"]
    found, _ = check(zpool(json.dumps(pool)))
    assert "zfs/tank/scrub-overdue" not in found.checked
    assert "zfs/tank/never-scrubbed" not in found.checked
    assert "completion time unknown" in found.notes[0]


@pytest.mark.parametrize("ended", [SCRUBBED, SCRUBBED + 20])
def test_scrub_completion_is_checked_against_observation_end(
    monkeypatch: pytest.MonkeyPatch, ended: float
) -> None:
    from horatio import zfs

    clock = [SCRUBBED - 5]
    monkeypatch.setattr(zfs, "time", SimpleNamespace(time=lambda: clock[0]))
    pool = json.loads(fixture("healthy"))
    pool["pools"]["tank"]["scan_stats"]["end_time"] = int(ended)

    def run(args: list[str]) -> tuple[int, str, str]:
        clock[0] = SCRUBBED + 5
        return 0, json.dumps(pool), ""

    found, summary = zfs.zfs_findings(
        run=run, labels=lambda: set(), zpool="zpool", module_loaded=True
    )
    assert ("zfs/tank/scrub-overdue" in found.checked) is (ended <= clock[0])
    assert found.partial is (ended > clock[0])
    assert summary["observed_at"] == SCRUBBED - 5


def test_incomplete_error_counters_hold_an_old_fault_but_report_known_errors() -> None:
    from horatio import alarm_state

    first, _ = check(zpool(fixture("degraded-errors")), now=SCRUBBED)
    known, _ = alarm_state.track_alarms({}, first.alarms, first.checked, SCRUBBED, 3)
    raw = json.loads(fixture("healthy"))
    root = raw["pools"]["tank"]["vdevs"]["tank"]
    del root["read_errors"]
    unknown, summary = check(zpool(json.dumps(raw)))
    assert "zfs/tank/errors" not in unknown.checked
    assert summary["pools"][0]["errors"] is None
    for step in range(1, 4):
        known, events = alarm_state.track_alarms(
            known, unknown.alarms, unknown.checked, SCRUBBED + step * 60, 3
        )
    assert "zfs/tank/errors" in known
    assert "zfs/tank/state" not in known  # independent healthy state can recover
    assert known["zfs/tank/errors"]["since"] == SCRUBBED
    root["write_errors"] = 2
    positive, _ = check(zpool(json.dumps(raw)))
    assert keys(positive) == ["zfs/tank/errors"]


def test_legacy_pool_inventory_survives_failed_reads_and_later_disappearance(
    tmp_path: Path,
) -> None:
    seen = tmp_path / "seen.json"

    def run_table(table: str, rc: int = 0) -> Any:
        replies = [(2, "", "invalid option 'j'"), (rc, table, "")]
        return lambda args: replies.pop(0)

    found, _ = check(run_table("tank\tONLINE\n"), seen=seen)
    assert keys(found) == ["zfs/json-unsupported"]
    assert json.loads(seen.read_text()) == ["tank"]
    found, summary = check(run_table("", rc=1), seen=seen)
    assert summary["status"] == "error"
    assert "zfs/tank/missing" not in found.checked
    assert json.loads(seen.read_text()) == ["tank"]
    # Every call reloads the file: no in-memory discovery survives this transition.
    found, _ = check(run_table(""), seen=seen)
    assert keys(found) == ["zfs/json-unsupported", "zfs/tank/missing"]
    assert json.loads(seen.read_text()) == ["tank"]


@pytest.mark.parametrize("pool", [None, [], {}, {"state": None}])
def test_malformed_pool_entries_are_unreadable(pool: Any, tmp_path: Path) -> None:
    seen = tmp_path / "seen.json"
    found, summary = check(
        zpool(json.dumps({"pools": {"tank": pool}})), pools=["tank"], seen=seen
    )
    assert keys(found) == ["zfs/unreadable"]
    assert summary["status"] == "error"
    assert not any(key.startswith("zfs/tank") for key in found.checked)
    assert not seen.exists()


def test_malformed_legacy_output_does_not_check_or_remember_partial_inventory(
    tmp_path: Path,
) -> None:
    replies = [(2, "", "invalid option 'j'"), (0, "tank\tONLINE\nbroken\n", "")]
    seen = tmp_path / "seen.json"
    found, summary = check(lambda args: replies.pop(0), seen=seen)
    assert summary["status"] == "error"
    assert "zfs/unreadable" in keys(found)
    assert not any(key.startswith("zfs/tank") for key in found.checked)
    assert not seen.exists()


def storage_check(
    percent: int = 80,
    snapshots: str = "tank/library@auto_old\t1000\n",
    failure: str = "",
    now: float | None = 10000,
    targets: str = "tank/library\n",
    policies: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    from horatio import zfs

    def run(args: list[str]) -> tuple[int, str, str]:
        if "name,guid,size,allocated,free,capacity,health" in args:
            return (
                (1, "", "permission denied")
                if failure == "capacity"
                else (
                    0,
                    f"tank\t42\t1000\t{percent * 10}\t{1000 - percent * 10}\t{percent}\tONLINE\n",
                    "",
                )
            )
        if "name,guid,used,available,referenced,quota,refquota,usedbysnapshots" in args:
            return 0, "tank/library\t9\t100\t800\t50\t0\t0\t20\n", ""
        if "filesystem,volume" in args:
            assert args[-2:] == ["-o", "name"]
            return (
                (1, "", "permission denied")
                if failure == "targets"
                else (0, targets, "")
            )
        assert "snapshot" in args
        return (
            (1, "", "permission denied")
            if failure == "snapshots"
            else (0, snapshots, "")
        )

    return zfs.storage_details(
        {"status": "ok", "pools": [{"name": "tank", "state": "ONLINE"}]},
        zfs.storage_settings(
            {"snapshots": policies or {"tank/library": {"pattern": "auto_*"}}}
        ),
        now=now,
        run=run,
        zpool="zpool",
        zfs="zfs",
    )


@pytest.mark.parametrize(
    ("percent", "severity"),
    [(79, "ok"), (80, "warning"), (89, "warning"), (90, "critical")],
)
def test_pool_capacity_thresholds(percent: int, severity: str) -> None:
    found, summary = storage_check(percent)
    pool = summary["pools"][0]
    assert pool["id"] == "zpool:42" and pool["capacity_severity"] == severity
    alarms = [a for a in found.alarms if a["key"] == "zfs/tank/capacity"]
    assert (alarms[0]["severity"] if alarms else "ok") == severity


@pytest.mark.parametrize("failure", ["", "targets", "snapshots"])
def test_snapshot_policies_include_volumes_without_filesystem_space(
    failure: str,
) -> None:
    names = ("tank/library", "tank/volume", "tank/empty", "tank/gone")
    found, summary = storage_check(
        targets="tank/library\ntank/volume\ntank/empty\n",
        policies={name: {"pattern": "auto_*"} for name in names},
        snapshots="tank/library@auto_new\t9900\ntank/volume@auto_new\t9900\n",
        failure=failure,
    )
    assert summary["datasets_status"] == "ok"
    assert [d["name"] for d in summary["datasets"]] == ["tank/library"]
    assert summary["datasets"][0]["usedbysnapshots_bytes"] == 20
    statuses = {s["dataset"]: s["status"] for s in summary["snapshots"]}
    if failure == "targets":
        assert set(statuses.values()) == {"unavailable"}
    elif failure == "snapshots":
        assert statuses == dict.fromkeys(names[:3], "unavailable") | {
            "tank/gone": "dataset-missing"
        }
    else:
        assert statuses == {
            "tank/library": "ok",
            "tank/volume": "ok",
            "tank/empty": "missing",
            "tank/gone": "dataset-missing",
        }
    for name, status in statuses.items():
        assert (f"zfs/snapshot/{name}" in found.checked) == (status != "unavailable")


def test_snapshots_selection_grace_future_and_failures() -> None:
    found, summary = storage_check(
        snapshots="tank/library@auto_old\t1000\ntank/library@manual_new\t9999\ntank/library/child@auto_new\t9999\n"
    )
    assert summary["snapshots"][0]["status"] == "overdue"
    assert "zfs/snapshot/tank/library" in keys(found)
    assert (
        storage_check(snapshots="tank/library@auto_one\t1900\n")[1]["snapshots"][0][
            "status"
        ]
        == "ok"
    )  # exactly 2 h + 15 min
    assert storage_check(snapshots="")[1]["snapshots"][0]["status"] == "missing"
    bad, summary = storage_check(snapshots="tank/library@auto_future\t10001\n")
    assert summary["snapshots"][0]["status"] == "invalid"
    assert "zfs/snapshot/tank/library" not in bad.checked
    bad, summary = storage_check(failure="snapshots")
    assert summary["snapshots"][0]["status"] == "unavailable"
    assert "zfs/snapshot/tank/library" not in bad.checked
    assert "zfs/tank/capacity" in bad.checked
    bad, summary = storage_check(failure="capacity")
    assert summary["capacity_status"] == "unavailable"
    assert "zfs/tank/capacity" not in bad.checked
    assert "zfs/snapshot/tank/library" in bad.checked


@pytest.mark.parametrize("created", [10010, 10021])
def test_snapshot_created_during_collection_is_not_in_the_future(
    monkeypatch: pytest.MonkeyPatch, created: int
) -> None:
    from horatio import zfs

    clock = iter([10000, 10020])
    monkeypatch.setattr(zfs, "time", SimpleNamespace(time=lambda: next(clock)))
    found, summary = storage_check(
        snapshots=f"tank/library@auto_new\t{created}\n", now=None
    )
    snapshot = summary["snapshots"][0]
    assert snapshot["status"] == ("ok" if created <= 10020 else "invalid")
    assert ("zfs/snapshot/tank/library" in found.checked) is (created <= 10020)
    if created <= 10020:
        assert snapshot["age_seconds"] == 10020 - created
    assert summary["observed_at"] == 10000


def test_cached_observations_do_not_advance_recovery() -> None:
    from horatio import alarm_state

    known, _ = alarm_state.track_alarms(
        {},
        [{"key": "zfs/tank/capacity", "text": "full", "severity": "critical"}],
        [],
        1,
        3,
    )
    known, _ = alarm_state.track_alarms(known, [], ["zfs/tank/capacity"], 2, 3)
    assert known["zfs/tank/capacity"]["absent"] == 1
    for tick in range(3, 8):
        before = known
        known, events = alarm_state.track_alarms(
            known, [], ["zfs/tank/capacity"], tick, 3, unchanged=("zfs/",)
        )
        assert known == before and not events
    known, _ = alarm_state.track_alarms(known, [], ["zfs/tank/capacity"], 8, 3)
    known, events = alarm_state.track_alarms(known, [], ["zfs/tank/capacity"], 9, 3)
    assert not known and events[0]["event"] == "cleared"
    assert events[0]["severity"] == "critical"


def test_unavailable_pool_does_not_discard_other_capacity() -> None:
    from horatio import zfs

    def run(args: list[str]) -> tuple[int, str, str]:
        if args[0] == "zpool":
            return (
                0,
                "full\t42\t1000\t900\t100\t90\tONLINE\nbroken\t43\t-\t-\t-\t-\tUNAVAIL\nempty\t44\t1000\t0\t1000\t0\tONLINE\n",
                "",
            )
        return 0, "", ""

    found, result = zfs.storage_details(
        {
            "status": "ok",
            "pools": [{"name": name} for name in ("full", "broken", "empty")],
        },
        zfs.storage_settings({}),
        now=10000,
        run=run,
        zpool="zpool",
        zfs="zfs",
    )
    full, broken, empty = result["pools"]
    assert result["capacity_status"] == "partial" and found.partial
    assert full["percent"] == 90 and full["capacity_severity"] == "critical"
    assert broken["percent"] is None and broken["size_bytes"] is None
    assert empty["percent"] == empty["used_bytes"] == 0
    assert "zfs/full/capacity" in keys(found) and "zfs/capacity-unreadable" in keys(
        found
    )
    assert "zfs/broken/capacity" not in found.checked
    assert "zfs/empty/capacity" in found.checked
