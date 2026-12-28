"""Generic onboarding: profile → catalog → entities → MQTT discovery → hub.

The promise is that a reviewed profile is enough to make a device usable with no vendor branch and
no core edit, and that the dry run is local: nothing touches a broker until the caller asks for it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.server  # noqa: F401 - rompe un ciclo preesistente del package `core.routes`
from core import device_profile
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog
from core.device_profile import DeviceProfile, install_profile
from core.onboarding import DiscoveryPublishError, onboard_profile
from core.routes import homeassistant
from core.safety import get_safety_gate

if TYPE_CHECKING:
    from pathlib import Path


def _body(profile_id: str = "demo-lamp", version: str = "1.0.0", **extra: Any) -> dict[str, Any]:
    return {
        "id": profile_id,
        "version": version,
        "name": "Demo Lamp",
        "vendor": "Acme",
        "model": "L1",
        "connector": "demo",
        "protocol": "demo-json",
        "capabilities": ["temperature_control", "battery"],
        "state_map": {"power": "on", "battery": "bat"},
        "commands": {
            "turn_on": {"handler": "on", "exempt": True},
            "set_target_temperature": {
                "handler": "temp",
                "deferrable": True,
                "safety": {"name": "demo-temp", "ranges": {"value": [5, 35]}},
            },
        },
        **extra,
    }


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(homeassistant.router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    configure_catalog(tmp_path / "catalog.json")
    shipped = tmp_path / "shipped"
    installed = tmp_path / "installed"
    shipped.mkdir()
    monkeypatch.setattr(device_profile, "profiles_dir", lambda: shipped)
    monkeypatch.setattr(device_profile, "installed_profiles_dir", lambda: installed)
    yield
    for device in get_catalog().all():
        get_safety_gate().unregister(device.device_id)
        if device.profile_id:
            get_safety_gate().unregister(device.profile_id)
    configure_catalog(tmp_path / "fresh.json")


def _written(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    written: dict[str, Any] = profile if profile is not None else _body()
    install_profile(DeviceProfile.model_validate(written))
    return written


# ── the pipeline, directly ────────────────────────────────────────────────────────────────


def test_a_profile_becomes_a_catalog_device_with_entities_and_discovery() -> None:
    result = onboard_profile(DeviceProfile.model_validate(_body()))

    assert result["onboarded"] is True
    assert result["profile"] == {
        "id": "demo-lamp",
        "version": "1.0.0",
        "firmware_range": None,
    }
    assert result["device"]["device_id"] == "demo-lamp"
    assert result["device"]["vendor"] == "Acme"
    assert result["device"]["profile_id"] == "demo-lamp"
    platforms = {entity["platform"] for entity in result["entities"]}
    assert "climate" in platforms
    assert "sensor" in platforms
    assert result["count"] == len(result["entities"])
    assert result["discovery_count"] == len(result["discovery"])
    assert result["discovery_count"] == result["count"]
    for message in result["discovery"]:
        assert message["topic"].startswith("homeassistant/")
        assert message["topic"].endswith("/config")
        assert "command_topic" not in message["payload"]
    assert result["published"] is None


def test_onboarding_registers_the_safety_rule_declared_by_the_profile() -> None:
    profile = DeviceProfile.model_validate(_body())
    onboard_profile(profile, command_handler=lambda _cmd, _value: True)

    rule = get_safety_gate().get_rule("demo-lamp")
    assert rule is not None
    assert rule.name == "demo-lamp:profile"
    outcome, message = get_catalog().command("demo-lamp", "set_target_temperature", 40)
    assert outcome is CommandOutcome.REFUSED
    assert message


def test_a_device_without_a_handler_answers_no_handler_instead_of_pretending() -> None:
    onboard_profile(DeviceProfile.model_validate(_body()))

    outcome, _message = get_catalog().command("demo-lamp", "turn_on")

    assert outcome is CommandOutcome.NO_HANDLER


def test_re_onboarding_keeps_an_existing_handler() -> None:
    profile = DeviceProfile.model_validate(_body())
    calls: list[tuple[str, Any]] = []

    def handler(command: str, value: Any) -> bool:
        calls.append((command, value))
        return True

    onboard_profile(profile, command_handler=handler)
    onboard_profile(profile)

    outcome, _message = get_catalog().command("demo-lamp", "turn_on")
    assert outcome is CommandOutcome.OK
    assert calls == [("turn_on", None)]


def test_re_onboarding_a_profile_is_idempotent() -> None:
    profile = DeviceProfile.model_validate(_body())

    first = onboard_profile(profile)
    second = onboard_profile(profile)

    assert second["entities"] == first["entities"]
    assert second["discovery"] == first["discovery"]
    assert len(get_catalog().all()) == 1


def test_the_cycle_entity_appears_only_when_the_profile_declares_cycles() -> None:
    profile = DeviceProfile.model_validate(
        _body(
            capabilities=["vacuum", "cycle_history"],
            cycles={"program_key": "mode", "outcome_key": "status"},
        )
    )

    result = onboard_profile(profile)

    assert "event" in {entity["platform"] for entity in result["entities"]}


def test_a_second_vendor_is_data_only_with_no_core_edit() -> None:
    """Un secondo produttore passa dallo stesso codice: cambia solo il contenuto del profilo."""
    other = DeviceProfile.model_validate(
        _body(
            profile_id="other-vendor-hub",
            vendor="Other",
            model="H2",
            connector="other",
            protocol="other-mqtt",
            capabilities=["vacuum", "battery"],
        )
    )

    result = onboard_profile(other, discovery_prefix="ha", node_id="hub1")

    payload = result["discovery"][0]["payload"]
    assert payload["device"]["manufacturer"] == "Other"
    assert payload["device"]["model"] == "H2"
    assert payload["device"]["identifiers"] == ["ride_the_api_other-vendor-hub"]
    assert result["discovery"][0]["topic"].startswith("ha/")
    assert result["discovery"][0]["topic"].split("/")[2] == "hub1"


# ── firmware range report ─────────────────────────────────────────────────────────────────


def test_firmware_report_matches_outside_and_unknown() -> None:
    profile = DeviceProfile.model_validate(_body(firmware_range={"min": "1.0.0", "max": "1.9.9"}))

    inside = onboard_profile(profile, firmware_version="1.5.0")["firmware"]
    outside = onboard_profile(profile, firmware_version="2.0.0")["firmware"]
    unreadable = onboard_profile(profile, firmware_version="beta")["firmware"]
    absent = onboard_profile(profile, firmware_version=None)["firmware"]

    expected_range = {"min": "1.0.0", "max": "1.9.9"}
    assert inside == {"reported": "1.5.0", "range": expected_range, "matches": True}
    assert outside["matches"] is False
    assert unreadable["matches"] is False
    assert absent["matches"] is None

    unbounded = onboard_profile(DeviceProfile.model_validate(_body()))
    assert unbounded["firmware"]["matches"] is None
    assert unbounded["firmware"]["range"] is None


# ── the route ─────────────────────────────────────────────────────────────────────────────


def test_the_route_onboards_an_installed_profile_without_touching_a_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _written()

    def _explode(_settings: Any) -> Any:
        raise AssertionError("dry-run must not construct a publisher")

    monkeypatch.setattr("core.mqtt_discovery.MqttDiscoveryPublisher", _explode)
    response = _client().post("/api/ha/profiles/demo-lamp/onboard")

    assert response.status_code == 200  # noqa: PLR2004
    body = response.json()
    assert body["onboarded"] is True
    assert body["published"] is None
    assert body["count"] >= 2  # noqa: PLR2004
    assert get_catalog().get("demo-lamp") is not None
    entities_route = _client().get("/api/ha/devices/demo-lamp/entities").json()
    assert entities_route["count"] == body["count"]


def test_the_route_reports_firmware_mismatch_from_the_query_string() -> None:
    _written(_body(firmware_range={"min": "2.0"}))

    response = _client().post("/api/ha/profiles/demo-lamp/onboard?firmware_version=1.4.2")

    assert response.status_code == 200  # noqa: PLR2004
    firmware = response.json()["firmware"]
    assert firmware["reported"] == "1.4.2"
    assert firmware["matches"] is False


def test_the_route_refuses_an_unknown_profile() -> None:
    response = _client().post("/api/ha/profiles/nope/onboard")

    assert response.status_code == 404  # noqa: PLR2004
    assert response.json()["error"] == "unknown profile"


def test_publishing_without_a_broker_is_refused_not_invented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.server as server_mod  # noqa: PLC0415 - monkeypatch dell'attributo del modulo

    _written()
    monkeypatch.setattr(server_mod, "config", SimpleNamespace(homeassistant=None), raising=False)

    response = _client().post("/api/ha/profiles/demo-lamp/onboard?publish=true")

    assert response.status_code == 409  # noqa: PLR2004
    assert response.json()["success"] is False
    assert get_catalog().get("demo-lamp") is None


def test_publishing_sends_the_discovery_and_reports_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.server as server_mod  # noqa: PLC0415 - monkeypatch dell'attributo del modulo
    from core import mqtt_discovery  # noqa: PLC0415

    seen: list[tuple[Any, list[str]]] = []

    class _Section:
        host = "broker.local"
        port = 1883
        username = "hub"
        password = "secret"
        discovery_prefix = "ha"
        node_id = "rta"

    class _Publisher:
        def __init__(self, settings: Any) -> None:
            self.settings = settings
            self.closed = False
            seen.append((settings, []))

        def publish_device(self, _device: dict[str, Any], entities: list[Any]) -> int:
            seen[-1][1].extend(entity.platform for entity in entities)
            return len(entities)

        def close(self) -> None:
            self.closed = True

    _written()
    monkeypatch.setattr(
        server_mod,
        "config",
        SimpleNamespace(homeassistant=_Section(), cloud_api=None),
        raising=False,
    )
    monkeypatch.setattr(mqtt_discovery, "MqttDiscoveryPublisher", _Publisher)

    response = _client().post("/api/ha/profiles/demo-lamp/onboard?publish=true")

    assert response.status_code == 200  # noqa: PLR2004
    body = response.json()
    assert body["published"] == body["count"]
    assert body["discovery"][0]["topic"].startswith("ha/")
    settings, platforms = seen[0]
    assert settings.host == "broker.local"
    assert settings.discovery_prefix == "ha"
    assert settings.node_id == "rta"
    assert "climate" in platforms


def test_a_failing_publish_does_not_echo_the_broker_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.server as server_mod  # noqa: PLC0415 - monkeypatch dell'attributo del modulo
    from core import mqtt_discovery  # noqa: PLC0415

    closed: list[bool] = []

    class _Section:
        host = "192.168.178.200"
        port = 1883
        username = "hub"
        password = "secret"
        discovery_prefix = "homeassistant"
        node_id = "rta"

    class _FailingPublisher:
        def __init__(self, _settings: Any) -> None:
            pass

        def publish_device(self, *_args: Any, **_kwargs: Any) -> int:
            raise ConnectionRefusedError("broker 192.168.178.200:1883 refused (password secret)")

        def close(self) -> None:
            closed.append(True)

    _written()
    monkeypatch.setattr(
        server_mod,
        "config",
        SimpleNamespace(homeassistant=_Section(), cloud_api=None),
        raising=False,
    )
    monkeypatch.setattr(mqtt_discovery, "MqttDiscoveryPublisher", _FailingPublisher)

    response = _client().post("/api/ha/profiles/demo-lamp/onboard?publish=true")

    assert response.status_code == 502  # noqa: PLR2004
    body = response.json()
    assert body["success"] is False
    assert body["error"] == "MQTT discovery publish failed"
    assert "secret" not in json.dumps(body)
    assert "192.168.178.200" not in json.dumps(body)
    assert closed == [True]


def test_a_publish_error_type_never_leaks_its_message() -> None:
    profile = DeviceProfile.model_validate(_body())

    class _Broken:
        def publish_device(self, *_args: Any, **_kwargs: Any) -> int:
            raise ConnectionRefusedError("internal detail /srv/broker password=secret")

    with pytest.raises(DiscoveryPublishError) as caught:
        onboard_profile(profile, publisher=_Broken())
    assert str(caught.value) == "MQTT discovery publish failed"
    assert "internal detail" not in str(caught.value)


def test_an_unexpected_failure_is_answered_generically_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _written()

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("secret internal path /srv/x")

    monkeypatch.setattr("core.onboarding.entities_for_catalog_device", _boom)

    with caplog.at_level("ERROR"):
        response = _client().post("/api/ha/profiles/demo-lamp/onboard")

    assert response.status_code == 500  # noqa: PLR2004
    body = response.json()
    assert body == {"onboarded": False, "reason": "onboarding failed"}
    assert "secret internal path" not in response.text
    assert "Traceback" not in response.text
    assert "RuntimeError" in caplog.text
