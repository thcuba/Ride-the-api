"""Tests for the capability-driven entity model."""

# ruff: noqa: PLR2004 — i valori sotto sono fixture (21.5 gradi, 87% di batteria), non soglie.

from __future__ import annotations

from datetime import UTC, datetime

from adapters.base import DeviceCapability, DeviceInfo, DeviceState
from core.entity_model import (
    CANONICAL_STATE_KEYS,
    SUPPORTED_PLATFORMS,
    build_entities,
    entities_for_catalog_device,
    entities_to_dicts,
)


def _info(**kwargs) -> DeviceInfo:
    defaults = dict(device_id="dev1", vendor="acme", device_type="unknown")
    defaults.update(kwargs)
    return DeviceInfo(**defaults)


def _state(**kwargs) -> DeviceState:
    defaults = dict(device_id="dev1", timestamp=datetime.now(UTC))
    defaults.update(kwargs)
    return DeviceState(**defaults)


class TestClimateDevice:
    def test_temperature_control_yields_climate(self):
        info = _info(
            device_type="ac",
            capabilities=[
                DeviceCapability.TEMPERATURE_CONTROL,
                DeviceCapability.MODE_CONTROL,
                DeviceCapability.FAN_SPEED_CONTROL,
            ],
        )
        entities = build_entities(info, _state(temp_actual=21.5, temp_target=22.0, mode="cool"))

        assert len(entities) == 1
        climate = entities[0]
        assert climate.platform == "climate"
        assert climate.entity_id == "dev1_climate"
        assert climate.command_map["set_temperature"] == "set_temperature"
        assert climate.command_map["set_hvac_mode"] == "set_mode"
        assert climate.command_map["set_fan_mode"] == "set_fan_speed"
        assert climate.state_attributes["current_temperature"] == 21.5
        assert climate.state_attributes["target_temperature"] == 22.0

    def test_no_swing_command_without_swing_capability(self):
        info = _info(capabilities=[DeviceCapability.TEMPERATURE_CONTROL])
        entities = build_entities(info, _state())
        assert "set_swing_mode" not in entities[0].command_map


class TestNonClimateDevice:
    """A cleaning robot must work without any HVAC capability."""

    def test_vacuum_device(self):
        info = _info(
            device_id="robot1",
            device_type="vacuum_robot",
            capabilities=[
                DeviceCapability.VACUUM,
                DeviceCapability.BATTERY,
                DeviceCapability.DOCK_CONTROL,
            ],
        )
        state = _state(
            device_id="robot1",
            attributes={"battery": 87, "status": "cleaning"},
        )
        entities = build_entities(info, state)
        platforms = {e.platform for e in entities}

        assert "vacuum" in platforms
        assert "sensor" in platforms
        assert "climate" not in platforms

        vacuum = next(e for e in entities if e.platform == "vacuum")
        assert vacuum.command_map["start"] == "start"
        assert vacuum.command_map["return_to_base"] == "dock"
        assert vacuum.state_attributes["battery_level"] == 87

        battery = next(e for e in entities if e.entity_id == "robot1_battery")
        assert battery.device_class == "battery"
        assert battery.unit == "%"

    def test_cover_device(self):
        info = _info(
            device_id="blind1",
            device_type="blind",
            capabilities=[DeviceCapability.COVER_CONTROL, DeviceCapability.POSITION],
        )
        entities = build_entities(info, _state(device_id="blind1", attributes={"position": 40}))
        cover = next(e for e in entities if e.platform == "cover")
        assert cover.command_map["set_position"] == "set_position"
        assert any(e.entity_id == "blind1_position" for e in entities)

    def test_light_device(self):
        info = _info(
            device_id="lamp1",
            device_type="bulb",
            capabilities=[DeviceCapability.LIGHT_CONTROL],
        )
        entities = build_entities(info, _state(device_id="lamp1", attributes={"brightness": 120}))
        light = next(e for e in entities if e.platform == "light")
        assert light.command_map["set_brightness"] == "set_brightness"


