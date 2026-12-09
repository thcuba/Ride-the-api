"""Adapter for devices that speak JSON over MQTT.

A whole family of consumer devices (robots, purifiers, purifier-like appliances) talk the same
way: a TLS'd MQTT session to the vendor cloud, a topic that carries the device identity, and a
JSON envelope with a method name, a request id and params. Only the vocabulary differs — the
property and action identifiers, the topic layout, a few method names.

So this adapter carries the *mechanism* and none of the vocabulary: the vocabulary arrives as
config (topic pattern, method names, envelope keys) and as a mapping file (identifier → name).
Nothing here names a vendor, and adding a device family is a JSON file, not a patch.

What it does locally:

* recognises a device and its channel from the topic;
* unwraps the envelope and turns a call into a ``CommandType`` plus readable params;
* keeps the last known state per device from whatever the device publishes on its state
  channels, so a ``get_properties`` can be answered without the cloud;
* confirms writes and actions it understood, and refuses everything else with ``success=False``
  so the caller forwards it to the real cloud instead of inventing an answer.

The last point is deliberate: an adapter that answers a request it did not understand turns a
device into a liar. ``error`` names the reason, and the forward path stays available.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from adapters.base.adapter import ProtocolAdapter
from adapters.base.models import (
    Command,
    CommandResult,
    CommandType,
    DeviceInfo,
    DeviceState,
    InterceptedRequest,
    ProtocolType,
)
from adapters.jsonmqtt.codec import Envelope, TopicSchema
from adapters.jsonmqtt.mapping import PropertyMap

logger = logging.getLogger(__name__)

DEFAULT_TOPIC_PATTERN = "/{channel}/{device_id}/{uid}/{model}/{region}/"
DEFAULT_STATE_CHANNELS = ("status", "props", "properties_changed", "event_occured", "event")
DEFAULT_GET_METHODS = ("get_properties", "get_prop", "get")
DEFAULT_SET_METHODS = ("set_properties", "set_prop", "set")
DEFAULT_ACTION_METHODS = ("action", "do_action")
DEFAULT_STATE_LIST_KEY = "properties_changed"

# Property names whose meaning is stable enough to map onto a standard command. Anything else
# stays UNKNOWN: guessing a command type is how a proxy sends the wrong thing confidently.
PROPERTY_COMMANDS: dict[str, CommandType] = {
    "temperature": CommandType.SET_TEMPERATURE,
    "temp_target": CommandType.SET_TEMPERATURE,
    "target_temperature": CommandType.SET_TEMPERATURE,
    "mode": CommandType.SET_MODE,
    "fan_speed": CommandType.SET_FAN_SPEED,
    "swing": CommandType.SET_SWING,
    "swing_mode": CommandType.SET_SWING,
    "power": CommandType.TURN_ON,
    "on_off": CommandType.TURN_ON,
}

ACTION_COMMANDS: dict[str, CommandType] = {
    "start": CommandType.TURN_ON,
    "resume": CommandType.TURN_ON,
    "stop": CommandType.TURN_OFF,
    "pause": CommandType.TURN_OFF,
    "reboot": CommandType.REBOOT,
    "factory_reset": CommandType.FACTORY_RESET,
}

# Marks a state whose device has gone quiet for a while, so consumers can tell a real value
# from a remembered one.
STALE_AFTER_SECONDS = 900.0


class JSONMQTTAdapter(ProtocolAdapter):
    """Generic JSON-over-MQTT normalizer; the device vocabulary lives in config and mapping."""

    def __init__(self, vendor: str, config: dict[str, Any]) -> None:
        super().__init__(vendor, config)
        config = config or {}

        self.topic_schema = TopicSchema(config.get("topic_pattern") or DEFAULT_TOPIC_PATTERN)
        raw_result_pattern = config.get("result_topic_pattern")
        self.result_topic_pattern = TopicSchema(raw_result_pattern) if raw_result_pattern else None
        self.state_channels = tuple(
            str(channel).lower()
            for channel in (config.get("state_channels") or DEFAULT_STATE_CHANNELS)
        )
        self.envelope = Envelope(
            data_key=config.get("data_key", "data"),
            method_key=config.get("method_key") or "method",
            params_key=config.get("params_key") or "params",
            id_key=config.get("id_key") or "id",
        )
        self.get_methods = tuple(config.get("get_methods") or DEFAULT_GET_METHODS)
        self.set_methods = tuple(config.get("set_methods") or DEFAULT_SET_METHODS)
        self.action_methods = tuple(config.get("action_methods") or DEFAULT_ACTION_METHODS)
        self.state_list_key = config.get("state_list_key") or DEFAULT_STATE_LIST_KEY
        self.result_key = config.get("result_key") or "result"
        self.error_key = config.get("error_key") or "error"
        self.code_key = config.get("code_key") or "code"
        self.code_ok = int(config.get("code_ok", 0))
        self.code_error = int(config.get("code_error", -1))
        self.hostnames = [str(name) for name in (config.get("hostnames") or []) if name]
        self.device_type = config.get("device_type") or "appliance"

        self.mapping = PropertyMap.from_dict(config.get("mapping"))
        mapping_file = config.get("mapping_file")
        if mapping_file:
            loaded = PropertyMap.load(mapping_file)
            if loaded.properties or loaded.actions:
                self.mapping = self.mapping.merge(loaded)
            else:
                logger.warning(
                    "JSON-MQTT adapter %s: mapping_file %s empty or unreadable; "
                    "property names stay unresolved",
                    vendor,
                    mapping_file,
                )

        # Per-device last known state, keyed by property name.
        self._states: dict[str, dict[str, Any]] = {}
        # Per-device identity hints taken from the topic (model, uid...).
        self._identity: dict[str, dict[str, str]] = {}
        self._state_timestamps: dict[str, datetime] = {}

    # ── identity ────────────────────────────────────────────────────────────────────────

    @property
    def supported_protocols(self) -> list[ProtocolType]:
        return [ProtocolType.MQTT]

    @property
    def vendor_hostnames(self) -> list[str]:
        return list(self.hostnames)

    # ── request parsing ─────────────────────────────────────────────────────────────────

    async def parse_request(self, request: InterceptedRequest) -> InterceptedRequest:
        """Turn a published message into an intent, a device id and readable params."""
        request.parsed_params = {}
        fields = self.topic_schema.parse(request.topic or request.path)
        if fields is None:
            # Not our topic shape: leave the intent untouched so other logic can decide.
            return request

        device_id = fields.get("device_id") or request.device_id
        if device_id:
            request.device_id = device_id

        channel = (fields.get("channel") or "").lower()
        inner, request_id = self.envelope.unwrap(request.body)

        params: dict[str, Any] = {"channel": channel, "topic_fields": fields}
        if request_id is not None:
            params["request_id"] = request_id
        request.parsed_params = params

        if channel in self.state_channels:
            self._ingest_state(device_id, inner)
            request.parsed_intent = CommandType.GET_STATE
            return request

        method = self.envelope.method(inner)
        call_params = self.envelope.params(inner)

        if method in self.get_methods:
            request.parsed_intent = CommandType.GET_STATE
            wanted = self._read_property_refs(call_params)
            if wanted:
                request.parsed_params["properties"] = wanted
            return request

        if method in self.set_methods:
            values = self._read_property_values(call_params)
            request.parsed_params["values"] = values
            first = next(iter(values), None)
            request.parsed_intent = PROPERTY_COMMANDS.get(first or "", CommandType.UNKNOWN)
            return request

        if method in self.action_methods:
            action = self._read_action(call_params)
            request.parsed_params["action"] = action
            request.parsed_intent = ACTION_COMMANDS.get((action or "").lower(), CommandType.UNKNOWN)
            return request

        request.parsed_intent = CommandType.UNKNOWN
        return request

    # ── request handling ────────────────────────────────────────────────────────────────

    async def handle_request(self, request: InterceptedRequest) -> CommandResult:
        """Answer what is known locally; refuse the rest so the caller forwards it."""
        device_id = request.device_id
        intent = request.parsed_intent
        params = request.parsed_params or {}

        if intent is CommandType.GET_STATE:
            wanted = params.get("properties") or []
            values = self._current_values(device_id, wanted)
            if values is None:
                return self._forward_required("no state for this device yet")
            return CommandResult(
                success=True,
                response={"values": values, "request_id": params.get("request_id")},
            )

        if "values" in params:
            values = params["values"] or {}
            if not values:
                return self._forward_required("write without values")
            self._states.setdefault(device_id, {}).update(values)
            self._state_timestamps[device_id] = datetime.now(UTC)
            return CommandResult(
                success=True,
                response={"values": values, "request_id": params.get("request_id")},
            )

        if params.get("action"):
            return CommandResult(
                success=True,
                response={
                    "action": params["action"],
                    "request_id": params.get("request_id"),
                },
            )

        return self._forward_required(f"unhandled intent {intent}")

    @staticmethod
    def _forward_required(reason: str) -> CommandResult:
        return CommandResult(
            success=False,
            error=f"not handled locally ({reason}); forward to cloud",
            forwarded=False,
        )

    # ── responses ───────────────────────────────────────────────────────────────────────

    async def build_response(
        self, request: InterceptedRequest, result: CommandResult
    ) -> dict[str, Any]:
        """Build the reply body the device expects, in its own envelope."""
        params = request.parsed_params or {}
        request_id = params.get("request_id")
        body: dict[str, Any] = {}
        if request_id is not None:
            body[self.envelope.id_key] = request_id

        if result.success:
            response = result.response or {}
            values = response.get("values")
            body[self.result_key] = (
                self._wire_items(values) if isinstance(values, dict) else response
            )
            body[self.code_key] = self.code_ok
        else:
            body[self.error_key] = {
                "code": self.code_error,
                "message": result.error or "unsupported",
            }
            body[self.code_key] = self.code_error
        return self.envelope.wrap(body)

    def result_topic(self, request: InterceptedRequest) -> str | None:
        """Where the reply goes, when the deployment configured a result topic."""
        if self.result_topic_pattern is None:
            return None
        fields = dict((request.parsed_params or {}).get("topic_fields") or {})
        fields["channel"] = fields.get("channel") or "result"
        return self.result_topic_pattern.format(**fields)

    # ── state and info ──────────────────────────────────────────────────────────────────

    async def get_device_state(self, device_id: str) -> DeviceState | None:
        state = self._states.get(device_id)
        if state is None:
            return None
        seen = self._state_timestamps.get(device_id)
        quality = "good"
        if seen is not None:
            age = (datetime.now(UTC) - seen).total_seconds()
            if age > STALE_AFTER_SECONDS:
                quality = "stale"
        return DeviceState(
            device_id=device_id,
            timestamp=seen or datetime.now(UTC),
            vendor_data=dict(state),
            source="device",
            quality=quality,
        )

    async def get_device_info(self, device_id: str) -> DeviceInfo | None:
        identity = self._identity.get(device_id)
        if identity is None and device_id not in self._states:
            return None
        identity = identity or {}
        return DeviceInfo(
            device_id=device_id,
            vendor=self.vendor,
            device_type=self.device_type,
            model=identity.get("model"),
            vendor_data=dict(identity),
        )

    async def send_command(self, device_id: str, command: Command) -> CommandResult:
        """This adapter has no transport of its own; it reports why instead of pretending."""
        return CommandResult(
            success=False,
            error=(
                "JSON-MQTT adapter has no transport bound: publish through the MQTT server "
                "plugin, which owns the broker connection"
            ),
            response={
                "device_id": device_id,
                "command": command.command_type.value,
                "params": command.params,
            },
        )

    async def forward_to_cloud(self, request: InterceptedRequest) -> CommandResult:
        """Delegated to ``core.cloud_forward``: this adapter holds no cloud credentials."""
        return CommandResult(
            success=False,
            forwarded=False,
            error=(
                "forwarding is handled by core.cloud_forward, not by the adapter "
                f"(request for {request.device_id or 'unknown device'})"
            ),
        )

    # ── internals ───────────────────────────────────────────────────────────────────────

    def _ingest_state(self, device_id: str, inner: dict[str, Any]) -> None:
        """Record what a state channel reported, resolving identifiers to names."""
        if not inner:
            return
        state = self._states.setdefault(device_id, {})
        entries = inner.get(self.state_list_key)
        if isinstance(entries, list):
            self._ingest_entries(state, entries)
        else:
            self._ingest_mapping(state, inner)
        self._state_timestamps[device_id] = datetime.now(UTC)
        self._remember_identity(device_id, inner)

    def _ingest_entries(self, state: dict[str, Any], entries: list[Any]) -> None:
        """``properties_changed``: a list of ``{siid, piid, value}`` items."""
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = self._name_for(entry)
            if name is not None:
                state[name] = self.mapping.decode(name, entry.get("value"))

    def _ingest_mapping(self, state: dict[str, Any], inner: dict[str, Any]) -> None:
        """A flat mapping: either ``"siid.piid"`` keys or plain names."""
        for key, value in inner.items():
            if key in {self.envelope.method_key, self.envelope.id_key}:
                continue
            name = key
            service, separator, instance = str(key).partition(".")
            if separator and service.isdigit() and instance.isdigit():
                name = self.mapping.property_name(service, instance) or key
            state[name] = self.mapping.decode(name, value)

    def _remember_identity(self, device_id: str, inner: dict[str, Any]) -> None:
        fields = self._identity.setdefault(device_id, {})
        for key in ("model", "uid", "region"):
            value = inner.get(key)
            if isinstance(value, str) and value:
                fields[key] = value

    def _name_for(self, entry: dict[str, Any]) -> str | None:
        """Resolve an identifier item to a name, falling back to ``"siid.piid"``."""
        name = self.mapping.property_name(entry.get("siid"), entry.get("piid"))
        if name is not None:
            return name
        siid, piid = entry.get("siid"), entry.get("piid")
        if siid is None or piid is None:
            return None
        return f"{siid}.{piid}"

    def _read_property_refs(self, params: Any) -> list[str]:
        """``[{siid, piid}]`` → readable names, keeping unknown pairs as "siid.piid"."""
        refs: list[str] = []
        if not isinstance(params, list):
            return refs
        for entry in params:
            if not isinstance(entry, dict):
                continue
            name = self._name_for(entry)
            if name is not None:
                refs.append(name)
        return refs

    def _read_property_values(self, params: Any) -> dict[str, Any]:
        """``[{siid, piid, value}]`` or a plain dict → ``{name: value}``."""
        values: dict[str, Any] = {}
        if isinstance(params, dict):
            for key, value in params.items():
                name = self.mapping.property_name(*key.split(".", 1)) if "." in str(key) else key
                values[name or key] = value
            return values
        if not isinstance(params, list):
            return values
        for entry in params:
            if not isinstance(entry, dict):
                continue
            name = self._name_for(entry)
            if name is not None:
                values[name] = self.mapping.decode(name, entry.get("value"))
        return values

    def _read_action(self, params: Any) -> str | None:
        if isinstance(params, dict):
            name = self.mapping.action_name(params.get("siid"), params.get("aiid"))
            if name:
                return name
            entry = params.get("action")
            return entry if isinstance(entry, str) else None
        if isinstance(params, list) and params and isinstance(params[0], dict):
            first = params[0]
            name = self.mapping.action_name(first.get("siid"), first.get("aiid"))
            if name:
                return name
            entry = first.get("action")
            return entry if isinstance(entry, str) else None
        return None

    def _current_values(self, device_id: str, wanted: list[str]) -> dict[str, Any] | None:
        """The known values for the requested names, or everything when nothing is asked."""
        state = self._states.get(device_id)
        if state is None:
            return None
        if not wanted:
            return dict(state)
        return {name: state[name] for name in wanted if name in state}

    def _wire_items(self, values: dict[str, Any]) -> list[dict[str, Any]]:
        """Render ``{name: value}`` back into the wire's array of identifier items."""
        items: list[dict[str, Any]] = []
        for name, value in values.items():
            identifier = self.mapping.property_identifier(name)
            if identifier is None:
                service, _, instance = str(name).partition(".")
                if service.isdigit() and instance.isdigit():
                    identifier = (int(service), int(instance))
            if identifier is None:
                continue
            siid, piid = identifier
            items.append(
                {
                    "siid": siid,
                    "piid": piid,
                    "value": self.mapping.encode(name, value),
                    "code": self.code_ok,
                }
            )
        return items
