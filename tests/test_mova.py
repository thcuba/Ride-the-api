"""The MOVA connector: registration, state translation, commands, and the failure modes.

The robot is faked at the paho boundary, because that is the only place where the connector
touches the outside world. Everything above it — the envelope, the ``siid``/``piid`` tables, the
canonical translation, the cycle history — is the code under test.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

import core.connectors.mova as mova_module
from core.connectors.discovery import KNOWN_PORTS
from core.connectors.mova import (
    ACTIONS,
    PROPERTIES,
    STATE_NAMES,
    MovaConnector,
    MovaRobotSpec,
    _action_input,
    _from_config,
    _property_name,
    _result_code,
    specs_from_config,
)
from core.connectors.registry import factory_for, registered_names
from core.cycle_history import configure_cycle_store
from core.device_catalog import CommandOutcome, configure_catalog, get_catalog
from core.device_profile import load_profile, profiles_dir


class _FakeClient:
    """A paho client that records what was published and can answer on demand."""

    def __init__(self, spec: MovaRobotSpec) -> None:
        self.spec = spec
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.subscriptions: list[str] = []
        self.connected_to: tuple[str, int] | None = None
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None
        self.answer_data: dict[str, Any] | None = None
        self.answer_code: int | None = 0
        self.silent = False

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:  # noqa: ARG002
        self.connected_to = (host, port)

    def loop_start(self) -> None:
        self.loop_started = True

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        self.disconnected = True

    def subscribe(self, topic: str, qos: int = 0) -> None:  # noqa: ARG002
        self.subscriptions.append(topic)

    def publish(self, topic: str, payload: str, qos: int = 0) -> None:  # noqa: ARG002
        envelope = json.loads(payload)
        self.published.append((topic, envelope))
        if self.silent:
            return
        if self.answer_data is not None:
            reply = {"id": envelope["id"], "did": envelope["did"], "data": self.answer_data}
        else:
            reply = {
                "id": envelope["id"],
                "did": envelope["did"],
                "data": {
                    "id": envelope["id"],
                    "result": {"did": envelope["did"], "code": self.answer_code},
                },
            }
        self.deliver(reply)

    def deliver(self, payload: dict[str, Any]) -> None:
        """Push a payload through the connector's message callback, as the broker would."""
        message = _FakeMessage(json.dumps(payload).encode("utf-8"))
        if self.on_message is not None:
            self.on_message(self, None, message)

    def connect_ok(self) -> None:
        if self.on_connect is not None:
            self.on_connect(self, None, None, _Reason(0), None)


class _FakeMessage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.topic = ""


class _Reason:
    def __init__(self, value: int) -> None:
        self.value = value


def _spec(**overrides: Any) -> MovaRobotSpec:
    values: dict[str, Any] = {
        "device_id": "robot-1",
        "did": 12345,
        "host": "192.0.2.10",
        "port": 19974,
        "name": "Cucina",
        "model": "L10s",
        "username": "user",
        "password": "s3cret",
    }
    values.update(overrides)
    return MovaRobotSpec(**values)


def _connector(**overrides: Any) -> tuple[MovaConnector, _FakeClient]:
    spec = _spec(**overrides)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, client_factory=lambda _spec: client)
    return connector, client


def _connected(**overrides: Any) -> tuple[MovaConnector, _FakeClient]:
    """A connector wired to a fake client that has already connected, as ``_run`` would."""
    connector, client = _connector(**overrides)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect(client.spec.host, client.spec.port)
    client.loop_start()
    client.connect_ok()
    return connector, client


def _push(client: _FakeClient, *changes: tuple[int, int, Any]) -> None:
    client.deliver(
        {
            "id": 101,
            "did": str(client.spec.did),
            "data": {
                "id": 101,
                "method": "properties_changed",
                "params": [
                    {"did": str(client.spec.did), "siid": siid, "piid": piid, "value": value}
                    for siid, piid, value in changes
                ],
            },
        }
    )


@pytest.fixture(autouse=True)
def _fresh_catalog(tmp_path: Any) -> None:
    configure_catalog(tmp_path / "catalog.json")
    configure_cycle_store(tmp_path / "cycles.json")


# ── the tables ──────────────────────────────────────────────────────────────────────────


