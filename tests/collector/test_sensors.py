#!/usr/bin/env python3
"""Exercise the real GPU shell capture and sensor parser without hardware/root."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from tests.support import ROOT

SOURCE: str = (ROOT / "collector/health-sensors.sh").read_text()
SHELL: str
PYTHON: str
SHELL, PYTHON = SOURCE.split('python3 - "$tmp" "$OUT" <<\'PY\'\n', 1)
# The per-call timeout limits read from the config, then the GPU capture.
LIMITS: str = SHELL[
    SHELL.index("read -r IPMI_TIMEOUT") : SHELL.index("capture_bmc() {")
]
BOUNDS: str = SHELL[
    SHELL.index("bounded_timeout() {") : SHELL.index(
        "\n}\n", SHELL.index("bounded_timeout() {")
    )
    + 3
]
GPU_CAPTURE: str = (
    BOUNDS
    + LIMITS
    + SHELL[SHELL.index("if command -v nvidia-smi") : SHELL.index("# Voltage uses")]
)
BMC_CAPTURE: str = SHELL[
    SHELL.index("capture_bmc() {") : SHELL.index(
        "\n}\n", SHELL.index("capture_bmc() {")
    )
    + 3
]
VOLTAGE_CAPTURE: str = BMC_CAPTURE + SHELL[SHELL.index("# Voltage uses") :]
PYTHON = PYTHON.rsplit("\nPY", 1)[0]

FAKE_SMI: str = """import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FAKE_SMI_CALLS'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
kind = ('temperature' if '-q' in args else
        'extended' if 'clocks_event_reasons_counters.' in args[0] else 'basic')
