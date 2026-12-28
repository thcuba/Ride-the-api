"""Connectors: the devices ride-the-api talks to instead of hosting.

Adding a family of devices must not mean editing this file. A connector registers itself
(``@register_connector``) or arrives as an installed package advertising the
``ride_the_api.connectors`` entry point; this module only asks who is registered and hands each one
its own configuration section.

That is the difference between a project that works for its author and infrastructure other people
can build on: the core knows *that* connectors exist, never *which*.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from core.connectors.base import Connector, ConnectorBase, ConnectorKind, ConnectorReport
from core.connectors.registry import (
    build_from,
    load_entry_points,
    register_connector,
    registered_names,
)

if TYPE_CHECKING:
    from core.config import ConnectorsConfig

logger = logging.getLogger(__name__)

__all__ = [
    "Connector",
    "ConnectorBase",
    "ConnectorKind",
    "ConnectorReport",
    "build_connectors",
    "load_entry_points",
    "register_connector",
    "registered_names",
    "report_all",
]


def _load_builtin() -> None:
    """Import the connectors that ship with the project so they register themselves."""
    from core.connectors import homeassistant as _homeassistant  # noqa: F401, PLC0415
    from core.connectors import jsonmqtt as _jsonmqtt  # noqa: F401, PLC0415
    from core.connectors import midea as _midea  # noqa: F401, PLC0415
    from core.connectors import mova as _mova  # noqa: F401, PLC0415


def _section(config: ConnectorsConfig, name: str) -> Any:
    """The configuration a connector gets: its own named section, or nothing."""
    section = getattr(config, name, None)
    if section is not None:
        return section
    extra = getattr(config, "model_extra", None) or {}
    return extra.get(name)


def build_connectors(config: ConnectorsConfig | None) -> list[Connector]:
    """Every configured connector, built by its own factory.

    A connector that fails to build is skipped with its error logged: one broken family of devices
    must not stop the others from starting.
    """
    if config is None:
        return []
    _load_builtin()
    load_entry_points()
    sections = {name: _section(config, name) for name in registered_names()}
    built = build_from({name: section for name, section in sections.items() if section is not None})
    for connector in built:
        logger.info("Connector %s pronta (%s)", connector.name, connector.kind)
    return built


def report_all(connectors: list[Connector]) -> list[dict[str, Any]]:
    """Diagnostics. Deliberately without credentials: a report is not a secret store."""
    return [connector.report().to_dict() for connector in connectors]
