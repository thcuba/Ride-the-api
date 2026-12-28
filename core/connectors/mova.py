"""MOVA and Dreame robots, spoken to directly over their own MQTT broker.

A robot of this family keeps the broker name it learned when it was paired with the vendor app,
and it keeps talking to it. Point that name at us (``core/dns``) and the robot connects here,
publishes its state on ``/status/<DID>/...`` and takes commands on ``/ctrl/<DID>/``. No cloud, no
account, no polling: the robot pushes.

The protocol facts — topic shapes, the ``siid``/``piid``/``aiid`` tables, the envelope — are
JustAnotherPU's, from ``mova-local-ha`` (MIT), which is credited in ``THIRD_PARTY_NOTICES.md``.
What this module adds is the part that repository does not have: the robot's own vocabulary is
translated into the canonical one, so ``POST /api/ha/devices/<id>/command`` works for a robot the
same way it works for an air conditioner.

Three rules, all learned from the failure modes of the same family of code:

* **a command that cannot be honoured says why.** ``offline`` when the robot is not connected,
  ``timeout`` when it does not answer, ``not_supported`` when the profile has no such command.
  Never a bare ``False``.
* **a robot that is not there must not stop the others.** One broker per robot, one thread each,
  and a failure is recorded in :meth:`report` instead of raised out of a background thread.
* **the password is never logged.** The robot's per-device password is a credential like any
  other; it is used to connect and then forgotten.
"""

from __future__ import annotations

import copy
import json
import logging
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from adapters.base.models import DeviceCapability
from core.connectors.base import ConnectorBase, ConnectorExchange, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.connectors.base import ConnectorExchangeRecorder
    from core.device_profile import DeviceProfile

logger = logging.getLogger(__name__)

# The robot's own numbers, kept as data rather than as branches: this is the vendor's vocabulary,
# not our opinion. ``siid``/``piid`` for properties, ``siid``/``aiid`` for actions.
PROPERTIES: dict[str, tuple[int, int]] = {
    "state": (2, 1),
    "error": (2, 2),
    "battery_level": (3, 1),
    "charging_status": (3, 2),
    "status": (4, 1),
    "cleaning_time": (4, 2),
    "cleaned_area": (4, 3),
    "suction_level": (4, 4),
    "water_volume": (4, 5),
    "water_tank": (4, 6),
    "task_status": (4, 7),
    "cleaning_mode": (4, 23),
    "self_clean": (4, 34),
    "warn_status": (4, 35),
    "child_lock": (4, 27),
    "carpet_boost": (4, 12),
    "drying_time": (4, 40),
    "low_water_warning": (4, 41),
}

ACTIONS: dict[str, tuple[int, int]] = {
    "start": (2, 1),
    "pause": (2, 2),
    "charge": (3, 1),
    "start_custom": (4, 1),
    "stop": (4, 2),
    "clear_warning": (4, 3),
    "start_washing": (4, 4),
    "locate": (7, 1),
    "play_sound": (7, 2),
    "start_auto_empty": (15, 1),
}

# The robot's own words for what it is doing, mapped onto the canonical vocabulary. A value that
# is not here is passed through as-is: an unknown state is still information, and inventing a
# name for it would be worse than showing the vendor's.
STATE_NAMES: dict[int, str] = {
    1: "idle",
    2: "cleaning",
    3: "returning",
    4: "charging",
    5: "error",
    6: "paused",
    7: "docked",
    8: "mapping",
    9: "updating",
    10: "washing",
}

# Errors that mean "stop and tell someone", as opposed to a warning the robot clears itself.
WARNING_ERROR_CODES = frozenset(
    {9, 10, 20, 47, 51, 56, 68, 70, 71, 72, 75, 82, 85, 107, 114, 117, 121, 122, 123, 129, 213, 214}
)

# How long a command waits for the robot's reply. The reference implementation uses 8 s for its
# own calls and 15 s when relaying; 10 s is the middle, and a robot that is not answering is
# better reported as a timeout than waited on forever.
REPLY_TIMEOUT = 10.0

