"""Un profilo e' un dispositivo dichiarato: se il profilo e' valido, il dispositivo esiste.

Quello che questi test difendono e' la promessa della Fase 0: aggiungere un dispositivo non
deve richiedere di scrivere Python. Se un profilo valido non produce un dispositivo con le sue
entita', la promessa e' falsa e il resto del lavoro (preflight, eventi, storico, gate) resta
raggiungibile solo per i dispositivi che qualcuno ha gia' scritto a mano.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

import pytest

from adapters.base.models import DeviceCapability
from core.cycle_history import CycleRecord, CycleStore, configure_cycle_store
from core.device_catalog import CommandOutcome, DeviceCatalog
from core.device_profile import (
    CheckSpec,
    DeviceProfile,
    FirmwareRange,
    ProfileError,
    load_profile,
    load_profiles,
)
from core.entity_model import entities_for_catalog_device
from core.safety import CommandDenied, SafetyGate, SafetyRule, check, get_safety_gate

if TYPE_CHECKING:
    from pathlib import Path


MINIMAL: dict = {
    "id": "test-lamp",
    "version": "1.0.0",
    "name": "Test Lamp",
    "vendor": "Acme",
    "model": "L1",
    "connector": "test",
    "protocol": "test",
    "capabilities": ["temperature_control"],
    "state_map": {"power": "on"},
}


def _profile(**overrides: object) -> DeviceProfile:
    return DeviceProfile.model_validate({**MINIMAL, **overrides})


# ── schema ───────────────────────────────────────────────────────────────────────────────


def test_a_minimal_profile_is_enough_to_declare_a_device() -> None:
    profile = _profile()
    assert profile.id == "test-lamp"
    assert DeviceCapability.TEMPERATURE_CONTROL in profile.capabilities


def test_an_unknown_field_is_refused_instead_of_ignored() -> None:
    """Un refuso deve essere un errore: un campo che non fa nulla e' peggio di uno assente."""
    with pytest.raises(ValueError, match="extra_forbidden|Extra inputs"):
        _profile(statemap={"power": "on"})


def test_a_state_key_outside_the_canonical_vocabulary_is_refused() -> None:
    """La vocabolario canonico e' il contratto che ogni consumatore legge."""
    with pytest.raises(ValueError, match="not canonical"):
        _profile(state_map={"temperature": "temp"})


def test_a_profile_id_with_whitespace_is_refused() -> None:
    with pytest.raises(ValueError, match="whitespace"):
        _profile(id="test lamp")


def test_a_profile_without_a_version_is_refused() -> None:
    payload = {key: value for key, value in MINIMAL.items() if key != "version"}
    with pytest.raises(ValueError, match="version"):
        DeviceProfile.model_validate(payload)


def test_a_profile_version_that_is_blank_or_has_whitespace_is_refused() -> None:
    with pytest.raises(ValueError, match="version"):
        _profile(version="  ")
    with pytest.raises(ValueError, match="whitespace"):
        _profile(version="1.0 beta")


def test_version_and_firmware_range_round_trip_through_dict() -> None:
    profile = _profile(version="2.1", firmware_range={"min": "1.0.0", "max": "1.9.2"})
    payload = profile.to_dict()
    assert payload["version"] == "2.1"
    assert payload["firmware_range"] == {"min": "1.0.0", "max": "1.9.2"}
    assert DeviceProfile.model_validate(payload).firmware_range is not None


def test_a_firmware_range_needs_at_least_one_bound() -> None:
    with pytest.raises(ValueError, match="at least one"):
        _profile(firmware_range={})


def test_a_firmware_range_compares_numerically_not_lexicographically() -> None:
    firmware = FirmwareRange(min="1.9", max="1.10")
    assert firmware.contains("1.9")
    assert firmware.contains("1.10")
    assert not firmware.contains("1.8.9")
    assert not firmware.contains("1.11")


def test_a_firmware_range_refuses_a_malformed_bound() -> None:
    with pytest.raises(ValueError, match="dotted numeric"):
        _profile(firmware_range={"min": "v1"})
    with pytest.raises(ValueError, match="newer than max"):
        _profile(firmware_range={"min": "2.0", "max": "1.0"})


def test_a_firmware_range_accepts_an_open_ended_bound_and_rejects_unplaceable_input() -> None:
    firmware = FirmwareRange(min="2.0")
    assert firmware.contains("2.0.1")
    assert not firmware.contains("1.99")
    assert not firmware.contains("unknown")


