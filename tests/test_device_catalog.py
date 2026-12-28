# ruff: noqa: PLR2004 — gli id e i valori sono fixture di protocollo.
"""The contract between ride-the-api and anything that consumes it.

What matters here is that the catalog says what it knows and nothing more: capabilities are the
device's promises, state is what it last reported, and a command either goes through a handler or
is refused. A consumer must never be able to believe a command was sent when it was not.
"""

from __future__ import annotations

import json
from pathlib import Path  # noqa: TC003 — usato a runtime come type di fixture
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Importare `core.routes` da solo inciampa in un ciclo pre-esistente (resilience): passare da
# core.server mette il package nell'ordine giusto, come in produzione.
import core.server  # noqa: F401, E402
from adapters.base.models import DeviceCapability
from core.dedup import get_dedup_cache
from core.device_catalog import CommandOutcome, DeviceCatalog, configure_catalog, get_catalog
from core.routes.homeassistant import router  # noqa: E402
from core.safety import SafetyGate, SafetyRule, get_safety_gate

if TYPE_CHECKING:
    from collections.abc import Iterator


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _fresh_catalog(tmp_path: Path) -> None:
    """Ogni test parte da un catalogo vuoto e isolato."""
    configure_catalog(tmp_path / "catalog.json")


def test_a_device_is_registered_with_its_promises() -> None:
    device = get_catalog().upsert(
        "852498922",
        name="MOVA E30 Ultra",
        model="dreame.vacuum.r2427a",
        protocol="mqtt-json",
        capabilities=["fan_speed_control", "mode_control"],
    )
    assert device.supports(DeviceCapability.FAN_SPEED_CONTROL)
    assert not device.supports(DeviceCapability.TEMPERATURE_CONTROL)


def test_an_unknown_capability_is_ignored_not_stored() -> None:
    """Una capability inventata produrrebbe un'entità che nessuno sa pilotare."""
    device = get_catalog().upsert("d1", capabilities=["mode_control", "antigravity"])
    assert device.to_dict()["capabilities"] == ["mode_control"]


def test_state_changes_report_whether_anything_changed() -> None:
    get_catalog().upsert("d1")
    assert get_catalog().update_state("d1", battery_level=100) is True
    assert get_catalog().update_state("d1", battery_level=100) is False
    assert get_catalog().get("d1").state["battery_level"] == 100


def test_identity_survives_a_restart_but_state_does_not(tmp_path: Path) -> None:
    """Una batteria di dieci minuti fa è peggio di nessuna batteria."""
    get_catalog().upsert("d1", name="Lavatrice", capabilities=["mode_control"])
    get_catalog().update_state("d1", battery_level=55)

    reloaded = DeviceCatalog(tmp_path / "catalog.json")
    device = reloaded.get("d1")
    assert device is not None
    assert device.name == "Lavatrice"
    assert device.to_dict()["capabilities"] == ["mode_control"]
    assert device.state == {}


def test_a_command_without_a_handler_is_refused_not_pretended() -> None:
    get_catalog().upsert("d1", capabilities=["mode_control"])
    outcome, message = get_catalog().command("d1", "start")
    assert outcome is CommandOutcome.NO_HANDLER
    assert "handler" in message


def test_a_command_reaches_the_handler_the_adapter_installed() -> None:
    received: list[tuple[str, Any]] = []

    def handler(command: str, value: Any) -> bool:
        received.append((command, value))
        return True

    get_catalog().upsert("d1", command_handler=handler)
    assert get_catalog().command("d1", "set_mode", "eco") == (CommandOutcome.OK, "sent")
    assert received == [("set_mode", "eco")]


def test_a_failing_handler_does_not_crash_the_caller() -> None:
    def handler(_command: str, _value: Any) -> bool:
        raise RuntimeError("device busy")

    get_catalog().upsert("d1", command_handler=handler)
    outcome, message = get_catalog().command("d1", "start")
    assert outcome is CommandOutcome.ERROR
    assert message == "command failed", "il testo dell'eccezione non va al consumatore"


def test_a_failing_handler_does_not_leak_its_exception_text_to_the_api() -> None:
    """Un'eccezione imprevista puo' portare path o credenziali: al chiamante solo la categoria."""

    def handler(_command: str, _value: Any) -> bool:
        raise RuntimeError("sqlite3.OperationalError: unable to open /var/lib/ride-the-api/x.db")

    get_catalog().upsert("d1", command_handler=handler)
    body = _client().post("/api/ha/devices/d1/command", json={"command": "start"}).json()
    assert body["outcome"] == "error"
    assert body["message"] == "command failed"
    assert "/var/lib" not in json.dumps(body)


