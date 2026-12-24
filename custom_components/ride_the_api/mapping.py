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


# ── clima ───────────────────────────────────────────────────────────────────────
# Le stesse parole del connettore Midea (MODE_NAMES) e di qualunque altro connettore che dichiari
# mode_control: se un connettore usa un nome diverso, si aggiunge qui e nient'altro.
HVAC_MODES: tuple[str, ...] = ("auto", "cool", "dry", "heat", "fan_only")

# Un condizionatore non va sotto i 16 ne' sopra i 30: fuori da li' l'utente sta sbagliando stanza.
MIN_TEMP = 16.0
MAX_TEMP = 30.0


def hvac_mode_for(state: dict[str, object]) -> str | None:
    """Il modo HVAC per lo stato del catalogo, o None se non lo conosciamo."""
    mode = state.get("mode")
    if not isinstance(mode, str):
        return None
    normalised = mode.strip().lower()
    return normalised if normalised in HVAC_MODES else None


def supported_hvac_modes(state: dict[str, object]) -> list[str]:
    modes = state.get("hvac_modes")
    if isinstance(modes, list):
        known = [str(mode).lower() for mode in modes]
        filtered = [mode for mode in known if mode in HVAC_MODES]
        if filtered:
            return filtered
    return list(HVAC_MODES)


FAN_MODES: tuple[str, ...] = ("auto", "low", "medium", "high")

SWING_MODES: tuple[str, ...] = ("off", "vertical", "horizontal", "both")


def supported_fan_modes(state: dict[str, object]) -> list[str]:
    """Le velocita' che il dispositivo dichiara, o quelle di un clima qualunque.

    Il catalogo le scrive in ``fan_modes`` (stessa convenzione di ``hvac_modes``);
    ``fan_speed_list`` e' il nome del bridge storico e resta come secondo tentativo.
    """
    return _declared_modes(state.get("fan_modes", state.get("fan_speed_list")), FAN_MODES)


def supported_swing_modes(state: dict[str, object]) -> list[str]:
    """Le modalita' di oscillazione dichiarate, o le quattro di sempre."""
    return _declared_modes(state.get("swing_modes"), SWING_MODES)


def _declared_modes(raw: object, fallback: tuple[str, ...]) -> list[str]:
    """La lista dichiarata, se c'e' ed e' utilizzabile; altrimenti il default."""
    if isinstance(raw, list):
        declared = [mode for mode in raw if isinstance(mode, str) and mode.strip()]
        if declared:
            return declared
    return list(fallback)


def _temperature(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def current_temperature(state: dict[str, object]) -> float | None:
    """La temperatura misurata, con i nomi del catalogo prima e quelli vecchi come fallback."""
    return _temperature(
        state.get("temp_current", state.get("indoor_temperature", state.get("current_temperature")))
    )


def target_temperature(state: dict[str, object]) -> float | None:
    raw = _temperature(
        state.get("temp_target", state.get("target_temperature", state.get("temperature")))
    )
    if raw is None:
        return None
    return max(MIN_TEMP, min(MAX_TEMP, raw))


def is_on(state: dict[str, object]) -> bool:
    """Acceso o spento: il catalogo scrive ``power``, la dataclass ``on_off``."""
    power = state.get("power", state.get("on_off"))
    return power is True


def vacuum_status(state: dict[str, object]) -> object:
    """Lo stato di un robot: il catalogo scrive ``status``, il bridge storico ``state``."""
    return state.get("status", state.get("state"))