def test_the_shipped_profile_declares_a_version_and_loads() -> None:
    profiles, errors = load_profiles()
    assert errors == []
    by_id = {profile.id: profile for profile in profiles}
    assert "mova-dreame" in by_id
    assert by_id["mova-dreame"].version


def test_a_cycle_history_without_the_capability_is_refused() -> None:
    """Se dichiari i cicli ma non la capacita', nessun consumatore chiedera' lo storico."""
    with pytest.raises(ValueError, match="cycle_history"):
        _profile(cycles={"program_key": "mode", "outcome_key": "status"})


def test_a_cycle_history_with_the_capability_is_accepted() -> None:
    profile = _profile(
        capabilities=["temperature_control", "cycle_history"],
        cycles={"program_key": "mode", "outcome_key": "status"},
    )
    assert profile.cycles is not None
    assert profile.cycles.event_kind == "cycle_done"


def test_a_cycle_spec_cannot_point_at_a_key_that_does_not_exist() -> None:
    with pytest.raises(ValueError, match="canonical"):
        _profile(
            capabilities=["cycle_history"],
            cycles={"program_key": "program", "outcome_key": "status"},
        )


def test_a_malformed_quiet_window_is_a_profile_error_not_a_silent_no_op() -> None:
    """Una finestra che nessuno sa leggere non deve semplicemente non applicarsi mai."""
    with pytest.raises(ValueError, match="quiet_hours"):
        _profile(
            commands={"start": {"safety": {"name": "r", "quiet_hours": "22:00/07:00"}}},
        )


def test_an_unknown_check_kind_is_refused() -> None:
    """Un check che nessuno implementa e' un check che passa sempre."""
    with pytest.raises(ValueError, match="unknown check kind"):
        CheckSpec(id="x", kind="telepathy", target="host:1")


# ── regola derivata ─────────────────────────────────────────────────────────────────────


def test_a_profile_without_commands_has_no_rule() -> None:
    """Un dispositivo senza regola passa invariato: il gate aggiunge, non inventa."""
    assert _profile().combined_rule() is None


def test_the_combined_rule_carries_the_quiet_hours_of_the_device() -> None:
    profile = _profile(
        commands={
            "start": {"safety": {"name": "r", "quiet_hours": "22:00-07:00"}},
            "stop": {"exempt": True},
        }
    )
    rule = profile.combined_rule()
    assert rule is not None
    assert rule.quiet_hours == "22:00-07:00"
    assert rule.is_exempt("stop")
    assert not rule.is_exempt("start")


def test_an_exempt_command_is_exempt_through_the_combined_rule() -> None:
    """Fermare un dispositivo non deve mai essere trattenuto da un orario."""
    profile = _profile(commands={"start": {"safety": {"name": "r"}}, "stop": {"exempt": True}})
    rule = profile.combined_rule()
    assert rule is not None
    assert "stop" in rule.exempt


def test_a_command_that_declares_nothing_still_gets_a_rule() -> None:
    profile = _profile(commands={"start": {}})
    rules = profile.safety_rules()
    assert "start" in rules
    assert rules["start"].name == "test-lamp:start"


# ── caricamento ─────────────────────────────────────────────────────────────────────────


def test_a_missing_directory_is_not_an_error(tmp_path: Path) -> None:
    """Una installazione senza profili deve comportarsi come prima dei profili."""
    profiles, errors = load_profiles(tmp_path / "does-not-exist")
    assert profiles == []
    assert errors == []


def test_a_broken_profile_is_collected_not_raised(tmp_path: Path) -> None:
    """Un file sbagliato per un dispositivo non deve spegnere gli altri."""
    (tmp_path / "good.json").write_text(json.dumps(MINIMAL), encoding="utf-8")
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    profiles, errors = load_profiles(tmp_path)
    assert [profile.id for profile in profiles] == ["test-lamp"]
    assert len(errors) == 1
    assert errors[0].source == "bad.json"


def test_a_profile_that_is_not_an_object_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "list.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ProfileError, match="JSON object"):
        load_profile(path)


def test_an_invalid_profile_reports_the_field_that_is_wrong(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({**MINIMAL, "state_map": {"nope": "x"}}), encoding="utf-8")
    with pytest.raises(ProfileError, match="canonical"):
        load_profile(path)


# ── integrazione col catalogo ───────────────────────────────────────────────────────────


