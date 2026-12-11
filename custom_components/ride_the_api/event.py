"""Event platform for the Ride-the-API integration.

Un ciclo finito non e' un cambio di stato: lo stato torna a ``idle`` e il fatto — durata,
programma, energia — va perso se nessuno lo registra. Il hub lo registra e lo espone su
``/api/ha/events``; qui diventa un'entita' ``event``, che e' la piattaforma che Home Assistant ha
per "e' successo qualcosa".
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import RideTheApiCoordinator, RideTheApiDevice
from .entity import RideTheApiEntity

DEFAULT_EVENT_TYPES = ("cycle_done",)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up event entities from the hub's descriptors."""
    coordinator: RideTheApiCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        RideTheApiEvent(coordinator, device, descriptor)
        for device in coordinator.data.values()
        for descriptor in device.entities_for("event")
    ]
    async_add_entities(entities)


class RideTheApiEvent(RideTheApiEntity, EventEntity):
    """A punctual fact the hub reported, not a state to read."""

    def __init__(
        self,
        coordinator: RideTheApiCoordinator,
        device: RideTheApiDevice,
        descriptor: dict[str, Any],
    ) -> None:
        super().__init__(coordinator, device, descriptor)
        attributes = descriptor.get("state_attributes")
        declared = attributes.get("event_types") if isinstance(attributes, dict) else None
        self._attr_event_types = (
            tuple(str(item) for item in declared)
            if isinstance(declared, list)
            else DEFAULT_EVENT_TYPES
        )
        self._seen: set[tuple[str, Any]] = set()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self._async_handle_update))

    @callback
    def _async_handle_update(self) -> None:
        """Fire once per new event, never twice for the same one.

        Il coordinatore rilegge la lista a ogni polling: senza il confronto sull'identita'
        dell'evento, lo stesso ciclo verrebbe emesso ogni volta e un'automazione partirebbe
        ripetutamente per un fatto solo.
        """
        for event in self.coordinator.events_for(self._device_id, self._attr_event_types):
            key = (str(event.get("kind") or ""), event.get("timestamp"))
            if key in self._seen:
                continue
            self._seen.add(key)
            data = event.get("data")
            self._trigger_event(key[0], dict(data) if isinstance(data, dict) else {})
            self.async_write_ha_state()
