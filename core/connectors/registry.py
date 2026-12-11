"""Connectors anyone can add, without touching the core.

Until now adding a family of devices meant editing ``build_connectors`` — that is, everyone's
contribution went through the same file, and a mistake there broke every connector at once. For a
project meant to be used by people other than its author, that is the wrong shape.

Two ways in, both external:

* ``@register_connector("name")`` in code that is imported at startup;
* a Python package advertising ``ride_the_api.connectors`` as an entry point — installed with pip,
  discovered without editing this repository.

The core only knows *that* connectors exist, never *which*.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.connectors.base import Connector

logger = logging.getLogger(__name__)


# A factory takes the connector's own configuration section and returns a Connector, or a list of
# them, or None when it is not configured. Nothing else is assumed about it.
ConnectorFactory = Callable[[Any], "Connector | Iterable[Connector] | None"]

_FACTORIES: dict[str, ConnectorFactory] = {}


def register_connector(name: str) -> Callable[[ConnectorFactory], ConnectorFactory]:
    """Declare a connector factory under ``name``. Usable as a decorator."""

    def wrapper(factory: ConnectorFactory) -> ConnectorFactory:
        if name in _FACTORIES and _FACTORIES[name] is not factory:
            logger.warning("Connector %r registered twice: the last one wins", name)
        _FACTORIES[name] = factory
        logger.debug("Connector %r registered", name)
        return factory

    return wrapper


def registered_names() -> list[str]:
    return sorted(_FACTORIES)


def factory_for(name: str) -> ConnectorFactory | None:
    return _FACTORIES.get(name)


def load_entry_points(group: str = "ride_the_api.connectors") -> list[str]:
    """Pick up connectors installed as separate packages.

    A failure in someone else's package must not stop ours from starting: the error is logged and
    that connector is simply absent.
    """
    loaded: list[str] = []
    try:
        from importlib.metadata import entry_points  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - pragma: no cover
        return loaded
    try:
        found = entry_points(group=group)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Connector entry points unavailable: %s", exc)
        return loaded
    for entry in found:
        try:
            entry.load()
            loaded.append(entry.name)
        except Exception:
            logger.exception("Connector plugin %r failed to load", entry.name)
    return loaded


def build_from(sections: dict[str, Any]) -> list[Connector]:
    """Run every registered factory against its configuration section.

    ``sections`` maps a connector name to its configuration. A factory that raises is isolated: the
    others still build, which is the whole point of not having one function that knows them all.
    """
    built: list[Connector] = []
    for name in registered_names():
        section = sections.get(name)
        if section is None:
            continue
        factory = _FACTORIES[name]
        try:
            produced = factory(section)
        except Exception:
            logger.exception("Connector %r failed to build", name)
            continue
        if produced is None:
            continue
        if isinstance(produced, (list, tuple)):  # noqa: UP038
            built.extend(produced)
        else:
            # A factory may return a single Connector; the union above cannot be narrowed by
            # isinstance because Connector is a Protocol, so the cast is the honest statement.
            built.append(cast("Connector", produced))
    return built
