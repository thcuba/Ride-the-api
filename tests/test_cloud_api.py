# ruff: noqa: PLR2004 — i numeri sono identificatori di protocollo, non costanti da estrarre.
"""The vendor cloud API: what the integration gets, and what it must never be told.

Two things are load-bearing here and both are quiet failures if wrong:

* ``masterUid`` must be the uid the device puts in its own topics — otherwise the integration
  subscribes to a topic nobody writes to, and the entity simply never updates;
* a repeated request ``id`` must not reach the hardware twice — the integration's HTTP client
  retries on timeout, and a duplicated command is a second command.

Surplus answers are refused on purpose: no file URL when there is no file server, no history when
there is no event store. A wrong blob once served as a map in the reference implementation.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
import paho.mqtt.client as mqtt
import pytest
from fastapi.testclient import TestClient

import core.cloud_api as cloud_module
from core.cloud_api import (
    CloudApiDevice,
    CloudApiSettings,
    DeviceRelay,
    PropertyCache,
    build_app,
    start_cloud_api,
)
from core.connectors.capture import CaptureRequest, ExchangeTracker


class FakeRelay:
    """Records calls and answers as the device would."""

    def __init__(self, result: Any = None, fail: bool = False) -> None:
        self.cache = PropertyCache()
        self.calls: list[tuple[str, Any, Any]] = []
        self.result = result
        self.fail = fail

    def call(self, method: str, params: Any, request_id: Any = None, timeout: Any = None) -> Any:  # noqa: ARG002
        self.calls.append((method, params, request_id))
        if self.fail:
            raise TimeoutError("no reply")
        return self.result


DEVICE = CloudApiDevice(
    device_id="123456789",
    uid="RZ000001",
    model="synthetic.vacuum.s1",
    region="eu",
    name="E30",
    ver="4.3.9_1539",
)


def _client(relay: Any = None, **overrides: Any) -> TestClient:
    settings = CloudApiSettings(
        broker_host="192.0.2.10",
        broker_port=19973,
        devices=[DEVICE],
        **overrides,
    )
    return TestClient(build_app(settings, relay))


def test_login_answers_at_the_top_level() -> None:
    """`expires_in` alto: sotto i 600 s l'integrazione riloggerebbe in continuazione."""
    response = _client().post("/dreame-auth/oauth/token", data={"grant_type": "password"})
    body = response.json()
    assert response.status_code == 200
    assert body["access_token"]
    assert body["expires_in"] == 86400
    assert body["region"] == "eu"
    assert "data" not in body  # questo endpoint non usa l'envelope


def test_refresh_is_accepted_too() -> None:
    assert _client().post("/dreame-auth/oauth/refresh").json()["access_token"]


def test_device_list_carries_the_fields_the_integration_needs() -> None:
    body = _client().post("/dreame-user-iot/iotuserbind/device/listV2").json()
    record = body["data"]["page"]["records"][0]
    assert body["code"] == 0
    assert record["model"] == "synthetic.vacuum.s1"
    assert record["did"] == 123456789
    assert record["mac"]
    assert record["customName"]


def test_device_info_sends_the_integration_to_our_broker() -> None:
    """Il bindDomain è il nostro broker: così lo stato arriva senza traduzioni."""
    record = (
        _client()
        .post("/dreame-user-iot/iotuserbind/device/info", json={"did": "123456789"})
        .json()["data"]
    )
    assert record["bindDomain"] == "192.0.2.10:19973"


def test_master_uid_is_the_uid_the_device_publishes_with() -> None:
    """Con un uid diverso l'integrazione si iscrive a un topic che nessuno scrive."""
    record = _client().post("/dreame-user-iot/iotuserbind/device/info").json()["data"]
    assert record["masterUid"] == "RZ000001"
    assert record["model"] == "synthetic.vacuum.s1"


def test_iot_id_is_a_json_string() -> None:
    record = _client().post("/dreame-user-iot/iotuserbind/device/info").json()["data"]
    assert json.loads(record["property"])["iotId"] == "123456789-local"


