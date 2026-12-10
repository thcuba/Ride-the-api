"""Climate entities, guidate dalle capability del catalogo.

Senza questa piattaforma i connettori dei condizionatori (Midea in LAN, o qualunque cosa arrivi
da Home Assistant) non avrebbero entita' corrispondenti: il catalogo dichiarerebbe mode_control e
nessuno potrebbe usarlo.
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
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CAP_FAN_SPEED, CAP_INDOOR_TEMP, CAP_MODE, CAP_TEMPERATURE, DOMAIN
from .coordinator import RideApiCoordinator, RideDevice
from .entity import RideEntity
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

CAPABILITIES = (CAP_MODE, CAP_TEMPERATURE)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: RideApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    def _add_new() -> None:
        new = [
            RideClimate(coordinator, device)
            for device_id, device in coordinator.data.items()
            if any(capability in device.capabilities for capability in CAPABILITIES)
            and device_id not in known
        ]
        if new:
            known.update(entity._device_id for entity in new)  # noqa: SLF001
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class RideClimate(RideEntity, ClimateEntity):
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_target_temperature_step = 1.0
    _attr_name = None

    def __init__(self, coordinator: RideApiCoordinator, device: RideDevice) -> None:
        super().__init__(coordinator, device)
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if CAP_TEMPERATURE in device.capabilities:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if CAP_FAN_SPEED in device.capabilities:
            features |= ClimateEntityFeature.FAN_MODE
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
        device = self._device
        if device is None or CAP_FAN_SPEED not in device.capabilities:
            return []
        speeds = self._state.get("fan_speed_list")
        if isinstance(speeds, list):
            return [str(speed) for speed in speeds]
        return ["auto", "low", "medium", "high"]

    async def _command(self, command: str, value: object | None = None) -> None:
        device = self._device
        if device is None:
            raise HomeAssistantError(f"{self.entity_id}: dispositivo non piu' nel catalogo")
        try:
            await self.coordinator.client.async_send_command(device.device_id, command, value)
        except Exception as exc:  # noqa: BLE001 - l'esito va detto, non inghiottito
            raise HomeAssistantError(f"{command} su {device.name}: {exc}") from exc
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._command("power_off")
            return
        if not is_on(self._state):
            await self._command("power_on")
        await self._command("set_mode", hvac_mode.value)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None and hvac_mode != self.hvac_mode:
            await self.async_set_hvac_mode(HVACMode(hvac_mode))
        if temperature is not None:
            await self._command("set_target_temperature", float(temperature))

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._command("set_fan_speed", fan_mode)

    async def async_turn_on(self) -> None:
        await self._command("power_on")

    async def async_turn_off(self) -> None:
        await self._command("power_off")
