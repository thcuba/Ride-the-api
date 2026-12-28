"""Devices that speak JSON calls over MQTT, described as data rather than as a family.

Many devices published their state and take their commands on their own MQTT broker with a JSON
envelope (a wrapper object, a method name, a ``siid``/``piid`` pair). What differs between families
is only data: the topic layout, where the call sits inside the envelope, which wire identifiers
mean which property, and which words an enum uses. All of that lives in the device configuration
and in the profile (``core/device_profile.py``); nothing here knows a vendor or a model.

The connector adds what the raw adapter mechanism did not have: the device becomes a catalog
entry with the capabilities its profile declares, its state is translated into canonical keys, its
commands go through the safety gate like every other device, and genuine request/reply exchanges
can be captured for learning. A new JSON-over-MQTT model is a profile file plus a config entry.

Three rules, the same ones the other native connectors follow:

* **a command that cannot be honoured says why** (``offline``, ``timeout``, ``not_supported``,
  ``refused``), never a bare ``False``;
* **a device that is not there must not stop the others** — a failure is recorded in the report;
* **the password is never logged**.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from adapters.base.models import DeviceCapability
from core.connectors.base import ConnectorBase, ConnectorExchange, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog
from core.entity_model import CANONICAL_STATE_KEYS
from core.jsonmqtt_codec import PLACEHOLDER, Envelope, TopicSchema

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.connectors.base import ConnectorExchangeRecorder
    from core.device_profile import DeviceProfile

logger = logging.getLogger(__name__)

# The schema of the JSON-over-MQTT wire format, as defaults. A family overrides whichever of
# these its broker actually uses; the names describe the mechanism, not any particular vendor.
DEFAULT_TOPIC_PATTERN = "/{channel}/{device_id}/{uid}/{model}/{region}/"
DEFAULT_COMMAND_TOPIC_PATTERN = "/{channel}/{device_id}/"
DEFAULT_STATE_CHANNELS: tuple[str, ...] = (
    "status",
    "props",
    "properties_changed",
    "event_occured",
    "event",
)
DEFAULT_GET_METHODS: tuple[str, ...] = ("get_properties", "get_prop", "get")
DEFAULT_SET_METHODS: tuple[str, ...] = ("set_properties", "set_prop", "set")
DEFAULT_ACTION_METHODS: tuple[str, ...] = ("action", "do_action")
# The generic words that mean "a job is running". A profile without cycles records none, and a
# family whose device uses other words overrides this list in its config.
DEFAULT_CYCLE_RUNNING: tuple[str, ...] = ("running", "busy", "active")

# How long a command waits for the device's reply. A device that is not answering is better
# reported as a timeout than waited on forever.
REPLY_TIMEOUT = 10.0

_IDENTIFIER_SEPARATOR = "."
_PAIR_RE = re.compile(r"^\d+\.\d+$")


def _format_identifier(service: Any, instance: Any) -> str:
    return f"{service}{_IDENTIFIER_SEPARATOR}{instance}"


def _split_identifier(identifier: str) -> tuple[int, int] | None:
    service, _, instance = identifier.partition(_IDENTIFIER_SEPARATOR)
    try:
        return int(service), int(instance)
    except ValueError:
        return None


@dataclass(frozen=True)
class PropertyMap:
    """Wire identifier to name translation, plus the enum vocabulary of those names.

    The same data the JSON-over-MQTT adapter exposes, kept local to the connector because the
    engine may not import from ``adapters`` beyond the shared base. ``properties`` maps
    ``"<siid>.<piid>"`` to a name, ``actions`` maps ``"<siid>.<aiid>"`` to an action name, and
    ``enums`` maps a name to ``{wire_value: meaning}``.
    """

    properties: dict[str, str] = field(default_factory=dict)
    actions: dict[str, str] = field(default_factory=dict)
    enums: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PropertyMap:
        """Build a map from an untrusted dict, ignoring malformed entries."""
        if not isinstance(data, dict):
            return cls()
        raw_props = data.get("properties") or {}
        raw_actions = data.get("actions") or {}
        raw_enums = data.get("enums") or {}
        return cls(
            properties={
                str(key): str(value) for key, value in raw_props.items() if isinstance(value, str)
            }
            if isinstance(raw_props, dict)
            else {},
            actions={
                str(key): str(value) for key, value in raw_actions.items() if isinstance(value, str)
            }
            if isinstance(raw_actions, dict)
            else {},
            enums={
                str(name): {str(k): str(v) for k, v in mapping.items()}
                for name, mapping in raw_enums.items()
                if isinstance(mapping, dict)
            }
            if isinstance(raw_enums, dict)
            else {},
        )

    @classmethod
    def load(cls, path: str | Path) -> PropertyMap:
        """Load a mapping file. A missing or broken file yields an empty map, never a crash."""
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls.from_dict(raw if isinstance(raw, dict) else None)

    def property_name(self, siid: Any, piid: Any) -> str | None:
        return self.properties.get(_format_identifier(siid, piid))

    def action_name(self, siid: Any, aiid: Any) -> str | None:
        return self.actions.get(_format_identifier(siid, aiid))

    def property_identifier(self, name: str) -> tuple[int, int] | None:
        for identifier, mapped in self.properties.items():
            if mapped == name:
                return _split_identifier(identifier)
        return None

    def action_identifier(self, name: str) -> tuple[int, int] | None:
        for identifier, mapped in self.actions.items():
            if mapped == name:
                return _split_identifier(identifier)
        return None

    def decode(self, name: str, value: Any) -> Any:
        """Turn a wire value into its meaning (``2`` → ``"cool"``) when the enum knows it."""
        table = self.enums.get(name)
        if not table:
            return value
        return table.get(str(value), value)

    def encode(self, name: str, value: Any) -> Any:
        """Turn a meaning back into its wire value, when the enum knows it."""
        table = self.enums.get(name)
        if not table:
            return value
        for wire, meaning in table.items():
            if meaning == value or wire == str(value):
                try:
                    return int(wire)
                except ValueError:
                    return wire
        return value

    def merge(self, other: PropertyMap) -> PropertyMap:
        """Overlay another map, letting a per-device file extend the inline one."""
        return PropertyMap(
            properties={**self.properties, **other.properties},
            actions={**self.actions, **other.actions},
            enums={**self.enums, **other.enums},
        )

    def describe(self) -> dict[str, int]:
        return {
            "properties": len(self.properties),
            "actions": len(self.actions),
            "enums": len(self.enums),
        }


@dataclass
class JsonMqttDeviceSpec:
    """One JSON-over-MQTT device: where its broker is, how its topics look, how it is mapped."""

    device_id: str
    host: str
    port: int = 1883
    name: str = ""
    model: str = ""
    vendor: str = ""
    username: str = ""
    password: str = ""
    ca_file: str = ""
    profile_id: str = ""
    poll_interval: int = 60
    topic_pattern: str = DEFAULT_TOPIC_PATTERN
    command_topic_pattern: str = DEFAULT_COMMAND_TOPIC_PATTERN
    command_topic: str = ""
    uid: str = ""
    region: str = ""
    state_channels: tuple[str, ...] = DEFAULT_STATE_CHANNELS
    get_methods: tuple[str, ...] = DEFAULT_GET_METHODS
    set_methods: tuple[str, ...] = DEFAULT_SET_METHODS
    action_methods: tuple[str, ...] = DEFAULT_ACTION_METHODS
    data_key: str | None = "data"
    method_key: str = "method"
    params_key: str = "params"
    id_key: str = "id"
    state_list_key: str = "properties_changed"
    result_key: str = "result"
    error_key: str = "error"
    code_key: str = "code"
    code_ok: int = 0
    code_error: int = -1
    mapping: dict[str, Any] = field(default_factory=dict)
    mapping_file: str = ""
    cycle_running: tuple[str, ...] = DEFAULT_CYCLE_RUNNING


@dataclass
class _Pending:
    """One request waiting for its reply, matched on the envelope's request id."""

    event: threading.Event = field(default_factory=threading.Event)
    payload: dict[str, Any] | None = None


