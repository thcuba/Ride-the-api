"""Climate entities, guidate dalle capability del catalogo.

Senza questa piattaforma i connettori dei condizionatori (Midea in LAN, o qualunque cosa arrivi
da Home Assistant) non avrebbero entita' corrispondenti: il catalogo dichiarerebbe mode_control e
nessuno potrebbe usarlo.

Il hub dice gia' che questo dispositivo merita un clima; qui resta solo la traduzione del
vocabolario (``mapping.py``), che e' l'unica cosa che Home Assistant non puo' dedurre da solo.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import RideTheApiCoordinator
from .entity import RideTheApiEntity
from .mapping import (
    MAX_TEMP,
    MIN_TEMP,
    current_temperature,
    hvac_mode_for,
    is_on,
    supported_hvac_modes,
    target_temperature,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiClimate(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("climate")
    ]
    async_add_entities(entities)


class RideTheApiClimate(RideTheApiEntity, ClimateEntity):
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_target_temperature_step = 1.0

    def __init__(self, coordinator, device, descriptor) -> None:
        super().__init__(coordinator, device, descriptor)
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if "set_temperature" in self.command_map:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if "set_fan_mode" in self.command_map:
            features |= ClimateEntityFeature.FAN_MODE
        if "set_swing_mode" in self.command_map:
            features |= ClimateEntityFeature.SWING_MODE
        self._attr_supported_features = features

    @property
    def _state(self) -> dict[str, Any]:
        device = self._device
        return dict(device.state) if device is not None else {}

    @property
    def hvac_mode(self) -> HVACMode | None:
        state = self._state
        if not is_on(state):
            return HVACMode.OFF
        mode = hvac_mode_for(state)
        return getattr(HVACMode, mode.upper()) if mode else None

    @property
    def hvac_modes(self) -> list[HVACMode]:
        modes = [HVACMode.OFF]
        for mode in supported_hvac_modes(self._state):
            candidate = getattr(HVACMode, mode.upper(), None)
            if candidate is not None:
                modes.append(candidate)
        return modes

    @property
    def current_temperature(self) -> float | None:
        return current_temperature(self._state)

    @property
    def target_temperature(self) -> float | None:
        return target_temperature(self._state)

    @property
    def fan_mode(self) -> str | None:
        speed = self._state.get("fan_speed")
        return str(speed) if speed is not None else None

    @property
    def fan_modes(self) -> list[str]:
        if "set_fan_mode" not in self.command_map:
            return []
        speeds = self._state.get("fan_speed_list")
        if isinstance(speeds, list):
            return [str(speed) for speed in speeds]
        return ["auto", "low", "medium", "high"]

    @property
    def swing_mode(self) -> str | None:
        swing = self._state.get("swing_mode")
        return str(swing) if swing is not None else None

    @property
    def swing_modes(self) -> list[str]:
        if "set_swing_mode" not in self.command_map:
            return []
        modes = self._state.get("swing_mode_list") or self._state.get("swing_modes")
        if isinstance(modes, list):
            return [str(mode) for mode in modes]
        return ["off", "vertical", "horizontal", "both"]

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_send("turn_off")
            return
        if not is_on(self._state):
            await self.async_send("turn_on")
        await self.async_send("set_hvac_mode", {"mode": hvac_mode.value})

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None and hvac_mode != self.hvac_mode:
            await self.async_set_hvac_mode(HVACMode(hvac_mode))
        if temperature is not None:
            await self.async_send("set_temperature", {"temperature": float(temperature)})

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.async_send("set_fan_mode", {"fan_mode": fan_mode})

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.async_send("set_swing_mode", {"swing_mode": swing_mode})

    async def async_turn_on(self) -> None:
        await self.async_send("turn_on")

    async def async_turn_off(self) -> None:
        await self.async_send("turn_off")
