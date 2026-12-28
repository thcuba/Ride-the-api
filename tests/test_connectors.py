# ruff: noqa: PLR2004, SLF001 — valori e metodi interni sono il punto dei test.
"""Connectors: devices ride-the-api talks to, verified without the hardware.

There is no Midea and no Haier on the network this was written on, so these tests use a fake
appliance and a fake Home Assistant. That proves the wiring — registration, state mapping, command
translation, outcomes — and it proves nothing about the devices themselves. Said plainly, because a
test that passes against a fake is not a device that works.
"""

from __future__ import annotations

import sys
import time as _time
import types
from datetime import UTC, datetime
from typing import Any

import pytest

from adapters.base.models import DeviceCapability
from core.config import (
    Config,
    ConnectorsConfig,
    MissingSecretError,
    mask_secrets,
    resolve_env_reference,
    restore_masked_secrets,
)
from core.connectors import (
    ConnectorKind,
    ConnectorReport,
    build_connectors,
    register_connector,
    report_all,
)
from core.connectors.discovery import (
    KNOWN_PORTS,
    MAX_HOSTS,
    discover,
    discover_midea,
    hosts_in,
    probe_ports,
)
from core.connectors.homeassistant import (
    HomeAssistantConnector,
    HomeAssistantImportConfig,
    HomeAssistantImportDeviceConfig,
    HomeAssistantImportSpec,
    specs_from_config,
)
from core.connectors.midea import (
    FAN_VALUES,
    MODE_VALUES,
    MideaConnector,
    MideaConnectorConfig,
    MideaDeviceConfig,
    MideaDeviceSpec,
)
from core.connectors.registry import registered_names
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog
from core.safety import get_safety_gate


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


# ── quiet hours su un dispositivo importato ─────────────────────────────────────────────


def _ha_with_quiet_hours(quiet_hours: str | None, inhibit_topic: str | None = None) -> Any:
    spec = _ha_spec()
    spec.quiet_hours = quiet_hours
    spec.inhibit_topic = inhibit_topic
    connector = HomeAssistantConnector(spec, client_factory=lambda _spec: FakeHomeAssistant({}))
    connector._register_all()
    return connector


def test_an_imported_device_without_quiet_hours_has_no_rule() -> None:
    """Una regola vuota e' peggio di nessuna regola: il preflight la conterebbe come protezione."""
    _ha_with_quiet_hours(None)
    assert "haier-washer" not in get_safety_gate().list_devices()


def test_quiet_hours_hold_a_start_inside_the_window() -> None:
    _ha_with_quiet_hours("22:00-07:00")
    at_night = datetime(2024, 1, 1, 23, 30, tzinfo=UTC)
    outcome, message = get_catalog().command("haier-washer", "start", defer_until=at_night)
    assert outcome is CommandOutcome.REFUSED
    assert "quiet" in message.lower()


def test_quiet_hours_let_a_start_through_outside_the_window() -> None:
    _ha_with_quiet_hours("22:00-07:00")
    midday = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    outcome, _message = get_catalog().command("haier-washer", "start", defer_until=midday)
    assert outcome is CommandOutcome.OK


def test_quiet_hours_never_hold_a_stop() -> None:
    """Una casa a cui non si puo' dire di fermarsi non e' una casa sicura."""
    _ha_with_quiet_hours("22:00-07:00")
    at_night = datetime(2024, 1, 1, 23, 30, tzinfo=UTC)
    outcome, _message = get_catalog().command("haier-washer", "stop", defer_until=at_night)
    assert outcome is not CommandOutcome.REFUSED


def test_the_window_is_judged_when_the_command_would_run_not_when_it_was_asked() -> None:
    """Accettato alle 21:59, eseguito alle 22:01: e' il secondo orario che conta."""
    _ha_with_quiet_hours("22:00-07:00")
    accepted = datetime(2024, 1, 1, 21, 59, tzinfo=UTC)
    runs_at = datetime(2024, 1, 1, 22, 1, tzinfo=UTC)
    assert get_catalog().command("haier-washer", "start", defer_until=accepted)[0] is (
        CommandOutcome.OK
    )
    assert get_catalog().command("haier-washer", "start", defer_until=runs_at)[0] is (
        CommandOutcome.REFUSED
    )


def test_an_inhibit_topic_alone_registers_a_rule() -> None:
    _ha_with_quiet_hours(None, inhibit_topic="homeassistant/inhibit")
    assert "haier-washer" in get_safety_gate().list_devices()


# ── configuration ───────────────────────────────────────────────────────────────────────