def test_a_timed_out_handler_does_not_echo_the_exception_text() -> None:
    def handler(_command: str, _value: Any) -> bool:
        raise TimeoutError("device 192.168.178.77 did not answer within 5s")

    get_catalog().upsert("d1", command_handler=handler)
    outcome, message = get_catalog().command("d1", "start")
    assert outcome is CommandOutcome.TIMEOUT
    assert message == "timeout"
    assert "192.168.178.77" not in message


# ── the API a consumer reads ─────────────────────────────────────────────────────────────


def test_devices_endpoint_lists_capabilities_and_state() -> None:
    get_catalog().upsert("d1", name="Lavatrice", capabilities=["mode_control"])
    get_catalog().update_state("d1", mode="eco")
    body = _client().get("/api/ha/devices").json()
    assert body["count"] == 1
    device = body["devices"][0]
    assert device["name"] == "Lavatrice"
    assert device["capabilities"] == ["mode_control"]
    assert device["state"]["mode"] == "eco"
    assert device["has_command_handler"] is False


def test_capabilities_endpoint_says_what_is_in_use() -> None:
    get_catalog().upsert("d1", capabilities=["mode_control"])
    get_catalog().upsert("d2", capabilities=["mode_control", "fan_speed_control"])
    body = _client().get("/api/ha/capabilities").json()
    assert body["capabilities"]["mode_control"] == ["d1", "d2"]
    assert body["capabilities"]["fan_speed_control"] == ["d2"]


def test_command_endpoint_reports_failure_with_a_conflict() -> None:
    get_catalog().upsert("d1")
    response = _client().post("/api/ha/devices/d1/command", json={"command": "start"})
    assert response.status_code == 409
    assert response.json()["success"] is False


def test_command_endpoint_sends_when_a_handler_exists() -> None:
    seen: list[str] = []
    get_catalog().upsert("d1", command_handler=lambda command, _value: seen.append(command) or True)
    response = _client().post("/api/ha/devices/d1/command", json={"command": "start"})
    assert response.status_code == 200
    assert seen == ["start"]


def test_command_without_a_command_field_is_a_bad_request() -> None:
    get_catalog().upsert("d1")
    assert _client().post("/api/ha/devices/d1/command", json={}).status_code == 400


def test_unknown_device_is_a_404_everywhere() -> None:
    client = _client()
    assert client.get("/api/ha/devices/nope").status_code == 404
    assert client.post("/api/ha/devices/nope/command", json={"command": "start"}).status_code == 404


def test_the_snapshot_is_json_serialisable() -> None:
    """Un consumatore riceve JSON, non oggetti Python."""
    get_catalog().upsert("d1", name="N", capabilities=["mode_control"])
    get_catalog().update_state("d1", temperature=21.5)
    body: dict[str, Any] = _client().get("/api/ha/devices").json()
    assert json.loads(json.dumps(body))["devices"][0]["state"]["temperature"] == 21.5


def test_the_process_catalog_is_the_one_the_api_reads(tmp_path: Path) -> None:
    """Le rotte leggono il catalogo di processo: se non fosse lo stesso, l'API sarebbe vuota."""
    configure_catalog(tmp_path / "c.json")
    get_catalog().upsert("abc", name="Dispositivo")
    assert _client().get("/api/ha/devices/abc").json()["name"] == "Dispositivo"


# ── the gate the catalog applies before a handler sees anything ─────────────────────────


@pytest.fixture
def gate() -> Iterator[SafetyGate]:
    """Il gate e' di processo: ogni test lo lascia vuoto com'era."""
    safety = get_safety_gate()
    yield safety
    for device_id in safety.list_devices():
        safety.unregister(device_id)


def test_a_device_without_a_rule_reaches_its_handler_unchanged(gate: SafetyGate) -> None:  # noqa: ARG001
    """Il gate aggiunge vincoli, non li inventa: chi non ha regola continua a funzionare."""
    received: list[Any] = []
    get_catalog().upsert("d1", command_handler=lambda _c, value: received.append(value) or True)

    assert get_catalog().command("d1", "set_temperature", 40) == (CommandOutcome.OK, "sent")
    assert received == [40]


