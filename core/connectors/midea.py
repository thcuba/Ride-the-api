"""Midea appliances over the local network — ride-the-api as the client.

Midea "M-Smart" devices listen on UDP/TCP 6445 and speak an encrypted V3 protocol. Each unit needs
a per-device ``token`` and ``key``, obtained once from the Midea cloud (MSmartHome / NetHomePlus /
Meiju) — the cloud is not consulted again afterwards, which is the whole point.

The protocol is not reimplemented here: ``midea-local`` (MIT) does it, and it is the same library
Home Assistant's own ``midea`` integration uses. What this module adds is the part nobody else
does — turning the appliance's own vocabulary into the standard one in the catalog, so the same
``POST /api/ha/devices/<id>/command`` works for a Midea air conditioner and for the robot we host.

Two rules learned the hard way elsewhere in this project:

* a command that the device cannot honour must say *why* (``not_supported``, ``offline``,
  ``timeout``), never a bare ``False``;
* a device that is not reachable must not prevent the others from starting, and must not raise out
  of a background thread.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from adapters.base.models import DeviceCapability
from core.connectors.base import ConnectorBase, ConnectorKind
from core.connectors.registry import register_connector
from core.device_catalog import CommandOutcome, get_catalog

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

logger = logging.getLogger(__name__)

# Midea's own numbers, kept as data rather than as branches: these are the vendor's vocabulary,
# not our opinion.
MODE_NAMES: dict[int, str] = {1: "auto", 2: "cool", 3: "dry", 4: "heat", 5: "fan_only"}
MODE_VALUES: dict[str, int] = {name: value for value, name in MODE_NAMES.items()}
FAN_NAMES: dict[int, str] = {102: "auto", 20: "silent", 40: "low", 60: "medium", 80: "high"}
FAN_VALUES: dict[str, int] = {name: value for value, name in FAN_NAMES.items()}

# Attributes worth carrying into the catalog, with the standard name they take there.
STATE_ATTRIBUTES: dict[str, str] = {
    "power": "power",
    "target_temperature": "temp_target",
    "indoor_temperature": "temp_current",
    "outdoor_temperature": "temp_outdoor",
    "indoor_humidity": "humidity",
    "realtime_power": "power_watts",
}


@dataclass
class MideaDeviceSpec:
    """One appliance, with the credentials that let us talk to it without the cloud."""

    device_id: int
    ip: str
    token: str
    key: str
    name: str = ""
    port: int = 6445
    device_type: int = 0xAC  # AC by default: the common case
    protocol: int = 3
    model: str = ""
    subtype: int = 1
    customize: str = ""
    poll_interval: int = 30


class MideaConnector(ConnectorBase):
    """Talks to Midea appliances on the LAN and keeps the catalog in step."""

    kind = ConnectorKind.NATIVE

    def __init__(
        self,
        specs: Iterable[MideaDeviceSpec],
        device_factory: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__("midea")
        self._specs = list(specs)
        self._factory = device_factory
        self._appliances: dict[int, Any] = {}
        self._last_seen: dict[int, float] = {}

    # ── lifecycle ────────────────────────────────────────────────────────────────────────

    def _build(self, spec: MideaDeviceSpec) -> Any:
        if self._factory is not None:
            return self._factory(spec)
        from midealocal.const import ProtocolVersion  # noqa: PLC0415
        from midealocal.devices import device_selector  # noqa: PLC0415

        return device_selector(
            name=spec.name or f"Midea {spec.device_id}",
            device_id=spec.device_id,
            device_type=spec.device_type,
            ip_address=spec.ip,
            port=spec.port,
            token=spec.token,
            key=spec.key,
            device_protocol=ProtocolVersion(spec.protocol),
            model=spec.model,
            subtype=spec.subtype,
            customize=spec.customize,
        )

    def _run(self) -> None:
        for spec in self._specs:
            try:
                device = self._build(spec)
            except Exception:  # noqa: BLE001 - una libreria mancante non ferma gli altri
                logger.exception("Midea: could not build device %s", spec.device_id)
                continue
            if device is None:
                logger.warning("Midea: device type 0x%02X is not supported", spec.device_type)
                continue
            self._appliances[spec.device_id] = device
            self._register(spec, device)
            try:
                device.open()
                device.register_update(self._on_update)
                device.start()
                logger.info(
                    "Midea: %s (%s) collegato su %s:%s",
                    spec.name or spec.device_id,
                    spec.device_id,
                    spec.ip,
                    spec.port,
                )
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{spec.device_id}: {exc}"
                logger.exception("Midea: could not start device %s", spec.device_id)
        while not self._stop.wait(1.0):
            self._poll()

    def _cleanup(self) -> None:
        for device_id, device in self._appliances.items():
            try:
                device.close()
            except Exception:  # noqa: BLE001
                logger.debug("Midea: closing %s failed", device_id, exc_info=True)
        self._appliances.clear()

    # ── catalog ──────────────────────────────────────────────────────────────────────────

    def _register(self, spec: MideaDeviceSpec, device: Any) -> None:
        catalog = get_catalog()
        attributes = getattr(device, "attributes", {}) or {}
        capabilities = [
            DeviceCapability.MODE_CONTROL,
            DeviceCapability.TEMPERATURE_CONTROL,
            DeviceCapability.FAN_SPEED_CONTROL,
            DeviceCapability.INDOOR_TEMP_SENSOR,
        ]
        if "swing_vertical" in attributes or "swing_horizontal" in attributes:
            capabilities.append(DeviceCapability.SWING_CONTROL)
        if "realtime_power" in attributes:
            capabilities.append(DeviceCapability.POWER_MONITORING)
        catalog.upsert(
            self._device_key(spec),
            name=spec.name or f"Midea {spec.device_id}",
            model=spec.model,
            vendor="Midea",
            protocol="midea-lan",
            capabilities=capabilities,
            command_handler=lambda command, value, _id=spec.device_id: self._handle_command(
                _id, command, value
            ),
        )
        self._record(self._device_key(spec))
        self._push_state(spec, device)

    @staticmethod
    def _device_key(spec: MideaDeviceSpec) -> str:
        return f"midea-{spec.device_id}"

    def _push_state(self, spec: MideaDeviceSpec, device: Any) -> None:
        attributes = getattr(device, "attributes", {}) or {}
        values: dict[str, Any] = {}
        for source, target in STATE_ATTRIBUTES.items():
            if source in attributes and attributes[source] is not None:
                values[target] = attributes[source]
        if "mode" in attributes:
            values["mode"] = MODE_NAMES.get(attributes["mode"], str(attributes["mode"]))
        if "fan_speed" in attributes:
            values["fan_speed"] = FAN_NAMES.get(
                attributes["fan_speed"], str(attributes["fan_speed"])
            )
        if not values:
            return
        get_catalog().update_state(self._device_key(spec), **values)
        get_catalog().set_available(
            self._device_key(spec), bool(getattr(device, "available", True))
        )

    def _on_update(self, device_id: int, _status: Any = None) -> None:
        """Callback the library calls when a status frame arrives."""
        spec = next((item for item in self._specs if item.device_id == device_id), None)
        device = self._appliances.get(device_id)
        if spec is None or device is None:
            return
        self._last_seen[device_id] = time.time()
        try:
            self._push_state(spec, device)
        except Exception:  # noqa: BLE001
            logger.exception("Midea: could not publish state for %s", device_id)

    def _poll(self) -> None:
        """Ask for a refresh when a device has gone quiet for longer than its interval."""
        now = time.time()
        for spec in self._specs:
            device = self._appliances.get(spec.device_id)
            if device is None:
                continue
            if now - self._last_seen.get(spec.device_id, 0.0) < spec.poll_interval:
                continue
            try:
                device.refresh_status()
                self._last_seen[spec.device_id] = now
            except Exception:  # noqa: BLE001
                logger.debug("Midea: refresh of %s failed", spec.device_id, exc_info=True)

    # ── commands ─────────────────────────────────────────────────────────────────────────

    def _handle_command(
        self, device_id: int, command: str, value: Any
    ) -> tuple[CommandOutcome, str]:
        device = self._appliances.get(device_id)
        if device is None:
            return CommandOutcome.OFFLINE, "device not connected"
        if not getattr(device, "available", True):
            return CommandOutcome.OFFLINE, "device is not answering"
        try:
            changed = self._apply(device, command, value)
        except ValueError as exc:
            return CommandOutcome.NOT_SUPPORTED, str(exc)
        except Exception as exc:  # noqa: BLE001
            return CommandOutcome.ERROR, str(exc)
        if not changed:
            return CommandOutcome.NOT_SUPPORTED, f"{command} is not supported by this appliance"
        return CommandOutcome.OK, "sent"

    @staticmethod
    def _apply(device: Any, command: str, value: Any) -> bool:
        """Translate a standard command into the appliance's own attribute names."""
        handler = _COMMANDS.get(command)
        if handler is None:
            return False
        handler(device, value)
        return True