def test_every_property_has_a_name() -> None:
    for name, (siid, piid) in PROPERTIES.items():
        assert _property_name(siid, piid) == name


def test_an_unknown_property_has_no_name() -> None:
    assert _property_name(99, 99) is None


def test_the_action_table_covers_the_canonical_commands() -> None:
    for command in ("start", "stop", "pause", "charge", "locate"):
        assert command in ACTIONS


def test_state_names_are_lowercase_words() -> None:
    for name in STATE_NAMES.values():
        assert name == name.lower()
        assert " " not in name


# ── registration ────────────────────────────────────────────────────────────────────────


def test_the_robot_is_registered_with_its_capabilities() -> None:
    connector, _client = _connector()
    connector._register()
    device = get_catalog().get("robot-1")
    assert device is not None
    assert device.vendor == "MOVA"
    assert device.protocol == "mova-mqtt"
    assert device.command_handler is not None
    assert "vacuum" in {str(capability) for capability in device.capabilities}


def test_the_connector_reports_the_device_it_serves() -> None:
    connector, _client = _connector()
    connector._register()
    report = connector.report()
    assert report.devices == ["robot-1"]
    assert report.profile_id == ""


def test_a_profile_supplies_the_capabilities_and_the_id() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._register()
    device = get_catalog().get("robot-1")
    assert device is not None
    assert device.profile_id == "mova-dreame"
    assert "cycle_history" in {str(capability) for capability in device.capabilities}
    assert connector.report().profile_id == "mova-dreame"


# ── state ───────────────────────────────────────────────────────────────────────────────


def test_a_push_becomes_canonical_state() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (2, 1, 2), (3, 1, 88), (4, 1, "cleaning"))
    state = get_catalog().get("robot-1").state
    assert state["power"] == "cleaning"
    assert state["battery"] == 88  # noqa: PLR2004
    assert state["status"] == "cleaning"


def test_an_unknown_state_number_is_passed_through_as_text() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (2, 1, 42))
    assert get_catalog().get("robot-1").state["power"] == "42"


def test_a_payload_that_is_not_json_is_ignored() -> None:
    connector, client = _connected()
    connector._register()
    connector._on_message(client, None, _FakeMessage(b"not json"))
    assert get_catalog().get("robot-1").state == {}


def test_a_push_without_a_data_object_is_ignored() -> None:
    connector, client = _connected()
    connector._register()
    client.deliver({"id": 1, "did": "12345"})
    assert get_catalog().get("robot-1").state == {}


def test_a_push_that_is_not_properties_changed_is_ignored() -> None:
    connector, client = _connected()
    connector._register()
    client.deliver({"id": 1, "data": {"method": "something_else", "params": []}})
    assert get_catalog().get("robot-1").state == {}


def test_an_unknown_property_in_a_push_is_skipped() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (99, 99, "x"), (3, 1, 50))
    state = get_catalog().get("robot-1").state
    assert state["battery"] == 50  # noqa: PLR2004
    assert len(state) == 1


def test_the_robot_is_marked_available_once_it_connects() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (3, 1, 50))
    assert get_catalog().get("robot-1").available is True


def test_a_disconnect_marks_the_robot_unavailable() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (3, 1, 50))
    connector._on_disconnect(client, None, None, None, None)
    assert get_catalog().get("robot-1").available is False


# ── connecting ──────────────────────────────────────────────────────────────────────────


def test_connecting_subscribes_to_the_robot_topics() -> None:
    connector, client = _connected()
    assert client.connected_to == ("192.0.2.10", 19974)
    assert client.loop_started is True
    assert f"/status/{client.spec.did}/#" in client.subscriptions
    assert f"/recv/{client.spec.did}/#" in client.subscriptions


def test_a_refused_connection_is_recorded_not_raised() -> None:
    connector, client = _connector()
    connector._client = client
    connector._on_connect(client, None, None, _Reason(5), None)
    assert connector._last_error is not None
    assert "5" in connector._last_error
    assert connector._connected.is_set() is False


