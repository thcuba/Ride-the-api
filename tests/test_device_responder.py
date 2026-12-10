# ruff: noqa: PLR2004 — the numbers below are protocol fixtures (ids, indexes), not constants.
"""Answering the device, end to end.

The unit tests pin the wire shapes; the last test starts a real broker, asks a question the way
a device does, and waits for the answer on the result topic. That last one is the only one that
would have caught the original problem — a reply published through the *upstream* client never
reaches the device, and every unit test in the world still passes.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any

import paho.mqtt.client as mqtt
import pytest

from core.config import MQTTRespondConfig, MQTTServerConfig
from core.device_responder import DeviceResponder, ResponderSettings
from core.protocol_servers.mqtt_server import MQTTServerPlugin

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

DEVICE = "852498922"
UID = "RZ585968"
QUERY_TOPIC = f"/query/{DEVICE}/{UID}/dreame.vacuum.r2427a/eu/"


def _responder(**overrides: Any) -> DeviceResponder:
    settings = ResponderSettings(result_topic_pattern="/result/{device_id}/")
    methods = {"local.query_time": "time", "dev_start": "ack"}
    methods.update(overrides.pop("methods", {}))
    return DeviceResponder(settings, methods, **overrides)


def test_time_query_is_answered_in_the_shape_the_device_expects() -> None:
    before = int(time.time())
    reply = _responder().reply_for(
        topic=QUERY_TOPIC, payload={"id": 7, "data": {"method": "local.query_time"}}
    )
    assert reply is not None
    topic, body = reply
    assert topic == f"/result/{DEVICE}/"
    assert body["id"] == 7
    assert body["method"] == "local.time"
    assert before <= body["params"] <= int(time.time())


def test_a_call_without_id_gets_no_reply() -> None:
    """Nothing could be correlated on the device side, so nothing is sent."""
    assert (
        _responder().reply_for(topic=QUERY_TOPIC, payload={"data": {"method": "local.query_time"}})
        is None
    )


def test_an_unmapped_method_gets_no_reply() -> None:
    """Silence is recoverable; a guessed answer to a firmware question is not."""
    payload = {"id": 11, "data": {"method": "something.else"}}
    assert _responder().reply_for(topic=QUERY_TOPIC, payload=payload) is None


def test_ack_returns_only_the_id() -> None:
    reply = _responder().reply_for(
        topic=f"/pair/{DEVICE}/{UID}/dreame.vacuum.r2427a/",
        payload={"data": {"id": 43, "method": "dev_start", "params": {}}},
    )
    assert reply is not None
    assert reply[1] == {"id": 43}


def test_upload_urls_keep_the_requested_order() -> None:
    responder = _responder(methods={"_sync.gen_tmp_presigned_url": "upload_urls"})
    reply = responder.reply_for(
        topic=QUERY_TOPIC,
        payload={
            "id": 9,
            "data": {"method": "_sync.gen_tmp_presigned_url", "params": {"indexes": [1, 0]}},
        },
    )
    assert reply is not None
    urls = reply[1]["result"]["urls"]
    assert [entry["index"] for entry in urls] == [1, 0]
    assert all(entry["expires_time"] > int(time.time()) for entry in urls)


def test_upload_urls_reject_a_malformed_request() -> None:
    responder = _responder(methods={"_sync.gen_tmp_presigned_url": "upload_urls"})
    for params in ({}, {"indexes": "0,1"}, {"indexes": [999]}, {"indexes": ["1"]}):
        payload = {"id": 1, "data": {"method": "_sync.gen_tmp_presigned_url", "params": params}}
        assert responder.reply_for(topic=QUERY_TOPIC, payload=payload) is None


def test_a_handler_key_that_does_not_exist_is_dropped_loudly() -> None:
    responder = _responder(methods={"weird.method": "no-such-handler"})
    assert "weird.method" not in responder.methods
    assert (
        responder.reply_for(
            topic=QUERY_TOPIC, payload={"id": 2, "data": {"method": "weird.method"}}
        )
        is None
    )


# ── through a real broker ───────────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _ask(
    port: int, topic: str, payload: dict[str, Any], wait: float = 8.0
) -> dict[str, Any] | None:
    """Subscribe to the result topic, ask the question, return the first answer."""
    received: list[dict[str, Any]] = []

    def on_message(client, userdata, msg):  # noqa: ANN001, ARG001
        received.append({"topic": msg.topic, "body": json.loads(msg.payload)})

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="asker")
    client.on_message = on_message
    client.connect("127.0.0.1", port, keepalive=15)
    client.subscribe("/result/#", qos=1)
    client.loop_start()
    try:
        deadline = time.time() + 3
        while time.time() < deadline and not client.is_connected():
            time.sleep(0.05)
        client.publish(topic, json.dumps(payload), qos=1)
        deadline = time.time() + wait
        while time.time() < deadline and not received:
            time.sleep(0.05)
    finally:
        client.loop_stop()
        client.disconnect()
    return received[0] if received else None


def test_a_device_question_is_answered_through_the_broker() -> None:
    async def scenario() -> dict[str, Any] | None:
        port = _free_port()
        config = MQTTServerConfig(
            host="127.0.0.1",
            port=port,
            respond=MQTTRespondConfig(
                enabled=True,
                result_topic="/result/{device_id}/",
                methods={"local.query_time": "time"},
            ),
        )
        plugin = MQTTServerPlugin(config)
        await plugin.start()
        try:
            await asyncio.sleep(1.5)  # let the local forwarder attach to the broker
            return await asyncio.to_thread(
                _ask, port, QUERY_TOPIC, {"id": 7, "data": {"method": "local.query_time"}}
            )
        finally:
            await plugin.stop()

    answer = asyncio.run(scenario())
    assert answer is not None, "the device asked and got no answer"
    assert answer["topic"] == f"/result/{DEVICE}/"
    assert answer["body"]["id"] == 7
    assert answer["body"]["method"] == "local.time"
