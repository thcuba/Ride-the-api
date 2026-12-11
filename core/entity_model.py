"""
Capability-driven entity model.

This module is what makes Ride-the-API a hub rather than an HVAC proxy: it turns
a ``DeviceInfo`` + ``DeviceState`` pair into a list of platform-agnostic entity
descriptors, driven purely by the capabilities the adapter advertises.

There is deliberately no knowledge of any vendor or device type here. An adapter
that reports ``VACUUM`` gets a vacuum entity; one that reports
``TEMPERATURE_CONTROL`` gets a climate entity; one that reports nothing but
``GENERIC`` still gets a sensor exposing its raw attributes.

Consumers (the Home Assistant integration, the REST API, the MQTT discovery
publisher) all read the same descriptors, so adding a new device class only
requires an adapter -- never a change in the consumers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from adapters.base import DeviceCapability, DeviceInfo, DeviceState

# Platforms a consumer may be asked to provide. Consumers should ignore any
# platform they do not implement rather than failing.
SUPPORTED_PLATFORMS: tuple[str, ...] = (
    "climate",
    "vacuum",
    "cover",
    "light",
    "media_player",
    "lock",
    "camera",
    "fan",
    "switch",
    "button",
    "sensor",
    "binary_sensor",
    # Un fatto puntuale, non uno stato: "il ciclo e' finito" non si legge da un valore che
    # resta li'. Un consumatore che non la implementa la ignora, come per ogni altra.
    "event",
)

# Capabilities that collapse into a single composite entity.
_CLIMATE_CAPABILITIES = frozenset(
    {
        DeviceCapability.TEMPERATURE_CONTROL,
        DeviceCapability.MODE_CONTROL,
        DeviceCapability.FAN_SPEED_CONTROL,
        DeviceCapability.SWING_CONTROL,
        DeviceCapability.HUMIDITY_CONTROL,
        DeviceCapability.ZONE_CONTROL,
    }
)

_VACUUM_CAPABILITIES = frozenset(
    {
        DeviceCapability.VACUUM,
        DeviceCapability.MOP,
        DeviceCapability.DOCK_CONTROL,
    }
)

# Capabilities that map 1:1 onto a single-platform entity.
_SINGLE_PLATFORM_CAPABILITIES: dict[DeviceCapability, str] = {
    DeviceCapability.COVER_CONTROL: "cover",
    DeviceCapability.LIGHT_CONTROL: "light",
    DeviceCapability.MEDIA_CONTROL: "media_player",
    DeviceCapability.LOCK_CONTROL: "lock",
    DeviceCapability.CAMERA: "camera",
    DeviceCapability.SELF_CLEAN: "button",
    DeviceCapability.HEAT_RECOVERY: "switch",
    DeviceCapability.SCHEDULING: "switch",
}

# Il vocabolario canonico dello stato: le chiavi che un connettore scrive nel catalogo e che
# ``/api/ha/devices`` serve. Un adapter che parla ``DeviceState`` usa invece i campi della
# dataclass (``temp_actual``, ``on_off``): qui si accettano entrambi, ma il catalogo scrive queste.
# Un connettore nuovo che inventa un nome diverso rompe ogni consumatore in silenzio, quindi la
# lista e' anche il contratto da rispettare.
CANONICAL_STATE_KEYS: tuple[str, ...] = (
    "power",
    "temp_target",
    "temp_current",
    "temp_outdoor",
    "humidity",
    "power_watts",
    "energy",
    "mode",
    "fan_speed",
    "swing_mode",
    "battery",
    "status",
    "position",
    "brightness",
    "speed",
    "air_quality",
)

# Capabilities that become a read-only sensor, with its HA device_class and unit.
_SENSOR_CAPABILITIES: dict[DeviceCapability, tuple[str, str, str | None, str | None]] = {
    # Ogni voce e' (suffisso dell'entity_id, chiave di stato, device_class, unita').
    # Il suffisso resta leggibile ("indoor_temperature") mentre la chiave letta e' quella che il
    # catalogo scrive davvero ("temp_current"): rinominare l'uno per l'altro cambierebbe gli
    # entity_id gia' registrati in Home Assistant.
    DeviceCapability.BATTERY: ("battery", "battery", "battery", "%"),
    DeviceCapability.POWER_MONITORING: ("power", "power_watts", "power", "W"),
    DeviceCapability.ENERGY_REPORTING: ("energy", "energy", "energy", "kWh"),
    DeviceCapability.INDOOR_TEMP_SENSOR: (
        "indoor_temperature",
        "temp_current",
        "temperature",
        "°C",
    ),
    DeviceCapability.OUTDOOR_TEMP_SENSOR: (
        "outdoor_temperature",
        "temp_outdoor",
        "temperature",
        "°C",
    ),
    DeviceCapability.HUMIDITY_SENSOR: ("humidity", "humidity", "humidity", "%"),
    DeviceCapability.AIR_QUALITY_SENSOR: ("air_quality", "air_quality", "aqi", None),
    DeviceCapability.POSITION: ("position", "position", None, "%"),
}

# La chiave di stato che ogni piattaforma singola legge, nell'ordine in cui provarle.
_SINGLE_PLATFORM_STATE_KEYS: dict[str, tuple[str, ...]] = {
    "cover": ("position",),
    "light": ("power", "on_off"),
    "media_player": ("power", "on_off"),
    "lock": ("locked", "lock_state"),
    "camera": ("power", "on_off"),
    "switch": ("power", "on_off"),
}

# Platforms that can already express on/off, so no extra switch is needed.
_POWER_PLATFORMS = frozenset({"climate", "vacuum", "light", "cover", "switch", "media_player"})


@dataclass
class EntityDescriptor:
    """A single entity a consumer should expose for a device.

    ``command_map`` maps a consumer-facing action name (``turn_on``,
    ``set_temperature``, ``dock``, ...) to the ``CommandType`` value the hub
    accepts on ``POST /api/devices/{id}/command``. Consumers build the ``params``
    payload from their own action arguments.
    """

    entity_id: str
    platform: str
    name: str
    device_class: str | None = None
    unit: str | None = None
    state_attributes: dict[str, Any] = field(default_factory=dict)
    command_map: dict[str, str] = field(default_factory=dict)
    enabled_by_default: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "platform": self.platform,
            "name": self.name,
            "device_class": self.device_class,
            "unit": self.unit,
            "state_attributes": self.state_attributes,
            "command_map": self.command_map,
            "enabled_by_default": self.enabled_by_default,
        }


def _climate_commands(capabilities: set[DeviceCapability]) -> dict[str, str]:
    commands = {"turn_on": "turn_on", "turn_off": "turn_off"}
    if DeviceCapability.TEMPERATURE_CONTROL in capabilities:
        commands["set_temperature"] = "set_temperature"
    if DeviceCapability.MODE_CONTROL in capabilities:
        commands["set_hvac_mode"] = "set_mode"
    if DeviceCapability.FAN_SPEED_CONTROL in capabilities:
        commands["set_fan_mode"] = "set_fan_speed"
    if DeviceCapability.SWING_CONTROL in capabilities:
        commands["set_swing_mode"] = "set_swing"
    return commands


def _vacuum_commands(capabilities: set[DeviceCapability]) -> dict[str, str]:
    commands = {
        "start": "start",
        "stop": "stop",
        "pause": "pause",
        "return_to_base": "dock",
        "locate": "locate",
    }
    if DeviceCapability.MOP in capabilities:
        commands["set_mop_mode"] = "set_mode"
    return commands


def _state_value(state: DeviceState | None, key: str) -> Any:
    """Read a value from the generic attributes channel, then the climate fields."""
    if state is None:
        return None
    if key in state.attributes:
        return state.attributes[key]
    return getattr(state, key, None)


def _first_state_value(state: DeviceState | None, *keys: str) -> Any:
    """The first of ``keys`` the device actually reports.

    Serve a chi deve leggere il vocabolario del catalogo (``power``) e, se non c'e', quello della
    dataclass (``on_off``): un adapter puo' usare l'uno o l'altro, e nessuno dei due deve
    diventare un'entita' muta.
    """
    for key in keys:
        value = _state_value(state, key)
        if value is not None:
            return value
    return None


def _descriptor(
    info: DeviceInfo,
    suffix: str,
    platform: str,
    name: str,
    **fields: Any,
) -> EntityDescriptor:
    return EntityDescriptor(
        entity_id=f"{info.device_id}_{suffix}",
        platform=platform,
        name=name,
        **fields,
    )


def _climate_entity(
    info: DeviceInfo, state: DeviceState | None, capabilities: set[DeviceCapability]
) -> EntityDescriptor:
    return _descriptor(
        info,
        "climate",
        "climate",
        info.name or info.device_id,
        command_map=_climate_commands(capabilities),
        state_attributes={
            "current_temperature": _first_state_value(state, "temp_current", "temp_actual"),
            "target_temperature": _state_value(state, "temp_target"),
            "current_humidity": _state_value(state, "humidity"),
            "hvac_mode": _state_value(state, "mode"),
            "fan_mode": _state_value(state, "fan_speed"),
            "swing_mode": _state_value(state, "swing_mode"),
            "supported_modes": info.attributes.get("supported_modes"),
            "supported_fan_modes": info.attributes.get("supported_fan_modes"),
        },
    )


def _vacuum_entity(
    info: DeviceInfo, state: DeviceState | None, capabilities: set[DeviceCapability]
) -> EntityDescriptor:
    return _descriptor(
        info,
        "vacuum",
        "vacuum",
        info.name or info.device_id,
        command_map=_vacuum_commands(capabilities),
        state_attributes={
            "battery_level": _state_value(state, "battery"),
            "status": _first_state_value(state, "status", "state"),
            "fan_speed": _state_value(state, "fan_speed"),
        },
    )


def _single_platform_commands(capability: DeviceCapability, platform: str) -> dict[str, str]:
    if platform == "lock":
        return {"lock": "turn_on", "unlock": "turn_off"}
    if platform == "button":
        return {"press": capability.value}
    commands: dict[str, str] = {}
    if platform in {"cover", "light", "switch", "media_player"}:
        commands = {"turn_on": "turn_on", "turn_off": "turn_off"}
    if platform == "cover":
        commands["set_position"] = "set_position"
    if platform == "light":
        commands["set_brightness"] = "set_brightness"
    return commands


def _single_platform_entities(
    info: DeviceInfo, state: DeviceState | None, capabilities: set[DeviceCapability]
) -> list[EntityDescriptor]:
    base_name = info.name or info.device_id
    return [
        _descriptor(
            info,
            capability.value,
            platform,
            f"{base_name} {capability.value.replace('_', ' ')}",
            command_map=_single_platform_commands(capability, platform),
            state_attributes={
                "value": _first_state_value(
                    state, *_SINGLE_PLATFORM_STATE_KEYS.get(platform, (capability.value,))
                )
            },
        )
        for capability, platform in _SINGLE_PLATFORM_CAPABILITIES.items()
        if capability in capabilities
    ]


def _sensor_entities(
    info: DeviceInfo, state: DeviceState | None, capabilities: set[DeviceCapability]
) -> list[EntityDescriptor]:
    base_name = info.name or info.device_id
    return [
        _descriptor(
            info,
            suffix,
            "sensor",
            f"{base_name} {suffix.replace('_', ' ')}",
            device_class=device_class,
            unit=unit,
            state_attributes={"value": _state_value(state, state_key)},
        )
        for capability, (suffix, state_key, device_class, unit) in _SENSOR_CAPABILITIES.items()
        if capability in capabilities
    ]


def _event_entities(
    info: DeviceInfo, capabilities: set[DeviceCapability]
) -> list[EntityDescriptor]:
    """Un'entita' ``event`` per chi dichiara di saper finire un ciclo.

    Non ha ``command_map``: un evento si osserva, non si comanda. Il tipo dichiarato e' quello
    che il catalogo emette davvero (``cycle_done``), cosi' un consumatore sa cosa aspettarsi
    invece di indovinarlo.
    """
    if DeviceCapability.CYCLE_HISTORY not in capabilities:
        return []
    base_name = info.name or info.device_id
    return [
        _descriptor(
            info,
            "cycle",
            "event",
            f"{base_name} cycle",
            state_attributes={"event_types": ["cycle_done"]},
        )
    ]


def build_entities(
    info: DeviceInfo,
    state: DeviceState | None = None,
) -> list[EntityDescriptor]:
    """Build the entity descriptors for a device from its advertised capabilities."""
    capabilities = set(info.capabilities)
    entities: list[EntityDescriptor] = []

    # Composito: un solo clima per tutte le capability che lo compongono.
    if capabilities & _CLIMATE_CAPABILITIES:
        entities.append(_climate_entity(info, state, capabilities))

    # Composito: un solo aspirapolvere per pulizia, lavaggio e base.
    if capabilities & _VACUUM_CAPABILITIES:
        entities.append(_vacuum_entity(info, state, capabilities))

    # Capability che diventano una piattaforma sola, senza traduzione.
    entities.extend(_single_platform_entities(info, state, capabilities))

    # Letture, sempre in sola lettura.
    entities.extend(_sensor_entities(info, state, capabilities))

    # Fatti puntuali: un ciclo che finisce non e' uno stato che resta.
    entities.extend(_event_entities(info, capabilities))

    # Un dispositivo che sa solo accendersi merita comunque un'entita'.
    if (
        state is not None
        and state.on_off is not None
        and not any(e.platform in _POWER_PLATFORMS for e in entities)
    ):
        entities.append(
            _descriptor(
                info,
                "power",
                "switch",
                info.name or info.device_id,
                command_map={"turn_on": "turn_on", "turn_off": "turn_off"},
                state_attributes={"value": state.on_off},
            )
        )

    # Niente dichiarato: si espongono gli attributi grezzi, cosi' il dispositivo resta usabile.
    if not entities:
        entities.append(
            _descriptor(
                info,
                "state",
                "sensor",
                info.name or info.device_id,
                device_class=info.device_type or None,
                state_attributes=dict(state.attributes) if state else {},
            )
        )

    return entities


def entities_to_dicts(entities: list[EntityDescriptor]) -> list[dict[str, Any]]:
    """Serialize descriptors for the REST API."""
    return [e.to_dict() for e in entities]


# I campi che ``DeviceState`` conosce per nome: tutto il resto vive in ``attributes``.
# ``temp_current`` non e' qui di proposito: non e' un campo della dataclass, quindi resta in
# ``attributes`` e ``_state_value`` lo trova li' prima di guardare i campi nominati.
_CLIMATE_STATE_FIELDS: tuple[str, ...] = (
    "temp_target",
    "temp_actual",
    "temp_outdoor",
    "humidity",
    "power_watts",
    "mode",
    "fan_speed",
    "swing_mode",
    "on_off",
)


def _capability(value: Any) -> DeviceCapability | None:
    """A capability from whatever the catalog stored, or None if we do not know it."""
    if isinstance(value, DeviceCapability):
        return value
    try:
        return DeviceCapability(str(value))
    except ValueError:
        return None


def entities_for_catalog_device(device: dict[str, Any]) -> list[EntityDescriptor]:
    """Build the descriptors for one device as the catalog serves it.

    ``device`` is the dict from ``RegisteredDevice.to_dict()``: the catalog stores state flat,
    so the climate fields are lifted into their named slots and the whole dict stays available
    as ``attributes`` for everything else (battery, position, brightness, status).
    """
    raw_capabilities = device.get("capabilities")
    capabilities = [
        capability
        for capability in (
            _capability(item)
            for item in (raw_capabilities if isinstance(raw_capabilities, list) else [])
        )
        if capability is not None
    ]

    info = DeviceInfo(
        device_id=str(device.get("device_id", "")),
        vendor=str(device.get("vendor") or "unknown"),
        device_type=str(device.get("protocol") or "unknown"),
        model=device.get("model") or None,
        name=device.get("name") or None,
        capabilities=capabilities,
    )

    raw_state = device.get("state")
    state: DeviceState | None = None
    if isinstance(raw_state, dict) and raw_state:
        state = DeviceState(
            device_id=info.device_id,
            timestamp=datetime.now(UTC),
            attributes=dict(raw_state),
            **{key: raw_state[key] for key in _CLIMATE_STATE_FIELDS if key in raw_state},
        )

    return build_entities(info, state)