def _require_value(value: Any, command: str) -> Any:
    if value is None:
        raise ValueError(f"{command} needs a value")
    return value


def _temperature(device: Any, value: Any) -> None:
    device.set_attribute(target_temperature=float(_require_value(value, "set_target_temperature")))


def _mode(device: Any, value: Any) -> None:
    mode = MODE_VALUES.get(str(_require_value(value, "set_mode")).lower())
    if mode is None:
        raise ValueError(f"unknown mode {value!r}")
    device.set_attribute(mode=mode)


def _fan_speed(device: Any, value: Any) -> None:
    speed = FAN_VALUES.get(str(_require_value(value, "set_fan_speed")).lower())
    if speed is None:
        raise ValueError(f"unknown fan speed {value!r}")
    device.set_attribute(fan_speed=speed)


_COMMANDS: dict[str, Callable[[Any, Any], None]] = {
    "power_on": lambda device, _value: device.set_attribute(power=True),
    "power_off": lambda device, _value: device.set_attribute(power=False),
    "refresh": lambda device, _value: device.refresh_status(),
    "set_fan_speed": _fan_speed,
    "set_mode": _mode,
    "set_swing": lambda device, value: device.set_attribute(swing_vertical=bool(value)),
    "set_target_temperature": _temperature,
    # Gli alias che il modello di entita' usa davvero: ``_climate_commands`` mappa
    # ``set_temperature`` e ``turn_on``/``turn_off``, e senza queste voci un comando partito da
    # Home Assistant tornava NOT_SUPPORTED su ogni clima Midea.
    "set_temperature": _temperature,
    "turn_on": lambda device, _value: device.set_attribute(power=True),
    "turn_off": lambda device, _value: device.set_attribute(power=False),
}


