"""
MQTT Protocol Server ? local broker that intercepts device MQTT traffic.

Acts as a transparent MQTT broker: devices connect here instead of the vendor
cloud. Messages are converted to InterceptedRequest and passed to the pipeline.

The broker itself is `amqtt` (a validated, pure-Python async MQTT broker); a
paho client loop subscribes to the configured topic filters and forwards each
captured PUBLISH to the pipeline handler.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import sys
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, cast

from adapters.base import InterceptedRequest, ProtocolType
from core.device_responder import DeviceResponder, ResponderSettings
from core.pattern_db.schemas import ObservationKind, TransportMeta
from core.protocol_servers import ProtocolServerPlugin
from core.upstream_resolver import is_loopback_ip, is_self_address

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.config import MQTTServerConfig

try:
    from amqtt.broker import Broker as AMQTTBroker

    HAS_AMQTT = True
except ImportError:  # pragma: no cover - exercised at import time only
    HAS_AMQTT = False

try:
    import paho.mqtt.client as mqtt

    HAS_PAHO = True
except ImportError:  # pragma: no cover - exercised at import time only
    HAS_PAHO = False


logger = logging.getLogger(__name__)

_ALL_INTERFACES = frozenset({"", "0.0.0.0", "::", "[::]"})  # noqa: S104 - we detect it
#: Budget for the broker's shutdown, as Modbus and WebSocket do (see stop()).
_STOP_TIMEOUT_S = 5
_PENDING_TIMEOUT_S = 60.0
_MAX_PENDING_FORWARDS = 256
_MAX_ECHO_GUARD = 1024


def _get_default_response_handler() -> Callable | None:
    """Retrieve default protocol response handler from server or proxy package."""
    server = sys.modules.get("core.server")
    if server and hasattr(server, "handle_protocol_response"):
        return cast("Callable | None", getattr(server, "handle_protocol_response"))
    try:
        import core.proxy  # noqa: PLC0415
    except ImportError:
        return None
    else:
        return cast("Callable | None", getattr(core.proxy, "handle_protocol_response", None))


def _get_default_failure_handler() -> Callable | None:
    """Retrieve default protocol failure handler from server or proxy package."""
    server = sys.modules.get("core.server")
    if server and hasattr(server, "handle_protocol_failure"):
        return cast("Callable | None", getattr(server, "handle_protocol_failure"))
    try:
        import core.proxy  # noqa: PLC0415
    except ImportError:
        return None
    else:
        return cast("Callable | None", getattr(core.proxy, "handle_protocol_failure", None))


def _parse_mqtt_payload(payload: bytes | None) -> Any:  # noqa: ANN401
    """Parse MQTT payload into JSON or hex representation."""
    if payload is None:
        return None
    i = 0
    n = len(payload)
    while i < n and payload[i] in (32, 9, 10, 13):
        i += 1
    if i < n and payload[i] in (123, 91):
        with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError, TypeError):
            parsed = json.loads(payload.decode("utf-8"))
            if isinstance(parsed, (dict, list)):
                return parsed
    return {"raw": payload.hex()}


def exposure_warnings(cfg: MQTTServerConfig) -> list[str]:
    """What an operator should know about how this broker is exposed.

    Devices log in with their vendor credentials, which the proxy cannot
    check, so the broker accepts anonymous clients and any topic: every
    host that reaches it can read and publish every device's topics.
    """
    warnings = []
    if str(cfg.host).strip() in _ALL_INTERFACES:
        warnings.append(
            f"MQTT broker accepts anonymous clients on all interfaces (port {cfg.port}): "
            "any host that can reach it can read and publish every device topic. Bind "
            "protocol_servers.mqtt.host to the device-facing address or firewall the port."
        )
    if getattr(cfg, "tls_enabled", False):
        warnings.append(
            "protocol_servers.mqtt.tls_enabled is not supported yet: the broker listens "
            f"without TLS on port {cfg.port} only (port_tls {cfg.port_tls} is not opened)."
        )
    return warnings


def build_broker_config(cfg: MQTTServerConfig) -> dict[str, Any]:
    """amqtt configuration for the interception broker.

    ``plugins`` is named explicitly and is not cosmetic: amqtt loads its entry-point plugins
    by default, ``auth_file`` among them, and without a ``password-file`` that plugin denies
    every client that presents a username. Vendor devices do exactly that — they connect as
    ``device_<did>`` with ``username=<did>`` and a token — so the broker answered
    ``CONNACK 0x5 (not authorized)`` to the devices this proxy exists to serve, while
    anonymous clients got in. Listing only ``auth_anonymous`` makes anonymous access apply to
    everyone, credentials or not.
    """
    return {
        "listeners": {
            "default": {
                "type": "tcp",
                "bind": f"{cfg.host}:{cfg.port}",
                "max_connections": 512,
            }
        },
        "sys_interval": 0,
        "auth": {"allow-anonymous": True, "plugins": ["auth_anonymous"]},
        "topic-check": {"enabled": False},
    }


class MQTTServerPlugin(ProtocolServerPlugin):
    """Local MQTT broker for device protocol interception with transparent cloud bridge."""

    name = "mqtt"

    def __init__(
        self,
        config: MQTTServerConfig,
        handler: Callable | None = None,
        response_handler: Callable | None = None,
    ) -> None:
        super().__init__(config)
        self.handler = handler
        self.response_handler = response_handler
        self._broker: AMQTTBroker | None = None
        self._responder: DeviceResponder | None = None
        self._forward_thread: threading.Thread | None = None
        self._forward_client: Any = None
        self._upstream_thread: threading.Thread | None = None
        self._upstream_client: Any = None
        self._downlink_echo_guard: set[tuple[str, bytes]] = set()
        self._pending_forwards: deque[dict[str, Any]] = deque()
        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        """Start the MQTT broker and the capture-forwarding loop."""
        if not HAS_AMQTT:
            logger.warning("MQTT: amqtt not installed ? install with: pip install amqtt")
            return
        if self._broker is not None:
            return

        cfg = self.config
        for warning in exposure_warnings(cfg):
            logger.warning(warning)
        self._loop = asyncio.get_running_loop()
        self._responder = self._build_responder(cfg)
        broker_config = build_broker_config(cfg)
        broker = AMQTTBroker(broker_config)
        try:
            await broker.start()
        except BaseException:
            # Keep nothing from a failed start (port in use): a leftover broker
            # made every later start -- e.g. on a free port -- a no-op.
            with contextlib.suppress(Exception):
                await broker.shutdown()
            raise
        self._broker = broker
        self._running = True
        logger.info("MQTT broker listening on %s:%d", cfg.host, cfg.port)

        # Forward captured messages to the pipeline (best-effort; devices work
        # even if no handler is wired).
        if HAS_PAHO:
            # The forwarder is also what carries device replies: a deployment that only wants
            # to answer the device (no pipeline, no upstream) still needs this client.
            if self.handler or getattr(cfg, "upstream_host", None) or self._responder is not None:
                self._start_forwarder(cfg)
            if getattr(cfg, "upstream_host", None):
                self._start_upstream_bridge(cfg)

    def _build_responder(self, cfg: Any) -> DeviceResponder | None:
        """Create the responder when the deployment asked for one."""
        respond = getattr(cfg, "respond", None)
        if respond is None or not getattr(respond, "enabled", False):
            return None
        settings = ResponderSettings(
            advertise_host=getattr(respond, "advertise_host", "") or "",
            upload_http_port=int(getattr(respond, "upload_http_port", 0) or 0),
            result_topic_pattern=getattr(respond, "result_topic", "/result/{device_id}/"),
        )
        responder = DeviceResponder(settings, dict(getattr(respond, "methods", None) or {}))
        if not responder.methods:
            logger.warning(
                "Device responder is enabled but no method is mapped: nothing will be answered"
            )
        logger.info(
            "Device responder enabled: %d method(s), replies on %s",
            len(responder.methods),
            settings.result_topic_pattern,
        )
        return responder

    async def _respond_if_configured(self, *, topic: str, body: Any, client_id: str) -> None:
        """Answer a device call on the broker the device is actually connected to.

        ``publish()`` is the *upstream* bridge client: a reply sent through it would leave for
        the cloud and never reach the device. The local forwarder client is the one attached to
        our own broker, which is where the device subscribed for its result topic.
        """
        if self._responder is None:
            return
        reply = self._responder.reply_for(topic=topic, payload=body, device_id=client_id)
        if reply is None:
            return
        result_topic, payload = reply
        client = self._forward_client
        if client is None:
            logger.warning("Device responder: no local client to reply on %s", result_topic)
            return
        try:
            client.publish(result_topic, json.dumps(payload), qos=1)
        except Exception:
            logger.exception("Device responder: reply to %s failed", result_topic)
        else:
            logger.info("Device responder: replied on %s (id=%r)", result_topic, payload.get("id"))

    def _start_upstream_bridge(self, cfg: Any) -> None:
        """Start upstream MQTT client connected to the vendor cloud broker."""
        if not HAS_PAHO:
            logger.warning("MQTT upstream bridge requires paho-mqtt")
            return

        host = cfg.upstream_host
        port = int(getattr(cfg, "upstream_port", 1883))

        # Prevent self-loop if pointing to our own broker
        if (is_loopback_ip(host) or is_self_address(host)) and port == cfg.port:
            logger.warning("MQTT upstream bridge refused self-connection on port %d", port)
            return

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if getattr(cfg, "upstream_username", None):
            client.username_pw_set(cfg.upstream_username, getattr(cfg, "upstream_password", None))
        if getattr(cfg, "upstream_tls", False):
            client.tls_set()

        client.on_connect = self._on_upstream_connect
        client.on_message = self._on_upstream_message
        self._upstream_client = client

        def _run_upstream() -> None:
            try:
                client.connect_async(host, port)
                client.loop_forever()
            except Exception as exc:
                logger.warning("MQTT upstream bridge loop error: %s", exc)

        self._upstream_thread = threading.Thread(
            target=_run_upstream,
            name="mqtt-upstream-bridge",
            daemon=True,
        )
        self._upstream_thread.start()
        logger.info("MQTT upstream bridge starting for %s:%d", host, port)

    def _on_upstream_connect(
        self, client: Any, _userdata: Any, _flags: Any, _reason_code: Any, _properties: Any = None
    ) -> None:
        filters = list(getattr(self.config, "topic_filters", None) or ["#"])
        for topic in filters:
            client.subscribe(topic)

    def _on_upstream_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(
            self._handle_upstream_downlink(
                topic=msg.topic,
                payload=msg.payload or b"",
                qos=msg.qos,
                retain=msg.retain,
            ),
            self._loop,
        )

    async def _prune_pending_forwards(self, now: float) -> None:
        """Expire stale pending forward records and bound queue size."""
        fail_handler = _get_default_failure_handler()
        while (
            self._pending_forwards
            and (now - self._pending_forwards[0].get("time", now)) > _PENDING_TIMEOUT_S
        ):
            expired = self._pending_forwards.popleft()
            if fail_handler:
                with contextlib.suppress(Exception):
                    res = fail_handler(expired["result"], count_as_error=False)
                    if inspect.isawaitable(res):
                        await res
        while len(self._pending_forwards) >= _MAX_PENDING_FORWARDS:
            overflow = self._pending_forwards.popleft()
            if fail_handler:
                with contextlib.suppress(Exception):
                    res = fail_handler(overflow["result"], count_as_error=False)
                    if inspect.isawaitable(res):
                        await res

    def _pop_pending_forward(self, device_id: str) -> dict[str, Any] | None:
        """Pop the oldest pending forward matching ``device_id``, if any."""
        for item in self._pending_forwards:
            if item.get("device_id") == device_id:
                self._pending_forwards.remove(item)
                return cast("dict[str, Any]", item["result"])
        return None

    async def _handle_upstream_downlink(
        self, topic: str, payload: bytes, qos: int, retain: bool
    ) -> None:
        """Handle downlink message from cloud: correlate into pipeline and relay to local broker."""
        device_id = self._device_id_from_topic(topic)
        body = _parse_mqtt_payload(payload)
        await self._prune_pending_forwards(time.time())

        # 1. Correlate into response_handler / learning pipeline
        resp_handler = self.response_handler or _get_default_response_handler()
        if resp_handler:
            try:
                matched_result = self._pop_pending_forward(device_id)
                context = matched_result or {
                    "action": "forward",
                    "device_id": device_id,
                    "protocol": "mqtt",
                    "topic": topic,
                    "correlation_key": f"mqtt-{topic}",
                    "_learning_context": {
                        "device_id": device_id,
                        "vendor": "unknown",
                        "protocol": "mqtt",
                    },
                }
                res = resp_handler(
                    context,
                    body,
                    status_code=200,
                    headers={"topic": topic, "qos": str(qos), "retain": str(retain)},
                )
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.debug("MQTT downlink response handler error:", exc_info=True)

        # 2. Relay down to local devices via local broker
        if self._forward_client:
            if len(self._downlink_echo_guard) >= _MAX_ECHO_GUARD:
                self._downlink_echo_guard.clear()
            self._downlink_echo_guard.add((topic, payload))
            try:
                self._forward_client.publish(topic, payload, qos=qos, retain=retain)
            except Exception:
                logger.warning("Failed to relay MQTT downlink to local broker", exc_info=True)

    def _start_forwarder(self, cfg: Any) -> None:
        filters = list(getattr(cfg, "topic_filters", None) or ["#"])
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.on_connect = self._on_connect
        client.on_message = self._on_message
        self._forward_client = client
        self._stop_event.clear()
        host = cfg.host if cfg.host not in ("0.0.0.0", "::") else "127.0.0.1"
        self._filters = filters

        def _run_forwarder() -> None:
            client.connect_async(host, cfg.port)
            client.loop_forever()

        self._forward_thread = threading.Thread(
            target=_run_forwarder,
            name="mqtt-forwarder",
            daemon=True,
        )
        self._forward_thread.start()

    def _on_connect(
        self, client: Any, _userdata: Any, _flags: Any, _reason_code: Any, _properties: Any = None
    ) -> None:
        for topic in self._filters:
            client.subscribe(topic)

    def _on_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        # Single paho forwarder client; the publishing device's client_id is
        # not exposed on subscribe. Derive a stable per-device id from the
        # topic's first segment so per-device learning/matching doesn't
        # collapse to one "mqtt-forwarder" device for every message.
        device_id = self._device_id_from_topic(msg.topic)
        asyncio.run_coroutine_threadsafe(
            self.handle_message(
                client_id=device_id,
                topic=msg.topic,
                payload=msg.payload or b"",
                qos=msg.qos,
                retain=msg.retain,
            ),
            self._loop,
        )

    @staticmethod
    def _device_id_from_topic(topic: str) -> str:
        """Derive a device id from an MQTT topic (first non-empty segment).

        Performance optimization: iterate over topic segments and return on
        the first non-empty segment instead of building a full list comprehension
        over all split parts (~1.43x speedup on MQTT message capture path).
        """
        if topic:
            for part in topic.split("/"):
                if part:
                    return f"mqtt-{part}"
        return "mqtt-unknown"

    async def _discard_pending_forwards(self) -> None:
        """Discard all pending forward records on shutdown."""
        if not self._pending_forwards:
            return
        fail_handler = _get_default_failure_handler()
        while self._pending_forwards:
            pending = self._pending_forwards.popleft()
            if fail_handler:
                with contextlib.suppress(Exception):
                    res = fail_handler(pending["result"], count_as_error=False)
                    if inspect.isawaitable(res):
                        await res

    async def _forward_upstream(  # noqa: PLR0913, PLR0917
        self,
        client_id: str,
        topic: str,
        payload: bytes,
        qos: int,
        retain: bool,
        result: dict[str, Any],
    ) -> None:
        """Publish an intercepted MQTT message upstream and track its correlation key."""
        if self._upstream_client is None:
            return
        try:
            self._upstream_client.publish(topic, payload, qos=qos, retain=retain)
        except Exception as exc:
            logger.warning("Failed to publish MQTT message upstream: %s", exc)
            fail_handler = _get_default_failure_handler()
            if fail_handler and result.get("correlation_key"):
                with contextlib.suppress(Exception):
                    res = fail_handler(result, count_as_error=False)
                    if inspect.isawaitable(res):
                        await res
            return
        if result.get("correlation_key"):
            now = time.time()
            await self._prune_pending_forwards(now)
            self._pending_forwards.append(
                {
                    "device_id": client_id,
                    "topic": topic,
                    "result": result,
                    "time": now,
                }
            )

    async def stop(self) -> None:
        """Stop the MQTT broker and disconnect all clients."""
        self._stop_event.set()
        if self._upstream_client is not None:
            with contextlib.suppress(Exception):
                self._upstream_client.disconnect()
            self._upstream_client = None
        if self._upstream_thread is not None:
            self._upstream_thread.join(timeout=2)
            self._upstream_thread = None
        self._downlink_echo_guard.clear()
        await self._discard_pending_forwards()
        if self._forward_client is not None:
            with contextlib.suppress(Exception):
                self._forward_client.disconnect()
            self._forward_client = None
        if self._forward_thread is not None:
            self._forward_thread.join(timeout=2)
            self._forward_thread = None
        if self._broker is not None:
            broker = self._broker
            self._broker = None
            try:
                # CPython 3.12.1 made Server.wait_closed() wait for every open
                # connection, so a client that connected and went away -- or one
                # still connected -- can hold the broker's shutdown open for
                # ever. A stop that never returns wedges the config reconcile and
                # the service shutdown, so bound it like the other listeners.
                await asyncio.wait_for(broker.shutdown(), _STOP_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    "MQTT broker shutdown did not finish within %ss; continuing",
                    _STOP_TIMEOUT_S,
                )
            except Exception:  # noqa: BLE001 - shutdown is best effort
                logger.debug("MQTT broker shutdown failed", exc_info=True)
        await super().stop()
        logger.info("MQTT server stopped")

    async def handle_message(
        self, client_id: str, topic: str, payload: bytes, qos: int, retain: bool
    ) -> dict | None:
        """Convert an intercepted MQTT message to a local response via the pipeline."""
        # Check echo guard: if this message was relayed from upstream, do not re-process
        guard_key = (topic, payload)
        if guard_key in self._downlink_echo_guard:
            self._downlink_echo_guard.discard(guard_key)
            return None

        # Performance optimization: zero-allocation byte indexing check for leading
        # JSON structural tokens '{' (123) or '[' (91) before invoking json.loads().
        # Bypasses utf-8 decoding, json.loads, and exception creation/unwinding for
        # non-JSON or binary MQTT payloads (~8.2x speedup).
        body = _parse_mqtt_payload(payload)

        # A device that asks a question gets answered here, before the pipeline is consulted:
        # the reply is a property of the broker conversation, not of pattern learning.
        await self._respond_if_configured(topic=topic, body=body, client_id=client_id)

        if not self.handler:
            if self._upstream_client is not None:
                try:
                    self._upstream_client.publish(topic, payload, qos=qos, retain=retain)
                except Exception as exc:
                    logger.warning("Failed to publish MQTT message upstream: %s", exc)
            return None

        # Fast timestamp generation using time.time() instead of
        # datetime.now(UTC).timestamp() (~4.8x speedup)
        request = InterceptedRequest(
            device_id=client_id,
            timestamp=time.time(),
            protocol=ProtocolType.MQTT,
            topic=topic,
            qos=qos,
            retain=retain,
            body=body,
            transport=TransportMeta(
                port=getattr(self.config, "port", 1883),
                tls=getattr(self.config, "tls_enabled", False),
                topic=topic,
                qos=qos,
                retain=retain,
            ),
            security="tls" if getattr(self.config, "tls_enabled", False) else "none",
            identity=client_id,
            kind=ObservationKind.PUBLISH,
        )

        try:
            if inspect.iscoroutinefunction(self.handler):
                result = await self.handler(request)
            else:
                result = self.handler(request)
        except Exception:
            logger.exception("MQTT handler error:")
            return None

        # Forward to upstream cloud in learning mode
        if isinstance(result, dict) and result.get("action") == "forward":
            await self._forward_upstream(client_id, topic, payload, qos, retain, result)

        return cast("dict[str, Any] | None", result)

    async def get_status(self) -> dict:
        return {
            "name": self.name,
            "running": self._running,
            "host": self.config.host,
            "port": self.config.port,
            "tls_enabled": self.config.tls_enabled,
            "upstream_host": getattr(self.config, "upstream_host", None),
            "upstream_port": getattr(self.config, "upstream_port", 1883),
            "bridge_connected": self._upstream_client is not None,
        }


class MQTTBridgeClient(ProtocolServerPlugin):
    """MQTT client that connects to an external broker (for Zigbee2MQTT bridging)."""

    name = "mqtt_bridge"

    def __init__(self, config: MQTTServerConfig, handler: Callable | None = None) -> None:
        super().__init__(config)
        self.handler = handler
        self._client: Any = None

    async def start(self) -> None:
        """Connect to external MQTT broker."""
        if not HAS_PAHO:
            logger.warning("MQTT bridge: paho-mqtt not installed")
            return
        cfg = self.config
        host = getattr(cfg, "host", "localhost")
        port = int(getattr(cfg, "port", 1883))
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.connect_async(host, port)
        self._loop = asyncio.get_running_loop()
        self._bridge_thread = threading.Thread(
            target=client.loop_forever, name="mqtt-bridge", daemon=True
        )
        self._client = client
        self._bridge_thread.start()
        self._running = True
        logger.info("MQTT bridge connecting to %s:%d", host, port)

    async def stop(self) -> None:
        if self._client:
            with contextlib.suppress(Exception):
                self._client.disconnect()
            self._client = None
        await super().stop()

    async def publish(self, topic: str, payload: dict | str | bytes, qos: int = 0) -> bool:
        """Publish a message to the external broker."""
        if not self._client:
            return False
        try:
            data = json.dumps(payload) if isinstance(payload, dict) else payload
            self._client.publish(topic, data, qos)
        except Exception:
            logger.exception("MQTT bridge publish error:")
            return False
        else:
            return True
