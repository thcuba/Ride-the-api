"""One place where ride-the-api says what it knows about a device (a catalog, not the DB table).

Every protocol adapter discovers devices and then keeps learning things about them: a state, a
capability, whether it answers. Until now that knowledge lived inside each adapter, so anything
that wanted to *use* it — Home Assistant, a webhook, a future consumer — had to know the protocol.

This registry is that missing middle. Adapters write, consumers read, and neither knows the other.
A new project means a new adapter: the consumers do not change.

The vocabulary is the one already in ``adapters.base.models`` (``DeviceCapability``,
``DeviceState``), because a capability is a promise about behaviour, not about a vendor.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from adapters.base.models import DeviceCapability

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

logger = logging.getLogger(__name__)

# State fields worth persisting between restarts: capabilities and identity, not live values
# (a value from ten minutes ago is worse than no value at all).
PERSISTED_FIELDS = ("name", "model", "vendor", "protocol", "capabilities")


@dataclass
class RegisteredDevice:
    """A device as consumers see it: identity, capability, last known state."""

    device_id: str
    name: str = ""
    model: str = ""
    vendor: str = ""
    protocol: str = ""
    capabilities: set[DeviceCapability] = field(default_factory=set)
    state: dict[str, Any] = field(default_factory=dict)
    available: bool = False
    last_seen: float = 0.0
    command_handler: Callable[[str, Any], bool] | None = None

    def supports(self, capability: DeviceCapability) -> bool:
        return capability in self.capabilities

    def to_dict(self, include_handler: bool = False) -> dict[str, Any]:
        payload = {
            "device_id": self.device_id,
            "name": self.name or self.device_id,
            "model": self.model,
            "vendor": self.vendor,
            "protocol": self.protocol,
            "capabilities": sorted(str(capability) for capability in self.capabilities),
            "state": dict(self.state),
            "available": self.available,
            "last_seen": self.last_seen,
        }
        if include_handler:
            payload["has_command_handler"] = self.command_handler is not None
        return payload


class DeviceCatalog:
    """Thread-safe registry of devices, their capabilities and their last known state."""

    def __init__(self, persist_path: Path | None = None) -> None:
        self._devices: dict[str, RegisteredDevice] = {}
        self._lock = threading.RLock()
        self._persist_path = persist_path
        self._load()

    # ── write ────────────────────────────────────────────────────────────────────────────

    def upsert(self, device_id: str, **fields: Any) -> RegisteredDevice:
        """Create or update a device. Unknown fields are ignored, not invented."""
        with self._lock:
            device = self._devices.get(device_id)
            created = device is None
            if device is None:
                device = RegisteredDevice(device_id=device_id)
                self._devices[device_id] = device
            changed = created
            for key, value in fields.items():
                if key == "capabilities":
                    found = {_as_capability(item) for item in value}
                    capabilities = {item for item in found if item is not None}
                    if capabilities != device.capabilities:
                        device.capabilities = capabilities
                        changed = True
                elif key == "command_handler":
                    device.command_handler = value
                elif hasattr(device, key) and key != "device_id":
                    if getattr(device, key) != value:
                        setattr(device, key, value)
                        changed = True
            if created:
                logger.info(
                    "Device catalog: %s (%d capability/ies: %s)",
                    device.name or device_id,
                    len(device.capabilities),
                    ", ".join(sorted(str(capability) for capability in device.capabilities)) or "-",
                )
            if changed:
                self._persist()
            return device

    def update_state(self, device_id: str, **values: Any) -> bool:
        """Merge state fields. Returns True when something actually changed."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                device = self.upsert(device_id)
            changed = False
            for key, value in values.items():
                if device.state.get(key) != value:
                    device.state[key] = value
                    changed = True
            device.last_seen = time.time()
            device.available = True
            return changed

    def set_available(self, device_id: str, available: bool) -> None:
        with self._lock:
            device = self._devices.get(device_id)
            if device is not None and device.available != available:
                device.available = available

    def forget(self, device_id: str) -> bool:
        with self._lock:
            removed = self._devices.pop(device_id, None)
            if removed is not None:
                self._persist()
            return removed is not None

    # ── read ─────────────────────────────────────────────────────────────────────────────

    def get(self, device_id: str) -> RegisteredDevice | None:
        with self._lock:
            return self._devices.get(device_id)

    def all(self) -> list[RegisteredDevice]:
        with self._lock:
            return list(self._devices.values())

    def snapshot(self) -> list[dict[str, Any]]:
        return [device.to_dict(include_handler=True) for device in self.all()]

    def command(self, device_id: str, command: str, value: Any = None) -> tuple[bool, str]:
        """Send a command through whatever handler the device's adapter installed."""
        device = self.get(device_id)
        if device is None:
            return False, "unknown device"
        if device.command_handler is None:
            return False, "device has no command handler"
        try:
            return bool(device.command_handler(command, value)), "sent"
        except Exception as exc:  # noqa: BLE001 - a handler must not take the API down
            logger.warning("Device catalog: command %r on %s failed: %s", command, device_id, exc)
            return False, str(exc)

    # ── persistence ──────────────────────────────────────────────────────────────────────

    def _persist(self) -> None:
        """Keep identity and capabilities across restarts; never the live values."""
        if self._persist_path is None:
            return
        try:
            payload = [
                {
                    "device_id": device.device_id,
                    **{key: _persisted_value(device, key) for key in PERSISTED_FIELDS},
                }
                for device in self.all()
            ]
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._persist_path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            temp.replace(self._persist_path)
        except Exception as exc:  # noqa: BLE001 - persistence is a convenience, not a lifeline
            logger.debug("Device catalog: could not persist: %s", exc)

    def _load(self) -> None:
        if self._persist_path is None or not self._persist_path.exists():
            return
        try:
            entries = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Device catalog: could not load: %s", exc)
            return
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("device_id"):
                self.upsert(
                    str(entry["device_id"]), **{k: v for k, v in entry.items() if k != "device_id"}
                )


def _persisted_value(device: RegisteredDevice, key: str) -> Any:
    if key == "capabilities":
        return sorted(str(capability) for capability in device.capabilities)
    return getattr(device, key)


def _as_capability(value: Any) -> DeviceCapability | None:
    if isinstance(value, DeviceCapability):
        return value
    try:
        return DeviceCapability(str(value))
    except ValueError:
        logger.debug("Device catalog: unknown capability %r ignored", value)
        return None


# The process-wide catalog: adapters write into it, consumers read from it.
_registry = DeviceCatalog()


def get_catalog() -> DeviceCatalog:
    return _registry


def configure_catalog(persist_path: Path | None) -> DeviceCatalog:
    """Point the process catalog at a file so identity survives a restart."""
    global _registry  # noqa: PLW0603
    _registry = DeviceCatalog(persist_path)
    return _registry
