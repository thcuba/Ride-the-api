"""Expose a locally-intercepted device to Home Assistant over MQTT discovery.

Home Assistant already speaks MQTT, so the shortest honest path between it and a device we have
taken over from its cloud is *not* a custom integration: publish a discovery document, keep a
state topic up to date, and listen on a command topic. HA then shows a normal entity and knows
nothing about the vendor protocol — which is the whole point, because the protocol is our
problem, not HA's.

Two connections, and they are not interchangeable:

* a client on the **Home Assistant broker** (discovery, state, commands in);
* a client on the **local broker**, which is where the device actually is. Commands are sent
  there as the calls the device already understands.

Nothing here invents identifiers: the ``siid``/``aiid`` pairs for commands and the
``siid``/``piid`` pairs for state come from configuration, because on this hardware those
numbers are per-model facts nobody can derive.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from adapters.base.models import DeviceCapability
from core.connectors.capture import CaptureRequest, ExchangeTracker

logger = logging.getLogger(__name__)

try:
    import paho.mqtt.client as mqtt

    HAS_PAHO = True
except ImportError:  # pragma: no cover - import-time only
    HAS_PAHO = False

# Property identifiers reported as state. Keys are (siid, piid) rendered as "siid.piid".
DEFAULT_STATE_PROPERTIES: dict[str, str] = {
    "3.1": "battery_level",
    "4.1": "vacuum_state",
    "4.4": "fan_speed",
}

# Vacuum commands HA may send, mapped to the device's own action identifiers.
DEFAULT_COMMANDS: dict[str, dict[str, int]] = {
    "start": {"siid": 2, "aiid": 1},
    "pause": {"siid": 2, "aiid": 2},
    "stop": {"siid": 4, "aiid": 2},
    "return_to_base": {"siid": 3, "aiid": 1},
}

VACUUM_STATES = {"idle", "cleaning", "paused", "returning", "docked", "error"}


@dataclass
class DeviceSpec:
    """One device to expose. Identifiers are facts from the deployment, not guesses."""

    device_id: str
    name: str = "Vacuum"
    uid: str = ""
    model: str = ""
    region: str = ""
    state_properties: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_STATE_PROPERTIES))
    commands: dict[str, dict[str, int]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_COMMANDS.items()}
    )

    @property
    def status_topic(self) -> str:
        return f"/status/{self.device_id}/{self.uid}/{self.model}/{self.region}/"

    @property
    def control_topic(self) -> str:
        return f"/ctrl/{self.device_id}/"

    @property
    def reply_topic(self) -> str:
        """Where the device answers a call. Not ``/status/``: observed on the hardware."""
        return f"/recv/{self.device_id}/{self.uid}/{self.model}/{self.region}/"


@dataclass
class HomeAssistantSettings:
    host: str = ""
    port: int = 1883
    username: str | None = None
    password: str | None = None
    discovery_prefix: str = "homeassistant"
    local_host: str = "127.0.0.1"
    local_port: int = 1883
    node_id: str = "ride_the_api"
    # Secondi fra due letture dello stato (0 = solo al connect). Il vacuum pubblica quando
    # cambia, ma non tutto: una lettura periodica tiene l'entita' onesta senza martellare.
    poll_interval: int = 60


class HomeAssistantBridge:
    """Publishes discovery and state to HA, forwards HA commands to the device."""

    def __init__(self, settings: HomeAssistantSettings, device: DeviceSpec) -> None:
        self.settings = settings
        self.device = device
        self._ha: Any = None
        self._local: Any = None
        self._threads: list[threading.Thread] = []
        self._running = False
        self._lifecycle_lock = threading.RLock()
        self._stop_poll = threading.Event()
        self._command_sequence = 0
        self._message_sequence = 0
        self._mid_base = int(time.time()) * 1000
        self._sequence_lock = threading.Lock()
        self._capture: ExchangeTracker | None = None
        self._owns_capture = False
        self.state: dict[str, Any] = {}

    def _next_request_id(self) -> int:
        with self._sequence_lock:
            self._command_sequence += 1
            return self._command_sequence

    def _next_mid(self) -> int:
        with self._sequence_lock:
            self._message_sequence += 1
            return self._mid_base + self._message_sequence

    def _reserve_capture(
        self, method: str, request_id: int, body: dict[str, Any]
    ) -> tuple[ExchangeTracker, int | None, float] | None:
        started = time.monotonic()
        details = CaptureRequest(
            device_id=self.device.device_id,
            reply_topic=self.device.reply_topic,
            request_id=request_id,
            method=method,
            request=body,
            protocol="homeassistant-mqtt",
            connector="homeassistant",
            name=self.device.name,
            model=self.device.model,
        )
        with self._sequence_lock:
            tracker = self._capture
            if tracker is None:
                return None
            # Keep detach serialized with slot creation, so a late publish cannot add a slot
            # after the bridge has moved on.
            token = tracker.reserve(self, details)
        return tracker, token, started

    @staticmethod
    def _finish_capture(
        reserved: tuple[ExchangeTracker, int | None, float] | None, accepted: bool
    ) -> None:
        if reserved is None:
            return
        tracker, token, started = reserved
        if token is None:
            return
        if accepted:
            tracker.confirm(token, started=started)
        else:
            tracker.cancel(token)

    def set_exchange_tracker(self, tracker: ExchangeTracker | None) -> None:
        """Attach a shared tracker or detach only this bridge, without touching the sink."""
        with self._sequence_lock:
            previous = self._capture
            owned = self._owns_capture
            self._capture = tracker
            self._owns_capture = False
            self._release_capture_locked(previous, tracker, owned)

    def _release_capture_locked(
        self,
        previous: ExchangeTracker | None,
        replacement: ExchangeTracker | None,
        owned: bool,
    ) -> None:
        # Called under the sequence lock: detach is ordered with slot reservation and publish.
        if previous is not None and previous is not replacement:
            previous.clear(self)
            if owned:
                previous.set_recorder(None)
        if replacement is not None:
            replacement.clear(self)

    def set_exchange_recorder(self, recorder: Any) -> None:
        """Attach a private capture sink before start, or detach it when stopping."""
        if not callable(recorder):
            self.set_exchange_tracker(None)
            return
        with self._sequence_lock:
            current = self._capture
            if self._owns_capture and current is not None:
                current.set_recorder(recorder)
                return
            tracker = ExchangeTracker(recorder)
            self._capture = tracker
            self._owns_capture = True
            self._release_capture_locked(current, tracker, False)

    # ── topics ───────────────────────────────────────────────────────────────────────────

    def _base(self) -> str:
        return (
            f"{self.settings.discovery_prefix}/vacuum/"
            f"{self.settings.node_id}_{self.device.device_id}"
        )

    def discovery_topic(self) -> str:
        return f"{self._base()}/config"

    def state_topic(self) -> str:
        return f"{self._base()}/state"

    def command_topic(self) -> str:
        return f"{self._base()}/command"

    def discovery_document(self) -> dict[str, Any]:
        """The MQTT vacuum discovery document HA expects.

        No ``name`` for the entity on purpose, plus ``has_entity_name``: HA's MQTT vacuum has a
        default name ("MQTT State Vacuum") and, when the entity carries the same name as its
        device, it concatenates the two ("Synthetic Vacuum Synthetic Vacuum"). With
        ``has_entity_name`` and no entity name, the entity is simply called like its device.
        """
        document: dict[str, Any] = {
            "unique_id": f"{self.settings.node_id}_{self.device.device_id}",
            "has_entity_name": True,
            "device": {
                "identifiers": [f"{self.settings.node_id}_{self.device.device_id}"],
                "name": self.device.name,
                "manufacturer": "ride-the-api",
                "model": self.device.model or "local cloud replacement",
            },
            "availability_topic": f"{self._base()}/availability",
            "payload_available": "online",
            "payload_not_available": "offline",
            "state_topic": self.state_topic(),
            "command_topic": self.command_topic(),
            "supported_features": ["start", "stop", "pause", "return_home", "fan_speed"],
            "fan_speed_list": ["quiet", "standard", "strong", "turbo"],
        }
        return document

    # ── lifecycle ────────────────────────────────────────────────────────────────────────

    def _build_start_clients(self) -> tuple[Any, Any, list[threading.Thread]] | None:
        if not HAS_PAHO:
            logger.warning("Home Assistant bridge needs paho-mqtt")
            return None
        if not self.settings.host:
            logger.warning("Home Assistant bridge: no broker configured")
            return None
        if any(thread.is_alive() for thread in self._threads):
            logger.warning("Home Assistant bridge: previous client threads are still running")
            return None
        ha = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=f"rideapi-ha-{self.device.device_id}"
        )
        if self.settings.username:
            ha.username_pw_set(self.settings.username, self.settings.password or "")
        ha.on_connect = self._on_ha_connect
        ha.on_message = self._on_ha_message
        ha.will_set(f"{self._base()}/availability", "offline", retain=True)

        local = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=f"rideapi-local-{self.device.device_id}"
        )
        local.on_connect = self._on_local_connect
        local.on_message = self._on_local_message

        threads = [
            threading.Thread(target=self._run_ha, name="ha-bridge-ha", daemon=True),
            threading.Thread(target=self._run_local, name="ha-bridge-local", daemon=True),
        ]
        if self.settings.poll_interval > 0:
            threads.append(
                threading.Thread(target=self._poll_state, name="ha-bridge-poll", daemon=True)
            )
        return ha, local, threads

    def start(self) -> bool:
        """Connect both clients and announce the entity. Idempotent."""
        with self._lifecycle_lock:
            if self._running:
                return True
            built = self._build_start_clients()
            if built is None:
                return False
            ha, local, threads = built
            self._ha = ha
            self._local = local
            self._threads = threads
            self._stop_poll.clear()
            self._running = True
            try:
                for thread in threads:
                    thread.start()
            except Exception as exc:  # noqa: BLE001 - roll back a partial start, never leak threads
                logger.warning("Home Assistant bridge: start failed (%s)", type(exc).__name__)
                # Detach only this bridge: a shared tracker keeps its sink for other producers.
                self._stop_locked()
                return False
            if not self._running:
                return False
            self._register_in_catalog()
            logger.info(
                "Home Assistant bridge: exposing %s on %s:%d (entity %s)",
                self.device.device_id,
                self.settings.host,
                self.settings.port,
                self.discovery_topic(),
            )
            return True

    def _run_ha(self) -> None:
        try:
            self._ha.connect_async(self.settings.host, self.settings.port, keepalive=30)
            self._ha.loop_forever(retry_first_connection=True)
        except Exception as exc:  # noqa: BLE001 - a bridge must never take the process down
            logger.warning("Home Assistant bridge: HA connection stopped (%s)", type(exc).__name__)

    def _run_local(self) -> None:
        try:
            self._local.connect_async(
                self.settings.local_host, self.settings.local_port, keepalive=30
            )
            self._local.loop_forever(retry_first_connection=True)
        except Exception as exc:  # noqa: BLE001 - same
            logger.warning(
                "Home Assistant bridge: local connection stopped (%s)", type(exc).__name__
            )

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        self._running = False
        self._stop_poll.set()
        self.set_exchange_tracker(None)
        ha, local = self._ha, self._local
        for client in (ha, local):
            if client is None:
                continue
            # Manual loop_forever threads only stop when paho's terminate flag is set.
            if hasattr(client, "_thread_terminate"):
                client._thread_terminate = True  # noqa: SLF001 - no public manual-loop stop
            try:
                if client is ha:
                    client.publish(f"{self._base()}/availability", "offline", retain=True)
                client.disconnect()
            except Exception as exc:  # noqa: BLE001 - best effort on shutdown
                logger.debug(
                    "Home Assistant bridge: client shutdown incomplete (%s)", type(exc).__name__
                )
        self._threads = [thread for thread in self._threads if not self._join(thread)]
        if not self._threads:
            self._ha = None
            self._local = None

    @staticmethod
    def _join(thread: threading.Thread, timeout: float = 2.0) -> bool:
        if not thread.is_alive():
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def _poll_state(self) -> None:
        """Ask the device for its state now, then every poll_interval seconds."""
        interval = max(5, int(self.settings.poll_interval))
        if self._stop_poll.wait(2):  # let the local client finish connecting
            return
        while self._running and not self._stop_poll.is_set():
            try:
                if self._local is not None and self._local.is_connected():
                    self.read_properties()
            except Exception as exc:  # noqa: BLE001 - un poll fallito non ferma il bridge
                logger.debug("Home Assistant bridge: state poll failed (%s)", type(exc).__name__)
            if self._stop_poll.wait(interval):
                return

    # ── HA side ──────────────────────────────────────────────────────────────────────────

    def _on_ha_connect(
        self, client: Any, _userdata: Any, _flags: Any, rc: Any, _properties: Any = None
    ) -> None:
        if getattr(rc, "value", rc) != 0:
            logger.warning("Home Assistant bridge: broker refused the connection (%s)", rc)
            return
        client.publish(
            self.discovery_topic(), json.dumps(self.discovery_document()), qos=1, retain=True
        )
        client.publish(f"{self._base()}/availability", "online", qos=1, retain=True)
        if self.state:
            client.publish(self.state_topic(), json.dumps(self.state), qos=1, retain=True)
        client.subscribe(self.command_topic(), qos=1)
        logger.info(
            "Home Assistant bridge: discovery published, listening on %s", self.command_topic()
        )

    def _on_ha_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        command = msg.payload.decode("utf-8", "replace").strip()
        if not command:
            return
        if command.startswith("set_fan_speed:"):
            self.set_fan_speed(command.split(":", 1)[1].strip())
            return
        self.handle_command(command)

    # ── device side ──────────────────────────────────────────────────────────────────────

    def _on_local_connect(
        self, client: Any, _userdata: Any, _flags: Any, rc: Any, _properties: Any = None
    ) -> None:
        if getattr(rc, "value", rc) != 0:
            logger.warning("Home Assistant bridge: local broker refused the connection (%s)", rc)
            return
        client.subscribe(self.device.status_topic, qos=1)
        client.subscribe(self.device.reply_topic, qos=1)
        logger.info(
            "Home Assistant bridge: watching %s and %s",
            self.device.status_topic,
            self.device.reply_topic,
        )

    def _on_local_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        try:
            payload = json.loads(msg.payload)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict):
            return
        with self._sequence_lock:
            tracker = self._capture
        if tracker is not None and getattr(msg, "topic", None) == self.device.reply_topic:
            tracker.resolve(
                self,
                reply_topic=msg.topic,
                request_id=payload.get("id"),
                reply=payload,
            )
        if self.absorb_device_payload(payload):
            self.publish_state()

    def _register_in_catalog(self) -> None:
        """Il catalogo è ciò che vede un consumatore generico (REST, webhook): se il dispositivo
        esiste solo dentro il bridge, esiste solo per Home Assistant."""
        try:
            from core.device_catalog import get_catalog  # noqa: PLC0415 - evita un ciclo all'import

            get_catalog().upsert(
                self.device.device_id,
                name=self.device.name,
                model=self.device.model,
                protocol="jsonmqtt",
                capabilities=[
                    DeviceCapability.MODE_CONTROL,
                    DeviceCapability.FAN_SPEED_CONTROL,
                    DeviceCapability.CLEANING_CONTROL,
                    DeviceCapability.BATTERY_MONITORING,
                ],
                command_handler=self._catalog_command,
            )
        except Exception:  # noqa: BLE001 - il catalogo non deve impedire l'avvio del bridge
            logger.exception("Home Assistant bridge: could not register the device in the catalog")

    def _catalog_command(self, command: str, value: Any = None) -> bool:
        """Un comando che arriva dal catalogo prende la stessa strada di uno che arriva da HA."""
        if command == "set_fan_speed":
            return self.set_fan_speed(str(value))
        return self.handle_command(command)

    # ── state ────────────────────────────────────────────────────────────────────────────

    def absorb_device_payload(self, payload: dict[str, Any]) -> bool:
        """Fold a device message into the state we show. Returns True when something changed."""
        data = payload.get("data")
        inner: dict[str, Any] = data if isinstance(data, dict) else payload

        result = inner.get("result")
        if isinstance(result, list):
            # A reply to get_properties: [{siid, piid, value, code}, ...]
            return self._absorb_items(result)

        method = inner.get("method")
        if method == "properties_changed":
            return self._absorb_items(inner.get("params"))
        if method == "props":
            return self._absorb_props(inner.get("params"))
        return False

    def _absorb_items(self, items: Any) -> bool:
        changed = False
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                changed |= self._absorb_property(
                    item.get("siid"), item.get("piid"), item.get("value")
                )
        return changed

    def _absorb_props(self, params: Any) -> bool:
        changed = False
        for key, value in params.items() if isinstance(params, dict) else []:
            if isinstance(key, str) and "." in key:
                siid, _, piid = key.partition(".")
                changed |= self._absorb_property(_as_int(siid), _as_int(piid), value)
        return changed

    def _absorb_property(self, siid: Any, piid: Any, value: Any) -> bool:
        key = f"{siid}.{piid}"
        name = self.device.state_properties.get(key)
        if name is None:
            return False
        previous = self.state.get(name)
        self.state[name] = value
        if name == "vacuum_state":
            self.state["state"] = _ha_vacuum_state(value)
        return bool(previous != value)

    def publish_state(self) -> None:
        self._publish_to_catalog()
        if self._ha is None or not self.state:
            return
        try:
            self._ha.publish(self.state_topic(), json.dumps(self.state), qos=1, retain=True)
        except Exception as exc:  # noqa: BLE001 - state must never crash the bridge
            logger.debug("Home Assistant bridge: state publish failed (%s)", type(exc).__name__)

    def _publish_to_catalog(self) -> None:
        """Lo stato che HA vede è lo stesso che il catalogo racconta, con nomi standard."""
        try:
            from core.device_catalog import get_catalog  # noqa: PLC0415

            values: dict[str, Any] = {}
            if "battery_level" in self.state:
                values["battery"] = self.state["battery_level"]
            # Il catalogo chiama ``status`` quello che il bridge chiama ``state``: senza questa
            # traduzione l'entita' vacuum del catalogo restava senza attivita'.
            if "state" in self.state:
                values["status"] = self.state["state"]
            if "fan_speed" in self.state:
                values["fan_speed"] = self.state["fan_speed"]
            if values:
                get_catalog().update_state(self.device.device_id, **values)
        except Exception:  # noqa: BLE001
            logger.debug("Home Assistant bridge: catalog update skipped", exc_info=True)

    # ── commands ─────────────────────────────────────────────────────────────────────────

    def handle_command(self, command: str) -> bool:
        """Send one HA vacuum command to the device. Unknown commands are refused, not guessed."""
        action = self.device.commands.get(command)
        if action is None:
            logger.warning(
                "Home Assistant bridge: command %r has no action mapped for this model; refusing",
                command,
            )
            return False
        return self.send_action(action.get("siid"), action.get("aiid"))

    def set_fan_speed(self, speed: str) -> bool:
        """Fan speed is a property write, not an action — only if the deployment mapped it."""
        write = self.device.commands.get("set_fan_speed")
        if write is None:
            logger.warning(
                "Home Assistant bridge: set_fan_speed is not mapped for this model; refusing"
            )
            return False
        return self.send_action(
            write.get("siid"), write.get("aiid"), [{"piid": write.get("piid"), "value": speed}]
        )

    def _envelope(self, method: str, params: Any, request_id: int) -> dict[str, Any]:
        """The envelope a device expects for a server-to-device call.

        Flat, *not* wrapped in ``data``: the ``data`` wrapper belongs to the device-to-cloud
        direction. A call in the wrong shape is not rejected — the device simply does not see a
        command at all, which is exactly what happened before this was found on the hardware.
        ``mid`` is a message counter kept apart from the request id, and ``from`` names the
        origin the firmware recognises.
        """
        did = _as_int(self.device.device_id)
        envelope: dict[str, Any] = {
            "mid": self._next_mid(),
            "did": did if did is not None else self.device.device_id,
            "id": request_id,
            "method": method,
            "params": params,
            "from": "userIot",
        }
        return envelope

    def read_properties(self, pairs: list[tuple[Any, Any]] | None = None) -> bool:
        """Ask the device for its current properties. A read: no actuator is touched."""
        if self._local is None:
            return False
        wanted = pairs or [
            (int(key.split(".")[0]), int(key.split(".")[1])) for key in self.device.state_properties
        ]
        if not wanted:
            return False
        request_id = self._next_request_id()
        did = _as_int(self.device.device_id)
        params = [
            {"siid": siid, "piid": piid, "did": did if did is not None else self.device.device_id}
            for siid, piid in wanted
        ]
        body = self._envelope("get_properties", params, request_id)
        reservation = self._reserve_capture("get_properties", request_id, body)
        accepted = False
        try:
            info = self._local.publish(self.device.control_topic, json.dumps(body), qos=1)
            accepted = _publish_accepted(info)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Home Assistant bridge: reading properties failed (%s)", type(exc).__name__
            )
            return False
        finally:
            self._finish_capture(reservation, accepted)
        if not accepted:
            logger.warning("Home Assistant bridge: property read was not accepted by the broker")
            return False
        logger.debug("Home Assistant bridge: read %s requested (id=%d)", wanted, request_id)
        return True

    def send_action(self, siid: Any, aiid: Any, params: list[dict[str, Any]] | None = None) -> bool:
        """Publish one `action` call on the device's control topic."""
        if self._local is None:
            return False
        if siid is None or aiid is None:
            return False
        request_id = self._next_request_id()
        body = self._envelope(
            "action", {"siid": siid, "aiid": aiid, "in": params or []}, request_id
        )
        reservation = self._reserve_capture("action", request_id, body)
        accepted = False
        try:
            info = self._local.publish(self.device.control_topic, json.dumps(body), qos=1)
            accepted = _publish_accepted(info)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Home Assistant bridge: sending action failed (%s)", type(exc).__name__)
            return False
        finally:
            self._finish_capture(reservation, accepted)
        if not accepted:
            logger.warning("Home Assistant bridge: action was not accepted by the broker")
            return False
        logger.info(
            "Home Assistant bridge: sent action siid=%s aiid=%s (id=%d) to %s",
            siid,
            aiid,
            request_id,
            self.device.control_topic,
        )
        return True


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _publish_accepted(info: Any) -> bool:
    """A publish is eligible for capture only when the broker did not refuse it."""
    rc = getattr(info, "rc", 0) if info is not None else 0
    rc = getattr(rc, "value", rc)
    return rc == 0


_STATE_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    # Order matters: "returning_to_charge" contains both "return" and "charg", and it is a
    # returning robot, not a docked one — the more specific intent has to win.
    (("return",), "returning"),
    (("pause",), "paused"),
    (("error", "fault"), "error"),
    (("clean", "sweep", "mop"), "cleaning"),
    (("charg", "dock", "sleep"), "docked"),
)


def _ha_vacuum_state(value: Any) -> str:
    """Map a vendor state onto the vocabulary HA understands; unknown stays idle."""
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in VACUUM_STATES:
            return lowered
        for keywords, state in _STATE_KEYWORDS:
            if any(word in lowered for word in keywords):
                return state
    return "idle"
