"""Connectors: the devices ride-the-api talks to instead of hosting."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from core.connectors.base import Connector, ConnectorBase, ConnectorKind, ConnectorReport

if TYPE_CHECKING:
    from core.config import ConnectorsConfig

logger = logging.getLogger(__name__)

__all__ = [
    "Connector",
    "ConnectorBase",
    "ConnectorKind",
    "ConnectorReport",
    "build_connectors",
]


def build_connectors(config: ConnectorsConfig) -> list[Connector]:
    """Turn configuration into running-capable connectors, skipping what is not configured."""
    from core.connectors.homeassistant import (  # noqa: PLC0415
        HomeAssistantConnector,
        specs_from_config,
    )
    from core.connectors.midea import MideaConnector, MideaDeviceSpec  # noqa: PLC0415

    built: list[Connector] = []
    midea = getattr(config, "midea", None)
    if midea is not None and midea.enabled and midea.devices:
        specs = []
        for device in midea.devices:
            if not device.token or not device.key:
                logger.warning(
                    "Connectors: Midea %s has no token/key, skipped (a V3 device answers nothing "
                    "without them)",
                    device.device_id,
                )
                continue
            specs.append(
                MideaDeviceSpec(
                    device_id=device.device_id,
                    ip=device.ip,
                    token=device.token,
                    key=device.key,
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
        if specs:
            built.append(MideaConnector(specs))

    for entry in getattr(config, "homeassistant", None) or []:
        if entry.devices:
            built.append(HomeAssistantConnector(specs_from_config([entry.model_dump()])[0]))
    return built


def report_all(connectors: list[Connector]) -> list[dict[str, Any]]:
    return [connector.report().to_dict() for connector in connectors]