def test_otc_info_reports_the_firmware_we_saw() -> None:
    body = _client().post("/dreame-user-iot/iotstatus/devOTCInfo", json={"did": "123456789"}).json()
    assert body["data"]["otcInfo"]["params"]["fw_ver"] == "4.3.9_1539"


def test_send_command_relays_method_and_params() -> None:
    relay = FakeRelay(result=[{"siid": 2, "piid": 1, "code": 0}])
    body = {
        "did": "123456789",
        "id": 57,
        "data": {
            "did": "123456789",
            "id": 57,
            "method": "action",
            "params": {"siid": 2, "aiid": 1, "in": []},
        },
    }
    response = _client(relay).post("/dreame-iot-com-192/device/sendCommand", json=body).json()
    assert response["code"] == 0
    assert response["success"] is True
    assert response["data"]["id"] == 57
    assert relay.calls == [("action", {"siid": 2, "aiid": 1, "in": []}, 57)]


def test_any_command_suffix_is_routed_to_the_same_handler() -> None:
    """Il suffisso dipende dall'host nel bindDomain: può essere un IP o un nome."""
    relay = FakeRelay(result="ok")
    for prefix in ("dreame-iot-com-192", "dreame-iot-com-eu", "dreame-iot-com"):
        body = {"id": 1, "data": {"id": 1, "method": "action", "params": {}}}
        answer = _client(relay).post(f"/{prefix}/device/sendCommand", json=body).json()
        assert answer["code"] == 0


def test_a_failing_command_is_an_error_not_a_silent_success() -> None:
    relay = FakeRelay(fail=True)
    body = {"id": 3, "data": {"id": 3, "method": "action", "params": {}}}
    answer = _client(relay).post("/dreame-iot-com-192/device/sendCommand", json=body).json()
    assert answer["code"] == -1
    assert answer["success"] is False
    assert answer["msg"]


def test_command_without_method_is_refused() -> None:
    body = {"id": 4, "data": {"id": 4, "params": {}}}
    answer = _client(FakeRelay()).post("/dreame-iot-com-192/device/sendCommand", json=body).json()
    assert answer["success"] is False


def test_props_asks_the_device_and_fills_gaps_from_the_cache() -> None:
    """Un get_properties parziale non deve diventare un'entità parziale."""
    relay = FakeRelay(result=[{"siid": 3, "piid": 1, "value": 100, "code": 0}])
    relay.cache.update(4, 1, 14)
    answer = (
        _client(relay)
        .post("/dreame-user-iot/iotstatus/props", json={"did": "123456789", "keys": ["3.1", "4.1"]})
        .json()
    )
    values = {(item["siid"], item["piid"]): item["value"] for item in answer["data"]}
    assert values[(3, 1)] == 100  # dal dispositivo
    assert values[(4, 1)] == 14  # dalla cache
    assert relay.calls[0][1][0]["did"] == 123456789


def test_props_without_a_relay_is_empty_not_invented() -> None:
    answer = _client(None).post("/dreame-user-iot/iotstatus/props", json={"keys": ["3.1"]}).json()
    assert answer["data"] == []


def test_history_is_empty_until_the_event_store_exists() -> None:
    answer = _client().post("/dreame-user-iot/iotstatus/history", json={"did": "123456789"}).json()
    assert answer["data"] == {"list": []}


def test_set_device_data_needs_a_top_level_result() -> None:
    answer = _client().post("/dreame-user-iot/iotuserdata/setDeviceData", json={"model": {}}).json()
    assert answer["result"] is True


def test_no_download_url_rather_than_a_wrong_one() -> None:
    """La stringa vuota è il "non trovato": un fallback ha già servito la mappa sbagliata."""
    answer = (
        _client().post("/dreame-user-iot/iotfile/getDownloadUrl", json={"filename": "x"}).json()
    )
    assert answer["data"] == ""


def test_files_are_missing_not_pretended() -> None:
    assert _client().get("/files/some/object").status_code == 404