def test_connectors_are_off_until_configured() -> None:
    assert build_connectors(Config().connectors) == []


def test_a_midea_appliance_without_token_is_skipped_with_a_reason() -> None:
    """Una V3 senza token/key non risponde a nulla: meglio dirlo che fingere che funzioni."""
    config = Config.model_validate(
        {
            "connectors": {
                "midea": {"enabled": True, "devices": [{"device_id": 1, "ip": "10.0.0.2"}]}
            }
        }
    )
    assert build_connectors(config.connectors) == []


def test_a_configured_midea_appliance_builds_a_connector() -> None:
    config = Config.model_validate(
        {
            "connectors": {
                "midea": {
                    "enabled": True,
                    "devices": [{"device_id": 1, "ip": "10.0.0.2", "token": "t", "key": "k"}],
                }
            }
        }
    )
    built = build_connectors(config.connectors)
    assert [connector.name for connector in built] == ["midea"]


def test_a_configured_home_assistant_import_builds_a_connector() -> None:
    config = Config.model_validate(
        {
            "connectors": {
                "homeassistant": [
                    {
                        "base_url": "http://192.168.178.28:8123",
                        "token": "abc",
                        "devices": [
                            {
                                "device_id": "washer-1",
                                "name": "Lavatrice",
                                "entities": {"state": "sensor.x"},
                            }
                        ],
                    }
                ]
            }
        }
    )
    built = build_connectors(config.connectors)
    assert [connector.name for connector in built] == ["homeassistant"]


def test_connector_sections_accept_models_and_plain_dicts() -> None:
    midea = MideaConnectorConfig(
        enabled=True, devices=[MideaDeviceConfig(device_id=1, ip="10.0.0.2", token="t", key="k")]
    )
    ha = HomeAssistantImportConfig(
        base_url="http://192.168.178.28:8123",
        token="abc",
        devices=[
            HomeAssistantImportDeviceConfig(device_id="washer-1", entities={"state": "sensor.x"})
        ],
    )
    section = ConnectorsConfig.model_validate({"midea": midea, "homeassistant": [ha]})
    assert sorted(c.name for c in build_connectors(section)) == ["homeassistant", "midea"]


def test_a_connector_secret_survives_the_config_api_masking_round_trip() -> None:
    config = Config.model_validate(
        {
            "connectors": {
                "midea": {
                    "enabled": True,
                    "devices": [{"device_id": 1, "ip": "10.0.0.2", "token": "tok", "key": "k"}],
                },
                "homeassistant": [{"base_url": "http://ha:8123", "token": "abc"}],
            }
        }
    )
    dumped = config.model_dump(mode="json")
    masked = mask_secrets(dumped)
    assert masked["connectors"]["midea"]["devices"][0]["token"] == "********"
    assert masked["connectors"]["homeassistant"][0]["token"] == "********"
    restored = restore_masked_secrets(masked, dumped)
    assert restored["connectors"] == dumped["connectors"]


# ── infrastruttura: chiunque può aggiungere un connettore, e i segreti non escono ────────


class _ThirdPartyConnector:
    """Un connettore che vive fuori da questo repository, come lo scriverebbe un terzo."""

    name = "acme"
    kind = ConnectorKind.NATIVE

    def __init__(self, section: Any) -> None:
        self.section = section

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def report(self) -> ConnectorReport:
        return ConnectorReport(name=self.name, kind=self.kind)


def test_a_third_party_connector_registers_itself_without_touching_the_core() -> None:
    """Il core non deve conoscere *quali* connettori esistono, solo *che* esistono."""
    register_connector("acme")(_ThirdPartyConnector)
    config = Config.model_validate({"connectors": {"acme": {"host": "x"}}})
    built = build_connectors(config.connectors)
    assert "acme" in registered_names()
    assert [connector.name for connector in built] == ["acme"]
    assert built[0].section == {"host": "x"}


def test_a_connector_that_fails_to_build_does_not_stop_the_others() -> None:
    def broken(_section: Any) -> Any:
        raise RuntimeError("acme went wrong")

    register_connector("broken")(broken)
    register_connector("acme")(_ThirdPartyConnector)
    config = Config.model_validate({"connectors": {"broken": {"a": 1}, "acme": {"b": 2}}})
    assert [connector.name for connector in build_connectors(config.connectors)] == ["acme"]


def test_an_env_reference_is_resolved_to_the_secret(monkeypatch: Any) -> None:
    """Il config contiene dove sta il segreto; il valore arriva dall'ambiente di chi installa."""
    monkeypatch.setenv("ACME_TOKEN", "s3gr3t0")
    assert resolve_env_reference("${ACME_TOKEN}") == "s3gr3t0"
    assert resolve_env_reference("plain-value") == "plain-value"


