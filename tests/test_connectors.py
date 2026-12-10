# ruff: noqa: PLR2004, SLF001 — valori e metodi interni sono il punto dei test.
"""Connectors: devices ride-the-api talks to, verified without the hardware.

There is no Midea and no Haier on the network this was written on, so these tests use a fake
appliance and a fake Home Assistant. That proves the wiring — registration, state mapping, command
translation, outcomes — and it proves nothing about the devices themselves. Said plainly, because a
test that passes against a fake is not a device that works.
"""

from __future__ import annotations

from typing import Any

import pytest

from adapters.base.models import DeviceCapability
from core.config import (
    Config,
    HomeAssistantImportConfig,
    HomeAssistantImportDeviceConfig,
    MideaDeviceConfig,
)
from core.connectors import build_connectors
from core.connectors.homeassistant import (
    HomeAssistantConnector,
    HomeAssistantImportSpec,
    specs_from_config,
)
from core.connectors.midea import FAN_VALUES, MODE_VALUES, MideaConnector, MideaDeviceSpec
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog


@pytest.fixture(autouse=True)
def _fresh_catalog(tmp_path: Any) -> None:
    configure_catalog(tmp_path / "catalog.json")


# ── Midea: the appliance we talk to ──────────────────────────────────────────────────────


class FakeMidea:
    """The shape midealocal exposes, with everything recorded instead of sent."""

    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {
            "power": True,
            "mode": 2,
            "target_temperature": 22.0,
            "indoor_temperature": 24.5,
            "outdoor_temperature": 30.0,
            "fan_speed": 60,
            "swing_vertical": False,
            "realtime_power": None,
        }
        self.available = True
        self.sent: list[dict[str, Any]] = []
        self.opened = False
        self.closed = False
        self.refreshed = 0
        self.update_callback: Any = None

    def open(self) -> None:
        self.opened = True

    def start(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def register_update(self, callback: Any) -> None:
        self.update_callback = callback

    def set_attribute(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)

    def refresh_status(self) -> None:
        self.refreshed += 1


def _midea_spec() -> MideaDeviceSpec:
    return MideaDeviceSpec(
        device_id=152732935481234, ip="192.168.178.50", token="t", key="k", name="Clima"
    )


def _midea() -> tuple[MideaConnector, FakeMidea]:
    """Un connettore già "avviato": il dispositivo è registrato come lo farebbe ``_run``."""
    appliance = FakeMidea()
    spec = _midea_spec()
    connector = MideaConnector([spec], device_factory=lambda _spec: appliance)
    connector._appliances[spec.device_id] = appliance
    connector._register(spec, appliance)
    return connector, appliance


def test_midea_registers_the_appliance_with_standard_capabilities() -> None:
    connector, appliance = _midea()
    device = get_catalog().get("midea-152732935481234")
    assert device is not None
    capabilities = device.to_dict()["capabilities"]
    assert DeviceCapability.TEMPERATURE_CONTROL in capabilities
    assert DeviceCapability.MODE_CONTROL in capabilities
    assert DeviceCapability.INDOOR_TEMP_SENSOR in capabilities
    assert device.to_dict(include_handler=True)["has_command_handler"] is True


def test_midea_state_speaks_the_standard_vocabulary_not_the_vendor_one() -> None:
    """Fuori di qui nessuno deve sapere che Midea chiama '2' il raffrescamento."""
    connector, appliance = _midea()
    state = get_catalog().get("midea-152732935481234").state
    assert state["mode"] == "cool"
    assert state["fan_speed"] == "medium"
    assert state["temp_target"] == 22.0
    assert state["temp_current"] == 24.5
    assert state["power"] is True


def test_midea_command_is_translated_into_the_vendor_attribute() -> None:
    connector, appliance = _midea()
    outcome, _message = get_catalog().command("midea-152732935481234", "set_mode", "heat")
    assert outcome is CommandOutcome.OK
    assert appliance.sent == [{"mode": MODE_VALUES["heat"]}]


def test_midea_fan_speed_by_name_is_translated_too() -> None:
    connector, appliance = _midea()
    assert (
        get_catalog().command("midea-152732935481234", "set_fan_speed", "high")[0]
        is CommandOutcome.OK
    )
    assert appliance.sent == [{"fan_speed": FAN_VALUES["high"]}]


def test_midea_rejects_an_unknown_mode_instead_of_guessing() -> None:
    connector, appliance = _midea()
    outcome, message = get_catalog().command("midea-152732935481234", "set_mode", "turbo_plus")
    assert outcome is CommandOutcome.NOT_SUPPORTED
    assert "turbo_plus" in message
    assert appliance.sent == []


def test_midea_command_that_the_appliance_lacks_says_so() -> None:
    connector, appliance = _midea()
    outcome, message = get_catalog().command("midea-152732935481234", "start_cleaning")
    assert outcome is CommandOutcome.NOT_SUPPORTED
    assert "start_cleaning" in message


def test_midea_offline_appliance_reports_offline_not_refused() -> None:
    """Distinguere "spento" da "non supportato" è ciò che permette a un'automazione di riprovare."""
    connector, appliance = _midea()
    appliance.available = False
    outcome, message = get_catalog().command("midea-152732935481234", "power_on")
    assert outcome is CommandOutcome.OFFLINE
    assert "answering" in message


def test_midea_an_update_refreshes_the_catalog_state() -> None:
    connector, appliance = _midea()
    appliance.attributes["target_temperature"] = 19.5
    connector._on_update(_midea_spec().device_id)
    assert get_catalog().get("midea-152732935481234").state["temp_target"] == 19.5


def test_midea_connector_survives_an_appliance_that_cannot_be_built() -> None:
    """Un dispositivo che non risponde non deve impedire l'avvio degli altri."""

    def factory(_spec: MideaDeviceSpec) -> Any:
        raise RuntimeError("device unreachable")

    spec = _midea_spec()
    connector = MideaConnector([spec], device_factory=factory)
    connector.start()
    connector.stop()
    assert connector.report().last_error is None  # l'errore è per dispositivo, non fatale
    assert get_catalog().get("midea-152732935481234") is None


# ── Home Assistant: the appliance someone else already speaks to ─────────────────────────


class _Response:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class FakeHomeAssistant:
    """A Home Assistant that answers from a dict and records service calls."""

    def __init__(self, states: dict[str, dict[str, Any]], fail: bool = False) -> None:
        self.states = states
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = fail

    def __enter__(self) -> FakeHomeAssistant:
        return self

    def __exit__(self, *_args: Any) -> bool:
        return False

    def get(self, path: str) -> _Response:
        if self.fail:
            raise ConnectionError("home assistant unreachable")
        entity = path.rsplit("/", 1)[-1]
        if entity not in self.states:
            return _Response(404, {})
        return _Response(200, self.states[entity])

    def post(self, path: str, json: dict[str, Any] | None = None) -> _Response:
        if self.fail:
            raise ConnectionError("home assistant unreachable")
        self.calls.append((path, json or {}))
        return _Response(200, [])


def _ha_spec() -> HomeAssistantImportSpec:
    return specs_from_config(
        [
            {
                "base_url": "http://192.168.178.28:8123",
                "token": "abc",
                "devices": [
                    {
                        "device_id": "haier-washer",
                        "name": "Lavatrice Haier",
                        "vendor": "Haier",
                        "capabilities": ["cleaning_control", "scheduling", "not_a_capability"],
                        "entities": {
                            "state": "sensor.haier_washer_state",
                            "time_remaining": "sensor.haier_washer_time",
                            "power": "switch.haier_washer_power",
                        },
                        "commands": {
                            "start": {
                                "domain": "button",
                                "service": "press",
                                "entity_id": "button.haier_start",
                            },
                            "set_program": {
                                "domain": "select",
                                "service": "select_option",
                                "entity_id": "select.haier_program",
                                "value_field": "option",
                            },
                        },
                    }
                ],
            }
        ]
    )[0]


def _ha(
    states: dict[str, dict[str, Any]] | None = None, fail: bool = False
) -> tuple[HomeAssistantConnector, FakeHomeAssistant]:
    fake = FakeHomeAssistant(
        states
        if states is not None
        else {
            "sensor.haier_washer_state": {
                "state": "running",
                "attributes": {"friendly_name": "Haier"},
            },
            "sensor.haier_washer_time": {"state": "37", "attributes": {}},
            "switch.haier_washer_power": {"state": "on", "attributes": {}},
        },
        fail=fail,
    )
    connector = HomeAssistantConnector(_ha_spec(), client_factory=lambda _spec: fake)
    return connector, fake


def test_homeassistant_imports_the_appliance_with_mapped_fields_only() -> None:
    connector, _fake = _ha()
    connector._register_all()
    connector._refresh(_ha_spec().devices[0])
    device = get_catalog().get("haier-washer")
    assert device is not None
    assert device.name == "Lavatrice Haier"
    assert device.state["state"] == "running"
    assert device.state["time_remaining"] == 37  # numero, non stringa
    assert device.state["power"] == "on"


def test_homeassistant_drops_an_invented_capability() -> None:
    connector, _fake = _ha()
    connector._register_all()
    capabilities = get_catalog().get("haier-washer").to_dict()["capabilities"]
    assert "cleaning_control" in capabilities
    assert "not_a_capability" not in capabilities


def test_homeassistant_command_becomes_a_service_call() -> None:
    connector, fake = _ha()
    connector._register_all()
    outcome, _message = get_catalog().command("haier-washer", "start")
    assert outcome is CommandOutcome.OK
    assert fake.calls == [("/api/services/button/press", {"entity_id": "button.haier_start"})]


def test_homeassistant_command_carries_the_value_in_the_declared_field() -> None:
    connector, fake = _ha()
    connector._register_all()
    get_catalog().command("haier-washer", "set_program", "Eco 40-60")
    assert fake.calls[0][1] == {"entity_id": "select.haier_program", "option": "Eco 40-60"}


def test_homeassistant_unmapped_command_is_refused_by_name() -> None:
    connector, fake = _ha()
    connector._register_all()
    outcome, message = get_catalog().command("haier-washer", "pause")
    assert outcome is CommandOutcome.NOT_SUPPORTED
    assert "pause" in message
    assert fake.calls == []


def test_homeassistant_unreachable_marks_the_appliance_unavailable_not_crashed() -> None:
    connector, fake = _ha(fail=True)
    connector._register_all()
    connector._refresh(_ha_spec().devices[0])
    assert get_catalog().get("haier-washer").available is False
    assert "unreachable" in connector.report().last_error


def test_homeassistant_error_status_is_a_refusal() -> None:
    connector, fake = _ha()
    connector._register_all()
    fake.fail = True
    outcome, _message = get_catalog().command("haier-washer", "start")
    assert outcome is CommandOutcome.ERROR


# ── configuration ───────────────────────────────────────────────────────────────────────


def test_connectors_are_off_until_configured() -> None:
    assert build_connectors(Config().connectors) == []


def test_a_midea_appliance_without_token_is_skipped_with_a_reason() -> None:
    """Una V3 senza token/key non risponde a nulla: meglio dirlo che fingere che funzioni."""
    config = Config()
    config.connectors.midea.enabled = True
    config.connectors.midea.devices = [MideaDeviceConfig(device_id=1, ip="192.168.178.50")]
    assert build_connectors(config.connectors) == []


def test_a_configured_midea_appliance_builds_a_connector() -> None:
    config = Config()
    config.connectors.midea.enabled = True
    config.connectors.midea.devices = [
        MideaDeviceConfig(device_id=1, ip="192.168.178.50", token="t", key="k")
    ]
    built = build_connectors(config.connectors)
    assert [connector.name for connector in built] == ["midea"]


def test_a_configured_home_assistant_import_builds_a_connector() -> None:
    config = Config()
    config.connectors.homeassistant = [
        HomeAssistantImportConfig(
            base_url="http://192.168.178.28:8123",
            token="abc",
            devices=[
                HomeAssistantImportDeviceConfig(
                    device_id="haier-washer", name="Lavatrice", entities={"state": "sensor.x"}
                )
            ],
        )
    ]
    built = build_connectors(config.connectors)
    assert [connector.name for connector in built] == ["homeassistant"]
