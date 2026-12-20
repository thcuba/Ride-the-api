"""Devices that ride-the-api talks *to*.

Until now every device came to us: we replaced its cloud and answered. Midea and Haier work the
other way round — they sit on the LAN, listening, and expect to be talked to. Same catalog, opposite
direction of the conversation.

A connector is what makes that difference invisible to everything downstream:

* it discovers or is handed the device, and registers it with its capabilities;
* it keeps the state fresh, and turns device-specific vocabulary into the standard one;
* it installs a command handler so ``POST /api/ha/devices/<id>/command`` works the same way it
  works for a device we host.

Two shapes exist, and they are honest about which one they are:

* **native** — we speak the device's protocol ourselves (``midea`` on port 6445). No dependency on
  anything else, but every protocol has to be implemented and, above all, verified on the device.
* **borrowed** — something else already speaks it (an existing Home Assistant integration), and we
  import what it knows (``homeassistant``). Less control, but it works today for families whose
  protocol is not ours to reimplement.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.device_catalog import CommandOutcome

logger = logging.getLogger(__name__)


@dataclass
class ConnectorExchange:
    """One request and the reply a connector genuinely received for it."""

    device_id: str
    vendor: str
    protocol: str
    method: str
    request: Any
    response: Any
    latency_ms: float
    connector: str = ""
    name: str = ""
    model: str = ""
    response_code: int | None = None


if TYPE_CHECKING:
    ConnectorExchangeRecorder = Callable[[ConnectorExchange], bool]
else:
    ConnectorExchangeRecorder = Any


class ConnectorKind(StrEnum):
    NATIVE = "native"
    BORROWED = "borrowed"


@dataclass
class ConnectorReport:
    """What a connector has to say about itself, for whoever has to debug it at 22:00."""

    name: str
    kind: ConnectorKind
    running: bool = False
    devices: list[str] = field(default_factory=list)
    last_error: str | None = None
    profile_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": str(self.kind),
            "running": self.running,
            "devices": list(self.devices),
            "last_error": self.last_error,
            "profile_id": self.profile_id,
        }


class Connector(Protocol):
    """The contract a connector honours. Deliberately small."""

    name: str
    kind: ConnectorKind

    def start(self) -> None:
        """Begin talking. Must not block, and must not raise for a device being offline."""
        ...

    def stop(self) -> None:
        """Stop cleanly; a thread left running is a bug, not a detail."""
        ...

    def report(self) -> ConnectorReport:
        """Current state, for diagnostics."""
        ...


class ConnectorBase:
    """Shared plumbing: one background thread, a stop flag, and error bookkeeping.

    A connector that dies must not take the process down, and must not disappear silently either:
    the error ends up in :meth:`report` where it can be read.
    """

    kind: ConnectorKind = ConnectorKind.NATIVE

    def __init__(self, name: str, profile_id: str = "") -> None:
        self.name = name
        # Il profilo che questo connettore istanzia, se ne ha uno: un connettore generico
        # puo' servire piu' profili, e allora ognuno ha il suo.
        self.profile_id = profile_id
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._devices: list[str] = []
        self._last_error: str | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._guarded_run, name=f"connector-{self.name}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._cleanup()

    def report(self) -> ConnectorReport:
        return ConnectorReport(
            name=self.name,
            kind=self.kind,
            running=self._thread is not None and self._thread.is_alive(),
            devices=list(self._devices),
            last_error=self._last_error,
            profile_id=self.profile_id,
        )

    # ── to implement ─────────────────────────────────────────────────────────────────────

    def _run(self) -> None:
        """The connector's own loop or one-shot setup."""
        raise NotImplementedError

    def _cleanup(self) -> None:
        """Release sockets, devices, subscriptions."""

    # ── internals ────────────────────────────────────────────────────────────────────────

    def _guarded_run(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - a connector failure is local, not global
            self._last_error = str(exc)
            logger.exception("Connector %s failed", self.name)

    def _record(self, *device_ids: str) -> None:
        for device_id in device_ids:
            if device_id not in self._devices:
                self._devices.append(device_id)


def accept(outcome: CommandOutcome) -> CommandOutcome:
    """Readability helper for handlers that just want to say 'this worked'."""
    return outcome