class MideaDeviceConfig(BaseModel):
    """One Midea appliance on the LAN.

    ``token`` and ``key`` are per-device and come from the Midea cloud **once** (MSmartHome,
    NetHomePlus or Meiju); after that the cloud is not needed. Without them a V3 device answers
    nothing, so an empty pair is refused at startup rather than silently never working.
    """

    device_id: int
    ip: str
    token: str = ""
    key: str = ""
    name: str = ""
    port: int = 6445
    device_type: int = 0xAC
    protocol: int = 3
    model: str = ""
    subtype: int = 1
    customize: str = ""
    poll_interval: int = 30


class MideaConnectorConfig(BaseModel):
    """ride-the-api talks to Midea appliances directly, no cloud in the middle."""

    enabled: bool = False
    devices: list[MideaDeviceConfig] = Field(default_factory=list)


@register_connector("midea")
def _from_config(section: Any) -> MideaConnector | None:
    """Build from the ``connectors.midea`` section, skipping what cannot work.

    Un dispositivo senza ``token``/``key`` non risponde a niente su un V3, quindi viene saltato con
    il motivo nel log invece di essere registrato e mai funzionante.
    """
    parsed = MideaConnectorConfig.model_validate(section)
    if not parsed.enabled or not parsed.devices:
        return None
    from core.config import MissingSecretError, resolve_env_reference  # noqa: PLC0415

    specs = []
    for device in parsed.devices:
        if not device.token or not device.key:
            logger.warning(
                "Midea: %s senza token/key, saltato (un V3 non risponde senza)", device.device_id
            )
            continue
        try:
            token = str(resolve_env_reference(device.token))
            key = str(resolve_env_reference(device.key))
        except MissingSecretError as exc:
            # il messaggio nomina la variabile, mai il contenuto
            logger.warning("Midea: %s saltato: %s", device.device_id, exc)
            continue
        specs.append(
            MideaDeviceSpec(
                device_id=device.device_id,
                ip=device.ip,
                token=token,
                key=key,
                name=device.name,
                port=device.port,
                device_type=device.device_type,
                protocol=device.protocol,
                model=device.model,
                subtype=device.subtype,
                customize=device.customize,
                poll_interval=device.poll_interval,
            )
        )
    return MideaConnector(specs) if specs else None
