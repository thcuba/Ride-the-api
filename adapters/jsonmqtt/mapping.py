"""Property and action maps for JSON-over-MQTT device protocols.

The identifiers a device puts on the wire are opaque pairs — ``siid``/``piid`` for a
property, ``siid``/``aiid`` for an action. This module keeps the translation table *outside*
the adapter: a mapping is data, either a dict or a JSON file, so adding a device family never
means editing code. Nothing here knows a vendor, a model or a feature name.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Wire identifiers are "service.instance" pairs rendered as "3.2".
IDENTIFIER_SEPARATOR = "."


def _format_identifier(service: Any, instance: Any) -> str:
    return f"{service}{IDENTIFIER_SEPARATOR}{instance}"


@dataclass(frozen=True)
class PropertyMap:
    """Wire identifier to name translation, plus the enum vocabulary of those names.

    ``properties`` maps ``"<siid>.<piid>"`` to a name, ``actions`` maps ``"<siid>.<aiid>"``
    to an action name, and ``enums`` maps a name to ``{wire_value: meaning}``. All three are
    plain data so a mapping file can describe any device without touching this module.
    """

    properties: dict[str, str] = field(default_factory=dict)
    actions: dict[str, str] = field(default_factory=dict)
    enums: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PropertyMap:
        """Build a map from an untrusted dict, ignoring malformed entries."""
        if not isinstance(data, dict):
            return cls()
        raw_props = data.get("properties") or {}
        raw_actions = data.get("actions") or {}
        raw_enums = data.get("enums") or {}
        return cls(
            properties={
                str(key): str(value) for key, value in raw_props.items() if isinstance(value, str)
            }
            if isinstance(raw_props, dict)
            else {},
            actions={
                str(key): str(value) for key, value in raw_actions.items() if isinstance(value, str)
            }
            if isinstance(raw_actions, dict)
            else {},
            enums={
                str(name): {str(k): str(v) for k, v in mapping.items()}
                for name, mapping in raw_enums.items()
                if isinstance(mapping, dict)
            }
            if isinstance(raw_enums, dict)
            else {},
        )

    @classmethod
    def load(cls, path: str | Path) -> PropertyMap:
        """Load a mapping file. A missing or broken file yields an empty map, never a crash.

        An empty map is a *silent* downgrade — names stop being resolved — so the caller is
        expected to log it. Failing hard would take a working installation down for a mistake
        that only affects readability.
        """
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls.from_dict(raw if isinstance(raw, dict) else None)

    # ── wire → name ─────────────────────────────────────────────────────────────────────

    def property_name(self, siid: Any, piid: Any) -> str | None:
        return self.properties.get(_format_identifier(siid, piid))

    def action_name(self, siid: Any, aiid: Any) -> str | None:
        return self.actions.get(_format_identifier(siid, aiid))

    # ── name → wire ─────────────────────────────────────────────────────────────────────

    def property_identifier(self, name: str) -> tuple[int, int] | None:
        for identifier, mapped in self.properties.items():
            if mapped == name:
                return _split_identifier(identifier)
        return None

    def action_identifier(self, name: str) -> tuple[int, int] | None:
        for identifier, mapped in self.actions.items():
            if mapped == name:
                return _split_identifier(identifier)
        return None

    # ── enum vocabulary ─────────────────────────────────────────────────────────────────

    def decode(self, name: str, value: Any) -> Any:
        """Turn a wire value into its meaning (``2`` → ``"paused"``) when the enum knows it."""
        table = self.enums.get(name)
        if not table:
            return value
        return table.get(str(value), value)

    def encode(self, name: str, value: Any) -> Any:
        """Turn a meaning back into its wire value, when the enum knows it."""
        table = self.enums.get(name)
        if not table:
            return value
        for wire, meaning in table.items():
            if meaning == value or wire == str(value):
                try:
                    return int(wire)
                except ValueError:
                    return wire
        return value

    def merge(self, other: PropertyMap) -> PropertyMap:
        """Overlay another map, letting a per-device file extend a shared one."""
        return PropertyMap(
            properties={**self.properties, **other.properties},
            actions={**self.actions, **other.actions},
            enums={**self.enums, **other.enums},
        )

    def describe(self) -> dict[str, int]:
        return {
            "properties": len(self.properties),
            "actions": len(self.actions),
            "enums": len(self.enums),
        }


def _split_identifier(identifier: str) -> tuple[int, int] | None:
    service, _, instance = identifier.partition(IDENTIFIER_SEPARATOR)
    try:
        return int(service), int(instance)
    except ValueError:
        return None