def test_unknown_endpoints_answer_the_generic_empty_envelope() -> None:
    answer = _client().post("/dreame-user-iot/something/else", json={}).json()
    assert answer["code"] == 0
    assert answer["data"] == {}


# ── relay: envelope e deduplica ─────────────────────────────────────────────────────────


class FakeMqtt:
    def __init__(self, rc: int = 0) -> None:
        self.published: list[tuple[str, str, int]] = []
        self.rc = rc

    def publish(self, topic: str, payload: str, qos: int = 0) -> Any:
        if self.rc:
            return SimpleNamespace(rc=self.rc)
        self.published.append((topic, payload, qos))
        return SimpleNamespace(rc=0)

    def disconnect(self) -> None:
        pass


def _relay() -> DeviceRelay:
    relay = DeviceRelay(CloudApiSettings(), DEVICE)
    relay._client = FakeMqtt()
    relay._connected.set()
    return relay


def test_the_command_envelope_is_flat() -> None:
    """`data` appartiene alla direzione device→cloud: qui il firmware non lo riconoscerebbe."""
    relay = _relay()
    relay._publish_call("action", {"siid": 2, "aiid": 1, "in": []}, 57)
    topic, payload, qos = relay._client.published[0]
    body = json.loads(payload)
    assert topic == "/ctrl/123456789/"
    assert qos == 1
    assert "data" not in body
    assert body["method"] == "action"
    assert body["from"] == "userIot"
    assert body["did"] == 123456789
    assert body["id"] == 57
    # mid su base temporale: ripartire da 1 collide con gli altri publisher e il device
    # scarta il comando come duplicato, senza dire niente
    assert body["mid"] > 1_000_000_000_000


def test_a_repeated_id_is_sent_to_the_hardware_once() -> None:
    """Il client HTTP ri-POST-a lo stesso id dopo 6 s: deve trovare lo stesso risultato."""
    relay = _relay()
    answer: list[Any] = []

    def first_call() -> None:
        answer.append(relay.call("action", {"siid": 2, "aiid": 1}, 57))

    thread = threading.Thread(target=first_call)
    thread.start()
    time.sleep(0.1)
    # il device risponde alla prima chiamata
    relay._on_message(None, None, _message({"id": 57, "data": {"id": 57, "result": "ok"}}))
    thread.join(timeout=3)

    assert answer == ["ok"]
    assert relay.call("action", {"siid": 2, "aiid": 1}, 57) == "ok"
    assert len(relay._client.published) == 1  # una sola pubblicazione


def _message(payload: dict[str, Any], topic: str | None = None) -> Any:
    class Msg:
        def __init__(self, body: dict[str, Any], msg_topic: str | None) -> None:
            self.payload = json.dumps(body).encode()
            self.topic = msg_topic

    return Msg(payload, topic)


def test_the_reply_updates_the_property_cache() -> None:
    relay = _relay()
    relay._on_message(
        None,
        None,
        _message({"id": 9, "data": {"id": 9, "result": [{"siid": 3, "piid": 1, "value": 100}]}}),
    )
    assert relay.cache.get(3, 1) == 100


def test_a_call_without_a_connected_broker_times_out() -> None:
    relay = DeviceRelay(CloudApiSettings(), DEVICE)
    relay._client = FakeMqtt()  # connesso mai segnalato
    with pytest.raises(TimeoutError):
        relay.call("action", {}, timeout=0.2)


def test_a_retry_after_timeout_attaches_instead_of_resending() -> None:
    """Il caso reale: il robot risponde dopo il timeout e il client riprova con lo stesso id.

    Senza questo, ogni comando lento arriverebbe due volte all'hardware.
    """
    relay = _relay()
    with pytest.raises(TimeoutError):
        relay.call("action", {"siid": 2, "aiid": 1}, 77, timeout=0.2)
    assert len(relay._client.published) == 1  # pubblicato una volta

    # la risposta del dispositivo arriva DOPO il timeout del chiamante
    relay._on_message(None, None, _message({"id": 77, "data": {"id": 77, "result": "late"}}))

    # il retry con lo stesso id trova il risultato e non rimanda nulla al robot
    assert relay.call("action", {"siid": 2, "aiid": 1}, 77, timeout=1.0) == "late"
    assert len(relay._client.published) == 1