# The states that mean "a job is running". A cycle is open while the robot is in one of these and
# closed when it leaves them, which is what makes the history a list of jobs and not a list of
# state changes.
_CYCLE_RUNNING = frozenset({"cleaning", "mapping", "washing"})


@dataclass
class MovaRobotSpec:
    """One robot: where its broker is, and which device id it answers to."""

    device_id: str
    did: int
    host: str
    port: int = 19974
    name: str = ""
    model: str = ""
    vendor: str = "MOVA"
    username: str = ""
    password: str = ""
    ca_file: str = ""
    profile_id: str = ""
    poll_interval: int = 60


@dataclass
class _Pending:
    """One request waiting for its reply, matched on the envelope's top-level ``id``."""

    event: threading.Event = field(default_factory=threading.Event)
    payload: dict[str, Any] | None = None


class MovaConnector(ConnectorBase):
    """Talks to one robot's broker and keeps the catalog in step with what it publishes."""

    kind = ConnectorKind.NATIVE

    def __init__(
        self,
        spec: MovaRobotSpec,
        profile: DeviceProfile | None = None,
        client_factory: Any = None,
    ) -> None:
        super().__init__("mova", profile_id=spec.profile_id or (profile.id if profile else ""))
        self._spec = spec
        self._profile = profile
        self._client_factory = client_factory
        self._client: Any = None
        self._pending: dict[int, _Pending] = {}
        self._lock = threading.Lock()
        self._next_id = 1001
        self._next_mid = int(time.time()) % 100000
        self._state: dict[str, Any] = {}
        self._connected = threading.Event()
        self._cycle_started_at: float | None = None
        self._cycle_program = ""
        self._last_poll: float | None = None
        self._exchange_recorder: ConnectorExchangeRecorder | None = None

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
        except Exception as exc:  # noqa: BLE001 - a robot that is off is not a crash
            self._last_error = f"could not connect to {self._spec.host}:{self._spec.port}: {exc}"
            logger.warning("MOVA %s: %s", self._spec.device_id, self._last_error)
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
            logger.debug("MOVA %s: closing the client failed", self._spec.device_id, exc_info=True)

    def _build_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self._spec)
        try:
            import paho.mqtt.client as mqtt  # noqa: PLC0415 - optional dependency
        except ImportError:
            self._last_error = "paho-mqtt is not installed; install the 'mqtt' extra"
            logger.warning("MOVA %s: %s", self._spec.device_id, self._last_error)
            return None
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"rta_{self._spec.did}",
            protocol=mqtt.MQTTv311,
        )
        if self._spec.username:
            client.username_pw_set(self._spec.username, self._spec.password or None)
        if self._spec.ca_file:
            # The robot pins a private vendor root, so the chain it accepts is the user's to
            # supply. Without a CA file we do not verify: the robot is on the LAN, and refusing
            # to connect would be worse than connecting to the wrong robot.
            client.tls_set(ca_certs=self._spec.ca_file, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        return client

    # ── MQTT callbacks ───────────────────────────────────────────────────────────────────

    def _on_connect(
        self, _client: Any, _userdata: Any, _flags: Any, reason: Any, *_rest: Any
    ) -> None:
        code = getattr(reason, "value", reason)
        if code != 0:
            self._last_error = f"the broker refused the connection (code {code})"
            logger.warning("MOVA %s: %s", self._spec.device_id, self._last_error)
            return
        self._connected.set()
        self._last_error = None
        self._client.subscribe(f"/status/{self._spec.did}/#", qos=1)
        self._client.subscribe(f"/recv/{self._spec.did}/#", qos=1)
        logger.info(
            "MOVA %s: connected to %s:%s",
            self._spec.device_id,
            self._spec.host,
            self._spec.port,
        )
        self._request_properties()

    def _on_disconnect(self, *_args: Any) -> None:
        self._connected.clear()
        get_catalog().set_available(self._spec.device_id, False)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        try:
            payload = json.loads(message.payload.decode("utf-8", "replace"))
        except ValueError:
            logger.debug("MOVA %s: a payload that is not JSON was ignored", self._spec.device_id)
            return
        if not isinstance(payload, dict):
            return
        self._resolve(payload)
        self._absorb(payload)

    def _resolve(self, payload: dict[str, Any]) -> None:
        """Hand a reply to whoever is waiting for it, matched on the top-level ``id``."""
        request_id = payload.get("id")
        if not isinstance(request_id, int):
            return
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return
        pending.payload = payload
        pending.event.set()

    def _absorb(self, payload: dict[str, Any]) -> None:
        """Take the state out of a push and put it in the catalog, in canonical names."""
        data = payload.get("data")
        if not isinstance(data, dict):
            return
        if data.get("method") != "properties_changed":
            return
        changed = data.get("params")
        if not isinstance(changed, list):
            return
        for item in changed:
            if not isinstance(item, dict):
                continue
            name = _property_name(item.get("siid"), item.get("piid"))
            if name is None:
                continue
            self._state[name] = item.get("value")
        self._publish_state()

    # ── catalog ──────────────────────────────────────────────────────────────────────────

    def _register(self) -> None:
        catalog = get_catalog()
        capabilities = self._capabilities()
        catalog.upsert(
            self._spec.device_id,
            name=self._spec.name or f"{self._spec.vendor} {self._spec.did}",
            model=self._spec.model,
            vendor=self._spec.vendor,
            protocol="mova-mqtt",
            capabilities=capabilities,
            command_handler=self._handle_command,
            profile_id=self._spec.profile_id,
        )
        self._record(self._spec.device_id)

    def _capabilities(self) -> list[DeviceCapability]:
        if self._profile is not None:
            return list(self._profile.capabilities)
        return [
            DeviceCapability.VACUUM,
            DeviceCapability.MOP,
            DeviceCapability.DOCK_CONTROL,
            DeviceCapability.BATTERY_MONITORING,
            DeviceCapability.CLEANING_CONTROL,
            DeviceCapability.CYCLE_HISTORY,
        ]

    def _publish_state(self) -> None:
        values = self._translate(self._state)
        if not values:
            return
        catalog = get_catalog()
        catalog.update_state(self._spec.device_id, **values)
        catalog.set_available(self._spec.device_id, self._connected.is_set())
        self._track_cycle(values)

    def _track_cycle(self, values: dict[str, Any]) -> None:
        """Notice a work cycle starting and finishing, and record it when it finishes.

        The profile says which canonical keys carry the program and the outcome; without one
        nothing is recorded, because guessing which field means "done" is how a history fills
        with noise. A cycle that ends in an error is recorded too: the failures are the entries
        worth reading.
        """
        spec = self._profile.cycles if self._profile is not None else None
        if spec is None:
            return
        outcome = str(values.get(spec.outcome_key) or "")
        if not outcome:
            return
        if outcome in _CYCLE_RUNNING:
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
        """Robot vocabulary into canonical vocabulary, using the profile's map when there is one.

        The profile is the authority: it says which robot property becomes which canonical key.
        Without one, the built-in table is used, which is the same table the profile ships with.
        """
        mapping = self._profile.state_map if self._profile is not None else _DEFAULT_STATE_MAP
        values: dict[str, Any] = {}
        for canonical, source in mapping.items():
            if source not in raw:
                continue
            value = raw[source]
            if source == "state" and isinstance(value, int):
                value = STATE_NAMES.get(value, str(value))
            values[canonical] = value
        return values

    # ── commands ─────────────────────────────────────────────────────────────────────────

    def _handle_command(  # noqa: PLR0911 - one return per outcome, and there are seven
        self, command: str, value: Any
    ) -> tuple[CommandOutcome, str]:
        if not self._connected.is_set():
            return CommandOutcome.OFFLINE, "the robot is not connected"
        target = self._property_for(command)
        action = None if target is not None else self._action_for(command)
        if target is None and action is None:
            return CommandOutcome.NOT_SUPPORTED, f"{command} is not supported by this robot"
        try:
            if target is not None:
                reply = self._set_property(target, value)
            else:
                reply = self._request(action, value)  # type: ignore[arg-type]
        except TimeoutError:
            return CommandOutcome.TIMEOUT, f"the robot did not answer {command}"
        except Exception as exc:  # noqa: BLE001 - a transport failure is local
            return CommandOutcome.ERROR, str(exc)
        code = _result_code(reply)
        if code is None:
            return CommandOutcome.OK, "sent"
        if code != 0:
            return CommandOutcome.REFUSED, f"the robot refused {command} (code {code})"
        return CommandOutcome.OK, "sent"

    def _action_for(self, command: str) -> tuple[int, int] | None:
        """Which ``siid``/``aiid`` a canonical command means, per the profile or the table."""
        if self._profile is not None:
            spec = self._profile.commands.get(command)
            if spec is None:
                return None
            return ACTIONS.get(spec.handler or command)
        return ACTIONS.get(command)

    def _property_for(self, command: str) -> tuple[int, int] | None:
        """Which ``siid``/``piid`` a command writes, when the profile says it is a property.

        A profile handler of the form ``set:<siid>:<piid>`` means "this command is a value the
        robot stores", not an action it performs: ``set_mode`` and ``set_fan_speed`` are the
        obvious ones. Without a profile there is no such mapping, so nothing is guessed.
        """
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

    def _request(self, action: tuple[int, int], value: Any) -> dict[str, Any] | None:
        siid, aiid = action
        payload = self._envelope(
            "action",
            {"did": str(self._spec.did), "siid": siid, "aiid": aiid, "in": _action_input(value)},
        )
        return self._send(payload)

    def _set_property(self, target: tuple[int, int], value: Any) -> dict[str, Any] | None:
        siid, piid = target
        payload = self._envelope(
            "set_properties",
            [{"did": str(self._spec.did), "siid": siid, "piid": piid, "value": value}],
        )
        return self._send(payload)

    def _request_properties(self) -> None:
        params = [
            {"did": str(self._spec.did), "siid": siid, "piid": piid}
            for siid, piid in PROPERTIES.values()
        ]
        try:
            self._send(self._envelope("get_properties", params))
        except Exception:  # noqa: BLE001 - a failed refresh is not a failed connection
            logger.debug(
                "MOVA %s: the property refresh failed", self._spec.device_id, exc_info=True
            )

    def _envelope(self, method: str, params: Any) -> dict[str, Any]:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            self._next_mid += 1
            mid = self._next_mid
        return {
            "mid": mid,
            "did": str(self._spec.did),
            "id": request_id,
            "method": method,
            "from": "userIot",
            "params": params,
        }

    def _send(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        client = self._client
        if client is None:
            raise ConnectionError("the client is not connected")
        request_id = payload["id"]
        pending = _Pending()
        with self._lock:
            self._pending[request_id] = pending
        started = time.monotonic()
        try:
            client.publish(f"/ctrl/{self._spec.did}/", json.dumps(payload), qos=1)
            if not pending.event.wait(REPLY_TIMEOUT):
                raise TimeoutError(f"no reply to request {request_id}")
            reply = pending.payload
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if reply is not None:
            self._record_exchange(payload, reply, max(0.0, (time.monotonic() - started) * 1000))
        return reply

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
            exchange = ConnectorExchange(
                device_id=self._spec.device_id,
                vendor=self._spec.vendor or "MOVA",
                protocol="mova-mqtt",
                method=str(request.get("method") or ""),
                request=request,
                response=response,
                latency_ms=latency_ms,
                connector=self.name,
                name=self._spec.name,
                model=self._spec.model,
                response_code=_result_code(response),
            )
            recorder(exchange)
        except Exception:  # noqa: BLE001 - learning capture must never break a command
            logger.warning("MOVA %s: exchange capture failed", self._spec.device_id)

    def _poll(self) -> None:
        """Ask for a refresh when the robot has gone quiet, so a missed push is not stale state."""
        if not self._connected.is_set():
            return
        now = time.monotonic()
        # ``None`` means "never polled": the first refresh must not be suppressed by an interval
        # measured against a clock whose origin is arbitrary (monotonic() is uptime on Linux).
        if self._last_poll is not None and now - self._last_poll < max(1, self._spec.poll_interval):
            return
        self._last_poll = now
        self._request_properties()


def _action_input(value: Any) -> list[dict[str, Any]]:
    """The robot's ``in`` list. A command with no value sends an empty list, not ``null``."""
    if value is None:
        return []
    return [{"piid": 1, "value": value}]


def _result_code(reply: dict[str, Any] | None) -> int | None:
    """The ``code`` inside a reply, or ``None`` when the reply carries no verdict."""
    if not isinstance(reply, dict):
        return None
    data = reply.get("data")
    if not isinstance(data, dict):
        return None
    result = data.get("result")
    if isinstance(result, dict):
        code = result.get("code")
        return code if isinstance(code, int) else None
    if isinstance(result, list):
        for item in result:
            if isinstance(item, dict) and isinstance(item.get("code"), int):
                return int(item["code"])
    return None


def _property_name(siid: Any, piid: Any) -> str | None:
    """The robot's name for a property, from its ``siid``/``piid`` pair."""
    for name, (known_siid, known_piid) in PROPERTIES.items():
        if known_siid == siid and known_piid == piid:
            return name
    return None


# Which robot property becomes which canonical key, when no profile says otherwise. The same
# table the shipped profile declares, so a robot configured without a profile still works.
_DEFAULT_STATE_MAP: dict[str, str] = {
    "power": "state",
    "battery": "battery_level",
    "status": "status",
    "mode": "cleaning_mode",
    "energy": "cleaned_area",
}


class MovaRobotConfig(BaseModel):
    """One MOVA or Dreame robot, reachable on its own broker.

    ``did`` is the robot's device id as it puts it in its own topics; ``password`` is the
    per-device credential it was paired with, and is never logged. ``ca_file`` is the chain the
    robot accepts: the vendor pins a private root, so the chain is the user's to supply and this
    repository does not ship one.
    """

    device_id: str
    did: int
    host: str
    port: int = 19974
    name: str = ""
    model: str = ""
    vendor: str = "MOVA"
    username: str = ""
    password: str = ""
    ca_file: str = ""
    profile_id: str = ""
    poll_interval: int = 60


class MovaConnectorConfig(BaseModel):
    """Robots of the MOVA/Dreame family, spoken to directly over their own MQTT broker."""

    enabled: bool = False
    devices: list[MovaRobotConfig] = Field(default_factory=list)


@register_connector("mova")
def _from_config(section: Any) -> list[MovaConnector]:
    """Build one connector per configured robot; ``section`` is the ``connectors.mova`` block."""
    from core.config import MissingSecretError, resolve_env_reference  # noqa: PLC0415
    from core.device_profile import load_profiles  # noqa: PLC0415

    parsed = MovaConnectorConfig.model_validate(section)
    if not parsed.enabled or not parsed.devices:
        return []
    profiles = {profile.id: profile for profile in load_profiles()[0]}
    built: list[MovaConnector] = []
    for device in parsed.devices:
        try:
            password = str(resolve_env_reference(device.password or ""))
        except MissingSecretError as exc:
            # the message names the variable, never the value
            logger.warning("MOVA %s skipped: %s", device.device_id, exc)
            continue
        spec = MovaRobotSpec(
            device_id=device.device_id,
            did=int(device.did),
            host=device.host,
            port=int(device.port),
            name=device.name,
            model=device.model,
            vendor=device.vendor,
            username=device.username,
            password=password,
            ca_file=device.ca_file,
            profile_id=device.profile_id,
            poll_interval=int(device.poll_interval),
        )
        built.append(MovaConnector(spec, profile=profiles.get(device.profile_id)))
    return built


def specs_from_config(entries: Iterable[dict[str, Any]]) -> list[MovaRobotSpec]:
    """Build specs from plain dictionaries, for tests and for callers that have no pydantic."""
    return [
        MovaRobotSpec(
            device_id=str(entry["device_id"]),
            did=int(entry["did"]),
            host=str(entry["host"]),
            port=int(entry.get("port") or 19974),
            name=str(entry.get("name") or ""),
            model=str(entry.get("model") or ""),
            vendor=str(entry.get("vendor") or "MOVA"),
            username=str(entry.get("username") or ""),
            password=str(entry.get("password") or ""),
            ca_file=str(entry.get("ca_file") or ""),
            profile_id=str(entry.get("profile_id") or ""),
            poll_interval=int(entry.get("poll_interval") or 60),
        )
        for entry in entries
    ]