reply = json.loads(Path(os.environ['FAKE_SMI_REPLIES']).read_text())[kind]
sys.stdout.write(reply.get('stdout', ''))
sys.stderr.write(reply.get('stderr', ''))
sys.exit(reply.get('status', 0))
"""


def gpu_csv(
    index: int = 0,
    bus: str = "00000000:01:00.0",
    core: int | str = 60,
    memory: int | str = 65,
    sw: str = "Not Active",
    ecc: int | str = 0,
    retired: str = "No",
    counters: bool = True,
) -> str:
    fields: list[str] = [
        str(index),
        bus,
        "NVIDIA RTX A6000",
        str(core),
        str(memory),
        sw,
        "Not Active",
        "Not Active",
        "1500000",
        "2000000",
        str(ecc),
        retired,
        "120.5",
        "300",
    ]
    if not counters:
        del fields[8:10]
    return ", ".join(fields) + "\n"


def tlimit_text(
    current: str = "2",
    threshold: str = "0",
    *,
    old: bool = False,
    bus: str = "00000000:01:00.0",
) -> str:
    current_key: str = "GPU T.Limit Temp" if old else "GPU Current T.Limit Temp"
    threshold_key: str = "GPU Max Operating T.Limit Temp" + (
        "" if old else " Specification"
    )
    return f"GPU {bus}\n    {current_key} : {current} C\n    {threshold_key} : {threshold} C\n"


class TestGPUSensors:
    def collect(
        self: TestGPUSensors,
        *,
        csv: str | None = None,
        temperature: str = "",
        extended: dict[str, str | int] | None = None,
        basic: dict[str, str | int] | None = None,
        config: dict[str, Any] | None = None,
        files: dict[str, str] | None = None,
        installed: bool = True,
        capture_start: int | None = None,
        budget: int = 110,
    ) -> tuple[dict[str, Any], list[list[str]]]:
        """`files` are written into the stage after the real GPU capture has run,
        so a test can supply BMC tables or overwrite a capture's .err sidecar."""
        folder: str
        with tempfile.TemporaryDirectory(prefix="horatio-sensors-test-") as folder:
            stage: Path = Path(folder)
            (stage / "capture-start").write_text(
                str(int(time.time()) if capture_start is None else capture_start)
            )
            name: str
            for name in ("fan", "temp", "power", "voltage", "rapl1", "rapl2"):
                (stage / f"{name}.txt").write_text("")
            (stage / "config.json").write_text(json.dumps(config or {}))
            replies: dict[str, Any] = {
                "extended": extended
                if extended is not None
                else {"stdout": csv if csv is not None else gpu_csv()},
                "basic": basic
                if basic is not None
                else {"stdout": gpu_csv(counters=False)},
                "temperature": {"stdout": temperature},
            }
            (stage / "replies.json").write_text(json.dumps(replies))
            fake_bin: Path = stage / "bin"
            fake_bin.mkdir()
            if installed:
                command: Path = fake_bin / "nvidia-smi"
                command.write_text(f"#!{sys.executable}\n{FAKE_SMI}")
                command.chmod(0o755)
            (fake_bin / "python3").symlink_to(sys.executable)
            # Records each limit it is given, then runs the command without one.
            fake_timeout: Path = fake_bin / "timeout"
            fake_timeout.write_text(
                '#!/bin/bash\n[ "$1" = --kill-after=2 ] || exit 99\nshift\n'
                f'echo "$1" >> "{stage}/timeouts"\nshift\nexec "$@"\n'
            )
            fake_timeout.chmod(0o755)
            env: dict[str, str] = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
                if installed
                else str(fake_bin),
                HEALTH_CONFIG=str(stage / "config.json"),
                FAKE_SMI_REPLIES=str(stage / "replies.json"),
                FAKE_SMI_CALLS=str(stage / "calls.jsonl"),
                CAPTURE_BUDGET=str(budget),
            )
            subprocess.run(
                [
                    "/bin/bash",
                    "-c",
                    'set -uo pipefail\ntmp="$1"\ncapture_deadline=$((SECONDS + CAPTURE_BUDGET))\n'
                    + GPU_CAPTURE,
                    "bash",
                    str(stage),
                ],
                env=env,
                check=True,
                capture_output=True,
                timeout=10,
            )
            text: str
            for name, text in (files or {}).items():
                (stage / name).write_text(text)
            out: Path = stage / "sensors.json"
            subprocess.run(
                [sys.executable, "-", str(stage), str(out)],
                input=PYTHON,
                text=True,
                env=env,
                check=True,
                capture_output=True,
                timeout=10,
            )
            state: dict[str, Any] = json.loads(out.read_text())
            # Every run: alarm_items is `alarms` with a unique key on each line.
            items: list[dict[str, Any]] = state["alarm_items"]
            assert [i["text"] for i in items] == state["alarms"]
            assert len({i["key"] for i in items}) == len(items), items
            calls: list[list[str]] = [
                json.loads(line)
                for line in (
                    (stage / "calls.jsonl").read_text().splitlines()
                    if (stage / "calls.jsonl").exists()
                    else []
                )
            ]
            self.timeouts: list[str] = (
                (stage / "timeouts").read_text().split()
                if (stage / "timeouts").exists()
                else []
            )
            return state, calls

    def test_capture_start_and_exhausted_budget(self: TestGPUSensors) -> None:
        state, calls = self.collect(capture_start=1790000000, budget=0)
        assert state["ts"] == 1790000000
        assert calls == []
        assert any("capture budget exhausted" in alarm for alarm in state["alarms"])
        assert not any(key.startswith("gpu/") for key in state["checked"])

    def test_gpu_timeout_comes_from_config(self: TestGPUSensors) -> None:
        self.collect()
        assert self.timeouts == ["15", "15"], "default per-call limit"
        self.collect(config={"gpu_timeout_s": 7})
        assert self.timeouts == ["7", "7"], "configured limit"
        bad: Any
        for bad in (0, -5, "10", True, None):
            self.collect(config={"gpu_timeout_s": bad})
            assert self.timeouts == ["15", "15"], f"invalid {bad!r} falls back"

    def test_modern_driver_keeps_counters_and_all_columns(self: TestGPUSensors) -> None:
        state: dict[str, Any]
        calls: list[list[str]]
        state, calls = self.collect()
        gpu: dict[str, Any]
        (gpu,) = state["gpus"]
        assert (gpu["core_c"], gpu["mem_c"], gpu["power_w"], gpu["power_limit_w"]) == (
            60,
            65,
            120.5,
            300,
        )
        assert (gpu["sw_thermal_s"], gpu["hw_thermal_s"]) == (1.5, 2)
        assert state["alarms"] == []
        assert len(calls) == 2

    def test_rejected_optional_counter_retries_from_either_stream(
        self: TestGPUSensors,
        subtests: pytest.Subtests,
    ) -> None:
        reason: str
        for reason in ("sw", "hw"):
            stream: str
            for stream in ("stdout", "stderr"):
                with subtests.test(reason=reason, stream=stream):
                    diagnostic: str = (
                        f'Field "clocks_event_reasons_counters.{reason}_thermal_slowdown" '
                        "is not a valid field to query.\n"
                    )
                    basic: str = gpu_csv(
                        sw="Active", ecc=3, retired="Yes", counters=False
                    )
                    state: dict[str, Any]
                    calls: list[list[str]]
                    state, calls = self.collect(
                        extended={stream: diagnostic, "status": 2},
                        basic={"stdout": basic},
                    )
                    gpu: dict[str, Any]
                    (gpu,) = state["gpus"]
                    assert (gpu["sw_thermal_s"], gpu["hw_thermal_s"]) == (None, None)
                    assert (
                        gpu["mem_c"],
                        gpu["ecc_uncorrected"],
                        gpu["retired_pending"],
                        gpu["power_w"],
                        gpu["power_limit_w"],
                    ) == (65, 3, True, 120.5, 300)
                    assert state["alarms"] == [
                        "GPU 0: thermal slowdown active (sw)",
                        "GPU 0: 3 uncorrected ECC errors since driver load",
                        "GPU 0: retired pages pending",
                    ]
                    assert "gpu/driver-mismatch" in state["checked"]
                    assert len(calls) == 3
                    assert "temperature.memory" in calls[1][0]
                    assert "clocks_event_reasons_counters" not in calls[1][0]

    def test_other_failures_do_not_retry_and_remain_alarms(
        self: TestGPUSensors,
        subtests: pytest.Subtests,
    ) -> None:
        status: int
        diagnostic: str
        for status, diagnostic in (
            (9, "Driver not loaded"),
            (124, ""),
            (2, 'Field "temperature.memory" is not a valid field to query.'),
        ):
            with subtests.test(status=status, diagnostic=diagnostic):
                state: dict[str, Any]
                calls: list[list[str]]
                state, calls = self.collect(
                    extended={"stderr": diagnostic, "status": status}
                )
                assert len(calls) == 2
                assert state["gpus"] == []
                assert any((f"exit {status}" in alarm for alarm in state["alarms"]))

    def test_failed_fallback_is_not_hidden_or_retried_again(
        self: TestGPUSensors,
    ) -> None:
        rejected: str = 'Field "clocks_event_reasons_counters.sw_thermal_slowdown" is not a valid field to query.'
        state: dict[str, Any]
        calls: list[list[str]]
        state, calls = self.collect(
            extended={"stdout": rejected, "status": 2},
            basic={"stderr": "Driver not loaded", "status": 9},
        )
        assert len(calls) == 3
        assert state["gpus"] == []
        assert state["alarms"] == ["collector: gpu: Driver not loadedexit 9"]

    def test_truncated_modern_row_is_not_mistaken_for_fallback(
        self: TestGPUSensors,
    ) -> None:
        state: dict[str, Any]
        state, _ = self.collect(csv=gpu_csv(counters=False))
        assert state["gpus"] == []
        assert state["alarms"][0].startswith("collector: gpu: unparsed line:")

    def test_absolute_core_and_memory_limits_keep_existing_rules(
        self: TestGPUSensors,
    ) -> None:
        temperature: str = """GPU 00000000:01:00.0
    GPU Shutdown Temp : 100 C
    GPU Slowdown Temp : 90 C
    GPU Max Operating Temp : 85 C
    Memory Max Operating Temp : 87 C
"""
        state: dict[str, Any]
        state, _ = self.collect(
            csv=gpu_csv(core=84, memory=86), temperature=temperature
        )
        assert state["alarms"] == [
            "GPU 0: memory 86 C >= max operating 87 C - 3",
            "GPU 0: core 84 C >= max operating 85 C - 3",
        ]
        limits: dict[str, float | None] = state["gpus"][0]["limits"]
        assert [
            limits[key] for key in ("shutdown", "slowdown", "max_op", "mem_max_op")
        ] == [100, 90, 85, 87]

    @pytest.mark.parametrize(
        "core,alarms", [(86, []), (87, ["GPU 0: core 87 C >= slowdown 90 C - 3"])]
    )
    def test_core_falls_back_to_slowdown_without_a_max_operating_limit(
        self: TestGPUSensors, core: int, alarms: list[str]
    ) -> None:
        state, _ = self.collect(
            csv=gpu_csv(core=core, memory=99),
            temperature="GPU 00000000:01:00.0\n    GPU Slowdown Temp : 90 C\n",
        )
        assert state["alarms"] == alarms
        assert "gpu/pci/0000:01:00.0/temp/core" in state["checked"]
        assert "gpu/pci/0000:01:00.0/temp/memory" not in state["checked"]
        assert "gpu/pci/0000:01:00.0/temp/tlimit" not in state["checked"]

    @pytest.mark.parametrize("current,threshold", [("N/A", "0"), ("1", "N/A")])
    def test_incomplete_tlimit_pair_allows_slowdown_fallback(
        self: TestGPUSensors, current: str, threshold: str
    ) -> None:
        state, _ = self.collect(
            csv=gpu_csv(core=88),
            temperature=tlimit_text(current, threshold)
            + "    GPU Slowdown Temp : 90 C\n",
        )
        assert state["alarms"] == ["GPU 0: core 88 C >= slowdown 90 C - 3"]
        assert "gpu/pci/0000:01:00.0/temp/tlimit" not in state["checked"]

    def test_usable_tlimit_and_absolute_limits_take_precedence_over_slowdown(
        self: TestGPUSensors,
    ) -> None:
        state, _ = self.collect(
            csv=gpu_csv(core=99),
            temperature=tlimit_text("9", "0") + "    GPU Slowdown Temp : 90 C\n",
        )
        assert state["alarms"] == []
        assert "gpu/pci/0000:01:00.0/temp/tlimit" in state["checked"]
        assert "gpu/pci/0000:01:00.0/temp/core" not in state["checked"]
        state, _ = self.collect(
            csv=gpu_csv(core=99),
            temperature="GPU 00000000:01:00.0\n    GPU Max Operating Temp : 85 C\n    GPU Slowdown Temp : 90 C\n",
        )
        assert state["alarms"] == ["GPU 0: core 99 C >= max operating 85 C - 3"]

    def test_slowdown_fallback_obeys_custom_and_disabled_margin(
        self: TestGPUSensors,
    ) -> None:
        limits = "GPU 00000000:01:00.0\n    GPU Slowdown Temp : 90 C\n"
        state, _ = self.collect(
            csv=gpu_csv(core=85),
            temperature=limits,
            config={"gpu_temp_alarm_margin_c": 5},
        )
        assert state["alarms"] == ["GPU 0: core 85 C >= slowdown 90 C - 5"]
        state, _ = self.collect(
            csv=gpu_csv(core=99, sw="Active"),
            temperature=limits,
            config={"gpu_temp_alarm_margin_c": None},
        )
        assert state["alarms"] == ["GPU 0: thermal slowdown active (sw)"]
        assert "gpu/pci/0000:01:00.0/temp" in state["checked"]

    @pytest.mark.parametrize("capture", ["gpu", "gpu-temp"])
    def test_failed_capture_cannot_clear_a_slowdown_temperature_alarm(
        self: TestGPUSensors, capture: str
    ) -> None:
        state, _ = self.collect(
            temperature="GPU 00000000:01:00.0\n    GPU Slowdown Temp : 90 C\n",
            files={f"{capture}.err": "exit 124\n"},
        )
        assert "gpu/pci/0000:01:00.0/temp/core" not in state["checked"]
        assert state["alarms"] == [f"collector: {capture}: exit 124"]

    @pytest.mark.parametrize("core,slowdown", [("N/A", "90"), ("60", "N/A")])
    def test_slowdown_fallback_needs_both_numeric_fields(
        self: TestGPUSensors, core: str, slowdown: str
    ) -> None:
        state, _ = self.collect(
            csv=gpu_csv(core=core),
            temperature=f"GPU 00000000:01:00.0\n    GPU Slowdown Temp : {slowdown} C\n",
        )
        assert state["alarms"] == []
        assert "gpu/pci/0000:01:00.0/temp/core" not in state["checked"]

    def test_old_and_new_tlimit_labels_use_relative_threshold(
        self: TestGPUSensors,
        subtests: pytest.Subtests,
    ) -> None:
        old: bool
        for old in (False, True):
            current: str
            threshold: str
            for current, threshold in (("2", "0"), ("-3", "-5"), ("3", "0")):
                with subtests.test(old=old, current=current, threshold=threshold):
                    state: dict[str, Any]
                    state, _ = self.collect(
                        temperature=tlimit_text(current, threshold, old=old)
                    )
                    assert state["alarms"] == [
                        f"GPU 0: T.Limit {current} C <= max operating {threshold} C + 3"
                    ]
                    limits: dict[str, float | None] = state["gpus"][0]["limits"]
                    assert limits["max_op"] is None
                    assert limits["mem_max_op"] is None
                    assert limits["current_tlimit"] == float(current)

    def test_far_or_unavailable_tlimit_has_no_temperature_alarm(
        self: TestGPUSensors,
        subtests: pytest.Subtests,
    ) -> None:
        current: str
        threshold: str
        for current, threshold in (
            ("4", "0"),
            ("-1", "-5"),
            ("N/A", "0"),
            ("1", "N/A"),
        ):
            with subtests.test(current=current, threshold=threshold):
                state: dict[str, Any]
                state, _ = self.collect(temperature=tlimit_text(current, threshold))
                assert state["alarms"] == []

    def test_tlimit_obeys_custom_and_disabled_margin(self: TestGPUSensors) -> None:
        state: dict[str, Any]
        state, _ = self.collect(
            temperature=tlimit_text("4"), config={"gpu_temp_alarm_margin_c": 5}
        )
        assert state["alarms"] == ["GPU 0: T.Limit 4 C <= max operating 0 C + 5"]
        state, _ = self.collect(
            csv=gpu_csv(sw="Active"),
            temperature=tlimit_text("-1"),
            config={"gpu_temp_alarm_margin_c": None},
        )
        assert state["alarms"] == ["GPU 0: thermal slowdown active (sw)"]

    def test_limits_match_bus_id_not_order_and_ignore_case(
        self: TestGPUSensors,
    ) -> None:
        csv: str = gpu_csv(bus="00000000:0a:00.0") + gpu_csv(
            index=1, bus="00000000:0b:00.0"
        )
        temperature: str = tlimit_text("9", bus="00000000:0B:00.0") + tlimit_text(
            "1", bus="00000000:0A:00.0"
        )
        state: dict[str, Any]
        state, _ = self.collect(csv=csv, temperature=temperature)
        assert state["alarms"] == ["GPU 0: T.Limit 1 C <= max operating 0 C + 3"]
        assert [gpu["limits"]["current_tlimit"] for gpu in state["gpus"]] == [1, 9]

    # ---- identity: a stable key per alarm, and what was really checked -------

    def test_keys_name_the_sensor_by_entity_and_the_gpu_by_pci_bus(
        self: TestGPUSensors,
    ) -> None:
        temps: str = (
            "Temp | 0Eh | ok | 3.1 | 32 degrees C\n"
            "Temp | 0Fh | cr | 3.2 | 99 degrees C\n"
            "Inlet Temp | 04h | nc | 7.1 | 45 degrees C\n"
        )
        state: dict[str, Any]
        state, _ = self.collect(
            csv=gpu_csv(sw="Active", ecc=2),
            files={
                "temp.txt": temps,
                "fan.txt": "Fan1 | 30h | ok | 7.1 | 17640 RPM\n",
            },
            config={"fan_rpm_alarm_above": 15000},
        )
        assert state["schema"] == 1
        assert state["alarm_items"] == [
            # The label gains "(3.2)" only because two sensors share the name;
            # the key carries the entity whether or not they do.
            {"key": "bmc/temp/Temp@3.2", "text": "Temp (3.2): status cr"},
            {"key": "bmc/temp/Inlet Temp@7.1", "text": "Inlet Temp: status nc"},
            {
                "key": "fans/ceiling/Fan1@7.1",
                "text": "fan Fan1: 17640 RPM over 15000 RPM ceiling (boost back on, manual override, or box hot)",
            },
            {
                "key": "gpu/pci/0000:01:00.0/slowdown",
                "text": "GPU 0: thermal slowdown active (sw)",
            },
            {
                "key": "gpu/pci/0000:01:00.0/ecc",
                "text": "GPU 0: 2 uncorrected ECC errors since driver load",
                "value": 2,
            },
        ]

    def test_a_failed_capture_leaves_its_alarms_unchecked(
        self: TestGPUSensors,
    ) -> None:
        def covered(state: dict[str, Any], key: str) -> bool:
            return any(
                key == prefix or key.startswith(prefix + "/")
                for prefix in state["checked"]
            )

        state: dict[str, Any]
        readings = {
            "fan.txt": "Fan1 | 30h | ok | 7.1 | 1200 RPM\n",
            "temp.txt": "Temp | 0Eh | ok | 3.1 | 32 degrees C\n",
        }
        state, _ = self.collect(
            files=readings,
            temperature="GPU 00000000:01:00.0\n    Memory Max Operating Temp : 95 C\n",
        )
        key: str
        for key in (
            "bmc/fan/Fan1@7.1",
            "bmc/temp/Temp@3.1",
            "fans/ceiling",
            "gpu/pci/0000:01:00.0/temp/memory",
            "gpu/pci/0000:01:00.0/slowdown",
            "capture/gpu",
            "unparsed/fan",
        ):
            assert covered(state, key), key

        # The BMC timed out on the fans; nvidia-smi answered the query but not -q.
        state, _ = self.collect(
            files={**readings, "fan.err": "exit 124\n", "gpu-temp.err": "exit 124\n"},
            config={"fan_rpm_alarm_above": 15000},
        )
        assert state["alarms"] == [
            "collector: fan: exit 124",
            "collector: gpu-temp: exit 124",
        ]
        for key in (
            "bmc/fan/Fan1@7.1",
            "fans/ceiling",
            "gpu/pci/0000:01:00.0/temp/memory",
        ):
            assert not covered(state, key), key
        for key in (
            "bmc/temp/Temp@3.1",
            "gpu/pci/0000:01:00.0/slowdown",
            "gpu/pci/0000:01:00.0/ecc",
        ):
            assert covered(state, key), key
        # With the temperature rules switched off there is nothing left to check.
        state, _ = self.collect(
            files={"gpu-temp.err": "exit 124\n"},
            config={"gpu_temp_alarm_margin_c": None},
        )
        assert covered(state, "gpu/pci/0000:01:00.0/temp/memory")
        # No BMC at all: its alarms are neither raised nor cleared.
        state, _ = self.collect(files={"no-bmc": ""})
        assert not covered(state, "bmc/temp/Temp@3.1")

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_a_driver_library_mismatch_remains_an_observed_alarm(
        self: TestGPUSensors,
        stream: str,
    ) -> None:
        # nvidia-smi after a driver update under the running module: exit 18 and
        # the message on stdout, for the query and for -q alike.
        mismatch: dict[str, str | int] = {
            stream: "Failed to initialize NVML: Driver/library version mismatch\n"
            "NVML library version: 580.190\n",
            "status": 18,
        }
        state, _ = self.collect(
            extended=mismatch, basic=mismatch, temperature=str(mismatch[stream])
        )
        # Exactly one diagnosis survives even if the server cannot inspect NVML.
        assert [a["key"] for a in state["alarm_items"]] == ["gpu/driver-mismatch"]
        assert "version mismatch" in state["alarms"][0]
        assert state["gpus"] == []
        assert "gpu/driver-mismatch" not in state["checked"]

    @pytest.mark.parametrize("csv", ["", "malformed\n", gpu_csv(bus="N/A")])
    def test_successful_capture_checks_driver_mismatch_without_valid_gpu_rows(
        self: TestGPUSensors, csv: str
    ) -> None:
        state, _ = self.collect(csv=csv)
        assert state["gpus"] == []
        assert "gpu/driver-mismatch" in state["checked"]
        assert not any(key.startswith("gpu/pci/") for key in state["checked"])

    def test_missing_nvidia_tool_does_not_check_driver_mismatch(
        self: TestGPUSensors,
    ) -> None:
        state, calls = self.collect(installed=False)
        assert calls == [] and self.timeouts == []
        assert state["gpus"] == [] and state["alarms"] == []
        assert "gpu/driver-mismatch" not in state["checked"]

    @pytest.mark.parametrize("status", [9, 124])
    def test_failed_nvidia_capture_does_not_check_driver_mismatch(
        self: TestGPUSensors, status: int
    ) -> None:
        state, _ = self.collect(extended={"status": status})
        assert "gpu/driver-mismatch" not in state["checked"]
        assert state["alarms"] == [f"collector: gpu: exit {status}"]


