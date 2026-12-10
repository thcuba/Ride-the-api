# ruff: noqa: PLR2004 — 87, 42 and friends are protocol fixtures, not constants.
"""The Home Assistant bridge: what we publish, and what we refuse to send.

The interesting behaviour here is not the publishing — it is the refusal. A command that has no
action mapped for the model is *not* sent: these identifiers write to real hardware, and a wrong
one is not an error message, it is a different command.
"""

from __future__ import annotations

import json
from typing import Any

from core.config import HomeAssistantConfig, HomeAssistantDeviceConfig
from core.homeassistant_bridge import (
    DEFAULT_COMMANDS,
    DeviceSpec,
    HomeAssistantBridge,
    HomeAssistantSettings,
    _ha_vacuum_state,
)


def _bridge(**device_overrides: Any) -> HomeAssistantBridge:
    settings = HomeAssistantSettings(
        host="ha.local", username="rideapi", password="x", node_id="ride_the_api"
    )
    spec = DeviceSpec(
        device_id="852498922",
        name="MOVA E30 Ultra",
        uid="RZ585968",
        model="dreame.vacuum.r2427a",
        region="eu",
        **device_overrides,
    )
    return HomeAssistantBridge(settings, spec)


def test_discovery_document_points_at_our_topics() -> None:
    bridge = _bridge()
    document = bridge.discovery_document()

    assert document["unique_id"] == "ride_the_api_852498922"
    assert document["state_topic"] == bridge.state_topic()
    assert document["command_topic"] == bridge.command_topic()
    assert document["device"]["model"] == "dreame.vacuum.r2427a"
    # The entity must be reachable in HA's own vocabulary, not the vendor's.
    assert "start" in document["supported_features"]
    assert document["fan_speed_list"]


def test_topics_follow_the_device_not_a_guess() -> None:
    bridge = _bridge()
    assert bridge.discovery_topic() == "homeassistant/vacuum/ride_the_api_852498922/config"
    assert bridge.device.status_topic == "/status/852498922/RZ585968/dreame.vacuum.r2427a/eu/"
    assert bridge.device.control_topic == "/ctrl/852498922/"


def test_state_is_folded_from_properties_changed() -> None:
    bridge = _bridge()
    payload = {
        "id": 12,
        "data": {
            "method": "properties_changed",
            "params": [
                {"did": "852498922", "siid": 3, "piid": 1, "value": 87},
                {"did": "852498922", "siid": 4, "piid": 1, "value": "cleaning"},
                {"did": "852498922", "siid": 1, "piid": 5, "value": "R2427A483EU5576801"},
            ],
        },
    }
    assert bridge.absorb_device_payload(payload) is True
    assert bridge.state["battery_level"] == 87
    assert bridge.state["vacuum_state"] == "cleaning"
    assert bridge.state["state"] == "cleaning"
    # siid 1/piid 5 is the serial: not mapped, so it must not leak into the entity state.
    assert "serial_number" not in bridge.state


def test_unchanged_state_reports_no_change() -> None:
    bridge = _bridge()
    payload = {
        "data": {"method": "properties_changed", "params": [{"siid": 3, "piid": 1, "value": 87}]}
    }
    assert bridge.absorb_device_payload(payload) is True
    assert bridge.absorb_device_payload(payload) is False


def test_props_method_is_understood_too() -> None:
    bridge = _bridge()
    assert (
        bridge.absorb_device_payload({"data": {"method": "props", "params": {"3.1": 42}}}) is True
    )
    assert bridge.state["battery_level"] == 42


def test_unknown_vendor_state_maps_to_a_ha_value() -> None:
    assert _ha_vacuum_state("charging_completed") == "docked"
    assert _ha_vacuum_state("Sweeping") == "cleaning"
    assert _ha_vacuum_state("returning_to_charge") == "returning"
    assert _ha_vacuum_state("Paused") == "paused"
    assert _ha_vacuum_state(17) == "idle"


def test_an_unmapped_command_is_refused_not_sent() -> None:
    """The refusal is the feature: no mapping means no write to the hardware."""
    bridge = _bridge()
    assert bridge.handle_command("clean_spot") is False
    assert bridge.handle_command("start") is False  # no client attached in this test


def test_set_fan_speed_without_mapping_is_refused() -> None:
    bridge = _bridge()
    assert bridge.set_fan_speed("turbo") is False


def test_default_commands_are_the_ones_observed_on_the_device() -> None:
    assert DEFAULT_COMMANDS["start"] == {"siid": 2, "aiid": 1}
    assert DEFAULT_COMMANDS["pause"] == {"siid": 2, "aiid": 2}
    assert DEFAULT_COMMANDS["stop"] == {"siid": 4, "aiid": 2}


def test_config_defaults_keep_the_bridge_off() -> None:
    config = HomeAssistantConfig()
    assert config.enabled is False
    assert config.devices == []
    # Discovery prefix must match what HA itself is configured with.
    assert config.discovery_prefix == "homeassistant"


def test_device_config_carries_the_model_facts() -> None:
    device = HomeAssistantDeviceConfig(
        device_id="852498922",
        name="E30",
        uid="RZ585968",
        model="dreame.vacuum.r2427a",
        region="eu",
        state_properties={"3.1": "battery_level"},
        commands={"start": {"siid": 2, "aiid": 1}},
    )
    spec = DeviceSpec(
        device_id=device.device_id,
        name=device.name,
        uid=device.uid,
        model=device.model,
        region=device.region,
        state_properties=dict(device.state_properties),
        commands={k: dict(v) for k, v in device.commands.items()},
    )
    assert spec.status_topic.endswith("/eu/")
    assert spec.commands == {"start": {"siid": 2, "aiid": 1}}


def test_discovery_document_is_json_serialisable() -> None:
    """HA receives a JSON document, not a Python repr."""
    document = _bridge().discovery_document()
    assert json.loads(json.dumps(document))["name"] == "MOVA E30 Ultra"
