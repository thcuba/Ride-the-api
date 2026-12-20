# ruff: noqa: PLR2004 — 87, 42 and friends are protocol fixtures, not constants.
"""The Home Assistant bridge: what we publish, and what we refuse to send.

The interesting behaviour here is not the publishing — it is the refusal. A command that has no
action mapped for the model is *not* sent: these identifiers write to real hardware, and a wrong
one is not an error message, it is a different command.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from core.config import HomeAssistantConfig, HomeAssistantDeviceConfig
from core.connectors.capture import ExchangeTracker
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog
from core.homeassistant_bridge import (
    DEFAULT_COMMANDS,
    DeviceSpec,
    HomeAssistantBridge,
    HomeAssistantSettings,
    _ha_vacuum_state,
)


def _bridge(**device_overrides: Any) -> HomeAssistantBridge:
    settings = HomeAssistantSettings(
        host="ha.local", username="synthetic-user", password="x", node_id="ride_the_api"
    )
    spec = DeviceSpec(
        device_id="123456789",
        name="Synthetic Vacuum",
        uid="RZ000001",
        model="synthetic.vacuum.s1",
        region="eu",
        **device_overrides,
    )
    return HomeAssistantBridge(settings, spec)


def test_discovery_document_points_at_our_topics() -> None:
    bridge = _bridge()
    document = bridge.discovery_document()

    assert document["unique_id"] == "ride_the_api_123456789"
    assert document["state_topic"] == bridge.state_topic()
    assert document["command_topic"] == bridge.command_topic()
    assert document["device"]["model"] == "synthetic.vacuum.s1"
    # The entity must be reachable in HA's own vocabulary, not the vendor's.
    assert "start" in document["supported_features"]
    assert document["fan_speed_list"]


def test_topics_follow_the_device_not_a_guess() -> None:
    bridge = _bridge()
    assert bridge.discovery_topic() == "homeassistant/vacuum/ride_the_api_123456789/config"
    assert bridge.device.status_topic == "/status/123456789/RZ000001/synthetic.vacuum.s1/eu/"
    assert bridge.device.control_topic == "/ctrl/123456789/"


def test_state_is_folded_from_properties_changed() -> None:
    bridge = _bridge()
    payload = {
        "id": 12,
        "data": {
            "method": "properties_changed",
            "params": [
                {"did": "123456789", "siid": 3, "piid": 1, "value": 87},
                {"did": "123456789", "siid": 4, "piid": 1, "value": "cleaning"},
                {"did": "123456789", "siid": 1, "piid": 5, "value": "SYNTHETIC0000001"},
            ],
        },
    }
    assert bridge.absorb_device_payload(payload) is True
    assert bridge.state["battery_level"] == 87
    assert bridge.state["vacuum_state"] == "cleaning"
    assert bridge.state["state"] == "cleaning"
    # siid 1/piid 5 is the serial: not mapped, so it must not leak into the entity state.
    assert "serial_number" not in bridge.state


@pytest.mark.usefixtures("catalog")
def test_ha_bridge_captures_confirmed_exact_reply_once() -> None:
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    captured: list[Any] = []

    def answer(topic: str, payload: str, qos: int = 0) -> Any:
        assert qos == 1
        if topic == bridge.device.control_topic:
            request_id = json.loads(payload)["id"]
            bridge._on_local_message(
                local,
                None,
                SimpleNamespace(
                    topic=bridge.device.reply_topic,
                    payload=json.dumps(
                        {
                            "id": request_id,
                            "data": {"id": request_id, "result": [{"code": 0}]},
                        }
                    ).encode(),
                ),
            )
        return SimpleNamespace(rc=0)

    local.publish = answer
    bridge.set_exchange_recorder(captured.append)
    assert bridge.read_properties() is True
    assert bridge.handle_command("start") is True
    assert [item.request["method"] for item in captured] == ["get_properties", "action"]
    assert captured[0].response_code == 0
    assert captured[0].device_id == "123456789"
    bridge._on_local_message(
        local,
        None,
        SimpleNamespace(
            topic=bridge.device.reply_topic,
            payload=b'{"id": 99, "data": {"id": 99, "result": "unsolicited"}}',
        ),
    )
    assert len(captured) == 2


@pytest.mark.usefixtures("catalog")
def test_ha_bridge_ignores_refused_publish_and_clears_on_stop() -> None:
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    captured: list[Any] = []
    bridge.set_exchange_recorder(captured.append)
    local.publish = lambda *_a, **_kw: SimpleNamespace(rc=1)
    assert bridge.send_action(2, 1) is False
    bridge._on_local_message(
        local,
        None,
        SimpleNamespace(
            topic=bridge.device.reply_topic,
            payload=b'{"id": 1, "data": {"id": 1, "result": "refused"}}',
        ),
    )
    assert captured == []
    bridge.set_exchange_tracker(None)
    local.publish = lambda *_a, **_kw: SimpleNamespace(rc=0)
    assert bridge.send_action(2, 1) is True
    bridge._on_local_message(
        local,
        None,
        SimpleNamespace(
            topic=bridge.device.reply_topic,
            payload=b'{"id": 2, "data": {"id": 2, "result": "detached"}}',
        ),
    )
    assert captured == []


def test_ha_failed_start_releases_private_sink_and_preserves_shared_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []
    bridge = _bridge()
    bridge.set_exchange_recorder(captured.append)
    private_tracker = bridge._capture
    assert private_tracker is not None
    original_start = threading.Thread.start

    def fail_start(self: threading.Thread) -> None:  # noqa: ARG001 - instance method hook
        raise RuntimeError("synthetic thread failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    assert bridge.start() is False
    assert bridge._capture is None
    assert private_tracker._recorder is None

    shared = ExchangeTracker(captured.append)
    bridge.set_exchange_tracker(shared)
    assert bridge.start() is False
    assert bridge._capture is None
    assert shared._recorder is not None
    monkeypatch.setattr(threading.Thread, "start", original_start)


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
        device_id="123456789",
        name="E30",
        uid="RZ000001",
        model="synthetic.vacuum.s1",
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
    assert json.loads(json.dumps(document))["device"]["name"] == "Synthetic Vacuum"


def test_the_entity_has_no_name_of_its_own() -> None:
    """Con un nome sia sull'entita' sia sul device, HA li concatena e l'entita' finisce
    chiamata "Synthetic Vacuum Synthetic Vacuum". Senza, prende il nome del device."""
    document = _bridge().discovery_document()
    assert "name" not in document
    assert document["has_entity_name"] is True
    assert document["device"]["name"] == "Synthetic Vacuum"


class _FakeClient:
    """Registra cosa il bridge pubblica e sottoscrive; basta a coprire le callback."""

    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.published: list[tuple[str, str, int, bool]] = []

    def subscribe(self, topic: str, qos: int = 0) -> None:  # noqa: ARG002 — firma di paho
        assert isinstance(topic, str), "il topic deve essere una stringa"
        assert topic, "topic vuoto"
        self.subscribed.append(topic)

    def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> Any:
        self.published.append((topic, payload, qos, retain))
        return type("Info", (), {"rc": 0})()


def test_local_connect_subscribes_to_state_and_replies() -> None:
    """Il percorso di connessione reale: era rotto (property chiamata come metodo) e i test
    unitari non lo coprivano. Le risposte ai comandi NON arrivano su /status/ ma su /recv/."""
    bridge = _bridge()
    client = _FakeClient()
    bridge._on_local_connect(client, None, None, 0)
    assert client.subscribed == [
        "/status/123456789/RZ000001/synthetic.vacuum.s1/eu/",
        "/recv/123456789/RZ000001/synthetic.vacuum.s1/eu/",
    ]


def test_ha_connect_publishes_discovery_state_and_subscribes_to_commands() -> None:
    bridge = _bridge()
    bridge.state = {"battery_level": 91}
    client = _FakeClient()
    bridge._on_ha_connect(client, None, None, 0)
    topics = [topic for topic, _payload, _qos, _retain in client.published]
    assert "homeassistant/vacuum/ride_the_api_123456789/config" in topics
    assert "homeassistant/vacuum/ride_the_api_123456789/state" in topics
    assert "homeassistant/vacuum/ride_the_api_123456789/availability" in topics
    assert client.subscribed == ["homeassistant/vacuum/ride_the_api_123456789/command"]
    # la discovery va ritenuta, altrimenti l'entita' sparisce al riavvio di HA
    retained = {topic for topic, _p, _q, retain in client.published if retain}
    assert "homeassistant/vacuum/ride_the_api_123456789/config" in retained


def test_a_command_reaches_the_device_control_topic() -> None:
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    assert bridge.handle_command("start") is True
    topic, payload, qos, _retain = local.published[0]
    assert topic == "/ctrl/123456789/"
    assert qos == 1
    body = json.loads(payload)
    # flat: il wrapper "data" appartiene alla direzione opposta e il device non lo riconosce
    assert "data" not in body
    assert body["method"] == "action"
    assert body["params"] == {"siid": 2, "aiid": 1, "in": []}
    assert body["from"] == "userIot"
    assert body["did"] == 123456789
    assert body["id"] == 1
    # mid derivato dal tempo: un contatore che riparte da 1 a ogni processo collide con
    # quello degli altri publisher e il device ignora il comando
    assert body["mid"] > 1_000_000_000_000


def test_each_message_has_its_own_mid() -> None:
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    bridge.handle_command("start")
    bridge.handle_command("pause")
    mids = [json.loads(payload)["mid"] for _t, payload, _q, _r in local.published]
    ids = [json.loads(payload)["id"] for _t, payload, _q, _r in local.published]
    assert mids[1] == mids[0] + 1  # crescente di uno
    assert ids == [1, 2]


def test_reading_properties_asks_only_for_mapped_state() -> None:
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    assert bridge.read_properties() is True
    _topic, payload, _qos, _retain = local.published[0]
    body = json.loads(payload)
    assert body["method"] == "get_properties"
    pairs = {(item["siid"], item["piid"]) for item in body["params"]}
    # 3.1 batteria, 4.1 stato, 4.4 ventola: solo quelli mappati, niente letture a caso
    assert pairs == {(3, 1), (4, 1), (4, 4)}


def test_a_reply_from_the_device_updates_the_state() -> None:
    """La forma osservata sul dispositivo: /recv/ con data.result."""
    bridge = _bridge()
    reply = {
        "id": 9101,
        "did": 123456789,
        "data": {
            "id": 9101,
            "result": [
                {"siid": 3, "did": "123456789", "piid": 1, "value": 100, "code": 0},
                {"siid": 4, "did": "123456789", "piid": 1, "value": 14, "code": 0},
            ],
        },
    }
    assert bridge.absorb_device_payload(reply) is True
    assert bridge.state["battery_level"] == 100
    assert bridge.state["vacuum_state"] == 14


# ── the catalog: the same device seen without Home Assistant in the middle ────────────────


@pytest.fixture
def catalog(tmp_path: Any) -> Any:
    return configure_catalog(tmp_path / "catalog.json")


@pytest.mark.usefixtures("catalog")
def test_the_bridge_registers_the_device_in_the_catalog() -> None:
    """Se il dispositivo vive solo nel bridge, esiste solo per Home Assistant."""
    _bridge()._register_in_catalog()
    device = get_catalog().get("123456789")
    assert device is not None
    assert device.name == "Synthetic Vacuum"
    capabilities = device.to_dict()["capabilities"]
    assert "cleaning_control" in capabilities
    assert "fan_speed_control" in capabilities
    assert device.to_dict(include_handler=True)["has_command_handler"] is True


@pytest.mark.usefixtures("catalog")
def test_a_catalog_command_takes_the_same_path_as_a_ha_command() -> None:
    """Chi comanda dal catalogo non deve avere un percorso diverso da chi comanda da HA."""
    bridge = _bridge()
    local = _FakeClient()
    bridge._local = local
    bridge._register_in_catalog()
    outcome, _message = get_catalog().command("123456789", "start")
    assert outcome is CommandOutcome.OK
    body = json.loads(local.published[0][1])
    assert body["params"]["siid"] == 2
    assert body["from"] == "userIot"


@pytest.mark.usefixtures("catalog")
def test_the_state_reaches_the_catalog_with_standard_names() -> None:
    """Il catalogo chiama ``battery`` e ``status`` quello che il bridge chiama ``battery_level`` e
    ``state``: senza la traduzione l'entita' vacuum del catalogo restava senza attivita'."""
    bridge = _bridge()
    bridge.absorb_device_payload(
        {"data": {"method": "properties_changed", "params": [{"siid": 3, "piid": 1, "value": 87}]}}
    )
    bridge.publish_state()
    device = get_catalog().get("123456789")
    assert device is not None
    assert device.state["battery"] == 87