def test_voltage_rows_preserve_missing_readings_and_do_not_invent_alarms() -> None:
    state, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": (
                "Rail | 60h | ok | 7.1 | 12.1 Volts\n"
                "Rail | 61h | ns | 7.2 | No Reading\n"
                "Negative rail | 62h | ok | 7.3 | -12.2 Volts\n"
                "Off | 63h | ok | 7.4 | 0 Volts\n"
                "Wrong unit | 64h | ok | 7.5 | 12 Amps\n"
            )
        }
    )
    assert [(row["label"], row["value"], row["unit"]) for row in state["voltage"]] == [
        ("Rail (7.1)", 12.1, "V"),
        ("Rail (7.2)", None, "V"),
        ("Negative rail", -12.2, "V"),
        ("Off", 0, "V"),
        ("Wrong unit", None, "V"),
    ]
    assert not any(
        item["key"].startswith("bmc/voltage/") for item in state["alarm_items"]
    )


def test_voltage_rail_past_a_bmc_threshold_is_an_alarm() -> None:
    state, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": (
                "PS1 Voltage | 6Ch | cr | 10.1 | 182 Volts\n"
                "Rail | 60h | ok | 7.1 | 12.1 Volts\n"
            )
        }
    )
    assert [
        item for item in state["alarm_items"] if item["key"].startswith("bmc/voltage/")
    ] == [
        {"key": "bmc/voltage/ipmi:10.1:6ch", "text": "PS1 Voltage: status cr"},
    ]
    assert "bmc/voltage/ipmi:7.1:60h" in state["checked"]


