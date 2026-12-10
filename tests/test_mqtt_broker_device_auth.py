"""The broker must accept the devices it exists to serve.

Vendor devices connect with credentials — ``device_<did>`` plus ``username=<did>`` and a token
the proxy cannot check. amqtt, however, loads its entry-point plugins by default and ``auth_file``
was among them; with no ``password-file`` configured that plugin denies every client presenting a
username, so the broker answered ``CONNACK 0x5 (not authorized)`` to every real device while
anonymous test clients sailed through. That asymmetry is exactly what made the bug survive a
green suite: the tests connected like a client, not like a device.

These tests start a real broker from the config the plugin actually uses and speak MQTT to it.
"""

from __future__ import annotations

import asyncio
import socket
import time
from typing import Any

import paho.mqtt.client as mqtt
import pytest
from amqtt.broker import Broker

from core.config import MQTTServerConfig
from core.protocol_servers.mqtt_server import build_broker_config

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

DEVICE_CLIENT_ID = "device_852498922"
DEVICE_USERNAME = "852498922"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _connect_rc(port: int, *, username: str | None, password: str | None) -> Any:
    """Connect once and return the CONNACK return code (or ``"no answer"``)."""
    result: dict[str, Any] = {}

    def on_connect(client, userdata, flags, rc, properties=None):  # noqa: ANN001, ARG001
        result["rc"] = rc
        client.disconnect()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_CLIENT_ID)
    if username is not None:
        client.username_pw_set(username, password or "")
    client.on_connect = on_connect
    try:
        client.connect("127.0.0.1", port, keepalive=10)
        client.loop_start()
        for _ in range(80):
            if "rc" in result:
                break
            time.sleep(0.05)
    finally:
        client.loop_stop()
    return result.get("rc", "no answer")


async def _with_broker(probe: Any) -> None:  # noqa: ANN401
    port = _free_port()
    cfg = MQTTServerConfig(host="127.0.0.1", port=port)
    broker = Broker(build_broker_config(cfg))
    await broker.start()
    try:
        await probe(port)
    finally:
        await broker.shutdown()


def test_broker_config_only_uses_the_anonymous_plugin() -> None:
    """Named explicitly, so amqtt does not silently re-add ``auth_file``."""
    config = build_broker_config(MQTTServerConfig(host="127.0.0.1", port=1883))
    assert config["auth"]["plugins"] == ["auth_anonymous"]
    assert config["auth"]["allow-anonymous"] is True


def test_device_with_credentials_gets_connack_success() -> None:
    """The regression: a device presenting username and token must be let in."""

    async def probe(port: int) -> None:
        rc = await asyncio.to_thread(
            _connect_rc, port, username=DEVICE_USERNAME, password="token-the-proxy-cannot-check"
        )
        assert rc == 0, f"device with credentials was rejected with CONNACK {rc!r}"

    asyncio.run(_with_broker(probe))


def test_anonymous_client_is_still_accepted() -> None:
    """What the previous config already allowed, kept on purpose."""

    async def probe(port: int) -> None:
        rc = await asyncio.to_thread(_connect_rc, port, username=None, password=None)
        assert rc == 0, f"anonymous client was rejected with CONNACK {rc!r}"

    asyncio.run(_with_broker(probe))
