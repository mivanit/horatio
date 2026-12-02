"""Presence is kernel inventory evidence, independent of SMART and browser reads."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest


def inventory(*devices: tuple[str, list[str]], errors: list[str] | None = None) -> Any:
    from horatio.storage import Inventory

    return Inventory(
        {
            name: {
                "device": name,
                "id": ids[0] if ids else "boot:test:" + name,
                "identity_candidates": ids,
                "model": "Test disk",
                "identity_errors": [],
            }
            for name, ids in devices
        },
        {name for name, _ in devices},
        errors or [],
    )


def observed(previous: Any, current: Any, now: float = 1000, **settings: Any) -> Any:
    from horatio import drive_presence

    return drive_presence.observe(
        previous, current, drive_presence.settings(settings), now
    )


def test_default_on_and_explicit_policy_validation() -> None:
    from horatio import core, drive_presence

    assert core.DRIVE_PRESENCE_CONFIG == {
        "enabled": True,
        "include": [],
        "exclude": [],
        "critical": [],
        "bays": [],
    }
    for value in (
        False,
        {"enabled": 1},
        {"exclude": ["sda"]},
        {"exclude": ["wwid:*"]},
        {"exclude": ["path:"]},
        {"include": ["size:*"]},
        {"bays": ["pci-0\n"]},
        {"unexpected": True},
    ):
        if value == {"exclude": ["wwid:*"]}:
            # '*' is literal, never a glob or a device-name wildcard.
            assert drive_presence.settings(value)["exclude"] == ["wwid:*"]
        else:
            with pytest.raises(ValueError):
                drive_presence.settings(value)


def test_rename_return_and_same_name_replacement() -> None:
    from horatio import drive_presence

    first, _, learned = observed(None, inventory(("sda", ["wwid:one"])))
    assert learned and not drive_presence.findings(first)[0]
    renamed, _, learned = observed(first, inventory(("sdd", ["wwid:one"])), 1030)
    assert not learned and renamed["drives"]["wwid:one"]["status"] == "present"
    replaced, _, learned = observed(renamed, inventory(("sdd", ["wwid:two"])), 1060)
    assert learned and replaced["drives"]["wwid:one"]["status"] == "missing"
    assert drive_presence.findings(replaced)[0][0]["severity"] == "warning"
    returned, _, _ = observed(
        replaced, inventory(("sdf", ["wwid:one"]), ("sdd", ["wwid:two"])), 1090
    )
    assert not drive_presence.findings(returned)[0]
    assert first["drives"]["wwid:one"]["last_seen"] == 1000, "observer is pure"


def test_missing_wwid_uses_known_alias_and_stronger_identity_keeps_expectation() -> (
    None
):
    first, _, _ = observed(None, inventory(("sda", ["udev:model_serial"])))
    stronger, _, learned = observed(
        first, inventory(("sdb", ["wwid:new", "udev:model_serial"])), 1030
    )
    assert not learned and set(stronger["drives"]) == {"udev:model_serial"}
    fallback, _, _ = observed(stronger, inventory(("sdc", ["udev:model_serial"])), 1060)
    assert fallback["drives"]["udev:model_serial"]["status"] == "present"
    assert fallback["drives"]["udev:model_serial"]["aliases"] == [
        "udev:model_serial",
        "wwid:new",
    ]


def test_later_serial_survives_restart_and_loss_of_wwid_and_model(
    tmp_path: Path,
) -> None:
    from horatio import drive_presence, storage

    sysfs, udev = tmp_path / "sys", tmp_path / "udev"
    disk = sysfs / "sda"
    (disk / "device").mkdir(parents=True)
    (disk / "slaves").mkdir()
    (disk / "wwid").write_text("one")
    (disk / "device/model").write_text("Disk")
    first, _, _ = observed(None, storage.read_inventory(sysfs, tmp_path / "boot", udev))
    assert first["drives"]["wwid:one"]["serial"] == ""

    (disk / "device/serial").write_text("S1")
    second, _, learned = observed(
        first, storage.read_inventory(sysfs, tmp_path / "boot", udev), 1030
    )
    assert not learned and second["drives"]["wwid:one"]["serial"] == "S1"
    saved = drive_presence.load(json.loads(json.dumps(second)))
    (disk / "wwid").unlink()
    (disk / "device/model").unlink()
    third, _, learned = observed(
        saved, storage.read_inventory(sysfs, tmp_path / "new-boot", udev), 1060
    )
    assert not learned and set(third["drives"]) == {"wwid:one"}
    assert third["drives"]["wwid:one"]["status"] == "present"
    assert not drive_presence.findings(third)[0]


def test_conflicting_serial_does_not_rewrite_a_matched_identity() -> None:
    from horatio import drive_presence

    first_scan = inventory(("sda", ["wwid:one", "serial:Test disk:S1"]))
    first_scan.devices["sda"]["serial"] = "S1"
    first, _, _ = observed(None, first_scan)
    changed = inventory(("sda", ["wwid:one", "serial:Test disk:S2"]))
    changed.devices["sda"]["serial"] = "S2"
    result, _, learned = observed(first, changed, 1030)
    row = result["drives"]["wwid:one"]
    assert not learned and row["status"] == "unknown"
    assert row["serial"] == "S1" and row["last_seen"] == 1000
    assert "serial:Test disk:S2" not in row["aliases"]
    assert [item["key"] for item in drive_presence.findings(result)[0]] == [
        drive_presence.CHECK_KEY
    ]


def test_later_duplicate_serial_is_not_adopted_as_a_fallback() -> None:
    first, _, _ = observed(None, inventory(("sda", ["wwid:one"])))
    duplicate = inventory(
        ("sda", ["wwid:one", "serial:Test disk:common"]),
        ("sdb", ["wwid:two", "serial:Test disk:common"]),
    )
    for row in duplicate.devices.values():
        row["serial"] = "common"
    result, _, _ = observed(first, duplicate, 1030)
    assert result["drives"]["wwid:one"]["status"] == "present"
    assert result["drives"]["wwid:one"]["serial"] == ""
    assert "serial:Test disk:common" not in result["drives"]["wwid:one"]["aliases"]


@pytest.mark.parametrize("unknown", ["unidentified", "inventory", "identity_error"])
def test_only_an_unreadable_inventory_suspends_absence(unknown: str) -> None:
    """Alarms are cheap: one unidentifiable device is reported, not a reason to
    stop watching every other drive."""
    from horatio import drive_presence

    first, _, _ = observed(
        None, inventory(("sda", ["wwid:one"]), ("sdb", ["wwid:two"]))
    )
    current = inventory(("sdb", ["wwid:two"]))
    if unknown == "unidentified":
        current.devices["sdc"] = {
            "device": "sdc",
            "id": "boot:b:sdc",
            "identity_candidates": [],
        }
    elif unknown == "inventory":
        current.errors.append("Cannot classify a device")
    else:
        current.devices["sdc"] = {
            "device": "sdc",
            "id": "wwid:other",
            "identity_errors": ["Unreadable serial"],
        }
    result, _, learned = observed(first, current, 1030)
    assert not learned
    assert result["drives"]["wwid:two"]["status"] == "present"
    items, checked = drive_presence.findings(result)
    key = drive_presence.alarm_key("wwid:one")
    if unknown == "inventory":
        assert result["drives"]["wwid:one"]["status"] == "unknown"
        assert [item["key"] for item in items] == [drive_presence.CHECK_KEY]
        assert key not in checked
    else:
        assert result["drives"]["wwid:one"]["status"] == "missing"
        assert [item["key"] for item in items] == [drive_presence.CHECK_KEY, key]
        assert "sdc" in items[0]["text"]


def test_duplicate_identity_remains_ambiguous_after_restart_and_one_disappears() -> (
    None
):
    from horatio import drive_presence

    first, _, _ = observed(None, inventory(("sda", ["wwid:duplicate"])))
    duplicate, _, _ = observed(
        first, inventory(("sda", ["wwid:duplicate"]), ("sdb", ["wwid:duplicate"])), 1030
    )
    after_restart = drive_presence.load(json.loads(json.dumps(duplicate)))
    one, _, _ = observed(after_restart, inventory(("sdc", ["wwid:duplicate"])), 1060)
    assert one["drives"]["wwid:duplicate"]["status"] == "unknown"
    assert one["ambiguous"] == ["wwid:duplicate"]


def test_duplicate_weak_alias_does_not_hide_distinct_wwids() -> None:
    first, _, _ = observed(
        None, inventory(("sda", ["wwid:one", "serial:model:common"]))
    )
    both, _, learned = observed(
        first,
        inventory(
            ("sda", ["wwid:one", "serial:model:common"]),
            ("sdb", ["wwid:two", "serial:model:common"]),
        ),
        1030,
    )
    assert learned and set(both["drives"]) == {"wwid:one", "wwid:two"}
    assert all(row["status"] == "present" for row in both["drives"].values())
    absent, _, _ = observed(both, inventory(), 1060)
    assert all(row["status"] == "missing" for row in absent["drives"].values())


def test_disable_exclude_and_reenable_preserve_expectation() -> None:
    from horatio import drive_presence

    first, _, _ = observed(None, inventory(("sda", ["wwid:one"])))
    key = drive_presence.alarm_key("wwid:one")
    disabled, retire, _ = observed(first, inventory(), enabled=False)
    assert retire == {key: "monitoring_disabled"}
    assert disabled["drives"]["wwid:one"]["status"] == "excluded"
    excluded, retire, _ = observed(first, inventory(), exclude=["wwid:one"])
    assert retire == {key: "expectation_excluded"}
    assert not drive_presence.findings(excluded)[0]
    resumed, _, _ = observed(excluded, inventory(), 1030)
    assert resumed["drives"]["wwid:one"]["status"] == "missing"


def test_inventory_retains_aliases_without_changing_display_ids(tmp_path: Path) -> None:
    from horatio import storage

    root, udev = tmp_path / "block", tmp_path / "udev"
    udev.mkdir()
    drive = root / "sda"
    (drive / "slaves").mkdir(parents=True)
    (drive / "device").mkdir()
    (drive / "wwid").write_text("naa.one")
    (drive / "device/serial").write_text("serial1")
    (drive / "device/model").write_text("disk")
    (drive / "dev").write_text("8:0")
    (udev / "b8:0").write_text(
        "E:ID_SERIAL=disk_serial1\nE:ID_SERIAL_SHORT=serial1\nE:ID_BUS=ata\n"
    )
    current = storage.read_inventory(root, tmp_path / "boot", udev)
    assert current.devices["sda"]["id"] == "wwid:naa.one"
    assert current.devices["sda"]["identity_candidates"] == [
        "wwid:naa.one",
        "serial:disk:serial1",
        "udev:disk_serial1",
    ]
    first, _, _ = observed(None, current)
    (drive / "wwid").unlink()
    returned, _, _ = observed(
        first, storage.read_inventory(root, tmp_path / "boot", udev), 1030
    )
    assert returned["drives"]["wwid:naa.one"]["status"] == "present"


def test_presence_alarm_does_not_expire_but_unrelated_fault_does() -> None:
    from horatio import alarm_state, drive_presence

    key = drive_presence.alarm_key("wwid:one")
    known, _ = alarm_state.track_alarms(
        None,
        [{"key": key, "text": "missing"}, {"key": "smart/S1/health", "text": "bad"}],
        [],
        100,
        3,
    )
    for now in (200, 300, 400):
        known, _ = alarm_state.track_alarms(known, [], [], now, 3, held_expire_sec=1)
    assert set(known) == {key}
    assert known[key]["unchecked_since"] == 200
    known, _ = alarm_state.track_alarms(known, [], [key], 500, 3)
    assert known[key]["absent"] == 1
    known, _ = alarm_state.track_alarms(known, [], [], 530, 3)
    assert "absent" not in known[key]


def test_model_disappearance_does_not_change_presence_identity(tmp_path: Path) -> None:
    from horatio import storage

    root = tmp_path / "block"
    disk = root / "sda"
    (disk / "slaves").mkdir(parents=True)
    (disk / "device").mkdir()
    (disk / "device/serial").write_text("S1")
    (disk / "device/model").write_text("Disk")
    first, _, _ = observed(
        None, storage.read_inventory(root, tmp_path / "boot", tmp_path / "udev")
    )
    (disk / "device/model").unlink()
    second, _, learned = observed(
        first, storage.read_inventory(root, tmp_path / "boot", tmp_path / "udev"), 1030
    )
    assert not learned
    assert set(second["drives"]) == {"serial:Disk:S1"}
    assert second["drives"]["serial:Disk:S1"]["status"] == "present"


def test_conflicting_wwid_cannot_match_on_weaker_alias() -> None:
    from horatio import drive_presence

    first, _, _ = observed(None, inventory(("sda", ["wwid:one", "udev:Disk_S1"])))
    second, _, learned = observed(
        first, inventory(("sda", ["wwid:two", "udev:Disk_S1"])), 1030
    )
    assert not learned
    assert second["drives"]["wwid:one"]["status"] == "unknown"
    assert drive_presence.findings(second)[0][0]["key"] == drive_presence.CHECK_KEY


def test_registry_survives_save_and_source_update_and_bad_registry_stays_blocked(
    tmp_path: Path,
) -> None:
    from horatio import alarm_state, drive_presence

    registry, _, _ = observed(None, inventory(("sda", ["wwid:one"])))
    memory = {
        "dashboard": {
            "ts": 1000,
            "boot_id": "boot",
            "alarms": {},
            "drive_registry": registry,
        }
    }
    alarm_state.observe_alarms(memory, "dashboard", [], [], 1030, "boot")
    assert memory["dashboard"]["drive_registry"] == registry
    path = tmp_path / "memory.json"
    alarm_state._save_alarm_memory(memory, path)
    assert alarm_state._load_alarm_memory(path) == memory
    memory["dashboard"]["drive_registry"]["drives"]["wwid:one"]["last_seen"] = "bad"
    alarm_state._save_alarm_memory(memory, path)
    loaded = alarm_state._load_alarm_memory(path)
    broken = loaded["dashboard"]["drive_registry"]
    assert (
        broken["blocked"]
        and broken["evidence"] == memory["dashboard"]["drive_registry"]
    )
    alarm_state.observe_alarms(loaded, "dashboard", [], [], 1060, "boot")
    alarm_state._save_alarm_memory(loaded, path)
    assert alarm_state._load_alarm_memory(path)["dashboard"]["drive_registry"] == broken
    assert (
        drive_presence.observe(
            broken, inventory(("sdb", ["wwid:new"])), drive_presence.settings({}), 1090
        )[0]
        == broken
    )


@pytest.mark.parametrize(
    "field,value", [("last_seen", 10**1000), ("status", {}), ("status", [])]
)
def test_malformed_saved_drive_fields_block_instead_of_crashing(
    field: str, value: Any
) -> None:
    from horatio import drive_presence

    registry, _, _ = observed(None, inventory(("sda", ["wwid:one"])))
    registry["drives"]["wwid:one"][field] = value
    loaded = drive_presence.load(registry)
    assert loaded["blocked"] and loaded["evidence"] == registry


def test_invalid_whole_memory_preserves_evidence_and_blocks_baseline(
    tmp_path: Path,
) -> None:
    from horatio import alarm_state

    path = tmp_path / "memory.json"
    path.write_text('{"dashboard": broken')
    memory = alarm_state._load_alarm_memory(path)
    assert memory["dashboard"]["drive_registry"]["evidence"] == path.read_text()
    alarm_state._save_alarm_memory(memory, path)
    assert alarm_state._load_alarm_memory(path)["dashboard"]["drive_registry"][
        "blocked"
    ]


def world(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, dict[str, Any]]:
    from horatio import alarm_state, alarms, system

    state = {"inventory": inventory(("sda", ["wwid:one"]))}
    monkeypatch.setattr(system, "_disk_inventory", lambda: state["inventory"])
    monkeypatch.setattr(
        alarms, "_server_findings_or_none", lambda: {"alarm_items": [], "checked": []}
    )
    monkeypatch.setattr(system, "_get_storage_health", lambda *a: {"status": "missing"})
    return alarm_state, alarms, state


def test_unreadable_state_cannot_be_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from horatio import alarm_state

    path = tmp_path / "memory.json"
    original = '{"dashboard": {"ts": 1000, "alarms": {}}}'
    path.write_text(original)
    read = Path.read_text

    def fail(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            raise PermissionError("permission denied")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    memory = alarm_state._load_alarm_memory(path)
    assert memory["dashboard"]["drive_registry"]["blocked"]
    with pytest.raises(OSError, match="Refusing to overwrite"):
        alarm_state._save_alarm_memory(memory, path)
    monkeypatch.setattr(Path, "read_text", read)
    assert path.read_text() == original
    repaired = alarm_state._load_alarm_memory(path)
    alarm_state._save_alarm_memory(repaired, path)


def test_tracker_reboot_missing_notification_and_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, drive_presence, notify

    alarm_state, alarms, state = world(monkeypatch)
    asyncio.run(alarms.track_alarms_once())
    registry = alarm_state._load_alarm_memory()["dashboard"]["drive_registry"]
    assert "wwid:one" in registry["drives"]
    alarm_state._alarm_memory = alarm_state._load_alarm_memory()
    monkeypatch.setattr(core, "_BOOT_ID", "another-boot")
    state["inventory"] = inventory()
    asyncio.run(alarms.track_alarms_once())
    key = drive_presence.alarm_key("wwid:one")
    fault = alarm_state._alarm_memory["dashboard"]["alarms"][key]
    assert fault["severity"] == "warning"
    assert (
        notify._event_line(
            {"source": "dashboard", "event": "raised", **fault, "initial": True}
        )
        is not None
    )
    state["inventory"] = inventory(("sdd", ["wwid:one"]))
    for _ in range(3):
        asyncio.run(alarms.track_alarms_once())
    assert key not in alarm_state._alarm_memory["dashboard"]["alarms"]


@pytest.mark.parametrize("failing_step", ["_save_alarm_memory", "_append_events"])
def test_retirement_fresh_check_save_failure_and_relearning(
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
) -> None:
    from horatio import drive_presence

    alarm_state, alarms, state = world(monkeypatch)
    asyncio.run(alarms.track_alarms_once())
    state["inventory"] = inventory()
    asyncio.run(alarms.track_alarms_once())
    key = drive_presence.alarm_key("wwid:one")
    since = alarm_state._alarm_memory["dashboard"]["alarms"][key]["since"]
    body = {"source": "dashboard", "key": key, "since": since}
    assert (
        asyncio.run(
            alarms._apply_alarm_action("retire", {**body, "since": since - 1})
        ).status_code
        == 409
    )
    state["inventory"] = inventory(("sdc", ["wwid:one"]))
    assert asyncio.run(alarms._apply_alarm_action("retire", body)).status_code == 409
    state["inventory"] = inventory(errors=["read failed"])
    assert asyncio.run(alarms._apply_alarm_action("retire", body)).status_code == 409
    state["inventory"] = inventory()
    before = copy.deepcopy(alarm_state._alarm_memory)
    monkeypatch.setattr(
        alarm_state,
        "get_hw_sensors",
        lambda: {"alarm_items": [], "checked": [], "notes": []},
    )
    real_save = getattr(alarm_state, failing_step)

    def fail(*args: Any) -> None:
        raise OSError("full disk")

    monkeypatch.setattr(alarm_state, failing_step, fail)
    assert asyncio.run(alarms._apply_alarm_action("retire", body)).status_code == 503
    assert alarm_state._alarm_memory == before
    monkeypatch.setattr(alarm_state, failing_step, real_save)
    assert asyncio.run(alarms._apply_alarm_action("retire", body)).status_code == 200
    assert not alarm_state._alarm_memory["dashboard"]["drive_registry"]["drives"]
    asyncio.run(alarms.track_alarms_once())
    assert key not in alarm_state._alarm_memory["dashboard"]["alarms"]
    state["inventory"] = inventory(("sdf", ["wwid:one"]))
    asyncio.run(alarms.track_alarms_once())
    assert (
        "wwid:one" in alarm_state._alarm_memory["dashboard"]["drive_registry"]["drives"]
    )


def test_initial_learning_is_saved_even_without_alarm_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alarm_state, alarms, _ = world(monkeypatch)
    import time

    monkeypatch.setattr(alarms, "_alarm_memory_saved", time.time())
    original = alarm_state._save_alarm_memory
    saved = []

    def record(memory: dict[str, Any]) -> None:
        saved.append(copy.deepcopy(memory))
        original(memory)

    monkeypatch.setattr(alarm_state, "_save_alarm_memory", record)
    asyncio.run(alarms.track_alarms_once())
    assert saved[0]["dashboard"]["drive_registry"]["drives"]


def test_learning_save_failure_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import core

    alarm_state, alarms, _ = world(monkeypatch)

    real_write = core._atomic_write

    def fail(*args: Any) -> None:
        raise OSError("full disk")

    monkeypatch.setattr(core, "_atomic_write", fail)
    asyncio.run(alarms.track_alarms_once())
    assert alarms._alarm_save_failed
    assert alarm_state._alarm_io_errors["memory_write"] == "full disk"
    assert not alarm_state.ALARM_MEMORY_FILE.exists()
    monkeypatch.setattr(core, "_atomic_write", real_write)
    asyncio.run(alarms.track_alarms_once())
    assert not alarms._alarm_save_failed
    assert "memory_write" not in alarm_state._alarm_io_errors
    assert alarm_state._load_alarm_memory()["dashboard"]["drive_registry"]["drives"]


def test_latched_close_keeps_expectation(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import core, drive_presence

    alarm_state, alarms, state = world(monkeypatch)
    monkeypatch.setitem(core._CONFIG, "alarm_latch", ["dashboard:drive/*/missing"])
    monkeypatch.setattr(
        alarm_state,
        "get_hw_sensors",
        lambda: {"alarm_items": [], "checked": [], "notes": []},
    )
    asyncio.run(alarms.track_alarms_once())
    state["inventory"] = inventory()
    asyncio.run(alarms.track_alarms_once())
    key = drive_presence.alarm_key("wwid:one")
    state["inventory"] = inventory(("sdb", ["wwid:one"]))
    asyncio.run(alarms.track_alarms_once())
    assert key in {
        item["key"] for item in alarm_state.server_findings(False)["alarm_items"]
    }
    for _ in range(2):
        asyncio.run(alarms.track_alarms_once())
    entry = alarm_state._alarm_memory["dashboard"]["alarms"][key]
    assert entry["cleared_at"]
    result = asyncio.run(
        alarms._apply_alarm_action(
            "retire",
            {
                "source": "dashboard",
                "key": key,
                "since": entry["since"],
                "cleared_at": entry["cleared_at"],
            },
        )
    )
    assert result.status_code == 200
    assert (
        "wwid:one" in alarm_state._alarm_memory["dashboard"]["drive_registry"]["drives"]
    )


def test_policy_changes_retire_instead_of_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import core, drive_presence

    alarm_state, alarms, state = world(monkeypatch)
    asyncio.run(alarms.track_alarms_once())
    state["inventory"] = inventory()
    asyncio.run(alarms.track_alarms_once())
    key = drive_presence.alarm_key("wwid:one")
    monkeypatch.setitem(core.DRIVE_PRESENCE_CONFIG, "exclude", ["wwid:one"])
    asyncio.run(alarms.track_alarms_once())
    events = [event for event in alarm_state._read_events() if event.get("key") == key]
    assert (
        events[-1]["event"] == "retired"
        and events[-1]["reason"] == "expectation_excluded"
    )
    assert not any(event["event"] == "cleared" for event in events)
    assert (
        "wwid:one"
        in alarm_state._load_alarm_memory()["dashboard"]["drive_registry"]["drives"]
    )
    monkeypatch.setitem(core.DRIVE_PRESENCE_CONFIG, "exclude", [])
    asyncio.run(alarms.track_alarms_once())
    assert key in alarm_state._alarm_memory["dashboard"]["alarms"]


def test_api_presentation_does_not_mutate_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horatio import drive_presence

    alarm_state, alarms, state = world(monkeypatch)
    asyncio.run(alarms.track_alarms_once())
    state["inventory"] = inventory()
    before = copy.deepcopy(alarm_state._alarm_memory)
    for _ in range(5):
        drive_presence.findings(
            alarm_state._alarm_memory["dashboard"]["drive_registry"]
        )
        drive_presence.summary(alarm_state._alarm_memory["dashboard"]["drive_registry"])
        alarm_state.server_findings(False)
        asyncio.run(alarms.alarms())
    assert alarm_state._alarm_memory == before


def test_usb_removable_and_empty_slots_are_ignored_unless_included() -> None:
    from horatio import drive_presence

    scan = inventory(
        ("sda", ["wwid:sata"]),
        ("sdb", ["wwid:usb-bridge"]),
        ("sdc", ["wwid:sd-card"]),
        ("sdd", []),
        ("sde", ["wwid:unknown-bus"]),
    )
    scan.devices["sdb"].update(bus="usb")
    scan.devices["sdc"].update(removable=True)
    scan.devices["sdd"].update(size_bytes=0)  # an empty card-reader slot
    first, _, _ = observed(None, scan)
    assert set(first["drives"]) == {"wwid:sata", "wwid:unknown-bus"}
    assert not first["issues"], "an empty slot is not an unidentifiable drive"
    opted, _, _ = observed(None, scan, include=["wwid:usb-bridge"])
    assert set(opted["drives"]) == {"wwid:sata", "wwid:usb-bridge", "wwid:unknown-bus"}
    gone, retire, _ = observed(opted, inventory(("sda", ["wwid:sata"])), 1030)
    assert gone["drives"]["wwid:usb-bridge"]["status"] == "excluded"
    assert drive_presence.alarm_key("wwid:usb-bridge") in retire
    assert gone["drives"]["wwid:unknown-bus"]["status"] == "missing"


def test_selectors_critical_and_bays() -> None:
    from horatio import drive_presence

    scan = inventory(("sda", ["wwid:boot"]), ("sdb", ["wwid:data"]))
    scan.devices["sda"].update(path="pci-0000:00:17.0-ata-1", bus="ata")
    scan.devices["sdb"].update(path="pci-0000:00:17.0-ata-2", bus="ata")
    rules = {
        "exclude": ["model:Scratch*"],
        "critical": ["path:pci-0000:00:17.0-ata-1"],
        "bays": ["pci-0000:00:17.0-ata-2", "pci-0000:00:17.0-ata-3"],
    }
    first, _, _ = observed(None, scan, 1000, **rules)
    items, checked = drive_presence.findings(first)
    empty_bay = drive_presence.bay_key("pci-0000:00:17.0-ata-3")
    assert [(i["key"], i["severity"]) for i in items] == [(empty_bay, "warning")]
    assert drive_presence.bay_key("pci-0000:00:17.0-ata-2") in checked
    assert drive_presence.missing_key(empty_bay)
    # The boot drive goes: critical by its remembered port.
    gone, _, _ = observed(first, inventory(("sdb", ["wwid:data"])), 1030, **rules)
    severities = {i["key"]: i["severity"] for i in drive_presence.findings(gone)[0]}
    assert severities[drive_presence.alarm_key("wwid:boot")] == "critical"
    # Removing bays from config retires their alarms.
    _, retire, _ = observed(first, scan, 1060)
    assert retire == {
        drive_presence.bay_key(path): "expectation_excluded" for path in rules["bays"]
    }
    scratch = inventory(("sdc", ["wwid:scratch"]))
    scratch.devices["sdc"]["model"] = "Scratch 1TB"
    assert not observed(None, scratch, 1000, **rules)[0]["drives"]


def test_ignored_usb_with_a_shared_weak_alias_keeps_the_missing_alarm() -> None:

    first, _, _ = observed(None, inventory(("sda", ["wwid:one", "serial:m:0000"])))
    gone, _, _ = observed(first, inventory(), 1030)
    usb = inventory(("sdz", ["serial:m:0000"]))
    usb.devices["sdz"]["bus"] = "usb"
    result, retire, _ = observed(gone, usb, 1060)
    assert result["drives"]["wwid:one"]["status"] == "missing" and not retire
    # Its own ID on USB: an ignored device, and its bus is remembered for next time.
    moved = inventory(("sdz", ["wwid:one"]))
    moved.devices["sdz"]["bus"] = "usb"
    result, retire, _ = observed(gone, moved, 1090)
    assert result["drives"]["wwid:one"]["bus"] == "usb"
    unplugged, _, _ = observed(result, inventory(), 1120)
    assert unplugged["drives"]["wwid:one"]["status"] == "excluded"


def test_a_scan_without_udev_keeps_port_and_bus() -> None:
    from horatio import drive_presence

    rules = {"critical": ["path:pci-1"], "bays": ["pci-1"]}
    scan = inventory(("sda", ["wwid:one"]))
    scan.devices["sda"].update(path="pci-1", bus="ata")
    first, _, _ = observed(None, scan, 1000, **rules)
    blind, _, _ = observed(first, inventory(("sda", ["wwid:one"])), 1030, **rules)
    row = blind["drives"]["wwid:one"]
    assert (row["path"], row["bus"], row["critical"]) == ("pci-1", "ata", True)
    assert blind["bays"]["pci-1"]["status"] == "present"
    gone, _, _ = observed(blind, inventory(), 1060, **rules)
    items = drive_presence.findings(gone)[0]
    assert {i["severity"] for i in items} == {"critical"} and len(items) == 2
