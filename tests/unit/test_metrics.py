from __future__ import annotations

import json
from typing import Any

import pytest

from tests.support import describe


def test_json_response_keeps_json_dumps_bytes() -> None:
    """Clients see json.dumps' default encoding: spaced separators, escaped
    non-ASCII, and NaN as NaN. FastAPI's JSONResponse would change all three."""
    from horatio import core

    body = {"name": "Système", "values": [1, 2.5, float("nan")], "none": None}
    response = core.json_response(body, status_code=503, headers={"X-Test": "1"})
    assert response.body == json.dumps(body).encode()
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert response.headers["x-test"] == "1"


def test_null_metrics_unit() -> None:
    """Unit tests for null-safe metric handling (no server/Glances/GPU needed).

    Regression guard: Glances can report a datacenter GPU's metrics (e.g. a Tesla
    P40's) as null, and `round(None)` once crashed the whole recorder every cycle.
    """
    from horatio import core, history, system

    inf: float = float("inf")
    nan: float = float("nan")

    # _num: numbers pass through; None/str/bool/non-finite -> None
    assert core._num(3.5) == 3.5, "_num(3.5) -> 3.5"
    assert core._num(0) == 0.0, "_num(0) -> 0.0 (real zero kept)"
    assert core._num(None) is None, "_num(None) -> None"
    assert core._num("x") is None, "_num(str) -> None"
    assert core._num(True) is None, "_num(bool) -> None (no 1/0 masquerade)"
    assert core._num(inf) is None and core._num(nan) is None, "_num(inf/nan) -> None"

    # _round: preserves None, never raises on None (the original crash)
    assert core._round(None, 1) is None, "_round(None, 1) -> None (no crash)"
    assert core._round(3.14159, 1) == 3.1, "_round(3.14159, 1) -> 3.1"
    assert core._round("x", 1) is None, "_round(str, 1) -> None"

    # compute_stats: drops None/non-finite; empty -> all None (not fake 0)
    assert history.compute_stats([]) == {"avg": None, "min": None, "max": None}, (
        "compute_stats([]) -> all None (empty window is unknown, not 0)"
    )
    assert history.compute_stats([None, None]) == {
        "avg": None,
        "min": None,
        "max": None,
    }, "compute_stats([None, None]) -> all None (no crash on None samples)"
    assert history.compute_stats([0.0, None, 2.0]) == {
        "avg": 1.0,
        "min": 0.0,
        "max": 2.0,
    }, "compute_stats drops None, keeps real 0.0"

    # aggregate_cpu_cores: each core averaged over the burst, then min/median/max
    # across those per-core averages; None samples dropped; empty -> None (omitted).
    assert history.aggregate_cpu_cores(
        {0: [10.0, 10.0], 1: [50.0, 50.0], 2: [90.0, 90.0]}
    ) == {"min": 10.0, "median": 50.0, "max": 90.0}, (
        "aggregate_cpu_cores: 3 steady cores -> min/median/max across cores"
    )
    assert history.aggregate_cpu_cores({0: [20.0, None], 1: [None, 60.0]}) == {
        "min": 20.0,
        "median": 40.0,
        "max": 60.0,
    }, "aggregate_cpu_cores: drops None samples within a core's burst"
    assert history.aggregate_cpu_cores({0: [None], 1: []}) is None, (
        "aggregate_cpu_cores: no finite samples -> None (key omitted)"
    )

    # missing_core_metrics: a key present but all-null still counts as missing,
    # since a Glances brownout writes {"avg": None, ...} rather than omitting it.
    assert (
        history.missing_core_metrics({"cpu": {"avg": 5.0}, "memory": {"percent": 40.0}})
        == []
    ), "missing_core_metrics: full record -> nothing missing"
    assert history.missing_core_metrics({"memory": {"percent": 40.0}}) == ["cpu"], (
        "missing_core_metrics: absent cpu key -> missing"
    )
    assert history.missing_core_metrics(
        {"cpu": {"avg": None, "min": None, "max": None}, "memory": {"percent": 1.0}}
    ) == ["cpu"], (
        "missing_core_metrics: cpu present but all-null -> missing (brownout case)"
    )
    assert history.missing_core_metrics({}) == ["cpu", "memory"], (
        "missing_core_metrics: empty record -> both missing"
    )

    # _parse_gpu_stats: real line + one with [N/A] fields (field -> None, row kept)
    stats: list[dict[str, Any]] = system._parse_gpu_stats(
        "0, 42, 1024, 24576, 50, 120.5\n1, [N/A], [N/A], 24576, [N/A], [N/A]"
    )
    assert (
        len(stats) == 2
        and stats[0]
        == {
            "index": 0,
            "util_percent": 42.0,
            "memory_used_mb": 1024.0,
            "memory_total_mb": 24576.0,
            "temperature": 50.0,
            "power_draw": 120.5,
            "temperature_memory": None,
            "throttle_sw_thermal_us": None,
            "throttle_hw_thermal_us": None,
        }
        and (stats[1]["index"] == 1)
        and (stats[1]["util_percent"] is None)
        and (stats[1]["temperature"] is None)
        and (stats[1]["power_draw"] is None)
    ), (
        f"_parse_gpu_stats: [N/A] fields -> None, row kept (index required): {describe(stats)}"
    )

    # _parse_gpu_stats: the full 9-column line (mem temp + thermal slowdown
    # counters). The P40 reports memory temp "N/A" (no brackets) and its sw
    # counter "[N/A]"; the V100 reads all of them.
    stats = system._parse_gpu_stats(
        "0, 0, 0, 24576, 22, 9.94, N/A, [N/A], 0\n"
        "1, 97, 30000, 32768, 79, 199.5, 86, 2391391956, 0"
    )
    assert (
        len(stats) == 2
        and stats[0]["temperature"] == 22.0
        and (stats[0]["temperature_memory"] is None)
        and (stats[0]["throttle_sw_thermal_us"] is None)
        and (stats[0]["throttle_hw_thermal_us"] == 0.0)
        and (stats[1]["temperature_memory"] == 86.0)
        and (stats[1]["throttle_sw_thermal_us"] == 2391391956.0)
    ), f"_parse_gpu_stats: 9 columns, P40 memory N/A -> None: {describe(stats)}"
    # ... and into the history: counters in seconds, "GPU N mem" only when readable
    recs: list[dict[str, Any]] = system.build_gpu_records(stats, [])
    assert (
        recs[0]["throttle_sw_thermal_s"] is None
        and recs[0]["throttle_hw_thermal_s"] == 0.0
        and (recs[1]["throttle_sw_thermal_s"] == 2391.4)
        and (json.loads(json.dumps(recs)) == recs)
    ), (
        f"build_gpu_records: thermal slowdown counters us -> s, None kept: {describe(recs)}"
    )
    from horatio import measurements

    temps = {
        row["label"]: row["value"]
        for row in measurements.gpu(stats, "boot")
        if row["metric"] == "temps"
    }
    assert temps == {
        "GPU 0": 22.0,
        "GPU 1": 79.0,
        "GPU 1 mem": 86.0,
    }, (
        f"measurements.gpu: 'GPU N mem' when readable, no key for the P40's N/A: {describe(temps)}"
    )

    # build_gpu_records: nvidia-smi with all metric fields [N/A] (P40-via-nvidia
    # edge) -> full record, fields None, no crash, JSON-safe.
    na_stats: list[dict[str, int | None]] = [
        {
            "index": 0,
            "util_percent": None,
            "memory_used_mb": None,
            "memory_total_mb": None,
            "temperature": None,
        }
    ]
    recs = system.build_gpu_records(na_stats, [])
    assert (
        len(recs) == 1
        and recs[0]["index"] == 0
        and (recs[0]["util_percent"] is None)
        and (recs[0]["mem_used_gb"] is None)
        and (recs[0]["mem_percent"] is None)
        and (json.loads(json.dumps(recs)) == recs)
    ), (
        f"build_gpu_records(nvidia N/A) -> record with None fields, JSON-safe: {describe(recs[0] if recs else {})}"
    )

    # build_gpu_records: real nvidia-smi stats -> computed util + memory
    recs = system.build_gpu_records(
        [
            {
                "index": 0,
                "util_percent": 42.0,
                "memory_used_mb": 1024.0,
                "memory_total_mb": 24576.0,
                "temperature": 50.0,
            }
        ],
        [],
    )
    assert (
        recs[0]["util_percent"] == 42.0
        and recs[0]["mem_used_gb"] == 1.0
        and (recs[0]["mem_total_gb"] == 24.0)
        and (recs[0]["mem_percent"] == 4.2)
    ), f"build_gpu_records(nvidia-smi) -> computed util + memory: {describe(recs[0])}"

    # build_gpu_records: nvidia util missing -> falls back to Glances proc
    recs = system.build_gpu_records(
        [
            {
                "index": 0,
                "util_percent": None,
                "memory_used_mb": 1024.0,
                "memory_total_mb": 24576.0,
            }
        ],
        [{"gpu_id": "nvidia0", "proc": 55.0}],
    )
    assert recs[0]["util_percent"] == 55.0 and recs[0]["mem_total_gb"] == 24.0, (
        f"build_gpu_records: nvidia util None -> Glances proc fallback: {describe(recs[0])}"
    )

    # build_gpu_records: no nvidia-smi -> Glances util only, memory None
    recs = system.build_gpu_records([], [{"gpu_id": "nvidia0", "proc": 30.0}])
    assert recs[0]["util_percent"] == 30.0 and recs[0]["mem_total_gb"] is None, (
        f"build_gpu_records(Glances only) -> util from proc, memory None: {describe(recs[0])}"
    )

    # The production normalizer keeps an unavailable core as a gap.
    for value in (23.0, None):
        row = measurements.gpu([{"index": 0, "temperature": value}], "boot")[0]
        assert row["label"] == "GPU 0" and row["value"] == value

    # aggregate_ping: loss fraction + stats; full outage -> null stats, loss 1.0
    pings: dict[str, Any] = history.aggregate_ping(
        {"8.8.8.8": [], "1.1.1.1": [10.0, 20.0], "9.9.9.9": [30.0, 30.0, 30.0]},
        {"8.8.8.8": 5, "1.1.1.1": 5, "9.9.9.9": 5},
    )
    assert pings["8.8.8.8"] == {"avg": None, "min": None, "max": None, "loss": 1.0}, (
        f"aggregate_ping: all-timeout -> null stats + loss 1.0: {describe(pings['8.8.8.8'])}"
    )
    assert pings["1.1.1.1"] == {"avg": 15.0, "min": 10.0, "max": 20.0, "loss": 0.6}, (
        f"aggregate_ping: 2/5 succeeded -> stats + loss 0.6: {describe(pings['1.1.1.1'])}"
    )
    assert pings["9.9.9.9"] == {"avg": 30.0, "min": 30.0, "max": 30.0, "loss": 0.4}, (
        f"aggregate_ping: 3/5 succeeded -> loss 0.4: {describe(pings['9.9.9.9'])}"
    )