class TestFallbacks:
    def test_generic_device_still_gets_an_entity(self):
        info = _info(device_id="mystery", capabilities=[DeviceCapability.GENERIC])
        entities = build_entities(info, _state(device_id="mystery", attributes={"foo": "bar"}))

        assert len(entities) == 1
        assert entities[0].platform == "sensor"
        assert entities[0].state_attributes == {"foo": "bar"}

    def test_no_capabilities_and_no_state(self):
        entities = build_entities(_info(), None)
        assert len(entities) == 1
        assert entities[0].platform == "sensor"

    def test_on_off_only_device_gets_a_switch(self):
        info = _info(device_id="plug1", capabilities=[DeviceCapability.GENERIC])
        entities = build_entities(info, _state(device_id="plug1", on_off=True))
        assert any(e.platform == "switch" for e in entities)

    def test_no_duplicate_switch_when_climate_exists(self):
        info = _info(capabilities=[DeviceCapability.TEMPERATURE_CONTROL])
        entities = build_entities(info, _state(on_off=True))
        assert not any(e.platform == "switch" for e in entities)


class TestSerialization:
    def test_entities_to_dicts(self):
        info = _info(capabilities=[DeviceCapability.BATTERY])
        payload = entities_to_dicts(build_entities(info, _state(attributes={"battery": 50})))
        assert isinstance(payload, list)
        assert payload[0]["platform"] == "sensor"
        assert payload[0]["unit"] == "%"
        assert set(payload[0]) == {
            "entity_id",
            "platform",
            "name",
            "device_class",
            "unit",
            "state_attributes",
            "command_map",
            "enabled_by_default",
        }

    def test_every_platform_is_declared(self):
        info = _info(
            capabilities=[
                DeviceCapability.TEMPERATURE_CONTROL,
                DeviceCapability.VACUUM,
                DeviceCapability.COVER_CONTROL,
                DeviceCapability.LIGHT_CONTROL,
                DeviceCapability.LOCK_CONTROL,
                DeviceCapability.CAMERA,
                DeviceCapability.MEDIA_CONTROL,
                DeviceCapability.BATTERY,
            ]
        )
        for entity in build_entities(info, _state()):
            assert entity.platform in SUPPORTED_PLATFORMS