def test_a_profile_registers_a_device_with_its_rule(tmp_path: Path) -> None:
    """Il giro completo: un file, un dispositivo nel catalogo, una regola nel gate."""
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    profile = _profile(
        capabilities=["temperature_control", "cycle_history"],
        cycles={"program_key": "mode", "outcome_key": "status"},
        commands={"start": {"safety": {"name": "r", "quiet_hours": "22:00-07:00"}}},
    )
    catalog.upsert_from_profile(profile)

    device = catalog.get("test-lamp")
    assert device is not None
    assert device.profile_id == "test-lamp"
    assert DeviceCapability.CYCLE_HISTORY in device.capabilities
    assert get_safety_gate().get_rule("test-lamp") is not None


def test_a_profile_device_declares_the_event_entity(tmp_path: Path) -> None:
    """Chi dichiara uno storico cicli deve avere un'entita' che dice "e' finito"."""
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    profile = _profile(
        capabilities=["temperature_control", "cycle_history"],
        cycles={"program_key": "mode", "outcome_key": "status"},
    )
    catalog.upsert_from_profile(profile)
    device = catalog.get("test-lamp")
    assert device is not None

    entities = entities_for_catalog_device(device.to_dict())
    events = [entity for entity in entities if entity.platform == "event"]
    assert len(events) == 1
    assert events[0].state_attributes["event_types"] == ["cycle_done"]


def test_a_profile_device_without_cycles_has_no_event_entity(tmp_path: Path) -> None:
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    catalog.upsert_from_profile(_profile())
    device = catalog.get("test-lamp")
    assert device is not None
    assert not [e for e in entities_for_catalog_device(device.to_dict()) if e.platform == "event"]


def test_a_command_outside_the_quiet_window_is_refused(tmp_path: Path) -> None:
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    profile = _profile(commands={"start": {"safety": {"name": "r", "quiet_hours": "22:00-07:00"}}})
    catalog.upsert_from_profile(profile, command_handler=lambda _cmd, _value: True)

    outcome, message = catalog.command(
        "test-lamp", "start", None, defer_until=datetime(2024, 1, 1, 23, 30)
    )
    assert outcome is CommandOutcome.REFUSED
    assert "quiet hours" in message


def test_a_stop_inside_the_quiet_window_is_allowed(tmp_path: Path) -> None:
    """Un dispositivo che non si puo' fermare e' un problema di sicurezza, non di orario."""
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    profile = _profile(
        commands={
            "start": {"safety": {"name": "r", "quiet_hours": "22:00-07:00"}},
            "stop": {"exempt": True},
        }
    )
    catalog.upsert_from_profile(profile, command_handler=lambda _cmd, _value: True)

    outcome, _ = catalog.command(
        "test-lamp", "stop", None, defer_until=datetime(2024, 1, 1, 23, 30)
    )
    assert outcome is CommandOutcome.OK


def test_a_deferred_command_is_judged_when_it_will_run_not_when_it_was_asked(
    tmp_path: Path,
) -> None:
    """Il punto della Fase 3: 07:00 e' fuori dalla finestra, anche se adesso e' notte."""
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    profile = _profile(commands={"start": {"safety": {"name": "r", "quiet_hours": "22:00-07:00"}}})
    catalog.upsert_from_profile(profile, command_handler=lambda _cmd, _value: True)

    outcome, _ = catalog.command(
        "test-lamp", "start", None, defer_until=datetime(2024, 1, 1, 7, 30)
    )
    assert outcome is CommandOutcome.OK


# ── storico cicli ───────────────────────────────────────────────────────────────────────


def test_a_cycle_is_stored_and_announced(tmp_path: Path) -> None:
    """Storico e evento sono la stessa cosa vista da due lati: chi legge, e chi aspetta."""
    configure_cycle_store(tmp_path / "cycles.json")
    catalog = DeviceCatalog(tmp_path / "catalog.json")
    seen: list[dict] = []
    catalog.subscribe(lambda event: seen.append({"kind": event.kind, **event.data}))

    catalog.record_cycle("test-lamp", program="deep", outcome="done", energy=1.5)

    stored = catalog.cycles("test-lamp")
    assert len(stored) == 1
    assert stored[0]["program"] == "deep"
    assert stored[0]["energy"] == pytest.approx(1.5)
    assert seen
    assert seen[0]["kind"] == "cycle_done"
    assert seen[0]["program"] == "deep"