class JsonMqttConnector(ConnectorBase):
    """Talks to one JSON-over-MQTT device and keeps the catalog in step with what it publishes."""

    kind = ConnectorKind.NATIVE

    def __init__(
        self,
        spec: JsonMqttDeviceSpec,
        profile: DeviceProfile | None = None,
        client_factory: Any = None,
    ) -> None:
        super().__init__("jsonmqtt", profile_id=spec.profile_id or (profile.id if profile else ""))
        self._spec = spec
        self._profile = profile
        self._client_factory = client_factory
        self._client: Any = None
        self._pending: dict[int, _Pending] = {}
        self._lock = threading.Lock()
        self._next_id = 1001
        self._state: dict[str, Any] = {}
        self._connected = threading.Event()
        self._cycle_started_at: float | None = None
        self._cycle_program = ""
        self._last_poll: float | None = None
        self._exchange_recorder: ConnectorExchangeRecorder | None = None
        self._codec = Envelope(
            data_key=spec.data_key or None,
            method_key=spec.method_key,
            params_key=spec.params_key,
            id_key=spec.id_key,
        )
        self._map = self._load_mapping()

    def _load_mapping(self) -> PropertyMap:
        mapping = PropertyMap.from_dict(self._spec.mapping)
        path = self._spec.mapping_file
        if not path:
            return mapping
        if not Path(path).is_file():
            logger.warning(
                "jsonmqtt %s: mapping file %s does not exist", self._spec.device_id, path
            )
            return mapping
        loaded = PropertyMap.load(path)
        if not loaded.properties and not loaded.actions and not loaded.enums:
            logger.warning(
                "jsonmqtt %s: mapping file %s could not be read", self._spec.device_id, path
            )
            return mapping
        return mapping.merge(loaded)

    def set_exchange_recorder(self, recorder: ConnectorExchangeRecorder | None) -> None:
        """Install a listener for genuine request/reply exchanges; ``None`` detaches it."""
        with self._lock:
            self._exchange_recorder = recorder

    # ── lifecycle ────────────────────────────────────────────────────────────────────────

    def _run(self) -> None:
        self._register()
        client = self._build_client()
        if client is None:
            return
        self._client = client
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        try:
            client.connect(self._spec.host, self._spec.port, keepalive=30)
            client.loop_start()
        except Exception as exc:  # noqa: BLE001 - a device that is off is not a crash
            self._last_error = f"could not connect to {self._spec.host}:{self._spec.port}: {exc}"
            logger.warning("jsonmqtt %s: %s", self._spec.device_id, self._last_error)
            return
        while not self._stop.wait(1.0):
            self._poll()

    def _cleanup(self) -> None:
        client = self._client
        self._client = None
        self._connected.clear()
        if client is None:
            return
        try:
            client.loop_stop()
            client.disconnect()
        except Exception:  # noqa: BLE001 - closing a dead socket is not an error worth raising
            logger.debug(
                "jsonmqtt %s: closing the client failed", self._spec.device_id, exc_info=True
            )

    def _build_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self._spec)
        try:
            import paho.mqtt.client as mqtt  # noqa: PLC0415 - optional dependency
        except ImportError:
            self._last_error = "paho-mqtt is not installed; install the 'mqtt' extra"
            logger.warning("jsonmqtt %s: %s", self._spec.device_id, self._last_error)
            return None
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"rta_{self._spec.device_id}",
            protocol=mqtt.MQTTv311,
        )
        if self._spec.username:
            client.username_pw_set(self._spec.username, self._spec.password or None)
        if self._spec.ca_file:
            client.tls_set(ca_certs=self._spec.ca_file, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        return client

    # ── topics ───────────────────────────────────────────────────────────────────────────

    def _format_values(self) -> dict[str, str]:
        values: dict[str, str] = {"device_id": self._spec.device_id}
        for key in ("uid", "model", "region"):
            value = getattr(self._spec, key)
            if value:
                values[key] = value
        return values

    def _subscription_filters(self) -> list[str]:
        """One filter per state channel, with the channel placeholder replaced or wildcarded."""
        pattern = self._spec.topic_pattern
        schema = TopicSchema(pattern)
        if not PLACEHOLDER.search(pattern):
            return [pattern]
        has_channel = any(name == "channel" for name in PLACEHOLDER.findall(pattern))
        channels = self._spec.state_channels if has_channel else ("",)
        filters: list[str] = []
        for channel in channels:
            values: dict[str, str] = self._format_values()
            if channel:
                values["channel"] = channel
            rendered = schema.format(**values)
            filter_topic = PLACEHOLDER.sub("+", rendered)
            if filter_topic not in filters:
                filters.append(filter_topic)
        return filters

    def _command_topic(self) -> str:
        if self._spec.command_topic:
            return self._spec.command_topic
        values = self._format_values()
        values["channel"] = "ctrl"
        return PLACEHOLDER.sub("+", TopicSchema(self._spec.command_topic_pattern).format(**values))

    # ── MQTT callbacks ───────────────────────────────────────────────────────────────────

    def _on_connect(
        self, _client: Any, _userdata: Any, _flags: Any, reason: Any, *_rest: Any
    ) -> None:
        code = getattr(reason, "value", reason)
        if code != 0:
            self._last_error = f"the broker refused the connection (code {code})"
            logger.warning("jsonmqtt %s: %s", self._spec.device_id, self._last_error)
            return
        self._connected.set()
        self._last_error = None
        client = self._client
        for filter_topic in self._subscription_filters():
            if client is not None:
                client.subscribe(filter_topic, qos=1)
        logger.info(
            "jsonmqtt %s: connected to %s:%s",
            self._spec.device_id,
            self._spec.host,
            self._spec.port,
        )
        # The first property refresh is left to the poller on the connector thread: a request
        # sent from inside this callback would wait for a reply on the very loop this blocks.

    def _on_disconnect(self, *_args: Any) -> None:
        self._connected.clear()
        get_catalog().set_available(self._spec.device_id, False)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        topic = getattr(message, "topic", "") or ""
        if topic:
            fields = TopicSchema(self._spec.topic_pattern).parse(topic)
            if fields is not None:
                seen = fields.get("device_id")
                if seen and seen != self._spec.device_id:
                    return
        try:
            payload = json.loads(message.payload.decode("utf-8", "replace"))
        except ValueError:
            logger.debug(
                "jsonmqtt %s: a payload that is not JSON was ignored", self._spec.device_id
            )
            return
        if not isinstance(payload, dict):
            return
        self._resolve(payload)
        self._absorb(payload)

    def _resolve(self, payload: dict[str, Any]) -> None:
        """Hand a reply to whoever is waiting for it, matched on the request id."""
        inner, request_id = self._codec.unwrap(payload)
        if request_id is None:
            request_id = payload.get(self._spec.id_key)
        if isinstance(request_id, bool) or not isinstance(request_id, int):
            return
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return
        pending.payload = payload
        pending.event.set()

    def _state_entries(self, inner: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The list of changed properties inside a push or a property reply, if any."""
        listed = inner.get(self._spec.state_list_key)
        if isinstance(listed, list):
            return [entry for entry in listed if isinstance(entry, dict)]
        for key in (self._spec.params_key, self._spec.result_key):
            listed = inner.get(key)
            if isinstance(listed, list):
                entries = [
                    entry
                    for entry in listed
                    if isinstance(entry, dict) and "siid" in entry and "piid" in entry
                ]
                if entries:
                    return entries
        return None

    def _absorb(self, payload: dict[str, Any]) -> None:  # noqa: C901
        """Take the state out of a push or a reply and put it in the catalog, canonically."""
        inner, _ = self._codec.unwrap(payload)
        if not inner:
            return
        method = self._codec.method(inner)
        entries = self._state_entries(inner)
        changed = False
        if entries is not None:
            for entry in entries:
                siid = entry.get("siid")
                piid = entry.get("piid")
                name = self._map.property_name(siid, piid)
                if name is None and siid is not None and piid is not None:
                    name = _format_identifier(siid, piid)
                if name is None or "value" not in entry:
                    continue
                self._state[name] = self._map.decode(name, entry.get("value"))
                changed = True
        elif method in self._spec.get_methods or not method or self._is_state_push(inner):
            source: dict[str, Any] = dict(inner)
            params = inner.get(self._spec.params_key)
            if isinstance(params, dict):
                source.update(params)
            skip = {
                self._spec.method_key,
                self._spec.id_key,
                self._spec.params_key,
                self._spec.result_key,
                self._spec.error_key,
            }
            for key, value in source.items():
                if key in skip or isinstance(value, dict | list):
                    continue
                name = key
                if _PAIR_RE.match(key):
                    service, _, instance = key.partition(_IDENTIFIER_SEPARATOR)
                    name = self._map.property_name(int(service), int(instance)) or key
                self._state[name] = self._map.decode(name, value)
                changed = True
        if changed:
            self._publish_state()

    def _is_state_push(self, inner: dict[str, Any]) -> bool:
        values = {str(channel).lower() for channel in self._spec.state_channels}
        return self._codec.method(inner).lower() in values

    # ── catalog ──────────────────────────────────────────────────────────────────────────

    def _register(self) -> None:
        catalog = get_catalog()
        capabilities = self._capabilities()
        default_name = " ".join(part for part in (self._spec.vendor, self._spec.device_id) if part)
        catalog.upsert(
            self._spec.device_id,
            name=self._spec.name or default_name,
            model=self._spec.model,
            vendor=self._spec.vendor,
            protocol=self._profile.protocol if self._profile is not None else "jsonmqtt",
            capabilities=capabilities,
            command_handler=self._handle_command,
            profile_id=self._spec.profile_id or (self._profile.id if self._profile else ""),
        )
        self._record(self._spec.device_id)

    def _capabilities(self) -> list[DeviceCapability]:
        if self._profile is not None:
            return list(self._profile.capabilities)
        return [DeviceCapability.GENERIC]

    def _publish_state(self) -> None:
        values = self._translate(self._state)
        if not values:
            return
        catalog = get_catalog()
        catalog.update_state(self._spec.device_id, **values)
        catalog.set_available(self._spec.device_id, self._connected.is_set())
        self._track_cycle(values)

    def _track_cycle(self, values: dict[str, Any]) -> None:
        """Notice a work cycle starting and finishing, and record it when it finishes."""
        spec = self._profile.cycles if self._profile is not None else None
        if spec is None:
            return
        outcome = str(values.get(spec.outcome_key) or "")
        if not outcome:
            return
        if outcome in self._spec.cycle_running:
            if self._cycle_started_at is None:
                self._cycle_started_at = time.time()
                self._cycle_program = str(values.get(spec.program_key) or "")
            return
        if self._cycle_started_at is None:
            return
        started_at = self._cycle_started_at
        program = self._cycle_program
        self._cycle_started_at = None
        self._cycle_program = ""
        energy = values.get(spec.energy_key) if spec.energy_key else None
        get_catalog().record_cycle(
            self._spec.device_id,
            started_at=started_at,
            program=program,
            outcome=outcome,
            energy=float(energy) if isinstance(energy, (int, float)) else None,
            event_kind=spec.event_kind,
        )

    def _translate(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Device vocabulary into canonical vocabulary, using the profile's map as authority.

        With a profile only the declared ``state_map`` pairs are published. Without one, the raw
        names that already are canonical keys are passed through.
        """
        mapping = (
            self._profile.state_map
            if self._profile is not None
            else {key: key for key in CANONICAL_STATE_KEYS}
        )
        values: dict[str, Any] = {}
        for canonical, source in mapping.items():
            if source in raw:
                values[canonical] = raw[source]
        return values

    # ── commands ─────────────────────────────────────────────────────────────────────────

    def _handle_command(  # noqa: PLR0911 - one return per outcome, and there are seven
        self, command: str, value: Any
    ) -> tuple[CommandOutcome, str]:
        if not self._connected.is_set():
            return CommandOutcome.OFFLINE, "the device is not connected"
        target = self._property_for(command)
        action = None if target is not None else self._action_for(command)
        if target is None and action is None:
            return CommandOutcome.NOT_SUPPORTED, f"{command} is not supported by this device"
        try:
            if target is not None:
                reply = self._set_property(target, value)
            elif action is not None:
                reply = self._request_action(action, value)
            else:  # pragma: no cover - guarded by the check above
                return CommandOutcome.NOT_SUPPORTED, f"{command} is not supported by this device"
        except TimeoutError:
            return CommandOutcome.TIMEOUT, f"the device did not answer {command}"
        except Exception as exc:  # noqa: BLE001 - a transport failure is local
            return CommandOutcome.ERROR, str(exc)
        code = self._result_code(reply)
        if code is None:
            return CommandOutcome.OK, "sent"
        if code != self._spec.code_ok:
            return CommandOutcome.REFUSED, f"the device refused {command} (code {code})"
        return CommandOutcome.OK, "sent"

    def _action_for(self, command: str) -> tuple[int, int] | None:
        if self._profile is not None:
            spec = self._profile.commands.get(command)
            if spec is None:
                return None
            return self._map.action_identifier(spec.handler or command)
        return self._map.action_identifier(command)

    def _property_for(self, command: str) -> tuple[int, int] | None:
        """Which ``siid``/``piid`` a command writes, when the profile says it is a property."""
        if self._profile is None:
            return None
        spec = self._profile.commands.get(command)
        if spec is None:
            return None
        parts = (spec.handler or "").split(":")
        if len(parts) != 3 or parts[0] != "set":  # noqa: PLR2004 - a three-part form
            return None
        try:
            return int(parts[1]), int(parts[2])
        except ValueError:
            return None

    def _first_method(self, methods: tuple[str, ...], fallback: str) -> str:
        return methods[0] if methods else fallback

    def _request_action(self, action: tuple[int, int], value: Any) -> dict[str, Any] | None:
        siid, aiid = action
        payload = self._envelope(
            self._first_method(self._spec.action_methods, "action"),
            {"siid": siid, "aiid": aiid, "in": _action_input(value)},
        )
        return self._send(payload)

    def _set_property(self, target: tuple[int, int], value: Any) -> dict[str, Any] | None:
        siid, piid = target
        name = self._map.property_name(siid, piid) or ""
        encoded = self._map.encode(name, value) if name else value
        payload = self._envelope(
            self._first_method(self._spec.set_methods, "set_properties"),
            [{"siid": siid, "piid": piid, "value": encoded}],
        )
        return self._send(payload)

    def _request_properties(self) -> None:
        if not self._spec.get_methods or not self._map.properties:
            return
        params: list[dict[str, int]] = []
        for identifier in self._map.properties:
            parsed = _split_identifier(identifier)
            if parsed is None:
                continue
            siid, piid = parsed
            params.append({"siid": siid, "piid": piid})
        if not params:
            return
        try:
            self._send(
                self._envelope(self._first_method(self._spec.get_methods, "get_properties"), params)
            )
        except Exception:  # noqa: BLE001 - a failed refresh is not a failed connection
            logger.debug(
                "jsonmqtt %s: the property refresh failed", self._spec.device_id, exc_info=True
            )

    def _envelope(self, method: str, params: Any) -> dict[str, Any]:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
        inner = {
            self._spec.id_key: request_id,
            self._spec.method_key: method,
            self._spec.params_key: params,
        }
        return self._codec.wrap(inner)

    def _request_id_of(self, payload: dict[str, Any]) -> Any:
        inner, request_id = self._codec.unwrap(payload)
        if request_id is None:
            request_id = payload.get(self._spec.id_key)
        return request_id

    def _send(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        client = self._client
        if client is None:
            raise ConnectionError("the client is not connected")
        request_id = self._request_id_of(payload)
        pending = _Pending()
        with self._lock:
            self._pending[request_id] = pending
        started = time.monotonic()
        reply: dict[str, Any] | None = None
        try:
            client.publish(self._command_topic(), json.dumps(payload), qos=1)
            if not pending.event.wait(REPLY_TIMEOUT):
                raise TimeoutError(f"no reply to request {request_id}")
            reply = pending.payload
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if reply is not None:
            self._record_exchange(payload, reply, max(0.0, (time.monotonic() - started) * 1000))
        return reply

    def _result_code(self, reply: dict[str, Any] | None) -> int | None:  # noqa: C901
        """The verdict code inside a reply, or ``None`` when the reply carries no verdict."""
        if not isinstance(reply, dict):
            return None
        inner, _ = self._codec.unwrap(reply)
        containers: list[dict[str, Any]] = [inner]
        if inner is not reply:
            containers.append(reply)
        for container in containers:
            result = container.get(self._spec.result_key)
            if isinstance(result, dict):
                code = result.get(self._spec.code_key)
                if isinstance(code, int) and not isinstance(code, bool):
                    return code
            if isinstance(result, list):
                for item in result:
                    if not isinstance(item, dict):
                        continue
                    code = item.get(self._spec.code_key)
                    if isinstance(code, int) and not isinstance(code, bool):
                        return code
            error = container.get(self._spec.error_key)
            if isinstance(error, dict):
                code = error.get(self._spec.code_key)
                if isinstance(code, int) and not isinstance(code, bool):
                    return code
            code = container.get(self._spec.code_key)
            if isinstance(code, int) and not isinstance(code, bool):
                return code
        return None

    def _record_exchange(
        self, payload: dict[str, Any], reply: dict[str, Any], latency_ms: float
    ) -> None:
        with self._lock:
            recorder = self._exchange_recorder
        if recorder is None:
            return
        try:
            # The callback gets its own copies: it must not be able to alter the command reply.
            request = copy.deepcopy(payload)
            response = copy.deepcopy(reply)
            inner, _ = self._codec.unwrap(request)
            exchange = ConnectorExchange(
                device_id=self._spec.device_id,
                vendor=self._spec.vendor,
                protocol=(self._profile.protocol if self._profile is not None else "jsonmqtt"),
                method=self._codec.method(inner),
                request=request,
                response=response,
                latency_ms=latency_ms,
                connector=self.name,
                name=self._spec.name,
                model=self._spec.model,
                response_code=self._result_code(response),
            )
            recorder(exchange)
        except Exception:  # noqa: BLE001 - learning capture must never break a command
            logger.warning("jsonmqtt %s: exchange capture failed", self._spec.device_id)

    def _poll(self) -> None:
        """Ask for a refresh when the device has gone quiet, so a missed push is not stale state."""
        if not self._connected.is_set():
            return
        now = time.monotonic()
        if self._last_poll is not None and now - self._last_poll < max(1, self._spec.poll_interval):
            return
        self._last_poll = now
        self._request_properties()


def _action_input(value: Any) -> list[dict[str, Any]]:
    """The action's ``in`` list. A command with no value sends an empty list, not ``null``."""
    if value is None:
        return []
    return [{"piid": 1, "value": value}]


class JsonMqttDeviceConfig(BaseModel):
    """One JSON-over-MQTT device, reachable on its broker."""

    device_id: str
    host: str
    port: int = 1883
    name: str = ""
    model: str = ""
    vendor: str = ""
    username: str = ""
    password: str = ""
    ca_file: str = ""
    profile_id: str = ""
    poll_interval: int = 60
    topic_pattern: str = DEFAULT_TOPIC_PATTERN
    command_topic_pattern: str = DEFAULT_COMMAND_TOPIC_PATTERN
    command_topic: str = ""
    uid: str = ""
    region: str = ""
    state_channels: list[str] = Field(default_factory=lambda: list(DEFAULT_STATE_CHANNELS))
    get_methods: list[str] = Field(default_factory=lambda: list(DEFAULT_GET_METHODS))
    set_methods: list[str] = Field(default_factory=lambda: list(DEFAULT_SET_METHODS))
    action_methods: list[str] = Field(default_factory=lambda: list(DEFAULT_ACTION_METHODS))
    data_key: str = "data"
    method_key: str = "method"
    params_key: str = "params"
    id_key: str = "id"
    state_list_key: str = "properties_changed"
    result_key: str = "result"
    error_key: str = "error"
    code_key: str = "code"
    code_ok: int = 0
    code_error: int = -1
    mapping: dict[str, Any] = Field(default_factory=dict)
    mapping_file: str = ""
    cycle_running: list[str] = Field(default_factory=lambda: list(DEFAULT_CYCLE_RUNNING))

    def to_spec(self) -> JsonMqttDeviceSpec:
        return JsonMqttDeviceSpec(
            device_id=self.device_id,
            host=self.host,
            port=int(self.port),
            name=self.name,
            model=self.model,
            vendor=self.vendor,
            username=self.username,
            password=self.password,
            ca_file=self.ca_file,
            profile_id=self.profile_id,
            poll_interval=int(self.poll_interval),
            topic_pattern=self.topic_pattern,
            command_topic_pattern=self.command_topic_pattern,
            command_topic=self.command_topic,
            uid=self.uid,
            region=self.region,
            state_channels=tuple(self.state_channels),
            get_methods=tuple(self.get_methods),
            set_methods=tuple(self.set_methods),
            action_methods=tuple(self.action_methods),
            data_key=self.data_key or None,
            method_key=self.method_key,
            params_key=self.params_key,
            id_key=self.id_key,
            state_list_key=self.state_list_key,
            result_key=self.result_key,
            error_key=self.error_key,
            code_key=self.code_key,
            code_ok=int(self.code_ok),
            code_error=int(self.code_error),
            mapping=dict(self.mapping),
            mapping_file=self.mapping_file,
            cycle_running=tuple(self.cycle_running),
        )


class JsonMqttConnectorConfig(BaseModel):
    """Devices that speak JSON calls over MQTT, spoken to directly on their own broker."""

    enabled: bool = False
    devices: list[JsonMqttDeviceConfig] = Field(default_factory=list)


@register_connector("jsonmqtt")
def _from_config(section: Any) -> list[JsonMqttConnector]:
    """Build one connector per device; ``section`` is the ``connectors.jsonmqtt`` block."""
    from core.config import MissingSecretError, resolve_env_reference  # noqa: PLC0415
    from core.device_profile import load_profiles  # noqa: PLC0415

    parsed = JsonMqttConnectorConfig.model_validate(section)
    if not parsed.enabled or not parsed.devices:
        return []
    profiles = {profile.id: profile for profile in load_profiles()[0]}
    built: list[JsonMqttConnector] = []
    for device in parsed.devices:
        try:
            password = str(resolve_env_reference(device.password or ""))
        except MissingSecretError as exc:
            # the message names the variable, never the value
            logger.warning("jsonmqtt %s skipped: %s", device.device_id, exc)
            continue
        spec = device.to_spec()
        spec.password = password
        built.append(JsonMqttConnector(spec, profile=profiles.get(device.profile_id)))
    return built


def specs_from_config(entries: Iterable[dict[str, Any]]) -> list[JsonMqttDeviceSpec]:
    """Build specs from plain dictionaries, for tests and for callers that have no pydantic."""
    return [JsonMqttDeviceConfig.model_validate(dict(entry)).to_spec() for entry in entries]