def test_visible_mounts_unit() -> None:
    """Mounts covered by another mount (the sandbox's tmpfs over /home) are not
    visible; a parent never hides its children, whatever the line order."""
    from horatio import system

    def line(mount_id: int, parent: int, mnt: str, fstype: str) -> str:
        return f"{mount_id} {parent} 8:1 / {mnt} rw - {fstype} /dev/x rw"

    mountinfo: str = "\n".join(
        [
            # Made in the initramfs: listed before / (id 33), their parent.
            line(28, 33, "/sys", "sysfs"),
            line(29, 33, "/usr", "ext4"),
            line(33, 2, "/", "ext4"),
            line(40, 33, "/home", "ext4"),  # its own partition...
            line(41, 40, "/home/example/media", "xfs"),  # ...with a disk inside
            line(42, 33, "/mnt/my\\040disk", "ext4"),  # space, escaped
            line(43, 40, "/home", "tmpfs"),  # ProtectHome=tmpfs covers both
            line(44, 43, "/home/example/horatio", "ext4"),  # BindReadOnlyPaths=
        ]
    )
    assert system._visible_mounts(mountinfo) == {
        "/sys": "sysfs",
        "/usr": "ext4",
        "/": "ext4",
        "/mnt/my disk": "ext4",
        "/home": "tmpfs",
        "/home/example/horatio": "ext4",
    }