def test_a_value_outside_the_rule_never_reaches_the_handler(gate: SafetyGate) -> None:
    received: list[Any] = []
    get_catalog().upsert("d1", command_handler=lambda _c, value: received.append(value) or True)
    gate.register("d1", SafetyRule(name="target", ranges={"value": (16, 40)}))

    outcome, message = get_catalog().command("d1", "set_temperature", 99)

    assert outcome is CommandOutcome.REFUSED
    assert "outside" in message
    assert received == [], "un handler che non e' stato chiamato non ha inviato niente"


def test_a_value_inside_the_rule_reaches_the_handler(gate: SafetyGate) -> None:
    received: list[Any] = []
    get_catalog().upsert("d1", command_handler=lambda _c, value: received.append(value) or True)
    gate.register("d1", SafetyRule(name="target", ranges={"value": (16, 40)}))

    assert get_catalog().command("d1", "set_temperature", 30) == (CommandOutcome.OK, "sent")
    assert received == [30]


def test_a_dict_payload_is_validated_key_by_key(gate: SafetyGate) -> None:
    received: list[Any] = []
    get_catalog().upsert("d1", command_handler=lambda _c, value: received.append(value) or True)
    gate.register(
        "d1",
        SafetyRule(name="miot", allowed_keys={"siid", "aiid"}, required_keys={"siid"}),
    )

    assert get_catalog().command("d1", "call", {"siid": 2, "aiid": 1})[0] is CommandOutcome.OK
    assert received == [{"aiid": 1, "siid": 2}], "l'handler riceve la copia canonica"

    outcome, message = get_catalog().command("d1", "call", {"aiid": 1})
    assert outcome is CommandOutcome.REFUSED
    assert "siid" in message


def test_a_denied_command_is_a_conflict_on_the_api(gate: SafetyGate) -> None:
    get_catalog().upsert("d1", command_handler=lambda _c, _v: True)
    gate.register("d1", SafetyRule(name="target", ranges={"value": (16, 40)}))

    response = _client().post(
        "/api/ha/devices/d1/command", json={"command": "set_temperature", "value": 99}
    )

    assert response.status_code == 409
    assert response.json()["outcome"] == "refused"


# ── a retry is not a second command ─────────────────────────────────────────────────────


@pytest.fixture
def dedup() -> Iterator[None]:
    """La cache e' di processo: ogni test la lascia vuota com'era."""
    get_dedup_cache().clear()
    yield
    get_dedup_cache().clear()