def test_a_connect_failure_is_recorded_in_the_report() -> None:
    connector, client = _connector()

    def _explode(_host: str, _port: int, keepalive: int = 60) -> None:  # noqa: ARG001
        raise OSError("no route to host")

    client.connect = _explode  # type: ignore[method-assign]
    connector._run()
    assert connector._last_error is not None
    assert "no route to host" in connector._last_error


def test_the_password_never_appears_in_the_report() -> None:
    connector, client = _connector()
    connector._client = client
    connector._on_connect(client, None, None, _Reason(5), None)
    assert "s3cret" not in json.dumps(connector.report().to_dict())


# ── commands ────────────────────────────────────────────────────────────────────────────


def test_a_command_is_published_on_the_control_topic() -> None:
    connector, client = _connected()
    connector._register()
    outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.OK
    assert message == "sent"
    topic, envelope = client.published[-1]
    assert topic == f"/ctrl/{client.spec.did}/"
    assert envelope["method"] == "action"
    assert envelope["params"]["siid"] == ACTIONS["start"][0]
    assert envelope["params"]["aiid"] == ACTIONS["start"][1]


def test_a_command_with_a_value_sends_it_in_the_input_list() -> None:
    connector, client = _connected()
    connector._register()
    connector._handle_command("start", 2)
    _topic, envelope = client.published[-1]
    assert envelope["params"]["in"] == [{"piid": 1, "value": 2}]


def test_a_command_without_a_value_sends_an_empty_list() -> None:
    assert _action_input(None) == []


def test_an_offline_robot_refuses_with_offline() -> None:
    connector, _client = _connector()
    outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.OFFLINE
    assert "not connected" in message


def test_an_unknown_command_is_not_supported() -> None:
    connector, _client = _connected()
    outcome, message = connector._handle_command("teleport", None)
    assert outcome is CommandOutcome.NOT_SUPPORTED
    assert "teleport" in message


def test_a_silent_robot_times_out() -> None:
    connector, client = _connected()
    client.silent = True
    connector._register()
    original = mova_module.REPLY_TIMEOUT
    mova_module.REPLY_TIMEOUT = 0.05
    try:
        outcome, message = connector._handle_command("start", None)
    finally:
        mova_module.REPLY_TIMEOUT = original
    assert outcome is CommandOutcome.TIMEOUT
    assert "did not answer" in message


def test_a_refused_code_becomes_refused() -> None:
    connector, client = _connected()
    client.answer_code = 7
    connector._register()
    outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.REFUSED
    assert "7" in message


def test_a_reply_without_a_verdict_is_still_ok() -> None:
    connector, client = _connected()
    client.answer_data = {"id": 1}
    connector._register()
    outcome, _message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.OK