def test_add_inode_usage_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inode usage from statvfs: math, no-inode-table filesystems, vanished mounts."""
    import os

    from horatio import core, system

    def fake_statvfs(path: str) -> os.statvfs_result:
        if path == "/gone":
            raise FileNotFoundError(path)
        files: int = {"/": 1000, "/boot/efi": 0}[path]
        # Field order: bsize frsize blocks bfree bavail files ffree favail flag namemax
        return os.statvfs_result(
            (4096, 4096, 1, 1, 1, files, 750 if files else 0, 0, 0, 255)
        )

    monkeypatch.setattr(core.os, "statvfs", fake_statvfs)
    rows: list[dict[str, Any]] = [
        {"mnt_point": "/"},
        {"mnt_point": "/boot/efi"},
        {"mnt_point": "/gone"},
    ]
    system._add_inode_usage(rows)
    assert (rows[0]["inodes_used"], rows[0]["inodes_percent"]) == (250, 25.0), describe(
        rows[0]
    )
    assert (rows[1]["inodes_used"], rows[1]["inodes_percent"]) == (None, None), (
        f"f_files=0 (vfat/btrfs) -> None: {describe(rows[1])}"
    )
    assert (rows[2]["inodes_used"], rows[2]["inodes_percent"]) == (None, None), (
        f"vanished mount -> None, no raise: {describe(rows[2])}"
    )


def test_gpu_stats_are_parsed_by_the_fields_the_query_named() -> None:
    from horatio import system

    fields: list[str] = [
        "index",
        "utilization.gpu",
        "memory.used",
        "memory.total",
        "temperature.gpu",
        "power.draw",
        "temperature.memory",
        "fan.speed",
    ]
    stats: list[dict[str, Any]] = system._parse_gpu_stats(
        "0, 3, 500, 6144, 35, 9.84, N/A, 28\n1, 0, 0, 24576, 30, 50, N/A, [N/A]",
        fields,
    )
    # The fan is percent of its maximum; a passive card's [N/A] is None.
    assert [(s["index"], s["fan_percent"]) for s in stats] == [(0, 28.0), (1, None)]
    assert stats[0]["throttle_sw_thermal_us"] is None
    # A query without fan.speed gives no fan_percent key at all.
    assert "fan_percent" not in system._parse_gpu_stats("0, 1, 2, 3, 4")[0]
