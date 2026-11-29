"""Tests for the functional protocol servers.

Covers the stdlib-asyncio servers end-to-end (raw TCP, Matter control
endpoint, HTTP/2, WebSocket) and lifecycle assertions for the library-backed
servers (CoAP, Modbus, MQTT, bridges) so that a regression from the old
non-binding shells is caught: every plugin must bind/mark running and stop.
"""

import asyncio
import json

import pytest

from core.config import (
    CoAPServerConfig,
    HTTP2ServerConfig,
    MatterBridgeConfig,
    ModbusServerConfig,
    MQTTServerConfig,
    ProtocolServersConfig,
    RawTCPServerConfig,
    WebSocketServerConfig,
    ZigbeeBridgeConfig,
    ZWaveBridgeConfig,
)
from core.protocol_servers import ProtocolServerManager
from core.protocol_servers.coap_server import CoAPServerPlugin
from core.protocol_servers.http2_server import HTTP2ServerPlugin
from core.protocol_servers.matter_bridge import MatterBridgePlugin
from core.protocol_servers.modbus_server import ModbusServerPlugin
from core.protocol_servers.mqtt_server import MQTTServerPlugin
from core.protocol_servers.raw_tcp_server import RawTCPServerPlugin
from core.protocol_servers.websocket_server import WebSocketServerPlugin
from core.protocol_servers.zigbee_bridge import ZigbeeBridgePlugin
from core.protocol_servers.zwave_bridge import ZWaveBridgePlugin


async def _bind_port(server: asyncio.AbstractServer) -> int:
    sock = server.sockets[0]
    return sock.getsockname()[1]


@pytest.mark.asyncio
async def test_raw_tcp_server_binds_and_routes():
    received = asyncio.get_running_loop().create_future()
    handler = received.set_result
    cfg = RawTCPServerConfig(host="127.0.0.1", port=0, enabled=True)
    plugin = RawTCPServerPlugin(cfg, handler=handler)
    await plugin.start()
    assert plugin.running
    assert plugin._server is not None  # noqa: SLF001
    port = await _bind_port(plugin._server)  # noqa: SLF001

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"hello raw")
    await writer.drain()
    req = await asyncio.wait_for(received, timeout=5)
    assert req is not None
    assert req.body["raw"].startswith("68656c6c6f")  # "hello" hex
    # D2 enrichment: raw TCP frames carry transport metadata + FRAME kind.
    assert req.kind is not None
    assert req.kind.value == "frame"
    assert req.transport is not None
    assert req.transport.port == port
    writer.close()
    await writer.wait_closed()

    await plugin.stop()
    assert not plugin.running


@pytest.mark.asyncio
async def test_matter_bridge_non_json_and_payload_variants():
    received = []
    cfg = MatterBridgeConfig(controller_port=0, enabled=True)
    plugin = MatterBridgePlugin(cfg, handler=lambda r: received.append(r.body))
    await plugin.start()
    port = await _bind_port(plugin._server)  # noqa: SLF001

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    # Test non-JSON binary/text
    raw_payload = b"non_json_binary_frame"
    writer.write(raw_payload)
    await writer.drain()
    await asyncio.sleep(0.05)
    assert len(received) == 1
    assert received[-1] == {"raw": raw_payload.hex()}

    # Test whitespace-padded JSON null
    writer.write(b"  null  ")
    await writer.drain()
    await asyncio.sleep(0.05)
    assert len(received) == 1 + 1
    assert received[-1] is None

    # Test JSON list
    writer.write(b"[1, 2, 3]")
    await writer.drain()
    await asyncio.sleep(0.05)
    assert len(received) == 1 + 2
    assert received[-1] == [1, 2, 3]

    writer.close()
    await writer.wait_closed()
    await plugin.stop()


@pytest.mark.asyncio
async def test_zwave_bridge_on_message_fast_path():
    cfg = ZWaveBridgeConfig(enabled=True)
    received = []
    plugin = ZWaveBridgePlugin(cfg, handler=lambda r: received.append(r.body))
    plugin._loop = asyncio.get_running_loop()

    class FakeMsg:
        def __init__(self, topic: str, payload: bytes) -> None:
            self.topic = topic
            self.payload = payload

    # Non-JSON payload should fast-path to {"raw": hex}
    raw_payload = b"sensor_hex_binary_123"
    plugin._on_message(None, None, FakeMsg("zwave/dev1", raw_payload))
    await asyncio.sleep(0.05)
    assert len(received) == 1
    assert received[-1] == {"raw": raw_payload.hex()}

    # Valid JSON null payload should be preserved as None
    plugin._on_message(None, None, FakeMsg("zwave/dev1", b"null"))
    await asyncio.sleep(0.05)
    assert len(received) == 1 + 1
    assert received[-1] is None

    # Valid JSON dict payload with whitespace padding
    plugin._on_message(None, None, FakeMsg("zwave/dev1", b'  {"state": true}  '))
    await asyncio.sleep(0.05)
    assert len(received) == 1 + 2
    assert received[-1] == {"state": True}