def test_a_transport_failure_becomes_error() -> None:
    connector, client = _connected()

    def _explode(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("socket closed")

    client.publish = _explode  # type: ignore[method-assign]
    connector._register()
    outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.ERROR
    assert "socket closed" in message


def test_a_profile_can_rename_a_command() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    outcome, _message = connector._handle_command("dock", None)
    assert outcome is CommandOutcome.OK
    _topic, envelope = client.published[-1]
    assert envelope["params"]["aiid"] == ACTIONS["charge"][1]


def test_a_profile_can_make_a_command_a_property_write() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    outcome, _message = connector._handle_command("set_mode", "mop")
    assert outcome is CommandOutcome.OK
    _topic, envelope = client.published[-1]
    assert envelope["method"] == "set_properties"
    assert envelope["params"] == [{"did": str(spec.did), "siid": 4, "piid": 23, "value": "mop"}]


def test_a_profile_command_that_is_not_in_the_table_is_not_supported() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    outcome, _message = connector._handle_command("set_temperature", 21)
    assert outcome is CommandOutcome.NOT_SUPPORTED


# ── replies ─────────────────────────────────────────────────────────────────────────────


def test_a_reply_is_matched_on_its_id() -> None:
    connector, client = _connected()
    pending = connector._pending
    assert pending == {}
    connector._register()
    connector._handle_command("start", None)
    assert pending == {}


def test_a_reply_for_an_unknown_id_is_ignored() -> None:
    connector, client = _connected()
    client.deliver({"id": 999999, "data": {"result": {"code": 0}}})
    assert connector._pending == {}


def test_a_result_code_is_read_from_a_dict() -> None:
    assert _result_code({"data": {"result": {"code": 3}}}) == 3  # noqa: PLR2004


def test_a_result_code_is_read_from_a_list() -> None:
    assert _result_code({"data": {"result": [{"code": 4}]}}) == 4  # noqa: PLR2004


def test_a_reply_without_a_code_has_no_verdict() -> None:
    assert _result_code({"data": {"result": {}}}) is None
    assert _result_code(None) is None
    assert _result_code({"data": "nope"}) is None


# ── cycles ──────────────────────────────────────────────────────────────────────────────


def test_a_cycle_is_recorded_when_the_robot_stops_cleaning() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    _push(client, (2, 1, 2), (4, 1, "cleaning"), (4, 23, "sweep"), (4, 3, 12.5))
    _push(client, (2, 1, 7), (4, 1, "done"))
    cycles = get_catalog().cycles("robot-1")
    assert len(cycles) == 1
    assert cycles[0]["outcome"] == "done"
    assert cycles[0]["program"] == "sweep"
    assert cycles[0]["energy"] == 12.5  # noqa: PLR2004


def test_a_cycle_that_ends_in_an_error_is_recorded() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    _push(client, (2, 1, 2), (4, 1, "cleaning"))
    _push(client, (2, 1, 5), (4, 1, "error"))
    cycles = get_catalog().cycles("robot-1")
    assert len(cycles) == 1
    assert cycles[0]["outcome"] == "error"


def test_a_cycle_event_is_emitted() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    _push(client, (2, 1, 2), (4, 1, "cleaning"))
    _push(client, (2, 1, 7), (4, 1, "done"))
    events = get_catalog().recent_events(50)
    assert any(event["kind"] == "cycle_done" for event in events)


def test_without_a_profile_no_cycle_is_recorded() -> None:
    connector, client = _connected()
    connector._register()
    _push(client, (2, 1, 2), (4, 1, "cleaning"))
    _push(client, (2, 1, 7), (4, 1, "done"))
    assert get_catalog().cycles("robot-1") == []


def test_a_state_that_never_started_a_cycle_records_nothing() -> None:
    profile = load_profile(profiles_dir() / "mova-dreame.json")
    spec = _spec(profile_id=profile.id)
    client = _FakeClient(spec)
    connector = MovaConnector(spec, profile=profile, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect_ok()
    connector._register()
    _push(client, (2, 1, 7), (4, 1, "done"))
    assert get_catalog().cycles("robot-1") == []


# ── polling ─────────────────────────────────────────────────────────────────────────────


def test_polling_asks_for_the_properties() -> None:
    connector, client = _connected(poll_interval=0)
    connector._register()
    before = len(client.published)
    connector._poll()
    assert len(client.published) == before + 1
    _topic, envelope = client.published[-1]
    assert envelope["method"] == "get_properties"
    assert len(envelope["params"]) == len(PROPERTIES)


def test_polling_respects_the_interval() -> None:
    connector, client = _connected(poll_interval=3600)
    connector._register()
    before = len(client.published)
    connector._poll()
    connector._poll()
    assert len(client.published) == before + 1


def test_polling_an_offline_robot_does_nothing() -> None:
    connector, client = _connector()
    connector._client = client
    connector._poll()
    assert client.published == []


# ── configuration ──────────────────────────────────────────────────────────────────────


def test_specs_are_built_from_plain_dictionaries() -> None:
    specs = specs_from_config([{"device_id": "r1", "did": 7, "host": "10.0.0.1"}])
    assert len(specs) == 1
    assert specs[0].port == 19974  # noqa: PLR2004
    assert specs[0].vendor == "MOVA"


def test_a_disabled_section_builds_nothing() -> None:
    class _Section:
        enabled = False
        devices: list[Any] = []

    assert _from_config(_Section()) == []


def test_a_missing_secret_skips_the_robot() -> None:
    class _Device:
        device_id = "r1"
        did = 7
        host = "10.0.0.1"
        port = 19974
        name = ""
        model = ""
        vendor = "MOVA"
        username = ""
        password = "${RTA_TEST_MISSING_SECRET}"
        ca_file = ""
        profile_id = ""
        poll_interval = 60

    class _Section:
        enabled = True
        devices = [_Device()]

    assert _from_config(_Section()) == []


def test_a_configured_robot_becomes_a_connector() -> None:
    class _Device:
        device_id = "r1"
        did = 7
        host = "10.0.0.1"
        port = 19974
        name = "Cucina"
        model = "L10s"
        vendor = "MOVA"
        username = "user"
        password = ""
        ca_file = ""
        profile_id = "mova-dreame"
        poll_interval = 30

    class _Section:
        enabled = True
        devices = [_Device()]

    built = _from_config(_Section())
    assert len(built) == 1
    assert built[0].report().profile_id == "mova-dreame"


def test_the_connector_is_registered_under_its_name() -> None:
    assert "mova" in registered_names()
    assert factory_for("mova") is not None


def test_the_robot_port_is_a_known_port() -> None:
    assert KNOWN_PORTS[19974] == "mova"
    assert KNOWN_PORTS[19973] == "dreame"


def test_the_thread_is_stopped_cleanly() -> None:
    connector, client = _connector()
    connector._client = client
    connector._cleanup()
    assert client.loop_stopped is True
    assert client.disconnected is True
    assert connector._connected.is_set() is False


def test_cleanup_without_a_client_is_harmless() -> None:
    connector, _client = _connector()
    connector._cleanup()


def test_the_lock_is_not_held_while_waiting() -> None:
    connector, client = _connected()
    connector._register()
    done = threading.Event()

    def _send() -> None:
        connector._handle_command("start", None)
        done.set()

    thread = threading.Thread(target=_send)
    thread.start()
    assert done.wait(5)
    thread.join()


def _with_recorder(
    *, profile: bool = False, **overrides: Any
) -> tuple[MovaConnector, _FakeClient, list[Any]]:
    """A connected robot whose replies are recorded from the first exchange onward."""
    spec = _spec(profile_id="mova-dreame" if profile else "", **overrides)
    client = _FakeClient(spec)
    loaded = load_profile(profiles_dir() / "mova-dreame.json") if profile else None
    connector = MovaConnector(spec, profile=loaded, client_factory=lambda _spec: client)
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    client.connect(client.spec.host, client.spec.port)
    client.loop_start()
    client.connect_ok()
    captured: list[Any] = []
    connector.set_exchange_recorder(captured.append)
    return connector, client, captured


def test_a_genuine_action_reply_is_recorded_with_its_request() -> None:
    connector, client, captured = _with_recorder()
    refused_code = 7
    client.answer_code = refused_code

    assert connector._handle_command("start", {"fan": "high"})[0] is CommandOutcome.REFUSED

    assert len(captured) == 1
    exchange = captured[0]
    assert exchange.device_id == "robot-1"
    assert exchange.vendor == "MOVA"
    assert exchange.protocol == "mova-mqtt"
    assert exchange.method == "action"
    assert exchange.connector == connector.name
    assert exchange.name == "Cucina"
    assert exchange.model == "L10s"
    assert exchange.latency_ms >= 0
    assert exchange.response_code == refused_code
    assert exchange.request == client.published[-1][1]
    assert exchange.response["id"] == exchange.request["id"]
    assert exchange.response["data"]["result"]["code"] == refused_code


def test_a_property_write_through_the_profile_is_recorded() -> None:
    connector, client, captured = _with_recorder(profile=True)

    outcome, _message = connector._handle_command("set_mode", "mop")

    assert outcome is CommandOutcome.OK
    assert len(captured) == 1
    exchange = captured[0]
    assert exchange.method == "set_properties"
    assert exchange.response_code == 0
    assert exchange.request["params"][0]["value"] == "mop"


def test_a_reply_without_a_verdict_is_recorded_without_a_code() -> None:
    connector, client, captured = _with_recorder()
    client.answer_data = {"acknowledged": "synthetic"}

    outcome, message = connector._handle_command("start", None)

    assert outcome is CommandOutcome.OK
    assert message == "sent"
    assert len(captured) == 1
    assert captured[0].response_code is None
    assert captured[0].response["data"] == {"acknowledged": "synthetic"}


def test_the_connection_property_refresh_is_recorded() -> None:
    connector, client = _connector()
    connector._client = client
    client.on_connect = connector._on_connect
    client.on_disconnect = connector._on_disconnect
    client.on_message = connector._on_message
    captured: list[Any] = []
    connector.set_exchange_recorder(captured.append)

    client.connect_ok()

    assert len(captured) == 1
    assert captured[0].method == "get_properties"
    assert captured[0].response_code == 0
    assert client.published[-1][1]["method"] == "get_properties"


def test_timeouts_failures_offline_and_unsolicited_pushes_are_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector, client, captured = _with_recorder()
    client.silent = True
    monkeypatch.setattr(mova_module, "REPLY_TIMEOUT", 0.05)

    assert connector._handle_command("start", None)[0] is CommandOutcome.TIMEOUT

    silent_publish = client.publish

    def _explode(_topic: str, _payload: str, _qos: int = 0) -> None:
        raise ConnectionError("synthetic transport failure")

    client.publish = _explode  # type: ignore[method-assign]
    assert connector._handle_command("start", None)[0] is CommandOutcome.ERROR
    client.publish = silent_publish  # type: ignore[method-assign]

    assert connector._handle_command("not_a_command", None)[0] is CommandOutcome.NOT_SUPPORTED
    client.silent = False
    _push(client, (2, 1, "idle"), (3, 1, 80))

    offline, offline_client = _connector()
    offline.set_exchange_recorder(captured.append)
    assert offline._handle_command("start", None)[0] is CommandOutcome.OFFLINE
    assert offline_client.published == []
    assert captured == []


def test_the_recorder_cannot_change_the_reply_and_failures_are_sanitized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connector, client, _captured = _with_recorder()
    client.answer_data = {"nested": {"value": "synthetic-answer"}}

    def _mutating_recorder(exchange: Any) -> None:
        exchange.request["method"] = "changed"
        exchange.response["data"]["nested"]["value"] = "changed"
        exchange.response_code = -1

    connector.set_exchange_recorder(_mutating_recorder)
    outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.OK
    assert message == "sent"
    assert client.answer_data == {"nested": {"value": "synthetic-answer"}}
    assert client.published[-1][1]["method"] == "action"

    secret = "SYNTHETIC-CAPTURE-SECRET"

    def _failing_recorder(_exchange: Any) -> None:
        raise RuntimeError(secret)

    connector.set_exchange_recorder(_failing_recorder)
    with caplog.at_level("WARNING", logger="core.connectors.mova"):
        outcome, message = connector._handle_command("start", None)
    assert outcome is CommandOutcome.OK
    assert message == "sent"
    assert any(
        "MOVA robot-1: exchange capture failed" in record.getMessage() for record in caplog.records
    )
    assert secret not in caplog.text

    connector.set_exchange_recorder(None)
    connector._handle_command("start", None)
    assert not any("callback" in record.getMessage() for record in caplog.records)


def test_detaching_stops_capture() -> None:
    connector, _client, captured = _with_recorder()
    connector._handle_command("start", None)
    assert len(captured) == 1
    connector.set_exchange_recorder(None)
    connector._handle_command("start", None)
    assert len(captured) == 1


def test_out_of_order_replies_are_paired_with_their_own_requests() -> None:
    connector, client, captured = _with_recorder()
    client.silent = True
    client.published.clear()
    done = [threading.Event(), threading.Event()]

    def _command(index: int) -> None:
        connector._handle_command("start", {"index": index})
        done[index].set()

    threads = [threading.Thread(target=_command, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    assert done[0].wait(0.2) is False
    assert done[1].wait(0.2) is False
    assert len(client.published) == len(threads)
    first_id = client.published[0][1]["id"]
    second_id = client.published[1][1]["id"]
    assert first_id != second_id
    client.deliver({"id": second_id, "did": str(client.spec.did), "data": {"marker": second_id}})
    assert done[1].wait(5)
    client.deliver({"id": first_id, "did": str(client.spec.did), "data": {"marker": first_id}})
    assert done[0].wait(5)
    for thread in threads:
        thread.join()

    assert [exchange.response["id"] for exchange in captured] == [second_id, first_id]
    assert all(
        exchange.response["id"] == exchange.request["id"]
        and exchange.response["data"]["marker"] == exchange.response["id"]
        for exchange in captured
    )