def test_a_missing_secret_names_the_variable_and_never_the_value() -> None:
    with pytest.raises(MissingSecretError) as error:
        resolve_env_reference("${ACME_TOKEN_MISSING}")
    assert "ACME_TOKEN_MISSING" in str(error.value)
    assert "${" not in str(error.value).replace("${ACME_TOKEN_MISSING}", "")


def test_a_midea_appliance_whose_secret_is_missing_is_skipped_with_a_named_reason(
    monkeypatch: Any,
) -> None:
    monkeypatch.delenv("ACME_MIDEA_KEY", raising=False)
    config = Config.model_validate(
        {
            "connectors": {
                "midea": {
                    "enabled": True,
                    "devices": [
                        {
                            "device_id": 7,
                            "ip": "10.0.0.2",
                            "token": "t",
                            "key": "${ACME_MIDEA_KEY}",
                        }
                    ],
                }
            }
        }
    )
    assert build_connectors(config.connectors) == []


def test_the_connector_report_carries_no_credential() -> None:
    """Una diagnostica non è un deposito di segreti."""
    connector = _ThirdPartyConnector({"token": "s3gr3t0"})
    payload = report_all([connector])
    assert "s3gr3t0" not in str(payload)
    assert set(payload[0]) == {
        "name",
        "kind",
        "running",
        "devices",
        "last_error",
        "profile_id",
    }


def test_discovery_bounds_a_huge_subnet_instead_of_scanning_forever() -> None:
    assert len(hosts_in("192.168.1.0/24")) == 254
    assert len(hosts_in("10.0.0.0/16")) == MAX_HOSTS


def test_discovery_refuses_an_invalid_subnet_with_a_message() -> None:
    result = discover(subnet="not-a-subnet")
    assert "invalid subnet" in result["error"]


def test_discovery_without_a_subnet_does_not_scan_and_returns_no_credentials() -> None:
    result = discover()
    assert result["scanned_hosts"] == 0
    assert "token" not in str(result).lower() or "needs" in str(result)


def test_discovery_handles_a_library_whose_discover_is_a_coroutine(monkeypatch: Any) -> None:
    """midealocal espone `discover` come coroutine: trattarla come un dict ha prodotto un 500."""
    fake = types.ModuleType("midealocal.discover")

    async def _async_discover() -> dict[int, dict[str, Any]]:
        return {42: {"ip_address": "192.168.178.50", "port": 6445, "type": 172, "model": "AC"}}

    fake.discover = _async_discover
    package = types.ModuleType("midealocal")
    package.discover = fake
    monkeypatch.setitem(sys.modules, "midealocal", package)
    monkeypatch.setitem(sys.modules, "midealocal.discover", fake)

    devices = discover_midea()
    assert len(devices) == 1
    assert devices[0].host == "192.168.178.50"
    assert devices[0].details["device_id"] == 42
    # il campo "needs" dice che serve un token: quello che non deve esserci è il token stesso
    assert "token" not in devices[0].details
    assert "key" not in devices[0].details


def test_discovery_handles_a_synchronous_discover_too(monkeypatch: Any) -> None:
    fake = types.ModuleType("midealocal.discover")
    fake.discover = lambda: {7: {"ip_address": "10.0.0.5", "port": 6445}}
    package = types.ModuleType("midealocal")
    package.discover = fake
    monkeypatch.setitem(sys.modules, "midealocal", package)
    monkeypatch.setitem(sys.modules, "midealocal.discover", fake)

    assert [device.host for device in discover_midea()] == ["10.0.0.5"]


def test_the_port_scan_is_parallel_not_sequential(monkeypatch: Any) -> None:
    """In sequenza una /24 sono minuti: un endpoint che ci mette minuti non lo usa nessuno."""

    def slow_probe(host: str, _port: int, _timeout: float) -> bool:
        _time.sleep(0.05)
        return host.endswith(".5")

    monkeypatch.setattr("core.connectors.discovery._probe", slow_probe)
    hosts = [f"10.0.0.{index}" for index in range(40)]
    started = _time.time()
    found = probe_ports(hosts, timeout=0.05)
    elapsed = _time.time() - started
    # un host trovato per ogni porta che lo scanner conosce: aggiungere una porta non deve
    # rompere il test, ma nemmeno passare inosservato
    assert [device.host for device in found] == ["10.0.0.5"] * len(KNOWN_PORTS)
    assert elapsed < 1.0, f"lo scan e' andato in serie ({elapsed:.1f}s)"
