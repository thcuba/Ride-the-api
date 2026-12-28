"""Profile-driven onboarding: a reviewed profile becomes a usable device.

One pipeline, no vendor branches: the catalog registers the device and its declared safety rule,
the entity model derives Home Assistant entities from the capabilities, and MQTT discovery
payloads are built from those entities. Publishing to a broker is an explicit optional last step;
everything before it is local and touches only the catalog.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from core.device_catalog import get_catalog
from core.entity_model import entities_for_catalog_device, entities_to_dicts
from core.mqtt_discovery import (
    DEFAULT_DISCOVERY_PREFIX,
    DEFAULT_NODE_ID,
    build_all_payloads,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.device_catalog import DeviceCatalog
    from core.device_profile import DeviceProfile

logger = logging.getLogger(__name__)


class DiscoveryPublishError(RuntimeError):
    """The device was onboarded, but its discovery payloads could not reach the broker."""


def _firmware_report(profile: DeviceProfile, firmware_version: str | None) -> dict[str, Any]:
    range_payload = (
        profile.firmware_range.model_dump(mode="json") if profile.firmware_range else None
    )
    matches: bool | None = None
    if firmware_version and profile.firmware_range is not None:
        matches = profile.firmware_range.contains(firmware_version)
    return {"reported": firmware_version, "range": range_payload, "matches": matches}


def onboard_profile(  # noqa: PLR0913 - each keyword is an explicit caller decision
    profile: DeviceProfile,
    *,
    catalog: DeviceCatalog | None = None,
    command_handler: Callable[[str, Any], Any] | None = None,
    discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX,
    node_id: str = DEFAULT_NODE_ID,
    firmware_version: str | None = None,
    publisher: Any = None,
) -> dict[str, Any]:
    """Register ``profile`` and derive every consumer-facing artifact from it.

    An existing command handler on the same device is preserved unless the caller passes a new
    one: re-onboarding a profile must not silently turn a commandable device into a read-only
    one. When no handler exists the device is still onboarded, and its commands answer
    ``no_handler`` instead of pretending they were sent. A broker failure while publishing is
    raised as :class:`DiscoveryPublishError`; its original text stays in the log.
    """
    target = catalog if catalog is not None else get_catalog()
    existing = target.get(profile.id)
    if command_handler is None and existing is not None:
        command_handler = existing.command_handler
    device = target.upsert_from_profile(profile, command_handler=command_handler)
    device_dict = device.to_dict(include_handler=True)
    entities = entities_for_catalog_device(device_dict)
    pairs = build_all_payloads(
        device_dict, entities, discovery_prefix=discovery_prefix, node_id=node_id
    )
    discovery = [{"topic": topic, "payload": payload} for topic, payload in pairs]

    published: int | None = None
    if publisher is not None:
        try:
            published = int(publisher.publish_device(device_dict, entities))
        except Exception as exc:  # noqa: BLE001 - broker details stay in the server log
            logger.warning("Onboarding: discovery publish failed for %s: %s", profile.id, exc)
            raise DiscoveryPublishError("MQTT discovery publish failed") from exc

    firmware = _firmware_report(profile, firmware_version)
    return {
        "onboarded": True,
        "profile": {
            "id": profile.id,
            "version": profile.version,
            "firmware_range": firmware["range"],
        },
        "firmware": firmware,
        "device": device_dict,
        "entities": entities_to_dicts(entities),
        "count": len(entities),
        "discovery": discovery,
        "discovery_count": len(discovery),
        "published": published,
    }