@pytest.mark.parametrize("channel", ["unknown", "60h"])
def test_ambiguous_voltage_channels_cannot_clear_an_alarm(channel: str) -> None:
    snapshot, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": (
                f"Rail | {channel} | cr | 7.1 | 10 Volts\n"
                f"Rail | {channel} | ok | 7.1 | 5 Volts\n"
            )
        }
    )
    assert any(a["key"].startswith("bmc/voltage/") for a in snapshot["alarm_items"])
    assert not any(key.startswith("bmc/voltage/") for key in snapshot["checked"])


def test_voltage_channels_keep_distinct_history_after_rename_and_reordering() -> None:
    before, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": (
                "Rail | 60h | ok | 7.1 | 12.1 Volts\n"
                "Rail | 61h | ok | 7.1 | 5.0 Volts\n"
            )
        }
    )
    after, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": (
                "Renamed | 61h | ok | 7.1 | 5.1 Volts\n"
                "Rail | 60h | ok | 7.1 | 12.2 Volts\n"
            )
        }
    )
    assert [row["label"] for row in before["voltage"]] == [
        "Rail (7.1) [60h]",
        "Rail (7.1) [61h]",
    ]
    assert {row["id"] for row in before["voltage"]} == {
        row["id"] for row in after["voltage"]
    }
    assert len({row["id"] for row in before["voltage"]}) == 2
    assert before["voltage"][0]["id"] == after["voltage"][1]["id"]