def test_a_slow_reply_is_still_recorded_for_later_retries() -> None:
    relay = _relay()
    with pytest.raises(TimeoutError):
        relay.call("get_properties", [], 88, timeout=0.1)
    relay._on_message(None, None, _message({"id": 88, "data": {"id": 88, "result": []}}))
    assert relay.call("get_properties", [], 88, timeout=1.0) == []
    assert len(relay._client.published) == 1


class SlowRelay(FakeRelay):
    """Un relay che aspetta davvero, come quello vero."""

    def __init__(self, delay: float = 0.4) -> None:
        super().__init__(result=[{"siid": 3, "piid": 1, "value": 100}])
        self.delay = delay

    def call(self, method: str, params: Any, request_id: Any = None, timeout: Any = None) -> Any:  # noqa: ARG002
        time.sleep(self.delay)
        return super().call(method, params, request_id)


def test_a_slow_command_does_not_freeze_the_whole_api() -> None:
    """Il caso che ha rotto tutto sul dispositivo reale.

    Il relay aspettando l'Event dentro l'event loop fermava anche il responder: il robot non
    riceveva piu' l'ora e si riconnetteva. Misurato qui: due comandi da 0.4 s devono costare
    circa 0.4 s in totale, non 0.8.
    """
    relay = SlowRelay()
    app = build_app(CloudApiSettings(broker_host="h", devices=[DEVICE]), relay)

    def command(request_id: int) -> dict[str, Any]:
        return {"id": request_id, "data": {"id": request_id, "method": "action", "params": {}}}

    async def scenario() -> tuple[float, list[Any]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.time()
            responses = await asyncio.gather(
                client.post("/dreame-iot-com-192/device/sendCommand", json=command(1)),
                client.post("/dreame-iot-com-192/device/sendCommand", json=command(2)),
            )
            return time.time() - started, list(responses)

    elapsed, responses = asyncio.run(scenario())
    assert [response.json()["code"] for response in responses] == [0, 0]
    assert elapsed < 0.75, f"i comandi sono andati in serie ({elapsed:.2f}s)"


def test_a_timed_out_command_does_not_echo_the_exception_text() -> None:
    """Il device non deve ricevere il testo dell'eccezione (host, porta, dettagli interni)."""

    class _LeakyRelay(FakeRelay):
        def call(self, *_args: Any, **_kwargs: Any) -> Any:
            raise TimeoutError("broker 192.0.2.10:19973 closed while waiting")

    body = {"id": 9, "data": {"id": 9, "method": "action", "params": {}}}
    answer = _client(_LeakyRelay()).post("/dreame-iot-com-192/device/sendCommand", json=body).json()
    assert answer["code"] == -1
    assert answer["msg"] == "command timed out"
    assert "192.0.2.10" not in json.dumps(answer)


def _details(relay: DeviceRelay, request_id: Any) -> CaptureRequest:
    return CaptureRequest(
        device_id=relay.device.device_id,
        reply_topic=relay.device.reply_topic,
        request_id=request_id,
        method="action",
        request={"id": request_id, "method": "action"},
        protocol="cloud-api-mqtt",
        connector="cloud-api",
    )


def test_cloud_relay_captures_only_accepted_correlated_replies() -> None:
    relay = _relay()
    captured: list[Any] = []
    relay.set_exchange_recorder(captured.append)
    reply_topic = relay.device.reply_topic
    relay._on_message(
        None,
        None,
        _message({"id": 100, "data": {"id": 100, "result": "unsolicited"}}, reply_topic),
    )
    assert captured == []

    def reply(_topic: str, raw: str, qos: int = 0) -> Any:
        assert qos == 1
        request_id = json.loads(raw)["id"]
        relay._on_message(
            None,
            None,
            _message({"id": request_id, "data": {"id": request_id, "result": "ok"}}, reply_topic),
        )
        return SimpleNamespace(rc=0)

    relay._client.publish = reply
    assert relay.call("action", {"siid": 2, "aiid": 1}, 101) == "ok"
    assert [item.request["id"] for item in captured] == [101]
    assert captured[0].response["data"]["result"] == "ok"

    relay._client = FakeMqtt(rc=1)
    with pytest.raises(TimeoutError, match="publish failed"):
        relay.call("action", {}, 102)
    relay._on_message(
        None, None, _message({"id": 102, "data": {"id": 102, "result": "late"}}, reply_topic)
    )
    assert [item.request["id"] for item in captured] == [101]


def test_cloud_stop_refuses_new_calls_and_wakes_blocked_callers() -> None:
    relay = _relay()
    relay._client.publish = lambda *_a, **_kw: SimpleNamespace(rc=0)
    outcomes: list[BaseException | str] = []

    def caller() -> None:
        try:
            outcomes.append(relay.call("action", {}, 201, timeout=5.0))
        except BaseException as exc:  # noqa: BLE001 - surface the caller's exact failure
            outcomes.append(exc)

    waiting = threading.Thread(target=caller)
    waiting.start()
    deadline = time.monotonic() + 2.0
    while 201 not in relay._pending and time.monotonic() < deadline:
        time.sleep(0.01)
    assert 201 in relay._pending
    relay.stop()
    waiting.join(timeout=2.0)
    assert not waiting.is_alive()
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], TimeoutError)
    assert str(outcomes[0]) == "relay stopped"
    with pytest.raises(TimeoutError, match="relay stopped"):
        relay.call("action", {}, 202)