@pytest.mark.asyncio
async def test_matter_bridge_binds_and_routes():
    received = asyncio.get_running_loop().create_future()
    handler = received.set_result
    cfg = MatterBridgeConfig(controller_port=0, enabled=True)
    plugin = MatterBridgePlugin(cfg, handler=handler)
    await plugin.start()
    assert plugin.running
    port = await _bind_port(plugin._server)  # noqa: SLF001

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(json.dumps({"on": True}).encode("utf-8"))
    await writer.drain()
    req = await asyncio.wait_for(received, 5)
    assert req is not None
    assert req.body == {"on": True}
    # D2 enrichment: Matter bridge events carry EVENT kind.
    assert req.kind is not None
    assert req.kind.value == "event"
    writer.close()
    await writer.wait_closed()

    await plugin.stop()
    assert not plugin.running


@pytest.mark.asyncio
async def test_websocket_server_binds():
    cfg = WebSocketServerConfig(host="127.0.0.1", port=0, enabled=True)
    plugin = WebSocketServerPlugin(cfg)
    await plugin.start()
    assert plugin.running
    assert plugin._server is not None  # noqa: SLF001
    await plugin.stop()
    assert not plugin.running


@pytest.mark.asyncio
async def test_http2_server_binds():
    cfg = HTTP2ServerConfig(host="127.0.0.1", cleartext_port=0, enabled=True)
    plugin = HTTP2ServerPlugin(cfg)
    await plugin.start()
    assert plugin.running
    assert plugin._server is not None  # noqa: SLF001
    await plugin.stop()
    assert not plugin.running


@pytest.mark.asyncio
async def test_coap_server_binds():
    cfg = CoAPServerConfig(host="127.0.0.1", port=0, enabled=True)
    plugin = CoAPServerPlugin(cfg)
    await plugin.start()
    assert plugin.running
    assert plugin._context is not None  # noqa: SLF001
    await plugin.stop()
    assert not plugin.running


@pytest.mark.asyncio
async def test_modbus_server_starts_and_stops():
    cfg = ModbusServerConfig(host="127.0.0.1", port=0, enabled=True)
    plugin = ModbusServerPlugin(cfg)
    await plugin.start()
    assert plugin.running
    await plugin.stop()
    assert not plugin.running


def test_mqtt_requires_amqtt_handler_graceful():
    """MQTT plugin with no handler must still construct cleanly."""
    cfg = MQTTServerConfig(host="127.0.0.1", port=0, enabled=True)
    plugin = MQTTServerPlugin(cfg)
    assert plugin.name == "mqtt"


@pytest.mark.asyncio
async def test_bridge_status_no_crash():
    zb = ZigbeeBridgePlugin(ZigbeeBridgeConfig(enabled=True))
    status = await zb.get_status()
    assert status["name"] == "zigbee_bridge"
    status2 = await ZWaveBridgePlugin(ZWaveBridgeConfig(enabled=True)).get_status()
    assert status2["name"] == "zwave_bridge"


@pytest.mark.asyncio
async def test_reconcile_config_starts_newly_enabled_and_stops_disabled():
    """Reconcile must start servers enabled in the new config and stop those
    disabled, without dropping plugins from registration."""

    mgr = ProtocolServerManager(ProtocolServersConfig())
    disabled_cfg = RawTCPServerConfig(host="127.0.0.1", port=0, enabled=False)
    mgr.register_plugin(RawTCPServerPlugin(disabled_cfg))

    # All disabled initially.
    status = await mgr.get_all_status()
    assert status[0]["running"] is False

    # Enable raw_tcp via a new config; plugin must start.
    new_cfg = ProtocolServersConfig(
        raw_tcp=RawTCPServerConfig(host="127.0.0.1", port=0, enabled=True)
    )
    await mgr.reconcile_config(new_cfg)
    status = await mgr.get_all_status()
    assert status[0]["running"] is True

    # Disable it again; plugin must stop but remain registered/reported.
    off_cfg = ProtocolServersConfig(
        raw_tcp=RawTCPServerConfig(host="127.0.0.1", port=0, enabled=False)
    )
    await mgr.reconcile_config(off_cfg)
    status = await mgr.get_all_status()
    assert len(status) == 1
    assert status[0]["running"] is False


@pytest.mark.asyncio
async def test_protocol_server_config_route_masks_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/protocol-servers/{name}/config must mask password/secret fields."""
    from core.config import SECRET_MASK  # noqa: PLC0415
    from core.routes.protocols import protocol_server_config  # noqa: PLC0415

    mgr = ProtocolServerManager(ProtocolServersConfig())
    mgr.register_plugin(
        MQTTServerPlugin(
            MQTTServerConfig(
                host="127.0.0.1",
                port=1883,
                upstream_host="broker.vendor.com",
                upstream_username="device-user",
                upstream_password="super-secret-password",  # noqa: S106
            )
        )
    )
    monkeypatch.setattr(
        "core.routes.protocols.get_protocol_server_manager",
        lambda: mgr,
    )

    resp = await protocol_server_config("mqtt")
    assert resp["name"] == "mqtt"
    assert resp["config"]["upstream_username"] == "device-user"
    assert resp["config"]["upstream_password"] == SECRET_MASK
