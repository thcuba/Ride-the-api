# ruff: noqa: PLR2004, SLF001 - literal expectations and private hooks are the point of these tests.
"""The generic JSON-over-MQTT connector: profile-driven, vendor-neutral, and broker-tested."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
import time
from typing import TYPE_CHECKING, Any

import paho.mqtt.client as mqtt
import pytest
from amqtt.broker import Broker

from core import device_profile
from core.config import ConnectorsConfig, MQTTServerConfig
from core.connectors import build_connectors, registered_names
from core.connectors import jsonmqtt as jsonmqtt_mod
from core.connectors.jsonmqtt import (
    DEFAULT_COMMAND_TOPIC_PATTERN,
    DEFAULT_STATE_CHANNELS,
    DEFAULT_TOPIC_PATTERN,
    JsonMqttConnector,
    JsonMqttDeviceSpec,
    PropertyMap,
    _format_identifier,
    _split_identifier,
    specs_from_config,
)
from core.connectors.registry import factory_for
from core.cycle_history import configure_cycle_store
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog
from core.device_profile import DeviceProfile, load_profile
from core.device_profile import profiles_dir as shipped_profiles_dir
from core.onboarding import onboard_profile
from core.protocol_servers.mqtt_server import build_broker_config
from core.safety import get_safety_gate

if TYPE_CHECKING:
    from core.connectors.base import ConnectorExchange

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

DEVICE_ID = "station-1"

_MAPPING: dict[str, Any] = {
    "properties": {
        "2.1": "power",
        "2.2": "mode",
        "2.3": "fan_speed",
        "2.4": "aqi",
        "2.7": "energy",
        "2.8": "status",
        "1.1": "fan_speed",
    },
    "actions": {"2.5": "reset_filter"},
    "enums": {
        "mode": {"0": "off", "1": "auto", "2": "cool"},
        "status": {"0": "idle", "1": "running", "2": "done", "3": "error"},
    },
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    configure_catalog(tmp_path / "catalog.json")
    configure_cycle_store(tmp_path / "cycles.json")
    shipped = tmp_path / "shipped"
    installed = tmp_path / "installed"
    shipped.mkdir()
    monkeypatch.setattr("core.device_profile.profiles_dir", lambda: shipped)
    monkeypatch.setattr("core.device_profile.installed_profiles_dir", lambda: installed)
    yield
    gate = get_safety_gate()
    for device in get_catalog().all():
        gate.unregister(device.device_id)
        if device.profile_id:
            gate.unregister(device.profile_id)
    configure_catalog(tmp_path / "fresh.json")
    configure_cycle_store(tmp_path / "fresh-cycles.json")


class _Reason:
    def __init__(self, value: int) -> None:
        self.value = value


class _FakeMessage:
    def __init__(self, payload: bytes, topic: str = "") -> None:
        self.payload = payload
        self.topic = topic


class _FakeClient:
    def __init__(self, _spec: Any = None) -> None:
        self.published: list[tuple[str, dict[str, Any], int]] = []
        self.subscriptions: list[tuple[str, int]] = []
        self.connected_to: tuple[str, int, int] | None = None
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None
        self.answer_data: Any = None
        self.answer_inner: dict[str, Any] | None = None
        self.answer_code: int = 0
        self.silent = False
        self.publish_error: Exception | None = None
        self.connect_error: Exception | None = None
        self.credentials: tuple[str, str | None] | None = None
        self.tls: tuple[str, Any] | None = None

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.credentials = (username, password)

    def tls_set(self, ca_certs: str, tls_version: Any = None) -> None:
        self.tls = (ca_certs, tls_version)

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected_to = (host, port, keepalive)

    def loop_start(self) -> None:
        self.loop_started = True

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        self.disconnected = True

    def subscribe(self, filter_topic: str, qos: int = 0) -> None:
        self.subscriptions.append((filter_topic, qos))

    def publish(self, topic: str, payload: str, qos: int = 0) -> None:
        envelope = json.loads(payload)
        self.published.append((topic, envelope, qos))
        if self.publish_error is not None:
            raise self.publish_error
        if self.silent:
            return
        rid = envelope["data"]["id"]
        if self.answer_inner is not None:
            reply: dict[str, Any] = {"data": {"id": rid, **self.answer_inner}}
        elif self.answer_data is not None:
            reply = {"data": {"id": rid, "result": self.answer_data}}
        else:
            reply = {"data": {"id": rid, "result": {"code": self.answer_code}}}
        self.deliver(reply)

    def deliver(self, reply: dict[str, Any], topic: str = "") -> None:
        self.on_message(self, None, _FakeMessage(json.dumps(reply).encode(), topic))

    def connect_ok(self) -> None:
        self.on_connect(self, None, None, _Reason(0), None)

    def last_request(self) -> dict[str, Any]:
        return self.published[-1][1]["data"]


def _spec(**overrides: Any) -> JsonMqttDeviceSpec:
    base: dict[str, Any] = {
        "device_id": DEVICE_ID,
        "host": "192.0.2.5",
        "port": 1883,
        "name": "Station",
        "vendor": "Acme",
        "model": "G1",
        "mapping": json.loads(json.dumps(_MAPPING)),
    }
    base.update(overrides)
    return JsonMqttDeviceSpec(**base)


def _connector(
    profile: DeviceProfile | None = None, **overrides: Any
) -> tuple[JsonMqttConnector, _FakeClient]:
    client = _FakeClient()
    conn = JsonMqttConnector(
        _spec(**overrides), profile=profile, client_factory=lambda _spec_arg: client
    )
    return conn, client


def _connected(
    profile: DeviceProfile | None = None, **overrides: Any
) -> tuple[JsonMqttConnector, _FakeClient]:
    conn, client = _connector(profile, **overrides)
    conn._client = client
    client.on_connect = conn._on_connect
    client.on_disconnect = conn._on_disconnect
    client.on_message = conn._on_message
    client.connect(conn._spec.host, conn._spec.port, keepalive=30)
    client.loop_start()
    client.connect_ok()
    return conn, client


def _push(client: _FakeClient, *changes: tuple[int, int, Any], topic: str = "") -> None:
    reply = {
        "data": {
            "id": 101,
            "method": "properties_changed",
            "params": [{"siid": s, "piid": p, "value": v} for s, p, v in changes],
        }
    }
    client.deliver(reply, topic)


def _shipped_example() -> DeviceProfile:
    return load_profile(shipped_profiles_dir() / "example-air-quality-station.json")


# ── the mapping table ────────────────────────────────────────────────────────────────────


def test_property_map_reads_properties_actions_and_enums() -> None:
    table = PropertyMap.from_dict(_MAPPING)

    assert table.describe() == {"properties": 7, "actions": 1, "enums": 2}
    assert table.property_name(2, 4) == "aqi"
    assert table.property_identifier("fan_speed") == (2, 3)
    assert table.action_name(2, 5) == "reset_filter"
    assert table.action_identifier("reset_filter") == (2, 5)
    assert table.decode("mode", 2) == "cool"
    assert table.decode("mode", 9) == 9
    assert table.encode("mode", "cool") == 2


def test_property_map_tolerates_bad_input_and_merges_with_file_winning() -> None:
    assert PropertyMap.from_dict(None).describe() == {"properties": 0, "actions": 0, "enums": 0}
    table = PropertyMap.from_dict({"properties": {"2.1": "power", "2.2": 7}, "enums": {"m": 1}})
    assert table.describe() == {"properties": 1, "actions": 0, "enums": 0}

    merged = PropertyMap.from_dict(_MAPPING).merge(
        PropertyMap.from_dict({"properties": {"2.2": "setpoint"}})
    )
    assert merged.property_name(2, 2) == "setpoint"
    assert merged.property_name(2, 1) == "power"
    assert _format_identifier(3, 9) == "3.9"
    assert _split_identifier("3.9") == (3, 9)
    assert _split_identifier("nope") is None


def test_mapping_file_is_overlaid_and_missing_or_broken_files_warn(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    good = tmp_path / "map.json"
    good.write_text(json.dumps({"properties": {"2.2": "setpoint"}}), encoding="utf-8")
    conn, _client = _connector(mapping_file=str(good))
    assert conn._map.property_name(2, 2) == "setpoint"
    assert conn._map.property_name(2, 1) == "power"

    with caplog.at_level(logging.WARNING):
        conn, _client = _connector(mapping_file=str(tmp_path / "missing.json"))
    assert conn._map.property_name(2, 1) == "power"
    assert "mapping file" in caplog.text
    assert "does not exist" in caplog.text

    broken = tmp_path / "broken.json"
    broken.write_text("not json at all", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        conn, _client = _connector(mapping_file=str(broken))
    assert conn._map.property_name(2, 1) == "power"
    assert "could not be read" in caplog.text


# ── topics ───────────────────────────────────────────────────────────────────────────────


def test_default_subscriptions_cover_every_channel_at_qos_one() -> None:
    conn, client = _connected()

    assert client.subscriptions == [
        ("/status/station-1/+/G1/+/", 1),
        ("/props/station-1/+/G1/+/", 1),
        ("/properties_changed/station-1/+/G1/+/", 1),
        ("/event_occured/station-1/+/G1/+/", 1),
        ("/event/station-1/+/G1/+/", 1),
    ]
    assert conn._command_topic() == "/ctrl/station-1/"


def test_topic_pattern_substitutes_known_fields_and_keeps_wildcards() -> None:
    conn, client = _connected(uid="u1", model="m1", region="eu", state_channels=["status", "props"])

    assert client.subscriptions == [
        ("/status/station-1/u1/m1/eu/", 1),
        ("/props/station-1/u1/m1/eu/", 1),
    ]
    assert conn._command_topic() == "/ctrl/station-1/"


def test_topic_pattern_variants_no_placeholder_no_channel_and_explicit_command_topic() -> None:
    fixed, _client = _connected(topic_pattern="fixed/out")
    assert fixed._subscription_filters() == ["fixed/out"]

    no_channel, _client = _connected(topic_pattern="/home/{device_id}/{region}/state")
    assert no_channel._subscription_filters() == ["/home/station-1/+/state"]

    explicit, _client = _connected(command_topic="/custom/down")
    assert explicit._command_topic() == "/custom/down"
    assert DEFAULT_TOPIC_PATTERN == "/{channel}/{device_id}/{uid}/{model}/{region}/"
    assert DEFAULT_COMMAND_TOPIC_PATTERN == "/{channel}/{device_id}/"


# ── registration and configuration ───────────────────────────────────────────────────────


def test_connector_is_registered_and_built_from_config() -> None:
    section = {
        "enabled": True,
        "devices": [{"device_id": DEVICE_ID, "host": "192.0.2.5"}],
    }
    built = build_connectors(ConnectorsConfig(jsonmqtt=section))
    assert [c.name for c in built].count("jsonmqtt") == 1
    assert built[-1].profile_id == ""
    assert factory_for("jsonmqtt") is not None
    assert "jsonmqtt" in registered_names()
    assert specs_from_config([{"device_id": DEVICE_ID, "host": "h"}])[0].poll_interval == 60


def test_disabled_or_empty_configuration_builds_nothing() -> None:
    assert build_connectors(ConnectorsConfig(jsonmqtt={"enabled": False, "devices": []})) == []
    assert build_connectors(ConnectorsConfig()) == []


def test_missing_secret_skips_the_device_without_leaking_anything(
    caplog: pytest.LogCaptureFixture,
) -> None:
    section = {
        "enabled": True,
        "devices": [
            {
                "device_id": DEVICE_ID,
                "host": "192.0.2.5",
                "password": "${RTA_JSONMQTT_TEST_MISSING}",
            }
        ],
    }
    with caplog.at_level(logging.WARNING):
        built = build_connectors(ConnectorsConfig(jsonmqtt=section))

    assert built == []
    assert "jsonmqtt station-1 skipped" in caplog.text
    assert "RTA_JSONMQTT_TEST_MISSING" in caplog.text


def test_secret_reference_resolves_and_is_never_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("RTA_JSONMQTT_TEST_PASSWORD", "hunter2-value")
    section = {
        "enabled": True,
        "devices": [
            {
                "device_id": DEVICE_ID,
                "host": "192.0.2.5",
                "password": "${RTA_JSONMQTT_TEST_PASSWORD}",
            }
        ],
    }
    with caplog.at_level(logging.DEBUG):
        built = build_connectors(ConnectorsConfig(jsonmqtt=section))

    assert len(built) == 1
    connector = built[0]
    assert connector._spec.password == "hunter2-value"
    assert "hunter2-value" not in caplog.text
    assert "hunter2-value" not in json.dumps(connector.report().to_dict())


def test_register_with_profile_uses_its_identity_and_without_one_falls_back() -> None:
    example = _shipped_example()
    conn, _client = _connector(profile=example, profile_id=example.id, name="")
    conn._register()

    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.name == "Acme station-1"
    assert device.protocol == "jsonmqtt-mqtt"
    assert device.profile_id == example.id
    assert device.capabilities == set(example.capabilities)

    bare, _client = _connector(profile=None, name="")
    bare._register()
    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.name == "Acme station-1"
    assert device.protocol == "jsonmqtt"
    assert device.profile_id == ""
    assert {cap.value for cap in device.capabilities} == {"generic"}

    nameless, _client = _connector(vendor="", name="")
    nameless._register()
    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.name == DEVICE_ID


# ── connecting ───────────────────────────────────────────────────────────────────────────


def test_connect_subscribes_and_does_not_publish_from_the_callback() -> None:
    conn, client = _connected()

    assert conn._connected.is_set()
    assert conn._last_error is None
    assert len(client.subscriptions) == len(DEFAULT_STATE_CHANNELS)
    assert client.published == []


def test_refused_connection_is_reported_and_subscribes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn, client = _connector()
    conn._client = client
    client.on_connect = conn._on_connect
    with caplog.at_level(logging.WARNING):
        client.on_connect(client, None, None, _Reason(5), None)

    assert "code 5" in (conn._last_error or "")
    assert "refused" in caplog.text
    assert client.subscriptions == []
    assert not conn._connected.is_set()


def test_run_records_connection_failure_and_cleanup_closes_the_client() -> None:
    client = _FakeClient()
    client.connect_error = OSError("connection refused")
    conn = JsonMqttConnector(_spec(), client_factory=lambda _spec_arg: client)
    conn._run()

    assert "could not connect to 192.0.2.5:1883" in (conn._last_error or "")
    assert "connection refused" in (conn._last_error or "")

    other = _FakeClient()
    conn2 = JsonMqttConnector(_spec(), client_factory=lambda _spec_arg: other)
    conn2._client = other
    conn2._connected.set()
    conn2._cleanup()
    assert other.loop_stopped
    assert other.disconnected
    assert conn2._client is None
    assert not conn2._connected.is_set()


def test_missing_paho_dependency_names_the_extra(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", None)
    conn = JsonMqttConnector(_spec())
    with caplog.at_level(logging.WARNING):
        built = conn._build_client()

    assert built is None
    assert "mqtt" in (conn._last_error or "")
    assert "extra" in (conn._last_error or "")


def test_paho_client_is_configured_with_credentials_and_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    class _StubPaho:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls["init"] = (args, kwargs)

        def username_pw_set(self, username: str, password: str | None = None) -> None:
            calls["credentials"] = (username, password)

        def tls_set(self, **kwargs: Any) -> None:
            calls["tls"] = kwargs

    monkeypatch.setattr(mqtt, "Client", _StubPaho)
    conn = JsonMqttConnector(_spec(username="user", password="secret", ca_file="/tmp/ca.pem"))
    client = conn._build_client()

    assert isinstance(client, _StubPaho)
    args, kwargs = calls["init"]
    assert kwargs["client_id"] == "rta_station-1"
    assert args[0] is mqtt.CallbackAPIVersion.VERSION2
    assert calls["credentials"] == ("user", "secret")
    assert calls["tls"]["ca_certs"] == "/tmp/ca.pem"

    plain = JsonMqttConnector(_spec())
    calls.clear()
    plain._build_client()
    assert "credentials" not in calls
    assert "tls" not in calls


# ── inbound state ────────────────────────────────────────────────────────────────────────


def test_push_without_profile_publishes_only_canonical_keys() -> None:
    conn, client = _connected(profile=None, name="")
    conn._register()

    _push(client, (2, 1, 1), (2, 3, 2), (2, 4, 55), (2, 8, 1), (1, 1, 9))

    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.state == {"power": 1, "fan_speed": 9, "status": "running"}
    assert device.available is True
    assert "aqi" in conn._state
    assert "mode" not in device.state


def test_push_with_profile_translates_every_declared_state_pair() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)
    conn._register()

    _push(client, (2, 2, 2), (2, 4, 42), (2, 7, 1.5), (2, 8, 1))

    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.state == {
        "mode": "cool",
        "air_quality": 42,
        "energy": 1.5,
        "status": "running",
    }


def test_flat_and_list_replies_populate_state() -> None:
    conn, client = _connected(profile=None, name="")
    conn._register()

    client.deliver(
        {
            "data": {
                "id": 1,
                "method": "get_properties",
                "result": [{"siid": 2, "piid": 1, "value": 1}],
            }
        }
    )
    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.state["power"] == 1

    client.deliver(
        {"data": {"id": 2, "method": "properties_changed", "params": {"2.3": 4, "energy": 7}}}
    )
    assert device.state["fan_speed"] == 4
    assert device.state["energy"] == 7

    client.deliver({"2.1": 5, "method": "get"})
    assert device.state["power"] == 5


def test_non_json_non_object_and_other_devices_are_ignored() -> None:
    conn, client = _connected(profile=None, name="")
    conn._register()

    client.on_message(client, None, _FakeMessage(b"not json"))
    client.on_message(client, None, _FakeMessage(b"[]"))
    _push(client, (2, 1, 1), topic="/status/other-device/u/m/r/")
    _push(client, (2, 1, 1), topic="/status/station-1/u/m/r/")

    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.state == {"power": 1}


def test_disconnect_marks_the_device_unavailable() -> None:
    conn, client = _connected()
    conn._register()

    client.on_disconnect(client, None, None, None, None)

    device = get_catalog().get(DEVICE_ID)
    assert device is not None
    assert device.available is False
    assert not conn._connected.is_set()


# ── commands ─────────────────────────────────────────────────────────────────────────────


def test_command_needs_a_connection_and_a_known_target() -> None:
    conn, _client = _connector()
    assert conn._handle_command("turn_on", 1) == (
        CommandOutcome.OFFLINE,
        "the device is not connected",
    )

    conn, _client = _connected()
    outcome, message = conn._handle_command("no_such_command", None)
    assert outcome == CommandOutcome.NOT_SUPPORTED
    assert "no_such_command" in message


def test_action_command_sends_an_action_envelope_and_empty_input_for_no_value() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)

    outcome, message = conn._handle_command("reset_filter", None)

    assert (outcome, message) == (CommandOutcome.OK, "sent")
    topic, envelope, qos = client.published[-1]
    assert topic == "/ctrl/station-1/"
    assert qos == 1
    request = client.last_request()
    assert request["method"] == "action"
    assert request["params"] == {"siid": 2, "aiid": 5, "in": []}

    conn._handle_command("reset_filter", "deep")
    assert client.last_request()["params"] == {
        "siid": 2,
        "aiid": 5,
        "in": [{"piid": 1, "value": "deep"}],
    }


def test_property_command_encodes_enum_values() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)

    outcome, message = conn._handle_command("set_mode", "cool")

    assert (outcome, message) == (CommandOutcome.OK, "sent")
    request = client.last_request()
    assert request["method"] == "set_properties"
    assert request["params"] == [{"siid": 2, "piid": 2, "value": 2}]


def test_command_outcomes_follow_the_reply_verdict_and_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)

    client.answer_code = -1
    assert conn._handle_command("set_mode", "cool") == (
        CommandOutcome.REFUSED,
        "the device refused set_mode (code -1)",
    )

    client.answer_code = 0
    client.answer_inner = {"result": {}}
    assert conn._handle_command("set_mode", "cool") == (CommandOutcome.OK, "sent")
    client.answer_inner = None

    client.publish_error = OSError("socket closed")
    assert conn._handle_command("set_mode", "cool") == (CommandOutcome.ERROR, "socket closed")
    client.publish_error = None

    monkeypatch.setattr(jsonmqtt_mod, "REPLY_TIMEOUT", 0.05)
    client.silent = True
    assert conn._handle_command("reset_filter", None) == (
        CommandOutcome.TIMEOUT,
        "the device did not answer reset_filter",
    )


def test_custom_method_names_and_ok_code_are_respected() -> None:
    example = _shipped_example()
    conn, client = _connected(
        profile=example, set_methods=["write"], action_methods=["do"], code_ok=1
    )
    client.answer_code = 1

    assert conn._handle_command("set_mode", "auto")[0] == CommandOutcome.OK
    assert client.last_request()["method"] == "write"
    assert conn._handle_command("reset_filter", None)[0] == CommandOutcome.OK
    assert client.last_request()["method"] == "do"

    client.answer_code = 0
    assert conn._handle_command("set_mode", "auto")[0] == CommandOutcome.REFUSED


def test_result_code_reads_every_documented_reply_shape() -> None:
    conn, _client = _connector()
    cases: list[tuple[Any, int | None]] = [
        ({"data": {"result": {"code": 0}}}, 0),
        ({"data": {"result": [{"code": -3}]}}, -3),
        ({"data": {"result": [{"code": True}]}}, None),
        ({"data": {"error": {"code": -5}}}, -5),
        ({"data": {"code": 2}}, 2),
        ({"code": 3}, 3),
        ({"data": {"result": {"code": True}}}, None),
        ({"data": {"result": "ok"}}, None),
        (["not", "a", "dict"], None),
        (None, None),
    ]
    for reply, expected in cases:
        assert conn._result_code(reply) == expected, reply


def test_the_reply_lock_is_free_while_a_command_waits() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)
    seen: list[str] = []

    def answer_synchronously(topic: str, payload: str, qos: int = 0) -> None:
        # Re-entering the lock from inside publish would deadlock if it were still held.
        conn.set_exchange_recorder(lambda exchange: seen.append(exchange.method))
        envelope = json.loads(payload)
        client.published.append((topic, envelope, qos))
        client.deliver({"data": {"id": envelope["data"]["id"], "result": {"code": 0}}})

    client.publish = answer_synchronously  # type: ignore[method-assign]
    assert conn._handle_command("set_mode", "cool") == (CommandOutcome.OK, "sent")
    assert seen == ["set_properties"]


# ── exchange capture ─────────────────────────────────────────────────────────────────────


def test_exchange_capture_receives_a_private_copy_with_latency_and_code() -> None:
    example = _shipped_example()
    conn, _client = _connected(profile=example)
    captured: list[ConnectorExchange] = []

    def recorder(exchange: ConnectorExchange) -> None:
        captured.append(exchange)
        snapshot["request"] = json.loads(json.dumps(exchange.request))
        snapshot["response"] = json.loads(json.dumps(exchange.response))
        exchange.request["data"]["params"] = "mutated"
        exchange.response["data"]["result"]["code"] = 99

    snapshot: dict[str, Any] = {}
    conn.set_exchange_recorder(recorder)
    assert conn._handle_command("set_mode", "cool")[0] == CommandOutcome.OK

    assert len(captured) == 1
    assert snapshot["request"]["data"]["params"] == [{"siid": 2, "piid": 2, "value": 2}]
    assert snapshot["response"]["data"]["result"]["code"] == 0
    exchange = captured[0]
    assert exchange.device_id == DEVICE_ID
    assert exchange.vendor == "Acme"
    assert exchange.model == "G1"
    assert exchange.connector == "jsonmqtt"
    assert exchange.method == "set_properties"
    assert exchange.protocol == "jsonmqtt-mqtt"
    assert exchange.response_code == 0
    assert exchange.latency_ms >= 0.0


def test_failing_recorder_never_breaks_a_command_and_timeouts_are_not_captured(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)

    def broken(_exchange: ConnectorExchange) -> None:
        raise RuntimeError("boom")

    conn.set_exchange_recorder(broken)
    with caplog.at_level(logging.WARNING):
        assert conn._handle_command("set_mode", "cool") == (CommandOutcome.OK, "sent")
    assert "exchange capture failed" in caplog.text

    captured: list[ConnectorExchange] = []
    conn.set_exchange_recorder(captured.append)
    monkeypatch.setattr(jsonmqtt_mod, "REPLY_TIMEOUT", 0.05)
    client.silent = True
    assert conn._handle_command("set_mode", "cool")[0] == CommandOutcome.TIMEOUT
    assert captured == []

    conn.set_exchange_recorder(None)
    client.silent = False
    assert conn._handle_command("set_mode", "cool")[0] == CommandOutcome.OK
    assert captured == []


# ── polling ──────────────────────────────────────────────────────────────────────────────


def test_poll_requests_every_mapped_property_once_per_interval() -> None:
    conn, client = _connected(poll_interval=3600)

    conn._poll()
    assert len(client.published) == 1
    request = client.last_request()
    assert request["method"] == "get_properties"
    assert request["params"][:2] == [{"siid": 2, "piid": 1}, {"siid": 2, "piid": 2}]
    assert len(request["params"]) == 7

    conn._poll()
    assert len(client.published) == 1


def test_poll_does_nothing_offline_without_methods_or_mapping() -> None:
    offline, offline_client = _connector()
    offline._poll()
    assert offline_client.published == []

    no_methods, nm_client = _connected(get_methods=())
    no_methods._poll()
    assert nm_client.published == []

    unmapped, um_client = _connected(mapping={})
    unmapped._poll()
    assert um_client.published == []

    failing, fail_client = _connected()
    fail_client.publish_error = OSError("gone")
    failing._poll()
    assert len(fail_client.published) == 1


# ── cycle history ────────────────────────────────────────────────────────────────────────


def test_a_cycle_is_recorded_when_a_running_program_finishes() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)
    conn._register()

    _push(client, (2, 2, 2), (2, 7, 1.5), (2, 8, 1))
    assert get_catalog().cycles(DEVICE_ID) == []

    _push(client, (2, 8, 2))
    cycles = get_catalog().cycles(DEVICE_ID)
    assert len(cycles) == 1
    cycle = cycles[0]
    assert cycle["program"] == "cool"
    assert cycle["outcome"] == "done"
    assert cycle["energy"] == 1.5
    assert cycle["duration"] >= 0

    events = get_catalog().recent_events()
    assert any(event["kind"] == "cycle_done" for event in events)


def test_cycle_error_and_spurious_finishes() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example)
    conn._register()

    _push(client, (2, 8, 2))
    assert get_catalog().cycles(DEVICE_ID) == []

    _push(client, (2, 2, 1), (2, 8, 1))
    _push(client, (2, 8, 3))
    cycles = get_catalog().cycles(DEVICE_ID)
    assert len(cycles) == 1
    assert cycles[0]["program"] == "auto"
    assert cycles[0]["outcome"] == "error"
    assert cycles[0]["energy"] is None

    plain, plain_client = _connected(profile=None)
    plain._register()
    _push(plain_client, (2, 8, 1))
    _push(plain_client, (2, 8, 2))
    assert len(get_catalog().cycles(DEVICE_ID)) == 1


# ── lifecycle and report ─────────────────────────────────────────────────────────────────


def test_start_and_stop_run_the_connector_on_its_own_thread() -> None:
    client = _FakeClient()
    conn = JsonMqttConnector(_spec(), client_factory=lambda _spec_arg: client)
    conn.start()
    for _ in range(100):
        if client.loop_started:
            break
        time.sleep(0.02)

    assert client.loop_started
    assert client.connected_to == ("192.0.2.5", 1883, 30)
    assert conn.report().to_dict()["running"] is True

    conn.stop()
    assert client.loop_stopped
    assert client.disconnected
    assert conn.report().to_dict()["running"] is False


# ── a real broker round trip ─────────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ?? the documented, code-free onboarding path ?????????????????????????????????????????


def test_a_shipped_profile_can_be_installed_and_loaded_with_no_code_change() -> None:
    example = _shipped_example()
    shipped = device_profile.profiles_dir()
    (shipped / f"{example.id}.json").write_text(
        json.dumps(example.model_dump(mode="json", exclude_none=True)), encoding="utf-8"
    )
    loaded = device_profile.load_profiles()
    assert loaded[1] == []
    assert [p.id for p in loaded[0]] == [example.id]

    profile = DeviceProfile.model_validate(example.model_dump(mode="json"))
    result = device_profile.install_profile(profile)
    assert (result["id"], result["replaced"]) == (example.id, False)

    profiles, errors = device_profile.load_profiles()
    installed = {p.id: p for p in profiles}
    assert errors == []
    assert installed[example.id] == example


def test_an_exempt_command_without_a_value_reaches_the_property_as_null() -> None:
    example = _shipped_example()
    conn, client = _connected(profile=example, profile_id=example.id, device_id=example.id)

    outcome, message = conn._handle_command("turn_on", None)

    assert (outcome, message) == (CommandOutcome.OK, "sent")
    assert client.published[0][1]["data"]["params"] == [{"siid": 2, "piid": 1, "value": None}]


def test_config_resolves_a_valid_secret_and_pairs_the_device_with_the_installed_profile(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    example = _shipped_example()
    shipped = tmp_path / "shipped"
    shipped.mkdir(exist_ok=True)
    (shipped / f"{example.id}.json").write_text(
        json.dumps(example.model_dump(mode="json", exclude_none=True)), encoding="utf-8"
    )
    monkeypatch.setenv("RTA_JSONMQTT_TEST_PASSWORD", "resolved-value")
    section = {
        "enabled": True,
        "devices": [
            {
                "device_id": "air-1",
                "host": "192.0.2.9",
                "profile_id": example.id,
                "password": "${RTA_JSONMQTT_TEST_PASSWORD}",
            }
        ],
    }

    built = build_connectors(ConnectorsConfig(jsonmqtt=section))

    assert len(built) == 1
    connector = built[0]
    assert connector._spec.password == "resolved-value"
    assert connector._profile is not None
    assert connector._profile.id == example.id
    assert connector._profile.commands["set_mode"].handler == "set:2:2"


def test_full_journey_against_an_embedded_broker() -> None:
    example = _shipped_example()
    port = _free_port()
    responses: list[dict[str, Any]] = []

    async def scenario() -> None:
        broker = Broker(build_broker_config(MQTTServerConfig(host="127.0.0.1", port=port)))
        await broker.start()
        try:
            await asyncio.to_thread(_journey, example, port, responses)
        finally:
            await broker.shutdown()

    asyncio.run(scenario())

    commands = [item for item in responses if item.get("method") != "get_properties"]
    assert [item["params"] for item in commands] == [
        [{"siid": 2, "piid": 2, "value": 2}],
        [{"siid": 2, "piid": 3, "value": 3}],
        {"siid": 2, "aiid": 5, "in": []},
    ]
    assert all(item["topic"] == "/ctrl/example-air-quality-station/" for item in commands)
    device = get_catalog().get("example-air-quality-station")
    assert device is not None
    assert device.state["mode"] == "cool"
    assert len(get_catalog().cycles("example-air-quality-station")) == 1


def _journey(example: DeviceProfile, port: int, responses: list[dict[str, Any]]) -> None:
    device_id = example.id
    simulator = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="device-sim")
    simulator.on_message = _simulator_message(responses, f"/status/{device_id}/u/G1/r/")
    simulator.connect("127.0.0.1", port, keepalive=10)
    simulator.loop_start()
    simulator.subscribe(f"/ctrl/{device_id}/", qos=1)
    time.sleep(0.2)

    spec = _spec(device_id=device_id, host="127.0.0.1", port=port, profile_id=device_id)
    connector = JsonMqttConnector(spec, profile=example)
    connector.start()
    try:
        for _ in range(200):
            if connector.report().devices:
                break
            time.sleep(0.05)

        onboarded = onboard_profile(example)
        assert onboarded["discovery_count"] == onboarded["count"]
        assert all(
            item["topic"].startswith("homeassistant/") and item["topic"].endswith("/config")
            for item in onboarded["discovery"]
        )
        platforms = {entity["platform"] for entity in onboarded["entities"]}
        assert {"climate", "sensor", "event"} <= platforms

        catalog = get_catalog()
        assert catalog.command(device_id, "set_mode", "cool") == (
            CommandOutcome.OK,
            "sent",
        )
        assert catalog.command(device_id, "set_mode", "heat")[0] == CommandOutcome.REFUSED
        assert catalog.command(device_id, "set_fan_speed", 9)[0] == CommandOutcome.REFUSED
        assert catalog.command(device_id, "set_fan_speed", 3) == (CommandOutcome.OK, "sent")
        assert catalog.command(device_id, "reset_filter") == (CommandOutcome.OK, "sent")

        simulator.publish(
            f"/status/{device_id}/u/G1/r/",
            json.dumps(
                {
                    "data": {
                        "id": 55,
                        "method": "properties_changed",
                        "params": [
                            {"siid": 2, "piid": 2, "value": 2},
                            {"siid": 2, "piid": 7, "value": 0.5},
                            {"siid": 2, "piid": 8, "value": 1},
                        ],
                    }
                }
            ),
            qos=1,
        )
        time.sleep(0.3)
        simulator.publish(
            f"/status/{device_id}/u/G1/r/",
            json.dumps(
                {
                    "data": {
                        "id": 56,
                        "method": "properties_changed",
                        "params": [{"siid": 2, "piid": 8, "value": 2}],
                    }
                }
            ),
            qos=1,
        )
        time.sleep(0.3)
    finally:
        connector.stop()
        simulator.loop_stop()
        simulator.disconnect()


def _simulator_message(responses: list[dict[str, Any]], state_topic: str) -> Any:
    def handle(client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage) -> None:
        request = json.loads(message.payload)
        inner = request["data"]
        responses.append({"topic": message.topic, **inner})
        reply = {"data": {"id": inner["id"], "result": {"code": 0}}}
        client.publish(state_topic, json.dumps(reply), qos=1)

    return handle