def test_cloud_stop_detaches_capture_and_ignores_late_replies() -> None:
    relay = _relay()
    captured: list[Any] = []
    tracker = ExchangeTracker(captured.append)
    relay.set_exchange_tracker(tracker)
    token = tracker.reserve(relay, _details(relay, 301))
    assert token is not None
    tracker.confirm(token)
    relay._on_message(
        None,
        None,
        _message({"id": 301, "data": {"id": 301, "result": "late"}}, relay.device.reply_topic),
    )
    assert len(captured) == 1
    relay.stop()
    relay._on_message(
        None,
        None,
        _message({"id": 301, "data": {"id": 301, "result": "again"}}, relay.device.reply_topic),
    )
    assert len(captured) == 1
    relay._client = FakeMqtt()
    relay._connected.set()
    with pytest.raises(TimeoutError, match="relay stopped"):
        relay.call("action", {}, 302)


def test_cloud_offline_paho_start_and_stop_exit_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = CloudApiSettings(relay_host="192.0.2.10", relay_port=1)

    original_client = mqtt.Client

    def client_factory(*args: Any, **kwargs: Any) -> mqtt.Client:
        return original_client(*args, **kwargs)

    monkeypatch.setattr(cloud_module.mqtt, "Client", client_factory)
    relay = DeviceRelay(settings, DEVICE)
    started = time.monotonic()
    assert relay.start() is True
    try:
        time.sleep(0.1)
        relay.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert relay._thread is None
        assert relay._client is None
    finally:
        relay.stop()


def test_cloud_start_cleans_up_relay_when_server_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[DeviceRelay] = []

    class _BrokenServer:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("synthetic failure")

    def fake_start(self: DeviceRelay) -> bool:  # noqa: ARG001 - instance method hook
        return True

    def fake_stop(self: DeviceRelay) -> None:
        stopped.append(self)

    monkeypatch.setattr(DeviceRelay, "start", fake_start)
    monkeypatch.setattr(DeviceRelay, "stop", fake_stop)
    monkeypatch.setattr(cloud_module.uvicorn, "Server", _BrokenServer)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="synthetic failure") as error:
            await start_cloud_api(
                CloudApiSettings(host="192.0.2.10", broker_host="192.0.2.10", devices=[DEVICE]),
                capture=ExchangeTracker(),
            )
        assert type(error.value) is RuntimeError

    asyncio.run(scenario())
    assert len(stopped) == 1