@pytest.mark.parametrize("problem", ["timeout", "malformed"])
def test_partial_voltage_capture_is_unavailable_not_a_fresh_reading(
    problem: str,
) -> None:
    files = {"voltage.txt": "Rail | 60h | ok | 7.1 | 12.1 Volts\n"}
    if problem == "timeout":
        files["voltage.err"] = "exit 124\n"
    else:
        files["voltage.txt"] += "truncated row\n"
    snapshot, _ = TestGPUSensors().collect(files=files)
    assert snapshot["voltage_status"] == "error"
    assert snapshot["voltage"][0]["id"] == "ipmi:7.1:60h"
    assert snapshot["voltage"][0]["value"] is None


def test_voltage_inventory_distinguishes_empty_capture_from_no_bmc() -> None:
    empty, _ = TestGPUSensors().collect()
    absent, _ = TestGPUSensors().collect(files={"no-bmc": ""})
    assert empty["voltage"] == absent["voltage"] == []
    assert empty["voltage_status"] == "ok"
    assert absent["voltage_status"] == "unavailable"


def test_voltage_capture_cannot_starve_existing_gpu_reads(tmp_path: Path) -> None:
    # Advance Bash's SECONDS instead of sleeping: each command needs less than
    # its configured timeout, but all four BMC reads plus GPU retries exceed the
    # overall budget. Established health observations must finish first.
    bmc = SHELL[SHELL.index("capture_bmc() {") : SHELL.index("# RAPL.")]
    bmc = bmc.replace("[ -e /dev/ipmi0 ]", "true")
    script = (
        BOUNDS
        + r"""
tmp="$1"
SECONDS=0
capture_deadline=110
IPMI_TIMEOUT=20
GPU_TIMEOUT=15
ipmitool() { :; }
nvidia-smi() { :; }
timeout() {
    shift
    local limit="$1" command="$2" duration=14
    shift; shift
    [ "$command" != ipmitool ] || duration=19
    echo "$command $*" >> "$tmp/calls"
    if awk -v limit="$limit" -v duration="$duration" 'BEGIN {exit !(limit < duration)}'; then
        SECONDS=$((SECONDS + ${limit%.*}))
        return 124
    fi
    SECONDS=$((SECONDS + duration))
    if [[ "$*" == *clocks_event_reasons_counters* ]]; then
        echo 'Field "clocks_event_reasons_counters.sw_thermal_slowdown" is not a valid field to query' >&2
        return 1
    fi
    echo 'read completed'
}
"""
        + bmc
        + "\nSECONDS=$((SECONDS + 1))\n"
        + SHELL[SHELL.index("if command -v nvidia-smi") :]
    )
    subprocess.run(
        ["bash", "-c", script, "fixture", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[-1] == "ipmitool sdr type voltage"
    assert len([c for c in calls if c.startswith("nvidia-smi ")]) == 3
    assert (tmp_path / "gpu.err").read_text() == ""
    assert (tmp_path / "gpu-temp.err").read_text() == ""
    assert (tmp_path / "voltage.err").read_text() == "exit 124\n"


def test_power_rows_say_their_unit_and_which_is_the_total(tmp_path: Path) -> None:
    """The BMC's whole-machine reading is marked `total`, PSU amps are not Watts,
    and RAPL sockets are parts: consumers read these fields, never the names."""
    power: str = (
        "Current 1        | 6Ah | ok  | 10.1 | 0.60 Amps\n"
        "PS1 Input Power  | 70h | ok  | 10.1 | 120 Watts\n"
        "Pwr Consumption  | 77h | ok  |  7.1 | 238 Watts\n"
        "Current 2        | 6Bh | ns  | 10.2 | No Reading\n"
    )
    rapl1: str = (
        "100.0\n/sys/class/powercap/intel-rapl:0 package-0 1000000 262143328850\n"
    )
    rapl2: str = (
        "101.0\n/sys/class/powercap/intel-rapl:0 package-0 51000000 262143328850\n"
    )
    files: dict[str, str] = {
        "capture-start": f"{int(time.time())}\n",
        "fan.txt": "",
        "temp.txt": "",
        "power.txt": power,
        "voltage.txt": "",
        "rapl1.txt": rapl1,
        "rapl2.txt": rapl2,
        "gpu.txt": "",
        "gpu-temp.txt": "",
        "config.json": "{}",
    }
    name: str
    text: str
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    out: Path = tmp_path / "sensors.json"
    subprocess.run(
        [sys.executable, "-", str(tmp_path), str(out)],
        input=PYTHON,
        text=True,
        env=dict(os.environ, HEALTH_CONFIG=str(tmp_path / "config.json")),
        check=True,
        capture_output=True,
        timeout=10,
    )
    rows: list[dict[str, Any]] = json.loads(out.read_text())["power"]
    assert [(r["label"], r["unit"], r["total"]) for r in rows] == [
        ("Current 1", "A", False),
        ("PS1 Input Power", "W", False),
        ("Pwr Consumption", "W", True),
        ("Current 2", None, False),
        ("CPU 0", "W", False),
    ]
    assert rows[-1]["value"] == 50.0


def voltage_plan(
    tmp_path: Path, config: Any, previous: Any, now: int = 1000
) -> dict[str, Any]:
    (tmp_path / "capture-start").write_text(str(now))
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "boot-id").write_text("boot-a")
    out = tmp_path / "sensors.json"
    out.write_text(json.dumps(previous))
    code = SHELL.split("<<'PLAN' || exit 1\n", 1)[1].split("\nPLAN", 1)[0]
    subprocess.run(
        [sys.executable, "-", str(tmp_path), str(out)],
        input=code,
        text=True,
        env={
            **os.environ,
            "HEALTH_CONFIG": str(tmp_path / "config.json"),
            "HEALTH_BOOT_ID": str(tmp_path / "boot-id"),
        },
        check=True,
        capture_output=True,
    )
    return json.loads((tmp_path / "voltage-plan.json").read_text())


@pytest.mark.parametrize("status", ["ok", "error"])
def test_voltage_schedule_waits_after_success_and_failure(
    tmp_path: Path, status: str
) -> None:
    previous = {
        "schema": 1,
        "boot_id": "boot-a",
        "voltage_status": status,
        "voltage": [],
        "voltage_observed_at": 100,
        "voltage_every_s": 900,
        "power_good_policy": "asserted",
    }
    assert voltage_plan(tmp_path, {}, {}, 100)["mode"] == "poll"
    assert voltage_plan(tmp_path, {}, previous, 969)["mode"] == "cached"
    # Due 30 s early, so timer jitter never pushes a read a whole cycle late.
    assert voltage_plan(tmp_path, {}, previous, 970)["mode"] == "poll"
    assert voltage_plan(tmp_path, {}, previous, 99)["mode"] == "poll"
    assert (
        voltage_plan(tmp_path, {}, {**previous, "boot_id": "old"}, 999)["mode"]
        == "poll"
    )
    assert (
        voltage_plan(
            tmp_path, {"bmc_tables": {"voltage": {"every_s": 1800}}}, previous, 999
        )["mode"]
        == "poll"
    )
    assert (
        voltage_plan(tmp_path, {"bmc_tables": {"voltage": False}}, previous)["mode"]
        == "disabled"
    )
    assert (
        voltage_plan(tmp_path, {}, {**previous, "voltage_status": "disabled"}, 999)[
            "mode"
        ]
        == "poll"
    )


@pytest.mark.parametrize(
    "config",
    [
        {"bmc_tables": {"voltage": setting}}
        for setting in (
            True,
            0,
            -1,
            "900",
            {"every_s": 0},
            {"every_s": True},
            {"every_s": None},
        )
    ]
    + [{"bmc_tables": []}, {"bmc_tables": {"volts": False}}],
)
def test_bad_bmc_table_setting_keeps_defaults_and_reports_it(
    tmp_path: Path, config: Any
) -> None:
    """A typo must not stop the run: every table keeps working on its default,
    and the main stage alarms config/bmc_tables with the reason."""
    plan = voltage_plan(tmp_path, config, {})
    assert plan == {"mode": "poll", "every_s": 900, "previous": {}}
    problems = (tmp_path / "bmc-config-problems").read_text()
    assert "bmc_tables" in problems
    fixture = TestGPUSensors()
    snap, _ = fixture.collect(files={"bmc-config-problems": problems})
    assert any(i["key"] == "config/bmc_tables" for i in snap["alarm_items"])
    clean, _ = fixture.collect(files={"bmc-config-problems": ""})
    assert "config/bmc_tables" in clean["checked"]


def test_voltage_cache_retains_evidence_without_claiming_checks() -> None:
    fixture = TestGPUSensors()
    initial, _ = fixture.collect(
        files={"voltage.txt": "Rail | 60h | cr | 7.1 | 12.0 Volts\n"}, capture_start=100
    )
    plan = {"mode": "cached", "every_s": 900, "previous": initial}
    cached, _ = fixture.collect(
        files={"voltage-plan.json": json.dumps(plan)}, capture_start=160
    )
    assert cached["voltage"] == initial["voltage"]
    assert cached["voltage_observed_at"] == 100
    assert cached["voltage_polled"] is False
    # The last read's fault is still current: listed with this minute's alarms.
    assert cached["alarm_items"] == initial["alarm_items"]
    assert cached["alarms"] == initial["alarms"]
    assert cached["voltage_alarm_items"] == initial["alarm_items"]
    assert cached["voltage_checked"] == initial["voltage_checked"]
    assert "bmc/voltage/ipmi:7.1:60h" in cached["voltage_checked"]
    assert not any(
        "voltage" in key or key in ("capture", "unparsed") for key in cached["checked"]
    )
    plan["mode"] = "disabled"
    disabled, _ = fixture.collect(files={"voltage-plan.json": json.dumps(plan)})
    assert disabled["voltage_status"] == "disabled"
    assert disabled["voltage"] == []
    assert disabled["voltage_observed_at"] is None
    assert not disabled["voltage_polled"]


def test_asserted_power_good_flag_is_an_alarm() -> None:
    """ipmitool prints ok for every discrete sensor; a PG flag's fault is only
    in its reading. Other discrete flags are not judged (vendor conventions)."""
    snap, _ = TestGPUSensors().collect(
        files={
            "voltage.txt": "VCORE PG | 61h | ok | 3.1 | State Asserted\n"
            "PS1 PG Fail | 62h | ok | 10.1 | State Deasserted\n"
            "Other Flag | 63h | ok | 7.1 | State Asserted\n"
            "CPU_PG | 64h | ok | 3.1 | State Asserted\n"
            "UPGRADE | 65h | ok | 3.1 | State Asserted\n"
        }
    )
    keys = [i["key"] for i in snap["alarm_items"]]
    assert keys == ["bmc/voltage/ipmi:3.1:61h", "bmc/voltage/ipmi:3.1:64h"]
    assert "power-good fault" in snap["alarm_items"][0]["text"]
    assert "bmc/voltage/ipmi:10.1:62h" in snap["checked"]


@pytest.mark.parametrize(
    "setting,alarmed,config_alarm",
    [
        ("deasserted", ["62h"], False),
        (None, [], False),
        ("on", ["61h"], True),
    ],
)
def test_power_good_fault_state_is_per_machine(
    setting: Any, alarmed: list[str], config_alarm: bool
) -> None:
    """Which flag state is the fault is the vendor's choice; null switches the
    rule off; a bad value alarms and keeps Dell's default."""
    snap, _ = TestGPUSensors().collect(
        config={"power_good_fault_state": setting},
        files={
            "voltage.txt": "VCORE PG | 61h | ok | 3.1 | State Asserted\n"
            "DIMM PG | 62h | ok | 3.1 | State Deasserted\n"
        },
    )
    keys = [i["key"] for i in snap["alarm_items"]]
    assert [k for k in keys if k.startswith("bmc/")] == [
        f"bmc/voltage/ipmi:3.1:{channel}" for channel in alarmed
    ]
    assert ("config/power_good_fault_state" in keys) is config_alarm
    assert snap["power_good_policy"] == setting


def test_power_good_rule_change_forces_voltage_read(tmp_path: Path) -> None:
    previous = {
        "schema": 1,
        "boot_id": "boot-a",
        "voltage": [],
        "voltage_status": "ok",
        "voltage_every_s": 900,
        "voltage_observed_at": 100,
        "power_good_policy": "asserted",
    }
    assert voltage_plan(tmp_path, {}, previous, 200)["mode"] == "cached"
    config = {"power_good_fault_state": "deasserted"}
    assert voltage_plan(tmp_path, config, previous, 200)["mode"] == "poll"


@pytest.mark.parametrize("mode", ["cached", "disabled"])
def test_skipped_voltage_never_calls_ipmitool(tmp_path: Path, mode: str) -> None:
    (tmp_path / "voltage-mode").write_text(mode)
    subprocess.run(
        [
            "bash",
            "-c",
            'set -eu\ntmp="$1"\nbounded_timeout() { exit 99; }\n' + VOLTAGE_CAPTURE,
            "fixture",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
    )
    assert (tmp_path / "voltage.err").read_text() == ""


@pytest.mark.parametrize(
    "table,field,default",
    [
        ("fan", "fans", 60),
        ("temperature", "temps", 60),
        ("current", "power", 60),
        ("voltage", "voltage", 900),
    ],
)
def test_each_bmc_table_has_independent_schedule(
    tmp_path: Path, table: str, field: str, default: int
) -> None:
    previous = {
        "schema": 1,
        "boot_id": "boot-a",
        field: [],
        f"{table}_status": "ok",
        f"{table}_every_s": default,
        "power_good_policy": "asserted",
        f"{table}_observed_at": 110,
        f"{table}_scheduled_at": 100,
    }
    voltage_plan(tmp_path, {}, previous, 129)
    assert json.loads((tmp_path / f"{table}-plan.json").read_text())["mode"] == "cached"
    # A run 59 s after the last one still reads a 60-second table.
    voltage_plan(tmp_path, {}, previous, 159 if default == 60 else 100 + default)
    assert json.loads((tmp_path / f"{table}-plan.json").read_text())["mode"] == "poll"
    voltage_plan(tmp_path, {"bmc_tables": {table: False}}, previous, 159)
    assert (
        json.loads((tmp_path / f"{table}-plan.json").read_text())["mode"] == "disabled"
    )
    voltage_plan(tmp_path, {}, {**previous, f"{table}_status": "disabled"}, 159)
    assert json.loads((tmp_path / f"{table}-plan.json").read_text())["mode"] == "poll"
    # An invalid setting falls back to the default interval, so the cache taken
    # at that interval is still valid.
    voltage_plan(tmp_path, {"bmc_tables": {table: {"every_s": -1}}}, previous, 129)
    plan = json.loads((tmp_path / f"{table}-plan.json").read_text())
    assert plan["mode"] == "cached" and plan["every_s"] == default


def test_cached_bmc_tables_preserve_evidence_without_caching_rapl() -> None:
    fixture = TestGPUSensors()
    config = {"fan_rpm_alarm_above": 1000}
    rapl = {
        "rapl1.txt": "100\n/sys/class/powercap/intel-rapl:0 package-0 0 1000000000\n",
        "rapl2.txt": "101\n/sys/class/powercap/intel-rapl:0 package-0 10000000 1000000000\n",
    }
    initial, _ = fixture.collect(
        config=config,
        capture_start=100,
        files={
            **rapl,
            "fan.txt": "Fan | 30h | cr | 7.1 | 1200 RPM\n",
            "temp.txt": "Temp | 0Eh | cr | 3.1 | 80 degrees C\n",
            "power.txt": "Pwr Consumption | 77h | cr | 7.1 | 300 Watts\n",
            "voltage.txt": "Rail | 60h | cr | 7.1 | 12 Volts\n",
        },
    )
    plans = {
        f"{table}-plan.json": json.dumps(
            {"mode": "cached", "every_s": 900, "previous": initial}
        )
        for table in ("fan", "temperature", "current", "voltage")
    }
    cached, _ = fixture.collect(
        config=config, capture_start=160, files={**rapl, **plans}
    )
    assert cached["alarm_items"] == [
        item
        for table in ("fan", "temperature", "current", "voltage")
        for item in initial[f"{table}_alarm_items"]
    ]
    assert not any(
        key.startswith(
            ("bmc/", "fans/ceiling", "capture/fan", "capture/temp", "capture/power")
        )
        for key in cached["checked"]
    )
    for table in ("fan", "temperature", "current", "voltage"):
        assert cached[f"{table}_observed_at"] == 100
        assert cached[f"{table}_alarm_items"] == initial[f"{table}_alarm_items"]
        assert cached[f"{table}_alarm_items"]
    assert len([r for r in cached["power"] if r["entity"] == "rapl"]) == 1
    disabled = {
        name: json.dumps({"mode": "disabled", "every_s": None}) for name in plans
    }
    off, _ = fixture.collect(config=config, files={**rapl, **disabled})
    assert off["fans"] == off["temps"] == off["voltage"] == []
    assert len(off["power"]) == 1 and off["power"][0]["entity"] == "rapl"
    for table in ("fan", "temperature", "current", "voltage"):
        assert off[f"{table}_status"] == "disabled"
        assert off[f"{table}_observed_at"] is None


def test_fan_rule_change_forces_new_evidence(tmp_path: Path) -> None:
    prior = {
        "schema": 1,
        "boot_id": "boot-a",
        "fans": [],
        "fan_status": "ok",
        "fan_every_s": 900,
        "fan_observed_at": 100,
        "fan_policy": 1000,
    }
    config = {"bmc_tables": {"fan": {"every_s": 900}}, "fan_rpm_alarm_above": 2000}
    voltage_plan(tmp_path, config, prior, 160)
    assert json.loads((tmp_path / "fan-plan.json").read_text())["mode"] == "poll"