def test_the_cycle_store_survives_a_reload(tmp_path: Path) -> None:
    path = tmp_path / "cycles.json"
    first = CycleStore(path)
    first.record(CycleRecord(device_id="a", program="p1", outcome="done"))
    second = CycleStore(path)
    assert [record["program"] for record in second.cycles("a")] == ["p1"]


def test_a_corrupt_cycle_file_is_never_wiped(tmp_path: Path) -> None:
    """Meglio uno storico in memoria che uno storico distrutto da una scrittura."""
    path = tmp_path / "cycles.json"
    path.write_text("not json at all", encoding="utf-8")
    store = CycleStore(path)
    assert store.degraded
    store.record(CycleRecord(device_id="a", program="p1", outcome="done"))
    assert path.read_text(encoding="utf-8") == "not json at all"
    assert len(store.cycles("a")) == 1


def test_the_cycle_store_keeps_only_the_last_records(tmp_path: Path) -> None:
    store = CycleStore(tmp_path / "cycles.json", max_records=3)
    for index in range(5):
        store.record(CycleRecord(device_id="a", program=f"p{index}", outcome="done"))
    assert [record["program"] for record in store.cycles("a")] == ["p2", "p3", "p4"]


def test_clearing_one_device_leaves_the_others(tmp_path: Path) -> None:
    store = CycleStore(tmp_path / "cycles.json")
    store.record(CycleRecord(device_id="a", program="p", outcome="done"))
    store.record(CycleRecord(device_id="b", program="p", outcome="done"))
    assert store.clear("a") == 1
    assert store.count("a") == 0
    assert store.count("b") == 1


# ── il gate, senza catalogo ─────────────────────────────────────────────────────────────


def test_the_gate_holds_everything_when_the_inhibit_flag_is_up() -> None:
    rule = SafetyRule(name="r", inhibit_key="inhibit")
    with pytest.raises(CommandDenied, match="inhibited"):
        check({"value": 1}, rule, command="start", state={"inhibit": True})


def test_the_gate_lets_an_exempt_command_through_an_inhibit() -> None:
    rule = SafetyRule(name="r", inhibit_key="inhibit")
    assert check({"value": 1}, rule, command="stop", state={"inhibit": True}) == {"value": 1}


def test_the_gate_passes_a_device_with_no_rule() -> None:
    assert SafetyGate().check("nothing", {"value": 1}) == {"value": 1}


def test_two_commands_constraining_the_same_key_keep_their_own_rules() -> None:
    """Due comandi sullo stesso campo non si sovrascrivono nel gate unico del dispositivo."""
    profile = _profile(
        commands={
            "set_mode": {"safety": {"name": "mode", "choices": {"value": ["cool", "auto"]}}},
            "set_level": {"safety": {"name": "level", "ranges": {"value": (0, 3)}}},
        }
    )
    rule = profile.combined_rule()
    assert rule is not None

    assert check({"value": "cool"}, rule, command="set_mode") == {"value": "cool"}
    with pytest.raises(CommandDenied, match="not in"):
        check({"value": 2}, rule, command="set_mode")
    assert check({"value": 3}, rule, command="set_level") == {"value": 3}
    with pytest.raises(CommandDenied, match="not in"):
        check({"value": 3}, rule, command="set_mode")
    with pytest.raises(CommandDenied, match="outside"):
        check({"value": 9}, rule, command="set_level")


def test_a_profile_choice_rule_survives_being_checked_more_than_once() -> None:
    """La lista di scelte di un profilo e' riutilizzabile, non un iteratore a un solo uso."""
    profile = _profile(
        commands={"set_mode": {"safety": {"name": "mode", "choices": {"value": ["cool", "auto"]}}}}
    )
    rule = profile.combined_rule()
    assert rule is not None
    assert rule.commands["set_mode"].choices == {"value": ["cool", "auto"]}

    for _ in range(3):
        assert check({"value": "cool"}, rule, command="set_mode") == {"value": "cool"}
    assert profile.to_dict()["commands"]["set_mode"]["safety"]["choices"] == {
        "value": ["cool", "auto"]
    }


def test_exempt_on_a_command_without_a_safety_block_is_honoured() -> None:
    profile = _profile(commands={"reset": {"exempt": True}})
    rule = profile.combined_rule()
    assert rule is not None
    assert rule.is_exempt("reset")
    assert rule.commands["reset"].is_exempt("reset")
