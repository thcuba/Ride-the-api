"""Shared entity plumbing.

Every entity here is one descriptor the hub handed out. The descriptor says which platform it
belongs to, which commands it accepts and where its value lives; this base class turns that into
the three things Home Assistant actually calls: a state, a command, and a device page.
"""

from __future__ import annotations

from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import RideTheApiCoordinator, RideTheApiDevice


class RideTheApiEntity(CoordinatorEntity[RideTheApiCoordinator]):
    """An entity whose device is one row of the catalog."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: RideTheApiCoordinator,
        device: RideTheApiDevice,
        descriptor: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        self._descriptor = descriptor
        self._attr_unique_id = str(descriptor.get("entity_id") or device.device_id)
        self._attr_name = descriptor.get("name") or None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.device_id)},
            name=device.name,
            manufacturer="ride-the-api",
            model=device.protocol or None,
            configuration_url=coordinator.client.base_url,
        )

    @property
    def _device(self) -> RideTheApiDevice | None:
        return self.coordinator.data.get(self._device_id)

    @property
    def command_map(self) -> dict[str, str]:
        """Consumer action name -> the command the hub accepts."""
        commands = self._descriptor.get("command_map")
        return dict(commands) if isinstance(commands, dict) else {}

    @property
    def available(self) -> bool:
        device = self._device
        return super().available and device is not None and device.available

    async def async_send(self, action: str, params: dict[str, Any] | None = None) -> None:
        """Send one action, or say why it could not be sent."""
        device = self._device
        if device is None:
            raise HomeAssistantError(f"{self.entity_id}: dispositivo non piu' nel catalogo")
        command = self.command_map.get(action, action)
        try:
            await self.coordinator.async_send_command(device.device_id, command, params)
        except Exception as exc:  # noqa: BLE001 - l'esito va detto, non inghiottito
            raise HomeAssistantError(f"{command} su {device.name}: {exc}") from exc
        await self.coordinator.async_request_refresh()