def test_a_retried_request_id_does_not_reach_the_handler_twice(dedup: None) -> None:  # noqa: ARG001
    """Un retry che arriva due volte non "riprova": applica la stessa modifica due volte."""
    seen: list[str] = []

    def handler(command: str, _value: Any) -> bool:
        seen.append(command)
        return True

    get_catalog().upsert("d1", command_handler=handler)
    client = _client()

    first = client.post("/api/ha/devices/d1/command", json={"command": "start", "request_id": "r1"})
    second = client.post(
        "/api/ha/devices/d1/command", json={"command": "start", "request_id": "r1"}
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert seen == ["start"], "l'handler ha visto il comando una volta sola"
    assert second.json()["duplicate"] is True
    assert second.json()["outcome"] == first.json()["outcome"]


def test_a_different_request_id_is_a_second_command(dedup: None) -> None:  # noqa: ARG001
    seen: list[str] = []

    def handler(command: str, _value: Any) -> bool:
        seen.append(command)
        return True

    get_catalog().upsert("d1", command_handler=handler)
    client = _client()

    client.post("/api/ha/devices/d1/command", json={"command": "start", "request_id": "r1"})
    client.post("/api/ha/devices/d1/command", json={"command": "start", "request_id": "r2"})

    assert seen == ["start", "start"]


def test_a_command_without_a_request_id_is_never_deduplicated(dedup: None) -> None:  # noqa: ARG001
    """Senza id non c'e' niente con cui riconoscere un retry, e inventarlo sarebbe peggio."""
    seen: list[str] = []

    def handler(command: str, _value: Any) -> bool:
        seen.append(command)
        return True

    get_catalog().upsert("d1", command_handler=handler)
    client = _client()

    client.post("/api/ha/devices/d1/command", json={"command": "start"})
    client.post("/api/ha/devices/d1/command", json={"command": "start"})

    assert seen == ["start", "start"]
    assert len(get_dedup_cache()) == 0


def test_a_refusal_is_remembered_too(dedup: None) -> None:  # noqa: ARG001
    """Un rifiuto ripetuto resta un rifiuto, con lo stesso stato, senza rifare il gate."""
    get_catalog().upsert("d1")
    client = _client()

    first = client.post("/api/ha/devices/d1/command", json={"command": "start", "request_id": "r1"})
    second = client.post(
        "/api/ha/devices/d1/command", json={"command": "start", "request_id": "r1"}
    )

    assert first.status_code == 409
    assert second.status_code == 409
    assert second.json()["outcome"] == "no_handler"
    assert second.json()["duplicate"] is True


def test_the_same_request_id_on_another_device_is_another_command(dedup: None) -> None:  # noqa: ARG001
    """Due dispositivi che usano lo stesso contatore non devono collidere."""
    seen: list[str] = []

    def handler(command: str, _value: Any) -> bool:
        seen.append(command)
        return True

    get_catalog().upsert("d1", command_handler=handler)
    get_catalog().upsert("d2", command_handler=handler)
    client = _client()

    client.post("/api/ha/devices/d1/command", json={"command": "start", "request_id": "1"})
    client.post("/api/ha/devices/d2/command", json={"command": "start", "request_id": "1"})

    assert seen == ["start", "start"]


def test_the_devices_endpoint_carries_the_entities_it_implies() -> None:
    """Un consumatore che polla una volta sola deve ricevere anche i descrittori."""
    get_catalog().upsert(
        "robot1",
        name="Robot",
        protocol="mqtt-json",
        capabilities=["vacuum", "battery"],
    )
    payload = _client().get("/api/ha/devices").json()
    device = payload["devices"][0]
    platforms = {entity["platform"] for entity in device["entities"]}
    assert "vacuum" in platforms
    assert "sensor" in platforms


def test_the_entities_route_describes_one_device() -> None:
    get_catalog().upsert(
        "ac1",
        name="AC",
        protocol="midea",
        capabilities=["temperature_control", "mode_control"],
    )
    response = _client().get("/api/ha/devices/ac1/entities")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["entities"][0]["platform"] == "climate"
    assert body["entities"][0]["command_map"]["set_hvac_mode"] == "set_mode"


def test_the_entities_route_says_so_for_an_unknown_device() -> None:
    response = _client().get("/api/ha/devices/nope/entities")
    assert response.status_code == 404
    assert response.json()["error"] == "unknown device"


def test_the_capabilities_endpoint_lists_the_platforms_a_consumer_may_see() -> None:
    get_catalog().upsert("d1", capabilities=["battery"])
    body = _client().get("/api/ha/capabilities").json()
    assert "battery" in body["capabilities"]
    assert "climate" in body["platforms"]


def test_the_mqtt_discovery_payloads_are_offered_without_a_broker() -> None:
    """Chi ha gia' un broker deve poter vedere cosa il hub direbbe prima di dirlo."""
    get_catalog().upsert(
        "robot1",
        name="Robot",
        protocol="mqtt-json",
        capabilities=["vacuum", "battery"],
    )
    body = _client().get("/api/ha/mqtt/discovery").json()
    assert body["count"] >= 2
    topics = [message["topic"] for message in body["messages"]]
    assert any(topic.startswith("homeassistant/vacuum/") for topic in topics)
    assert all(topic.endswith("/config") for topic in topics)


def test_a_discovery_payload_carries_only_keys_home_assistant_knows() -> None:
    """``platform`` e' il segmento del topic, non un campo; ``command_map`` non esiste nel
    protocollo. Un ``command_topic`` verso un topic che nessuno ascolta promette comandi che non
    arrivano da nessuna parte."""
    get_catalog().upsert(
        "robot1",
        name="Robot",
        model="X1",
        protocol="mqtt-json",
        capabilities=["vacuum", "battery"],
    )
    body = _client().get("/api/ha/mqtt/discovery").json()
    for message in body["messages"]:
        payload = message["payload"]
        assert "platform" not in payload
        assert "command_map" not in payload
        assert "command_topic" not in payload
        assert payload["unique_id"].startswith("ride_the_api_")
        assert payload["device"]["identifiers"] == ["ride_the_api_robot1"]
        # ``to_dict()`` emette ``protocol``: leggere ``device_type`` dava modello "unknown".
        assert payload["device"]["model"] == "X1"


def test_a_device_without_a_model_still_names_its_protocol() -> None:
    get_catalog().upsert("plug1", name="Plug", protocol="shelly", capabilities=["battery"])
    body = _client().get("/api/ha/mqtt/discovery").json()
    models = {message["payload"]["device"]["model"] for message in body["messages"]}
    assert "shelly" in models
    assert "unknown" not in models


def test_publishing_without_a_broker_is_refused_not_invented() -> None:
    response = _client().post("/api/ha/mqtt/discovery/publish")
    assert response.status_code == 409
    assert response.json()["success"] is False


def test_a_failing_mqtt_publish_does_not_echo_the_broker_exception(monkeypatch) -> None:
    """Un broker irraggiungibile non deve raccontare al chiamante host o credenziali."""
    from types import SimpleNamespace  # noqa: PLC0415

    from core import mqtt_discovery  # noqa: PLC0415

    class _Section:
        host = "192.168.178.200"
        port = 1883
        username = "hub"
        password = "secret"
        discovery_prefix = "homeassistant"
        node_id = "ride"

    class _FailingPublisher:
        def __init__(self, _settings: Any) -> None:
            pass

        def publish_device(self, *_args: Any, **_kwargs: Any) -> int:
            raise ConnectionRefusedError("broker 192.168.178.200:1883 refused (password secret)")

        def close(self) -> None:
            pass

    get_catalog().upsert("robot1", name="Robot", protocol="mqtt-json", capabilities=["vacuum"])
    monkeypatch.setattr(
        "core.server.config_manager",
        SimpleNamespace(config=SimpleNamespace(homeassistant=_Section(), cloud_api=None)),
        raising=False,
    )
    monkeypatch.setattr(mqtt_discovery, "MqttDiscoveryPublisher", _FailingPublisher)

    response = _client().post("/api/ha/mqtt/discovery/publish")
    assert response.status_code == 502
    body = response.json()
    assert body["success"] is False
    assert body["error"] == "MQTT discovery publish failed"
    assert "secret" not in json.dumps(body)
    assert "192.168.178.200" not in json.dumps(body)


def test_bulk_publish_reads_the_live_config_and_reports_the_count(monkeypatch) -> None:
    """La rotta legge ``server.config_manager.config``, non un ``server.config`` inesistente."""
    from types import SimpleNamespace  # noqa: PLC0415

    from core import mqtt_discovery  # noqa: PLC0415

    seen: list[Any] = []

    class _Section:
        host = "broker.local"
        port = 1884
        username = "hub"
        password = "secret"
        discovery_prefix = ""  # i default del publisher si applicano anche qui
        node_id = ""

    class _Publisher:
        def __init__(self, settings: Any) -> None:
            self.settings = settings
            self.closed = False
            seen.append(settings)

        def publish_device(self, _device: dict[str, Any], entities: list[Any]) -> int:
            return len(entities)

        def close(self) -> None:
            self.closed = True

    get_catalog().upsert("robot1", name="Robot", protocol="mqtt-json", capabilities=["vacuum"])
    monkeypatch.setattr(
        "core.server.config_manager",
        SimpleNamespace(config=SimpleNamespace(homeassistant=_Section(), cloud_api=None)),
        raising=False,
    )
    monkeypatch.setattr(mqtt_discovery, "MqttDiscoveryPublisher", _Publisher)

    response = _client().post("/api/ha/mqtt/discovery/publish")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["published"] == 1
    settings = seen[0]
    assert settings.host == "broker.local"
    assert settings.port == 1884
    assert settings.discovery_prefix == "homeassistant"
    assert settings.node_id == "ride_the_api"


def test_bulk_publish_without_a_broker_in_the_live_config_is_refused(monkeypatch) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    get_catalog().upsert("robot1", name="Robot", protocol="mqtt-json", capabilities=["vacuum"])
    monkeypatch.setattr(
        "core.server.config_manager",
        SimpleNamespace(config=SimpleNamespace(homeassistant=None, cloud_api=None)),
        raising=False,
    )

    response = _client().post("/api/ha/mqtt/discovery/publish")

    assert response.status_code == 409
    assert response.json()["success"] is False
