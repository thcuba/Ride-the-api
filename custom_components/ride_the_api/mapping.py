"""Pure translation between the catalog's vocabulary and Home Assistant's.

Deliberately free of Home Assistant imports so it can be tested without an HA install: if this
mapping is wrong, every entity is wrong, and that is not something to discover at runtime.
"""

from __future__ import annotations

# Il catalogo usa parole sue ("idle", "docked"); Home Assistant ha un enum chiuso. Qui si traduce,
# e uno stato sconosciuto diventa None invece di un'entita' che mente.
STATE_MAP: dict[str, str] = {
    "idle": "idle",
    "cleaning": "cleaning",
    "cleaning_room": "cleaning",
    "paused": "paused",
    "pause": "paused",
    "returning": "returning",
    "return_to_base": "returning",
    "docked": "docked",
    "charging": "docked",
    "charging_complete": "docked",
    "error": "error",
    "offline": "offline",
}

# I comandi che questa integrazione sa inviare, per capability. Sono le parole che gli handler del
# catalogo gia' usano: inventarne altre qui vorrebbe dire due vocabolari da tenere allineati.
COMMANDS_CLEANING: dict[str, str] = {
    "start": "start",
    "pause": "pause",
    "stop": "stop",
    "return_to_base": "return_to_base",
}

VACUUM_ACTIVITY: dict[str, str] = {
    "idle": "IDLE",
    "cleaning": "CLEANING",
    "paused": "PAUSED",
    "returning": "RETURNING",
    "docked": "DOCKED",
    "error": "ERROR",
    "offline": "IDLE",
}


def activity_for(state: object) -> str | None:
    """The Home Assistant activity for a catalog state, or None if we do not know it."""
    if not isinstance(state, str):
        return None
    normalised = STATE_MAP.get(state.strip().lower())
    if normalised is None:
        return None
    return VACUUM_ACTIVITY.get(normalised, "IDLE")


def battery_level(state: dict[str, object]) -> int | None:
    """Battery percentage, clamped to what Home Assistant accepts (0-100)."""
    raw = state.get("battery_level", state.get("battery"))
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return max(0, min(100, int(raw)))


def device_name(device: dict[str, object]) -> str:
    name = device.get("name")
    if isinstance(name, str) and name.strip():
        return name
    return str(device.get("device_id", "Device"))


def has_capability(device: dict[str, object], capability: str) -> bool:
    capabilities = device.get("capabilities")
    return isinstance(capabilities, list) and capability in capabilities