class TestCatalogBridge:
    """``entities_for_catalog_device`` reads the flat dict the catalog actually serves."""

    def test_a_vacuum_dict_yields_vacuum_and_battery(self):
        device = {
            "device_id": "robot1",
            "name": "Robot",
            "vendor": "acme",
            "protocol": "midea",
            "model": "X1",
            "capabilities": ["vacuum", "battery", "cleaning_control"],
            "state": {"battery": 80, "state": "cleaning"},
            "available": True,
        }
        entities = entities_for_catalog_device(device)
        platforms = {entity.platform for entity in entities}
        assert "vacuum" in platforms
        assert "sensor" in platforms
        vacuum = next(entity for entity in entities if entity.platform == "vacuum")
        assert vacuum.entity_id == "robot1_vacuum"
        assert vacuum.command_map["return_to_base"] == "dock"

    def test_flat_state_reaches_the_descriptor(self):
        device = {
            "device_id": "ac1",
            "name": "AC",
            "vendor": "acme",
            "protocol": "midea",
            "capabilities": ["temperature_control", "mode_control"],
            "state": {"temp_actual": 21.5, "temp_target": 22.0, "mode": "cool"},
        }
        climate = entities_for_catalog_device(device)[0]
        assert climate.platform == "climate"
        assert climate.state_attributes["current_temperature"] == 21.5
        assert climate.state_attributes["target_temperature"] == 22.0

    def test_an_unknown_capability_is_ignored_not_fatal(self):
        device = {
            "device_id": "odd1",
            "name": "Odd",
            "vendor": "acme",
            "protocol": "custom",
            "capabilities": ["teleportation", "battery"],
            "state": {"battery": 12},
        }
        entities = entities_for_catalog_device(device)
        assert [entity.platform for entity in entities] == ["sensor"]

    def test_a_device_with_no_capabilities_still_gets_an_entity(self):
        device = {
            "device_id": "mute1",
            "name": "Mute",
            "vendor": "acme",
            "protocol": "custom",
            "capabilities": [],
            "state": {"whatever": 1},
        }
        entities = entities_for_catalog_device(device)
        assert len(entities) == 1
        assert entities[0].platform == "sensor"
        assert entities[0].state_attributes == {"whatever": 1}

    def test_a_device_without_state_does_not_crash(self):
        device = {
            "device_id": "cold1",
            "name": "Cold",
            "vendor": "acme",
            "protocol": "custom",
            "capabilities": ["battery"],
            "state": {},
        }
        entities = entities_for_catalog_device(device)
        assert entities[0].state_attributes["value"] is None

    def test_a_midea_shaped_dict_reaches_every_temperature(self):
        """Il connettore Midea scrive ``temp_current``: se il modello legge ``temp_actual``,
        ogni clima reale arriva in Home Assistant senza temperatura misurata."""
        device = {
            "device_id": "ac1",
            "name": "AC",
            "vendor": "midea",
            "protocol": "midea",
            "capabilities": [
                "temperature_control",
                "mode_control",
                "fan_speed_control",
                "indoor_temp_sensor",
                "outdoor_temp_sensor",
                "power_monitoring",
            ],
            "state": {
                "power": True,
                "mode": "cool",
                "fan_speed": "auto",
                "temp_target": 24.0,
                "temp_current": 26.5,
                "temp_outdoor": 33.0,
                "power_watts": 640,
            },
        }
        entities = entities_for_catalog_device(device)
        climate = next(entity for entity in entities if entity.platform == "climate")
        assert climate.state_attributes["current_temperature"] == 26.5
        assert climate.state_attributes["target_temperature"] == 24.0

        sensors = {entity.entity_id: entity for entity in entities if entity.platform == "sensor"}
        assert sensors["ac1_indoor_temperature"].state_attributes["value"] == 26.5
        assert sensors["ac1_outdoor_temperature"].state_attributes["value"] == 33.0
        assert sensors["ac1_power"].state_attributes["value"] == 640

    def test_a_vacuum_status_is_read_under_the_catalog_name(self):
        device = {
            "device_id": "robot1",
            "name": "Robot",
            "vendor": "acme",
            "protocol": "jsonmqtt",
            "capabilities": ["vacuum", "battery"],
            "state": {"battery": 80, "status": "cleaning"},
        }
        vacuum = next(
            entity for entity in entities_for_catalog_device(device) if entity.platform == "vacuum"
        )
        assert vacuum.state_attributes["status"] == "cleaning"
        assert vacuum.state_attributes["battery_level"] == 80

    def test_a_switch_reads_the_power_the_catalog_writes(self):
        device = {
            "device_id": "plug1",
            "name": "Plug",
            "vendor": "acme",
            "protocol": "shelly",
            "capabilities": ["heat_recovery"],
            "state": {"power": True},
        }
        entities = entities_for_catalog_device(device)
        assert entities[0].platform == "switch"
        assert entities[0].state_attributes["value"] is True

    def test_the_canonical_keys_are_the_ones_the_connectors_write(self):
        """La lista e' il contratto: se un connettore inventa un nome, questo test lo dice."""
        assert "temp_current" in CANONICAL_STATE_KEYS
        assert "power" in CANONICAL_STATE_KEYS
        assert "status" in CANONICAL_STATE_KEYS
        assert "temp_actual" not in CANONICAL_STATE_KEYS
        assert "on_off" not in CANONICAL_STATE_KEYS
